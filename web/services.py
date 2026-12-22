"""Контракт между страницами Streamlit и источником данных Restoka."""

from abc import abstractmethod
from collections.abc import MutableMapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class ChatNotice:
    level: Literal["error", "warning", "info"]
    text: str


@dataclass(frozen=True)
class ChatMessage:
    role: Literal["user", "assistant"]
    text: str
    simulated_action: bool = False
    request_id: str | None = None
    notices: tuple[ChatNotice, ...] = ()


@dataclass(frozen=True)
class Conversation:
    id: str
    title: str
    messages: tuple[ChatMessage, ...]


@dataclass(frozen=True)
class ChatSubmission:
    request_id: str
    conversation_id: str | None
    text: str


@dataclass(frozen=True)
class ChatFeedback:
    conversation_id: str | None
    unresolved: bool = False
    message: str | None = None


DeliveryStatus = Literal["prepared", "sent", "delivered", "failed", "rejected", "unknown"]
DELIVERY_LABELS = {
    "prepared": "Подготовлено к отправке",
    "sent": "Отправлено",
    "delivered": "Доставлено",
    "failed": "Ошибка доставки",
    "rejected": "Отправка отклонена",
    "unknown": "Доставка не подтверждена",
}


@dataclass(frozen=True)
class Review:
    report_date: date
    prepared_at: datetime
    text: str
    delivery_status: DeliveryStatus | None = None
    limitations: tuple[str, ...] = ()
    simulated_delivery: bool = False


@dataclass(frozen=True)
class ActivityEvent:
    id: str
    type: str
    occurred_at: datetime
    title: str
    description: str
    status: str | None = None
    has_time: bool = True


ApprovalAction = Literal["approved", "rejected", "request_clarification"]
ApprovalStatus = Literal["pending", "clarification_requested", "approved", "rejected", "unknown"]


@dataclass(frozen=True)
class Clarification:
    text: str
    requested_at: datetime


@dataclass(frozen=True)
class Approval:
    id: str
    order_id: str | None
    created_at: datetime
    supplier: str | None
    material: str | None
    quantity: int | Decimal | None
    unit: str | None
    unit_price_rub: Decimal | None
    reason: str
    explanation: str | None
    status: ApprovalStatus = "pending"
    decided_at: datetime | None = None
    comment: str = ""
    clarification: Clarification | None = None
    stored_total_rub: Decimal | None = None
    terms_from_current_order: bool = False
    purchase_status: str | None = None
    delivery_fee_rub: Decimal | None = None
    delivery_date: date | None = None
    supplier_terms_verification_required: bool = False
    lot_total_rub: Decimal | None = None
    fixed_lot: bool = False

    @property
    def awaiting_decision(self) -> bool:
        return self.status in ("pending", "clarification_requested")

    @property
    def total_rub(self) -> Decimal | None:
        if self.quantity is not None and self.unit_price_rub is not None:
            return self.quantity * self.unit_price_rub
        return None


def conversation_title(text: str) -> str:
    title = " ".join(text.split())
    return title if len(title) <= 48 else title[:47].rstrip() + "…"


class DataUnavailable(Exception):
    """Безопасное сообщение об источнике данных."""


class MessageError(Exception):
    """Безопасное сообщение об ошибке для интерфейса."""


class ApprovalError(Exception):
    """Безопасное сообщение об обработке заявки."""


class RestokaService(Protocol):
    can_chat: bool
    can_decide_approvals: bool

    @property
    @abstractmethod
    def is_demo(self) -> bool: ...

    def list_conversations(self) -> tuple[Conversation, ...]: ...
    def get_conversation(self, conversation_id: str) -> Conversation | None: ...
    def submit_chat(self, submission: ChatSubmission) -> ChatFeedback: ...
    def list_reviews(self) -> tuple[Review, ...]: ...
    def list_activity(self) -> tuple[ActivityEvent, ...]: ...
    def list_approvals(self) -> tuple[Approval, ...]: ...
    def apply_approval(self, approval_id: str, action: ApprovalAction, comment: str = "", *,
                       supplier_terms_verified: bool = False) -> Approval: ...


class DemoService(RestokaService):
    is_demo = True
    can_chat = True
    can_decide_approvals = True

    def __init__(self, state: MutableMapping[str, object]):
        from web.demo_data import APPROVALS, CONVERSATIONS

        self._state = state
        if "restoka_conversations" not in state:
            state["restoka_conversations"] = {chat.id: chat for chat in CONVERSATIONS}
        if "restoka_approvals" not in state:
            state["restoka_approvals"] = {item.id: item for item in APPROVALS}

    @property
    def _conversations(self) -> dict[str, Conversation]:
        return self._state["restoka_conversations"]

    def list_conversations(self) -> tuple[Conversation, ...]:
        return tuple(reversed(self._conversations.values()))

    def get_conversation(self, conversation_id: str) -> Conversation | None:
        return self._conversations.get(conversation_id)

    def send_message(self, conversation_id: str | None, text: str) -> Conversation:
        from web.demo_data import reply

        text = text.strip()
        if not text or len(text) > 4000:
            raise MessageError("Введите сообщение длиной от 1 до 4000 символов.")
        if conversation_id is None:
            chat = Conversation(uuid4().hex, conversation_title(text), ())
        else:
            chat = self.get_conversation(conversation_id)
            if chat is None:
                raise MessageError("Диалог недоступен. Откройте другой или начните новый.")

        updated = replace(chat, messages=(
            *chat.messages, ChatMessage("user", text),
            ChatMessage("assistant", reply(text, chat.messages)),
        ))
        self._conversations.pop(updated.id, None)
        self._conversations[updated.id] = updated
        return updated

    def submit_chat(self, submission: ChatSubmission) -> ChatFeedback:
        return ChatFeedback(self.send_message(submission.conversation_id, submission.text).id)

    def list_reviews(self) -> tuple[Review, ...]:
        from web.demo_data import REVIEWS

        return tuple(sorted(REVIEWS, key=lambda item: item.report_date, reverse=True))

    def list_activity(self) -> tuple[ActivityEvent, ...]:
        from web.demo_data import ACTIVITY

        return tuple(sorted(ACTIVITY, key=lambda item: item.occurred_at, reverse=True))

    @property
    def _approvals(self) -> dict[str, Approval]:
        return self._state["restoka_approvals"]

    def list_approvals(self) -> tuple[Approval, ...]:
        return tuple(sorted(self._approvals.values(), key=lambda item: item.created_at, reverse=True))

    def apply_approval(self, approval_id: str, action: ApprovalAction, comment: str = "", *,
                       supplier_terms_verified: bool = False) -> Approval:
        item = self._approvals.get(approval_id)
        if item is None:
            raise ApprovalError("Заявка не найдена.")
        if not item.awaiting_decision:
            raise ApprovalError("По этой заявке уже принято решение.")

        text = comment.strip()
        now = datetime.now(ZoneInfo("Europe/Moscow"))
        if action == "request_clarification":
            if item.clarification is not None:
                raise ApprovalError("По этой заявке уже запрошено уточнение.")
            if not text:
                raise ApprovalError("Напишите, что нужно уточнить.")
            updated = replace(item, status="clarification_requested", clarification=Clarification(text, now))
        elif action in ("approved", "rejected"):
            updated = replace(item, status=action, decided_at=now, comment=text)
        else:
            raise ApprovalError("Неизвестное действие.")

        self._approvals[approval_id] = updated
        return updated
