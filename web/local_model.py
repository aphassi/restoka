"""Offline model transport for the explicitly selected local chat test."""

import json
from datetime import datetime
from hashlib import sha1, sha256
from os import environ
from pathlib import Path
from tempfile import gettempdir
from zoneinfo import ZoneInfo

from common.performance_profile import timed
from web.services import DataUnavailable


O200K_BLOB = "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken"
O200K_DIGEST = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"


def stub_token_counter():
    """Use the project's BPE vocabulary. Reject an unprepared cache before tiktoken can fetch it."""
    import tiktoken

    default_cache = str(Path(gettempdir()) / "data-gym-cache")
    cache_dir = environ.get("TIKTOKEN_CACHE_DIR", environ.get("DATA_GYM_CACHE_DIR", default_cache))
    if cache_dir:
        cache_file = Path(cache_dir) / sha1(O200K_BLOB.encode()).hexdigest()
        try:
            if sha256(cache_file.read_bytes()).hexdigest() == O200K_DIGEST:
                encoding = tiktoken.get_encoding("o200k_base")
                return lambda value: len(encoding.encode_ordinary(value))
        except OSError:
            pass
    raise DataUnavailable("Для тестовой модели сначала подготовьте локальный кэш токенизатора o200k_base.")


class InventoryModel:
    """Local responses for inventory and trusted purchase continuations."""

    @timed("agent.stub")
    def complete(self, *, model, messages, tools, temperature):
        # The event precedes the tool round trips. A chat message containing
        # these words still has kind=user_message.
        event = {}
        if messages[3]["role"] == "user" and isinstance(messages[3]["content"], str):
            try:
                event = json.loads(messages[3]["content"])
            except ValueError:
                pass
        if isinstance(event, dict) and event.get("kind") == "manager_decision":
            return _manager_response(messages, event)
        previous = messages[-1]
        if previous["role"] != "tool":
            message = {"role": "assistant", "tool_calls": [{
                "id": "local-inventory", "type": "function",
                "function": {"name": "get_inventory", "arguments": "{}"},
            }]}
        else:
            result = json.loads(previous["content"])
            rows = result.get("data") if result.get("ok") else None
            if rows:
                # The date and amount stay attached to their individual DB observations.
                table = ["| Материал | Остаток | Дата учёта |", "| --- | ---: | --- |"]
                for row in rows[:8]:
                    material = " ".join(row["material"].split()).replace("|", "｜")
                    table.append(f"| {material} | {row['quantity']} | {row['as_of']} |")
                answer = "Показываю сохранённые остатки по данным учёта.\n\n" + "\n".join(table)
                page = result.get("page")
                if page and page["partial"]:
                    answer += f"\n\nПоказана часть списка. Всего позиций: {page['total_count']}."
                action, status = "act", "completed"
            else:
                answer = "Не удалось получить остатки. Уточните, какие данные доступны в учёте."
                action, status = "clarify", "waiting"
            message = {"role": "assistant", "content": json.dumps({
                "action": action, "text": answer, "facts": {}, "process_status": status,
            }, ensure_ascii=False)}
        return {"choices": [{"message": message}]}


def _manager_response(messages, event):
    previous = messages[-1]
    snapshot = json.loads(messages[2]["content"].split(": ", 1)[1])["business"]
    draft = snapshot.get("approved_draft")
    runtime = json.loads(messages[1]["content"])
    today = datetime.fromisoformat(runtime["now"]).astimezone(ZoneInfo(runtime["timezone"])).date().isoformat()
    text = "Согласование сохранено. Отправка заказа не началась."
    call = None
    process_status = "waiting"
    if previous is messages[3] and draft:
        identity = event["event_id"] + ":submit"
        call = ("create_order", {
            "order_id": draft["order_id"], "offer_id": draft["offer_id"],
            "as_of": today, "required_by": draft["required_by"],
            "operation_id": identity, "idempotency_key": identity,
        })
    elif previous["role"] == "tool":
        result = json.loads(previous["content"])
        if previous.get("tool_call_id") == "local-create_order" and result.get("ok"):
            call = ("dispatch_order", {"submission_id": result["data"]["submission_id"], "as_of": today})
        elif previous.get("tool_call_id") == "local-dispatch_order" and result.get("ok"):
            text = "Заказ отправлен."
            process_status = "completed"
        elif (result.get("error") or {}).get("operation_outcome") == "unknown":
            text = "Исход отправки заказа не подтверждён. Требуется сверка."

    if call:
        name, args = call
        message = {"role": "assistant", "tool_calls": [{
            "id": f"local-{name}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }]}
    else:
        message = {"role": "assistant", "content": json.dumps({
            "action": "act" if process_status == "completed" else "escalate",
            "text": text, "facts": {}, "process_status": process_status,
        }, ensure_ascii=False)}
    return {"choices": [{"message": message}]}
