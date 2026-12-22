from html import escape
from os import environ
from pathlib import Path
import sys

import streamlit as st

# The Streamlit console script adds web/ to sys.path, not its parent.
repository_root = str(Path(__file__).resolve().parents[1])
if repository_root not in sys.path:
    sys.path.insert(0, repository_root)

from common.performance_profile import enabled, measure, profile_scope
from web.components import bow, decorative_svg
from web.demo_data import SALON_NAME
from web.services import DataUnavailable, DemoService, RestokaService
from web.theme import apply_theme
from web.views import activity, approvals, chat, reviews


def navigate(page: str, conversation_id: str | None = None) -> None:
    st.session_state.restoka_page = page
    if page == "chat":
        st.session_state.restoka_chat = conversation_id
    chat.invalidate_controls()


@st.cache_resource(show_spinner=False, on_release=lambda service: service.close())
def backend_service(database_url: str, model_mode: str, snapshot_at: str, remote: bool = False, neon: bool = False) -> RestokaService:
    from web.backend import create_backend

    if neon:
        return create_backend(database_url, model_mode=model_mode, snapshot_at=snapshot_at, neon=True)
    return create_backend(database_url, model_mode=model_mode, snapshot_at=snapshot_at, remote=remote)


def get_service() -> RestokaService:
    mode = environ.get("RESTOKA_WEB_DATA_MODE", "demo")
    if mode == "demo":
        return DemoService(st.session_state)
    if mode != "backend":
        raise DataUnavailable("Укажите demo или backend в RESTOKA_WEB_DATA_MODE.")
    remote = environ.get("RESTOKA_WEB_REMOTE_POSTGRES") == "1"
    provider = environ.get("RESTOKA_POSTGRES_PROVIDER", "default")
    if provider not in ("default", "neon") or (provider == "neon" and remote):
        raise DataUnavailable("Выберите один режим подключения PostgreSQL.")
    neon = provider == "neon"
    if not (remote or neon) and st.get_option("server.address") not in ("localhost", "127.0.0.1", "::1"):
        raise DataUnavailable("Режим PostgreSQL доступен только на локальном адресе Streamlit.")
    database_url = environ.get("RESTOKA_WEB_DATABASE_URL")
    if not database_url:
        raise DataUnavailable("Для доступа к PostgreSQL задайте RESTOKA_WEB_DATABASE_URL.")
    try:
        return backend_service(database_url, environ.get("RESTOKA_WEB_MODEL_MODE", "stub"),
                               environ.get("RESTOKA_WEB_SNAPSHOT_AT", ""), remote, neon)
    except ImportError:
        raise DataUnavailable("Для режима PostgreSQL запустите приложение в окружении Restoka.") from None


def sidebar(service: RestokaService, page: str) -> None:
    active_chat = st.session_state.restoka_chat if page == "chat" else None
    pending_count = sum(item.awaiting_decision for item in service.list_approvals())
    approvals_label = f"Согласования · {pending_count}" if pending_count else "Согласования"
    with st.sidebar, st.container(key="restoka_sidebar", width="stretch", gap="small"):
        with st.container(key="restoka_sidebar_nav", width="stretch", gap="small"):
            st.html(f'<div class="restoka-brand"><strong>restoka.</strong>{bow(40)}</div>')
            st.button(
                "Новый диалог", icon=":material/add:", width="stretch", key="restoka_new",
                type="primary" if page == "chat" and active_chat is None else "secondary",
                on_click=navigate, args=("chat",),
            )
            for target, label, icon in (
                ("reviews", "Ежедневное ревью", ":material/description:"),
                ("activity", "История действий", ":material/history:"),
                ("approvals", approvals_label, ":material/fact_check:"),
            ):
                st.button(
                    label, icon=icon, width="stretch", key=f"restoka_nav_{target}",
                    type="primary" if page == target else "secondary",
                    on_click=navigate, args=(target,),
                )
        with st.container(key="restoka_history", width="stretch", gap="small"):
            st.html('<h2 class="restoka-history-heading">История диалогов</h2>')
            for item in service.list_conversations():
                st.button(
                    item.title, width="stretch", wrap=False, key=f"restoka_open_{item.id}",
                    type="primary" if item.id == active_chat else "tertiary",
                    on_click=navigate, args=("chat", item.id),
                )
        with st.container(key="restoka_sidebar_footer", width="stretch", gap=None):
            st.html(
                '<div class="restoka-footer">'
                f'<div class="restoka-salon">{escape(SALON_NAME)}'
                '<svg width="13" height="13" viewBox="0 0 16 16" aria-hidden="true">'
                '<path fill="#BF9B65" d="M8 0 10 6 16 8 10 10 8 16 6 10 0 8 6 6Z"/>'
                '</svg></div>'
                '<div class="restoka-edition">Holiday Edition</div>'
                f'{decorative_svg("snowflake.svg", 60)}'
                f'{decorative_svg("snowflake.svg", 34)}</div>'
            )


def main() -> None:
    if not enabled():
        _render_page()
        return
    phase, submission = st.session_state.get("restoka_submission", (None, None))
    rerender_id = st.session_state.pop("restoka_profile_rerender_id", None)
    label = "streamlit.after_response" if rerender_id else "streamlit.page"
    request_id = rerender_id or (submission.request_id if phase == "queued" and submission else None)
    with profile_scope(label, request_id):
        _render_page()


@st.fragment(run_every="20s")
def _render_live_page(service: RestokaService, page: str) -> None:
    # The full run registers only the open page. Timer runs never enter chat.
    if st.session_state.restoka_page != page:
        return
    try:
        {"reviews": reviews.render, "activity": activity.render, "approvals": approvals.render}[page](service)
    except DataUnavailable as exc:
        st.error(str(exc))


def _render_page() -> None:
    st.set_page_config(page_title="Restoka", layout="wide", initial_sidebar_state="auto")
    apply_theme()
    st.session_state.setdefault("restoka_page", "chat")
    st.session_state.setdefault("restoka_chat", None)
    page = st.session_state.restoka_page
    try:
        with measure("backend.get_service"):
            service = get_service()
        with measure("streamlit.sidebar"):
            sidebar(service, page)
        with st.container(key="restoka_content"):
            if page in ("reviews", "activity", "approvals"):
                _render_live_page(service, page)
            else:
                chat.render(service)
    except DataUnavailable as exc:
        st.error(str(exc))


if __name__ == "__main__":
    main()
