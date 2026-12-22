"""PostgreSQL source and chat runtime for the Beauty Studio stand."""

import json
import re
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from os import environ
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from sqlalchemy import DateTime, and_, cast, func, or_, select, text as sql_text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from database.database import make_engine, make_session_factory, session_scope
from database.models import APPLICATION_EVENT_TYPE, ApprovalRequest, BusinessEvent, Conversation, Message, PurchaseOrder
from database.neon import neon_tls, neon_url
from database.stand import LEGACY_DATABASE, LOCAL_HOSTS, check_stand, is_clean_database, is_local_database
from common.performance_profile import instrument_engine, timed
from runtime.model import DEFAULT_MODE
from web import services as web
from web.chat_notices import confirmed_effect, journal_notices

if TYPE_CHECKING:
    from runtime.agent import AgentRuntime


ORGANIZATION_ID = "beauty-studio-test"
USER_ID = "beauty-studio-manager"
DATABASE_NAME = LEGACY_DATABASE
MOSCOW = ZoneInfo("Europe/Moscow")
EXTERNAL_ACTIONS = frozenset({"dispatch_order", "send_supplier_message", "send_review"})

ACTIVITY_LABELS = {
    "supplier_email_review_required": ("Подлинность ответа поставщика не подтверждена",
                                       "Условия из письма не применены."),
    "supplier_email_received": ("Получен ответ поставщика по почте", "Ответ внесён в журнал."),
    "supplier_terms_verified": ("Условия поставщика сверены", "Управляющая подтвердила сверку условий для этой закупки."),
    "salon_data_changed": ("Обновлены данные салона", "Изменения из исходных файлов проверены."),
    "salon_data_analyzed": ("Проанализированы изменения салона", "Проверка потребности завершена."),
    "order_draft_prepared": ("Подготовлен черновик закупки", "Условия закупки сохранены в черновике."),
    "order_submission_started": ("Начата отправка заказа", "Результат отправки появится после проверки."),
    "order_submission_result": ("Результат отправки заказа", "Сохранён результат обращения к каналу закупок."),
    "approval_requested": ("Запрошено согласование", "Закупка передана на рассмотрение управляющему."),
    "approval_decided": ("Решение по согласованию", "Решение управляющего внесено в журнал."),
    "supplier_reply_received": ("Получен ответ поставщика", "Входящее сообщение зарегистрировано."),
    "supplier_reply_applied": ("Обработан ответ поставщика", "Результат обработки внесён в журнал."),
    "supplier_offer_updated": ("Обновлено предложение поставщика", "Новые условия сохранены в базе."),
    "supplier_message_result": ("Результат отправки сообщения поставщику", "Сохранено состояние доставки."),
    "daily_review": ("Подготовлено ежедневное ревью", "Отчёт сохранён в архиве."),
    "daily_review_result": ("Результат отправки ревью", "Сохранено состояние доставки отчёта."),
}

def _remote_tls(url, resources):
    if (url.drivername != "postgresql+psycopg" or not is_clean_database(url.database)
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", url.host or "") or not url.port
            or not url.username or not url.password or url.query):
        raise web.DataUnavailable("Для туннеля укажите адрес, порт и реквизиты чистой PostgreSQL без параметров URL.")
    names = {"sslrootcert": ("CA", "CERTIFICATE"), "sslcert": ("CERT", "CERTIFICATE"),
             "sslkey": ("KEY", "PRIVATE KEY")}
    material = {}
    for option, (name, marker) in names.items():
        pem = environ.get(f"RESTOKA_WEB_PG_{name}_PEM", "")
        if f"BEGIN {marker}" not in pem:
            raise web.DataUnavailable("Для туннеля нужны CA, клиентский сертификат и приватный ключ PostgreSQL.")
        material[option] = pem
    directory = Path(resources.enter_context(TemporaryDirectory(prefix="restoka-pg-")))
    paths = {}
    for option, pem in material.items():
        path = directory / option
        path.touch(mode=0o600)
        try:
            path.write_text(pem, encoding="ascii")
        except UnicodeError:
            raise web.DataUnavailable("Проверьте формат PEM для подключения к PostgreSQL.") from None
        paths[option] = str(path)
    return dict(paths, sslmode="verify-full", gssencmode="disable", ssl_min_protocol_version="TLSv1.2")


@timed("tokenizer.prepare")
def _prepare_public_tokenizer(model_mode):
    if environ.get("RESTOKA_WEB_FETCH_TOKENIZER") != "1":
        return
    from llm.tokens import DEEPSEEK_MODEL, DEEPSEEK_TOKENIZER_REPO, DEEPSEEK_TOKENIZER_REVISION

    try:
        if model_mode == "stub":
            import tiktoken

            tiktoken.get_encoding("o200k_base")
        elif (model_mode == "deepseek" and not environ.get("RESTOKA_TOKENIZER_PATH")
              and environ.get("RESTOKA_LLM_MODEL", DEEPSEEK_MODEL) == DEEPSEEK_MODEL):
            from huggingface_hub import hf_hub_download

            hf_hub_download(DEEPSEEK_TOKENIZER_REPO, "tokenizer.json",
                            revision=DEEPSEEK_TOKENIZER_REVISION, token=False)
    except Exception:
        raise web.DataUnavailable("Не удалось подготовить публичный токенизатор.") from None


@timed("backend.create")
def create_backend(database_url: str, *, model_mode: str = DEFAULT_MODE, snapshot_at: str = "",
                   remote: bool = False, neon: bool = False) -> "PostgresService":
    try:
        if remote and neon:
            raise ValueError("Select exactly one remote mode")
        url = neon_url(database_url) if neon else make_url(database_url)
    except (ArgumentError, ValueError):
        raise web.DataUnavailable("Некорректный RESTOKA_WEB_DATABASE_URL.") from None
    clean = is_clean_database(url.database)
    if not (remote or neon) and (not is_local_database(url) or (url.database != DATABASE_NAME and not clean)):
        raise web.DataUnavailable(
            "Укажите локальную PostgreSQL restoka_web_test или restoka_web_clean_<имя> без параметров URL."
        )
    if model_mode not in ("disabled", "stub", "deepseek"):
        raise web.DataUnavailable("Укажите disabled, stub или deepseek в RESTOKA_WEB_MODEL_MODE.")
    if snapshot_at and (model_mode != "stub" or _timestamp(snapshot_at) is None):
        raise web.DataUnavailable("Время снимка доступно в режиме stub и должно включать часовой пояс.")
    if snapshot_at and environ.get("RESTOKA_MAIL_MODE", "simulated") != "simulated":
        raise web.DataUnavailable("Почтовый режим требует текущего времени сервера.")
    stub = model_mode == "stub"
    if stub and environ.get("RESTOKA_LANGFUSE_ENABLED", "").strip().lower() in ("1", "true", "yes", "on"):
        raise web.DataUnavailable("Для режима stub отключите экспорт в Langfuse.")
    options = "-c statement_timeout=5000 -c lock_timeout=3000"
    if model_mode == "disabled":
        options += " -c default_transaction_read_only=on"
    with ExitStack() as resources:
        connect_args = {"connect_timeout": 3, "options": options}
        if remote:
            connect_args.update(_remote_tls(url, resources), channel_binding="require")
        if neon:
            connect_args.update(neon_tls())
        pool = {"pool_size": 4, "max_overflow": 0} if remote or neon else {}
        engine = make_engine(url, connect_args=connect_args, hide_parameters=remote or neon, **pool)
        instrument_engine(engine)
        resources.callback(engine.dispose)
        factory = make_session_factory(engine)
        if remote or neon:
            # Authenticate PostgreSQL before preparing the model or mail adapters.
            try:
                with engine.connect():
                    pass
            except SQLAlchemyError:
                raise web.DataUnavailable("Защищённое подключение к удалённой PostgreSQL недоступно.") from None
            _prepare_public_tokenizer(model_mode)
        runtime = _create_runtime(engine, model_mode, resources) if model_mode != "disabled" else None
        try:
            check_stand(factory, ORGANIZATION_ID, environ.get("RESTOKA_MAIL_MODE", "simulated") if runtime else None,
                        clean=clean)
        except (ValueError, SQLAlchemyError) as exc:
            raise web.DataUnavailable("Проверьте подготовку стенда и выбранный режим почты.") from exc
        return PostgresService(factory, runtime=runtime, now=_timestamp(snapshot_at),
                               resources=resources.pop_all())


@timed("backend.runtime_init")
def _create_runtime(engine: Engine, model_mode: str, resources: ExitStack) -> "AgentRuntime":
    from runtime.agent import AgentRuntime, RuntimeIdentity
    from runtime.mail import configured_mail
    from runtime.model import configured_runner
    from web.local_model import InventoryModel, stub_token_counter

    identity = RuntimeIdentity(organization_id=ORGANIZATION_ID, user_id=USER_ID)
    try:
        mail = configured_mail(make_session_factory(engine), ORGANIZATION_ID,
                               allow_live=is_clean_database(engine.url.database))
        runner = configured_runner(model_mode, resources, stub_client=InventoryModel,
                                   stub_token_counter=stub_token_counter, stub_name="local-inventory")
    except (RuntimeError, ValueError, SQLAlchemyError) as exc:
        raise web.DataUnavailable("Проверьте настройки модели, локальный токенизатор и конфигурацию почты.") from exc
    runtime = AgentRuntime(engine, runner=runner, identity=identity, services=mail.services() if mail else None)
    resources.callback(runtime.close)
    return runtime


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _text(value) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(MOSCOW) if parsed.tzinfo is not None else None


def _number(value: object) -> Decimal | None:
    try:
        parsed = Decimal(str(value))
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() and parsed >= 0 else None


def _payload(content):
    if isinstance(content, str):
        try:
            return json.loads(content)
        except ValueError:
            pass
    return content


def _user_text(content) -> str | None:
    payload = _payload(content)
    if isinstance(payload, dict) and "kind" in payload:
        return _text(_object(payload.get("data")).get("text")) if payload["kind"] == "user_message" else None
    return _text(content)


def _delivery(details: dict, event_id: str) -> tuple[web.DeliveryStatus, bool]:
    state = details.get("state")
    receipt = _object(details.get("receipt"))
    if state == "prepared":
        return "prepared", False
    if state not in ("sent", "delivered", "failed", "rejected") or (
        receipt.get("operation_id") != event_id or receipt.get("status") != state
    ):
        return "unknown", False
    if state in ("failed", "rejected"):
        return state, False
    reference = _text(receipt.get("reference"))
    sent = _timestamp(receipt.get("sent_at"))
    delivered = _timestamp(receipt.get("delivered_at"))
    observed = _timestamp(details.get("observed_at"))
    if not reference or not sent or (observed and sent > observed):
        return "unknown", False
    if state == "delivered" and (not delivered or delivered < sent or (observed and delivered > observed)):
        return "unknown", False
    return state, reference.startswith("mock-message:")


def _activity_status(event: BusinessEvent, details: dict) -> str | None:
    state = details.get("state")
    if event.type == "supplier_email_review_required":
        return "Условия не используются"
    if event.type == "supplier_email_received":
        if state == "superseded":
            return "Заменено подтверждённым ответом"
        if state == "review":
            return {
                "waiting": "Уточнение отправлено · ожидаем ответ",
                "verify_send": "Проверьте отправку запроса на уточнение",
                "needs_manager": "Условия не получены · требуется участие управляющей",
                "resolved": "Условия получены в другом ответе",
            }.get(details.get("clarification"), "Условия требуют уточнения")
        if state == "extract_pending":
            return "Проверяются условия письма"
        if state == "extracted":
            return "Предварительные условия"
        if details.get("sender_verified") is False:
            return "Предварительные условия"
        return "Условия подтверждены поставщиком" if details.get("full_confirmation") else "Условия не подтверждены"
    if event.type == "salon_data_analyzed":
        return {"completed": "Готово", "failed": "Ошибка анализа", "needs_review": "Требуется проверка",
                "awaiting_approval": "Ожидает согласования", "awaiting_supplier": "Ожидает ответа поставщика",
                "unknown": "Требуется сверка"}.get(state)
    if event.type == "salon_data_changed" and details.get("conflicts"):
        return "Есть конфликты с текущими данными"
    if event.type in ("daily_review_result", "supplier_message_result"):
        identity = _text(details.get("message_event_id"))
        delivery, simulated = _delivery(details, identity) if identity else ("unknown", False)
        if details.get("clarification") is True and delivery == "unknown":
            return "Требуется сверка отправки"
        label = web.DELIVERY_LABELS[delivery]
        return f"{label} · тестовый канал" if simulated else label
    if event.type == "approval_decided":
        return {"approved": "Подтверждено управляющим", "rejected": "Отклонено управляющим"}.get(_text(state))
    if event.type == "order_submission_result":
        receipt = _object(details.get("receipt"))
        if state == "sent":
            reference = _text(receipt.get("reference"))
            if (not reference or receipt.get("outcome") != state
                    or not _text(details.get("submission_id"))
                    or receipt.get("submission_id") != details.get("submission_id")):
                return "Отправка не подтверждена"
            return "Отправлено · тестовый канал" if reference.startswith("mock-order:") else "Отправлено"
        return {"failed": "Ошибка отправки", "rejected": "Отправка отклонена",
                "unknown": "Отправка не подтверждена"}.get(_text(state))
    return None


def _email_activity(details):
    if options := details.get("options"):
        lines = [str(details.get("supplier_id", ""))]
        for index, option in enumerate(options, 1):
            quantity = f"{option['quantity']} {option['unit']}"
            if option.get("lot_total_rub") is not None:
                price = f"{option['lot_total_rub']} ₽ за партию"
            elif option.get("unit_price_rub") is not None:
                price = f"{option['unit_price_rub']} ₽ за единицу"
            else:
                price = "цена требует уточнения"
            fee, eta = option.get("delivery_fee_rub"), option.get("delivery_date")
            delivery = (f"доставка {fee} ₽, {eta}" if fee is not None and eta
                        else "условия доставки требуют уточнения")
            fixed = " · партия целиком" if option["fixed"] else ""
            total = ""
            if fee is not None and option.get("lot_total_rub") is not None:
                total = f" · итого {Decimal(option['lot_total_rub']) + Decimal(fee):f} ₽"
            lines.append(f"{index}. {option['material']} · {quantity}{fixed} · {price} · {delivery}{total}")
        return "  \n".join(filter(None, lines))
    parsed = _object(details.get("parsed"))
    fields = [str(details.get("supplier_id", ""))]
    if details.get("state") not in ("review", "extract_pending") and not (
        parsed.get("uncertain") or parsed.get("ambiguities")
    ):
        fields.extend(str(parsed[key]) for key in ("material", "quantity") if parsed.get(key) is not None)
        for key, label in (("unit_price_rub", "цена за единицу"), ("delivery_fee_rub", "стоимость доставки")):
            if parsed.get(key) is not None:
                fields.append(f"{label} {parsed[key]} ₽")
    return " · ".join(filter(None, fields)) or "Ответ внесён в журнал."


def _wakeup_activity(event):
    details = _object(event.details)
    result = _object(_object(details.get("execution")).get("result"))
    execution = _object(details.get("execution"))
    if _object(result.get("facts")).get("reason") == "stock_confirmation_required":
        description, status = "Подтвердите актуальность складского учёта. Закупка не начата.", "Ожидает данных"
    elif execution.get("operation_outcome") == "unknown" or details.get("dispatch_error"):
        description, status = "Перед повторными действиями проверьте журнал операций.", "Требуется сверка"
    elif details.get("state") == "missed":
        description, status = "Запуск не состоялся в отведённое время.", "Пропущено"
    elif not result:
        description, status = "Окончательный результат пока не сохранён.", "Выполняется"
    elif result.get("technical_status") != "completed":
        reasons = {
            "truncated_response": "Ответ модели оборвался.",
            "model_round_limit": "Достигнут лимит раундов модели.",
            "context_limit": "Достигнут лимит контекста модели.",
            "timeout": "Истекло время выполнения.",
        }
        description, status = reasons.get(_object(result.get("metadata")).get("technical_reason"),
                                          "Проверка завершилась технической ошибкой."), "Ошибка анализа"
    elif result.get("process_status") == "waiting":
        status = {"awaiting_approval": "Ожидает согласования", "awaiting_supplier": "Ожидает ответа поставщика"}.get(
            _object(result.get("metadata")).get("autonomous_status"), "Требуется проверка")
        description = _text(result.get("text")) or "Требуется проверка результата анализа."
    else:
        description, status = "Проверка потребности завершена.", "Готово"
    occurred = _timestamp(details.get("occurred_at") or details.get("started_at") or details.get("planned_at"))
    if occurred:
        return web.ActivityEvent(event.id, "scheduled_wakeup", occurred, "Утренняя проверка закупок",
                                 description, status)


class PostgresService(web.RestokaService):
    is_demo = False

    def __init__(self, factory: sessionmaker[Session], *, runtime: "AgentRuntime | None" = None,
                 now: datetime | None = None, resources: ExitStack | None = None):
        self._factory = factory
        self._runtime = runtime
        self._now = now
        self._resources = resources
        self.can_chat = runtime is not None
        self.can_decide_approvals = runtime is not None

    def close(self) -> None:
        if self._resources is not None:
            self._resources.close()

    @contextmanager
    def _read(self) -> Iterator[Session]:
        try:
            with session_scope(self._factory) as session:
                session.execute(sql_text("SET TRANSACTION READ ONLY"))
                yield session
        except SQLAlchemyError:
            raise web.DataUnavailable(
                "Не удалось прочитать данные PostgreSQL. Проверьте подключение к локальному стенду."
            ) from None

    @staticmethod
    def _owned_conversations():
        return select(Conversation.id).where(
            Conversation.organization_id == ORGANIZATION_ID, Conversation.user_id == USER_ID,
        )

    @staticmethod
    def _messages():
        return select(Message).join(Conversation, and_(
            Conversation.organization_id == Message.organization_id,
            Conversation.id == Message.conversation_id,
        )).where(Conversation.organization_id == ORGANIZATION_ID, Conversation.user_id == USER_ID)

    @timed("history.dialog_list")
    def list_conversations(self) -> tuple[web.Conversation, ...]:
        received = select(func.max(cast(
            BusinessEvent.details["received_at"].as_string(), DateTime(timezone=True),
        ))).where(
            BusinessEvent.organization_id == Conversation.organization_id,
            BusinessEvent.type == APPLICATION_EVENT_TYPE,
            BusinessEvent.details["kind"].as_string() == "user_message",
            BusinessEvent.details["user_id"].as_string() == USER_ID,
            BusinessEvent.details["conversation_id"].as_string() == Conversation.id,
        ).scalar_subquery()
        # Older conversations lack a wall-clock journal timestamp. Keep their saved dates.
        last_user_message = select(func.max(Message.created_at)).where(
            Message.organization_id == Conversation.organization_id,
            Message.conversation_id == Conversation.id,
            Message.role == "user",
        ).scalar_subquery()
        with self._read() as session:
            ids = session.scalars(self._owned_conversations().order_by(
                func.coalesce(received, last_user_message, Conversation.created_at).desc(),
                Conversation.created_at.desc(), Conversation.id,
            )).all()
            titles = {}
            candidates = self._messages().with_only_columns(Message.conversation_id, Message.content).where(
                Message.role == "user",
            ).order_by(Message.sequence)
            for row in session.execute(candidates):
                if row.conversation_id not in titles and (message := _user_text(row.content)):
                    titles[row.conversation_id] = web.conversation_title(message)
            return tuple(web.Conversation(identity, titles.get(identity, "Диалог без названия"), ()) for identity in ids)

    @timed("history.dialog_messages")
    def get_conversation(self, conversation_id: str) -> web.Conversation | None:
        with self._read() as session:
            if session.scalar(self._owned_conversations().where(Conversation.id == conversation_id)) is None:
                return None
            events = dict(session.execute(select(BusinessEvent.id, BusinessEvent.details).where(
                BusinessEvent.organization_id == ORGANIZATION_ID, BusinessEvent.type == APPLICATION_EVENT_TYPE,
                BusinessEvent.details["user_id"].as_string() == USER_ID,
                BusinessEvent.details["conversation_id"].as_string() == conversation_id,
            )).all())
            rows = session.scalars(self._messages().where(
                Message.conversation_id == conversation_id,
            ).order_by(Message.sequence))
            transcript = []
            title = None
            user_turn = False
            simulated_channel = simulated_action = False
            calls = {}
            effects = []
            user_index = None

            def finish_turn():
                if user_index is not None and user_index == len(transcript) - 1 and effects:
                    user = transcript[user_index]
                    if any(notice.level in ("error", "warning") for notice in user.notices):
                        transcript[user_index] = replace(user, notices=(*user.notices, *dict.fromkeys(effects)))

            for row in rows:
                if row.role == "tool":
                    if name := calls.pop(row.tool_call_id, None):
                        result = _object(_payload(row.content))
                        if simulated_channel and name in EXTERNAL_ACTIONS:
                            outcome = _object(result.get("error")).get("operation_outcome")
                            simulated_action |= result.get("ok") is True or outcome in ("failed", "unknown")
                        if effect := confirmed_effect(name, result, simulated=simulated_channel):
                            effects.append(effect)
                    continue
                if row.tool_calls:
                    if user_index is not None:
                        calls.update((_text(call.get("id")), _text(_object(call.get("function")).get("name")))
                                     for call in row.tool_calls if isinstance(call, dict) and _text(call.get("id")))
                    continue
                if row.role == "user":
                    finish_turn()
                    message = _user_text(row.content)
                    user_turn = message is not None
                    event_id = _text(_object(_payload(row.content)).get("event_id"))
                    details = _object(events.get(event_id))
                    simulated_channel = "simulated" in (
                        details.get("external_mode"), _object(details.get("execution")).get("external_mode"),
                    )
                    simulated_action = False
                    calls.clear()
                    effects.clear()
                    user_index = None
                    if user_turn and title is None:
                        title = web.conversation_title(message)
                    if message:
                        user_index = len(transcript)
                        transcript.append(web.ChatMessage(
                            "user", message, request_id=_text(details.get("request_id")),
                            notices=journal_notices(details),
                        ))
                else:
                    if user_turn and (message := _text(row.content)):
                        transcript.append(web.ChatMessage("assistant", message, simulated_action))
            finish_turn()
            return web.Conversation(conversation_id, title or "Диалог без названия", tuple(transcript))

    def submit_chat(self, submission: web.ChatSubmission) -> web.ChatFeedback:
        if self._runtime is None:
            raise web.MessageError("Агент ещё не подключён. Доступна только история диалогов.")
        from pydantic import ValidationError
        from runtime.agent import ConversationUnavailable, ExecutionUnresolved, RequestConflict, UserMessage

        try:
            message = UserMessage(request_id=submission.request_id, conversation_id=submission.conversation_id,
                                  text=submission.text)
        except ValidationError:
            raise web.MessageError("Введите сообщение длиной от 1 до 4000 символов.") from None
        try:
            execution = self._runtime.handle_user_message(message, now=self._now)
        except ConversationUnavailable:
            raise web.MessageError("Диалог недоступен. Откройте другой или начните новый.") from None
        except RequestConflict:
            raise web.MessageError("Эта отправка уже связана с другим запросом.") from None
        except ExecutionUnresolved as exc:
            return web.ChatFeedback(exc.conversation_id, unresolved=True)
        except Exception:
            # A connection loss during claim can leave a committed request in PostgreSQL.
            return web.ChatFeedback(submission.conversation_id, unresolved=True)
        return web.ChatFeedback(execution.conversation_id)

    @staticmethod
    def _events(*types: str):
        return select(BusinessEvent).where(
            BusinessEvent.organization_id == ORGANIZATION_ID, BusinessEvent.type.in_(types),
        )

    def list_reviews(self) -> tuple[web.Review, ...]:
        reviews = []
        with self._read() as session:
            for event in session.scalars(self._events("daily_review")):
                details = _object(event.details)
                request = _object(details.get("request"))
                body = _text(request.get("body"))
                prepared = _timestamp(details.get("prepared_at"))
                try:
                    report_date = date.fromisoformat(_text(request.get("report_date")) or "")
                except ValueError:
                    continue
                if body and prepared:
                    delivery, simulated = _delivery(details, event.id)
                    reviews.append((event.id, web.Review(
                        report_date, prepared, body, delivery, simulated_delivery=simulated,
                    )))
        # Older operation-keyed records can contain several versions for one day.
        versions = sorted(reviews, key=lambda pair: (pair[1].prepared_at, pair[0]))
        by_date = {review.report_date: review for _, review in versions}
        return tuple(by_date[day] for day in sorted(by_date, reverse=True))

    def list_activity(self) -> tuple[web.ActivityEvent, ...]:
        events = []
        with self._read() as session:
            metadata = BusinessEvent.details
            rows = session.scalars(select(BusinessEvent).where(BusinessEvent.organization_id == ORGANIZATION_ID,
                or_(BusinessEvent.type.in_(ACTIVITY_LABELS),
                    and_(BusinessEvent.type == APPLICATION_EVENT_TYPE,
                         or_(metadata["kind"].as_string() == "scheduled_wakeup",
                             and_(metadata["kind"].as_string() == "scheduler_slot",
                                  metadata["event_kind"].as_string() == "scheduled_wakeup",
                                  metadata["state"].as_string().in_(("started", "missed")))))),
            )).all()
            wakeups = {row.id for row in rows if row.type == APPLICATION_EVENT_TYPE
                       and _object(row.details).get("kind") == "scheduled_wakeup"}
            emails = {row.id for row in rows if row.type == "supplier_email_received"}
            for event in rows:
                details = _object(event.details)
                if event.type == APPLICATION_EVENT_TYPE:
                    if details.get("runtime_event_id") not in wakeups and (item := _wakeup_activity(event)):
                        events.append(item)
                    continue
                if event.type == "supplier_reply_received" and details.get("message_id") in emails:
                    continue
                occurred = _timestamp(details.get("occurred_at"))
                title, description = ACTIVITY_LABELS[event.type]
                if event.type == "supplier_email_received":
                    description = _email_activity(details)
                elif event.type == "supplier_message_result" and details.get("clarification") is True:
                    title = "Запрос на уточнение условий поставки"
                    description = "Агент запросил у поставщика недостающие условия по исходной переписке."
                if occurred or event.date:
                    moment = occurred or datetime.combine(event.date, time.min, tzinfo=MOSCOW)
                    events.append(web.ActivityEvent(
                        event.id, event.type, moment, title,
                        (_text(details.get("summary")) or description) if event.type == "salon_data_analyzed" else description,
                        _activity_status(event, details), has_time=occurred is not None,
                    ))
        return tuple(sorted(events, key=lambda event: (event.occurred_at, event.id), reverse=True))

    def list_approvals(self) -> tuple[web.Approval, ...]:
        query = select(ApprovalRequest, PurchaseOrder).outerjoin(PurchaseOrder, and_(
            PurchaseOrder.organization_id == ApprovalRequest.organization_id,
            PurchaseOrder.id == ApprovalRequest.order_id,
        )).where(ApprovalRequest.organization_id == ORGANIZATION_ID).order_by(
            ApprovalRequest.created_at.desc(), ApprovalRequest.id,
        )
        with self._read() as session:
            rows = session.execute(query).all()
            if not rows:
                return ()
            snapshots = {}
            for event in session.scalars(self._events("approval_requested").order_by(
                BusinessEvent.date.asc().nulls_first(), BusinessEvent.id,
            )):
                details = _object(event.details)
                snapshot_id = (_text(details.get("approval_id")), _text(details.get("order_id")))
                snapshots[snapshot_id] = details
            executions = {}
            submissions = {}
            approval_ids = [row.id for row, _ in rows]
            order_ids = [row.order_id for row, _ in rows if row.order_id]
            for event in session.scalars(self._events(APPLICATION_EVENT_TYPE, "order_submission").where(
                ((BusinessEvent.type == "order_submission")
                 & BusinessEvent.details["order_id"].as_string().in_(order_ids))
                | ((BusinessEvent.details["kind"].as_string() == "manager_decision")
                   & BusinessEvent.details["approval_id"].as_string().in_(approval_ids)),
            )):
                details = _object(event.details)
                if event.type == "order_submission":
                    submissions[details.get("order_id")] = {**details, "submission_id": event.id}
                else:
                    executions[details.get("approval_id")] = details
            return tuple(_approval(
                row, order, snapshots.get((row.id, row.order_id), {}),
                _purchase_status(row, executions.get(row.id, {}), submissions.get(row.order_id, {})),
            ) for row, order in rows)

    def apply_approval(self, approval_id: str, action: web.ApprovalAction, comment: str = "", *,
                       supplier_terms_verified: bool = False) -> web.Approval:
        if self._runtime is None:
            raise web.ApprovalError("Для обработки согласований включите режим агента.")
        if action not in ("approved", "rejected") or comment:
            raise web.ApprovalError("Доступны подтверждение и отклонение без комментария.")
        from harness.contracts import ManagerDecision
        from pydantic import ValidationError
        from runtime.agent import ApprovalUnavailable, ExecutionUnresolved, RequestConflict

        try:
            decision = ManagerDecision(approval_id=approval_id, decision=action, decided_by=USER_ID)
            if supplier_terms_verified:
                self._runtime.handle_manager_decision(decision, now=self._now, supplier_terms_verified=True)
            else:
                self._runtime.handle_manager_decision(decision, now=self._now)
        except (ValidationError, ApprovalUnavailable):
            raise web.ApprovalError("Заявка недоступна или решение уже принято.") from None
        except RequestConflict:
            raise web.ApprovalError("По этой заявке уже принято другое решение. Обновите страницу.") from None
        except (ExecutionUnresolved, SQLAlchemyError):
            # Re-read durable state. The transaction may have been committed.
            pass
        for item in self.list_approvals():
            if item.id == approval_id and item.status == action:
                return item
        raise web.ApprovalError("Решение не подтверждено журналом. Сверьте состояние заявки перед новым действием.")


def _purchase_status(row: ApprovalRequest, execution: dict, submission: dict) -> str | None:
    if row.status not in ("approved", "rejected"):
        return None
    if row.status == "rejected":
        return "Обработка закупки остановлена." if execution else None
    if row.order_id is None:
        return "Связанный заказ отсутствует."
    state = submission.get("state")
    receipt = _object(submission.get("receipt"))
    if state == "sent" and receipt.get("submission_id") == submission["submission_id"] and (
        receipt.get("outcome") == "sent" and (reference := _text(receipt.get("reference")))
    ):
        return "Отправлено · тестовый канал" if reference.startswith("mock-order:") else "Отправлено"
    if state in ("unknown", "sending", "sent"):
        return "Исход отправки не подтверждён. Требуется сверка."
    if state in ("failed", "rejected"):
        return {"failed": "Ошибка отправки", "rejected": "Отправка отклонена"}[state]
    if execution.get("state") == "running":
        return "Продолжение закупки не завершено. Проверьте историю действий."
    outcome = _object(execution.get("execution"))
    if outcome.get("operation_outcome") == "unknown":
        return "Исход отправки не подтверждён. Требуется сверка."
    run = _object(outcome.get("result"))
    if _object(run.get("metadata")).get("purchase_recheck_failed"):
        return "Отправка не началась. Закупка не прошла повторную проверку."
    if run.get("technical_status") in ("error", "timeout", "limit_exceeded", "cancelled"):
        return "Обработка закупки прервана. Отправка не подтверждена."
    if state == "prepared":
        return "Заказ подготовлен к отправке."
    if execution:
        return "Отправка не началась."
    return None


def _approval(row: ApprovalRequest, order: PurchaseOrder | None, snapshot: dict, purchase_status: str | None) -> web.Approval:
    terms = _object(snapshot.get("terms"))
    saved_order = _object(terms.get("order")) or _object(snapshot.get("order"))
    offer = _object(terms.get("offer"))
    quote = _object(terms.get("quoted_option"))
    use_current_order = not saved_order and order is not None
    if use_current_order:
        saved_order = {field: getattr(order, field) for field in ("material", "supplier_id", "quantity", "total_rub")}
    status = row.status if row.status in ("pending", "approved", "rejected") else "unknown"
    try:
        delivery_date = date.fromisoformat(offer.get("delivery_date") or "")
    except ValueError:
        delivery_date = None
    return web.Approval(
        id=row.id,
        order_id=row.order_id,
        created_at=row.created_at.astimezone(MOSCOW),
        supplier=_text(saved_order.get("supplier_id")),
        material=_text(saved_order.get("material")),
        quantity=_number(saved_order.get("quantity")),
        unit=_text(quote.get("unit")) or _text(saved_order.get("unit")),
        unit_price_rub=_number(offer.get("unit_price_rub")),
        reason=row.reason,
        explanation=None,
        status=status,
        decided_at=row.decided_at.astimezone(MOSCOW) if row.decided_at else None,
        stored_total_rub=_number(saved_order.get("total_rub")),
        terms_from_current_order=use_current_order,
        purchase_status=purchase_status,
        delivery_fee_rub=_number(offer.get("delivery_fee_rub")),
        delivery_date=delivery_date,
        supplier_terms_verification_required=snapshot.get("supplier_terms_verification_required") is True,
        lot_total_rub=_number(quote.get("lot_total_rub")),
        fixed_lot=quote.get("fixed") is True,
    )
