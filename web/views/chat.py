from html import escape
from pathlib import Path
from uuid import uuid4

import streamlit as st

from common.performance_profile import enabled, profile_scope
from web.components import bow
from web.chat_notices import UNRESOLVED
from web.services import ChatFeedback, ChatNotice, ChatSubmission, MessageError, RestokaService


BOW_AVATAR = str(Path(__file__).resolve().parents[1] / "assets" / "bow.svg")

PROMPTS = (
    "Готовы ли мы к Новому году?",
    "Хватит ли материалов на завтра?",
    "Что с последней закупкой?",
)


def invalidate_controls() -> None:
    state = st.session_state
    state.restoka_chat_generation = state.get("restoka_chat_generation", 0) + 1


def _queue(generation: int, conversation_id: str | None, key: str, prompt: str | None = None) -> None:
    state = st.session_state
    phase, _ = state.get("restoka_submission", (None, None))
    if phase in ("queued", "running") or generation != state.get("restoka_chat_generation", 0):
        return
    text = prompt if prompt is not None else state.get(key)
    if text is not None:
        state.restoka_submission = ("queued", ChatSubmission(uuid4().hex, conversation_id, text))
        invalidate_controls()


def _remember_unrecorded(submission: ChatSubmission, conversation_id: str | None, notice: ChatNotice) -> None:
    # Validation failures and connectivity loss can happen before a journal row exists.
    st.session_state.restoka_unrecorded_attempt = (submission, conversation_id, notice)


def _render_notice(notice: ChatNotice) -> None:
    icon = {"error": "!", "warning": "!", "info": "i"}[notice.level]
    st.html(
        f'<div class="restoka-turn-notice restoka-turn-notice-{notice.level}" role="status">'
        f'<span aria-hidden="true">{icon}</span><div>{escape(notice.text)}</div></div>'
    )


def _user_message(text: str, notices: tuple[ChatNotice, ...]) -> None:
    with st.chat_message("user"):
        st.text(text)
    for notice in notices:
        _render_notice(notice)


def _render_unrecorded(conversation_id: str | None, stored_ids: set[str]) -> None:
    attempt = st.session_state.get("restoka_unrecorded_attempt")
    if attempt is not None:
        submission, origin, notice = attempt
        if origin == conversation_id and submission.request_id not in stored_ids:
            _user_message(submission.text, (notice,))


def composer(service: RestokaService, conversation_id: str | None, busy: bool) -> None:
    if not service.can_chat:
        st.caption("Агент ещё не подключён. Доступна только история диалогов.")
        return
    generation = st.session_state.get("restoka_chat_generation", 0)
    key = f"restoka_input_{generation}"
    st.chat_input("Напишите сообщение", key=key, max_chars=4000, disabled=busy,
                  on_submit=_queue, args=(generation, conversation_id, key))


def render(service: RestokaService) -> None:
    state = st.session_state
    conversation_id = state.restoka_chat
    phase, submission = state.get("restoka_submission", (None, None))
    if phase == "running":
        # A previous script run was interrupted after handing off the submission.
        # Leave reconciliation to the journal and never dispatch it again here.
        _remember_unrecorded(submission, submission.conversation_id, UNRESOLVED)
        state.restoka_submission = ("handled", submission)
    busy = phase == "queued" and service.can_chat
    conversation = service.get_conversation(conversation_id) if conversation_id else None
    if conversation:
        with st.container(key="restoka_thread", gap="small"):
            # A fixed-height container enables native auto-scroll. CSS sizes it
            # to the available viewport, and a new turn resets its scroll state.
            with st.container(
                key=f"restoka_transcript_{conversation.id}_{len(conversation.messages)}",
                height=400, border=False, gap="small", autoscroll=True,
            ):
                for message in conversation.messages:
                    if message.role == "user":
                        _user_message(message.text, message.notices)
                    else:
                        with st.chat_message("assistant", avatar=BOW_AVATAR):
                            st.markdown(message.text)
                            if message.simulated_action:
                                st.caption("Внешнее действие · тестовый канал")
                _render_unrecorded(conversation_id, {message.request_id for message in conversation.messages
                                                     if message.request_id})
            with st.container(key="restoka_composer", gap="small"):
                composer(service, conversation_id, busy)
    else:
        with st.container(key="restoka_hero"):
            st.html(
                f'<div class="restoka-hero">{bow(120)}'
                '<h1>Время создавать красоту</h1>'
                '<p>А заботу о закупках оставьте мне</p></div>'
            )

        _render_unrecorded(conversation_id, set())
        composer(service, conversation_id, busy)
        if service.can_chat:
            with st.container(horizontal=True, horizontal_alignment="center", gap="small"):
                generation = state.get("restoka_chat_generation", 0)
                for index, prompt in enumerate(PROMPTS):
                    key = f"restoka_prompt_{index}" if generation == 0 else f"restoka_prompt_{index}_{generation}"
                    st.button(prompt, key=key, icon=":material/arrow_outward:", disabled=busy,
                              on_click=_queue, args=(generation, conversation_id, key, prompt))

    if not busy:
        return
    with st.spinner("Готовлю ответ…"):
        state.restoka_submission = ("running", submission)
        try:
            with profile_scope("message.total", submission.request_id):
                feedback = service.submit_chat(submission)
        except MessageError as exc:
            feedback = ChatFeedback(submission.conversation_id, message=str(exc))
        if feedback.message:
            _remember_unrecorded(submission, submission.conversation_id, ChatNotice("error", feedback.message))
        elif feedback.unresolved:
            _remember_unrecorded(submission, feedback.conversation_id, UNRESOLVED)
        else:
            state.pop("restoka_unrecorded_attempt", None)
        if state.restoka_chat == submission.conversation_id:
            state.restoka_chat = feedback.conversation_id
        state.restoka_submission = ("handled", submission)
    if enabled():
        state.restoka_profile_rerender_id = submission.request_id
    st.rerun()
