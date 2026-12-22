"""Presentation of saved reviews for the web and mail channels."""

import json
import re
from dataclasses import dataclass


COMPLETENESS = {
    "unknown": "Полнота отчёта не подтверждена",
    "incomplete": "Отчёт неполный",
    "complete": "Отчёт полный",
}

LIMITATIONS = {
    "No authoritative closed-day execution ledger exists: total coverage cannot be proven.":
        "Нет подтверждённого журнала за весь закрытый день, поэтому полноту отчёта нельзя проверить.",
    "Only persisted errors and risks are included; rolled-back or unlogged failures are unknown.":
        "В отчёт вошли только сохранённые ошибки и риски. Сбои, которых нет в журнале, не учтены.",
    "orders, approvals and pending_approvals_current contain current observations; use transitions for history.":
        "Заказы и согласования показаны в текущем состоянии. История изменений приведена в журнале.",
    "Undated events are excluded from this day's actions; their attribution is unknown.":
        "События без даты не включены в действия за день: нельзя определить, когда они произошли.",
    "Orders without dated references cannot be attributed to a day.":
        "Заказы без датированных записей нельзя отнести к конкретному дню.",
    "Legacy mutable events lack immutable historical snapshots.":
        "Для некоторых старых событий нет сохранённой копии их состояния на дату отчёта.",
    "Some approval decisions have trusted timestamps but no immutable decision event.":
        "Для некоторых решений есть подтверждённое время, но нет отдельной записи о решении в журнале.",
}

_FOOTER = re.compile(r"\n\nЖурнал за (\d{4}-\d{2}-\d{2})\n```json\n(.*?)\n```\s*\Z", re.S)
_STATUS = re.compile(r"([^\s=]+) = (pending|unknown|sending)")
_STATE_LABELS = {"pending": "Ожидает согласования", "unknown": "Исход не подтверждён", "sending": "Отправляется"}


@dataclass(frozen=True)
class ReviewDisplay:
    analysis: str
    completeness: str | None = None
    limitations: tuple[str, ...] = ()
    technical: dict | None = None
    statuses: tuple[tuple[str, str], ...] = ()


def _journal(body, report_date):
    try:
        payload = json.loads(body)
    except ValueError:
        return None
    if (isinstance(payload, dict) and payload.get("report_date") == report_date
            and isinstance(payload.get("events"), list)):
        return payload
    return None


def review_display(body, report_date):
    day = report_date.isoformat()
    # Restrict the match to the final, dated journal of the saved report.
    prefix, _, appendix = body.rpartition("\n\nЖурнал за ")
    footer = _FOOTER.fullmatch("\n\nЖурнал за " + appendix) if prefix else None
    if footer and footer[1] == day and (technical := _journal(footer[2], day)) is not None:
        analysis, marker, metadata = prefix.rpartition("\n\nПолнота: ")
        if marker:
            tag, *lines = metadata.splitlines()
            warnings = [line[2:] for line in lines if line.startswith("- ")]
            statuses = [tuple(match.groups()) for line in lines if (match := _STATUS.fullmatch(line))]
            return ReviewDisplay(analysis, COMPLETENESS.get(tag.strip()), _translate(warnings),
                                 technical, _translate_statuses(statuses))
        return ReviewDisplay(prefix, technical=technical)
    if (technical := _journal(body, day)) is not None:
        analysis = technical.get("analysis")
        tag = technical.get("completeness")
        warnings = technical.get("limitations")
        rows = technical.get("review_statuses")
        statuses = [(row.get("id"), row.get("state")) for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
        return ReviewDisplay(analysis if isinstance(analysis, str) else "",
                             COMPLETENESS.get(tag) if isinstance(tag, str) else None,
                             _translate(warnings) if isinstance(warnings, list) else (),
                             technical, _translate_statuses(statuses))
    return ReviewDisplay(body)


def _translate(warnings):
    return tuple(LIMITATIONS.get(item, item) for item in warnings if isinstance(item, str))


def _translate_statuses(statuses):
    return tuple((identity, _STATE_LABELS[state]) for identity, state in statuses
                 if isinstance(identity, str) and isinstance(state, str) and state in _STATE_LABELS)
