from base64 import b64encode
from pathlib import Path

import streamlit as st


MANROPE_DATA = b64encode((Path(__file__).parent / "assets" / "Manrope.ttf").read_bytes()).decode("ascii")
GARLAND_DATA = b64encode((Path(__file__).parent / "assets" / "garland.svg").read_bytes()).decode("ascii")


def apply_theme() -> None:
    st.html(f"""
        <style>
        @font-face {{
            font-family: "Restoka Manrope";
            src: url("data:font/ttf;base64,{MANROPE_DATA}") format("truetype");
            font-weight: 400 600;
            font-style: normal;
            font-display: swap;
        }}
        [data-testid="stHeader"] {{
            --restoka-garland: url("data:image/svg+xml;base64,{GARLAND_DATA}");
        }}
        """ + """
        [data-testid="stHeader"]::before {
            content: "";
            position: absolute;
            inset: 5px clamp(42px, 7vw, 90px) auto;
            height: 32px;
            background: var(--restoka-garland) center / 100% 100% no-repeat;
            pointer-events: none;
        }
        .st-key-restoka_content { max-width: 760px; margin-inline: auto; }
        [data-testid="stAlertContainer"]:has(> [data-testid^="stAlertContent"]) {
            background: var(--restoka-alert-bg, #F5EFEB);
            color: var(--restoka-alert-text, #5C3041);
            border-inline-start: 3px solid var(--restoka-alert-accent, #B98296);
        }
        [data-testid="stAlertContainer"]:has(> [data-testid="stAlertContentError"]) {
            --restoka-alert-bg: #F7E5EB;
            --restoka-alert-text: #651D36;
            --restoka-alert-accent: #792B40;
        }
        [data-testid="stAlertContainer"]:has(> [data-testid="stAlertContentWarning"]) {
            --restoka-alert-bg: #F6EDE0;
            --restoka-alert-text: #654139;
            --restoka-alert-accent: #A56F5C;
        }
        [data-testid="stAlertContainer"]:has(> [data-testid="stAlertContentSuccess"]) {
            --restoka-alert-bg: #F1E7E2;
            --restoka-alert-text: #53323A;
            --restoka-alert-accent: #906473;
        }
        .st-key-restoka_hero { text-align: center; padding-top: clamp(24px, 9vh, 105px); }
        .restoka-hero h1, .restoka-heading h1 {
            font-family: Georgia, serif; font-weight: 400; letter-spacing: -.04em;
            color: #792B40; line-height: 1.07; padding: 0;
        }
        .restoka-hero h1 { font-size: clamp(2.2rem, 5vw, 3.65rem); margin: .55rem 0; }
        .restoka-hero p { color: #69515a; font-size: 1.1rem; margin-bottom: 1.3rem; }
        [data-testid="stMainBlockContainer"]:has(.st-key-restoka_thread) {
            --restoka-thread-top: clamp(3rem, 8dvh, 4.5rem);
            --restoka-thread-bottom: max(16px, env(safe-area-inset-bottom));
            padding-block: var(--restoka-thread-top) var(--restoka-thread-bottom);
        }
        .st-key-restoka_thread[data-testid="stVerticalBlock"] {
            display: grid;
            flex: none;
            grid-template: minmax(0, 1fr) auto / minmax(0, 1fr);
            height: calc(100dvh - var(--restoka-thread-top) - var(--restoka-thread-bottom));
            gap: 12px;
        }
        .st-key-restoka_thread > [data-testid="stLayoutWrapper"]:has(> [class*="st-key-restoka_transcript_"]),
        .st-key-restoka_thread [data-testid="stVerticalBlock"][class*="st-key-restoka_transcript_"] {
            height: 100%;
            min-height: 0;
        }
        .st-key-restoka_thread [data-testid="stVerticalBlock"][class*="st-key-restoka_transcript_"] {
            overflow-y: auto;
            overscroll-behavior-y: contain;
            scrollbar-width: thin;
            gap: 10px;
            padding: 2px 6px 6px 0;
            box-sizing: border-box;
        }
        .st-key-restoka_thread [data-testid="stVerticalBlock"][class*="st-key-restoka_transcript_"] > * {
            flex-shrink: 0;
        }
        .st-key-restoka_thread [data-testid="stChatMessage"] {
            background: transparent;
            justify-content: flex-start;
            align-items: flex-start;
            gap: 8px;
            padding: 0;
        }
        .st-key-restoka_thread [data-testid="stChatMessageContent"] {
            flex: 0 1 auto;
            width: fit-content;
            max-width: min(calc(100% - 38px), 92%);
            margin: 0;
            padding: 10px 15px;
            box-sizing: border-box;
            border-radius: 20px;
            background: #F7F1E9;
            overflow-wrap: anywhere;
            overflow-x: auto;
        }
        .st-key-restoka_thread [data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) {
            justify-content: flex-end;
        }
        .st-key-restoka_thread [data-testid="stChatMessageAvatarUser"] { display: none; }
        .st-key-restoka_thread [data-testid="stChatMessageAvatarImage"] {
            width: 30px;
            height: 30px;
            margin-top: 5px;
            object-fit: contain;
        }
        .st-key-restoka_thread [aria-label="Chat message from user"] {
            background: #F0E5E3;
            max-width: 84%;
        }
        .restoka-turn-notice {
            display: flex;
            align-items: flex-start;
            gap: 8px;
            width: 100%;
            box-sizing: border-box;
            margin: -4px 0 0;
            padding: 6px 10px;
            border: 1px solid #A76A7F;
            border-radius: 12px;
            background: #F7E5EB;
            color: #651D36;
            font-size: .85rem;
            line-height: 1.4;
            overflow-wrap: anywhere;
        }
        .restoka-turn-notice-warning, .restoka-turn-notice-info {
            background: #F6EDE0;
            color: #5C3041;
        }
        .restoka-turn-notice > span {
            display: inline-grid;
            place-items: center;
            flex: 0 0 1rem;
            height: 1rem;
            border: 1px solid currentColor;
            border-radius: 50%;
            font-size: .7rem;
            font-weight: 600;
        }
        .st-key-restoka_thread [data-testid="stText"] * {
            font-family: inherit;
            white-space: pre-wrap;
            overflow-wrap: anywhere;
        }
        .restoka-brand { display: flex; align-items: center; gap: .4rem; margin-bottom: .15rem; }
        .restoka-brand strong { color: #792B40; font: bold 2.2rem Georgia, serif; letter-spacing: -.065em; }
        .restoka-brand img { width: 40px; }
        /* Keep Streamlit's sidebar toggle in the corner, beside the wordmark. */
        [data-testid="stSidebarContent"]:has(.st-key-restoka_sidebar) [data-testid="stSidebarHeader"] {
            position: absolute; inset: .15rem .65rem auto auto; margin: 0; z-index: 1;
        }
        [data-testid="stSidebarContent"]:has(.st-key-restoka_sidebar) {
            overflow: hidden;
        }
        [data-testid="stSidebarUserContent"]:has(.st-key-restoka_sidebar) {
            padding: 0;
        }
        /* Set the height on the actual grid, even when Streamlit puts the key
           on a layout wrapper or applies its own content height. */
        :is(.st-key-restoka_sidebar[data-testid="stVerticalBlock"],
            .st-key-restoka_sidebar[data-testid="stLayoutWrapper"] > [data-testid="stVerticalBlock"]) {
            display: grid !important;
            grid-template-columns: minmax(0, 1fr);
            grid-template-rows: minmax(0, max-content) minmax(min(2rem, 12vh), 1fr) max-content;
            height: 100vh !important;
            height: 100dvh !important;
            min-height: 0;
            flex: none;
            gap: .35rem;
            padding-block: .2rem max(22px, env(safe-area-inset-bottom, 0px));
            box-sizing: border-box;
        }
        :is(.st-key-restoka_sidebar[data-testid="stVerticalBlock"],
            .st-key-restoka_sidebar[data-testid="stLayoutWrapper"] > [data-testid="stVerticalBlock"]) >
        :is(.st-key-restoka_sidebar_nav, [data-testid="stLayoutWrapper"]:has(.st-key-restoka_sidebar_nav)) {
            grid-row: 1;
            min-height: 0;
            overflow-y: auto;
        }
        .st-key-restoka_sidebar_nav[data-testid="stVerticalBlock"] {
            gap: .3rem;
            align-items: stretch;
        }
        .st-key-restoka_sidebar_nav :is([data-testid="stElementContainer"], [data-testid="stButton"], button) {
            box-sizing: border-box;
            width: 100%;
            max-width: 100%;
        }
        .st-key-restoka_history :is(h2.restoka-history-heading, button) {
            font-family: "Restoka Manrope", system-ui, -apple-system, "Segoe UI", sans-serif;
            letter-spacing: normal;
        }
        .st-key-restoka_history h2.restoka-history-heading {
            color: #69515a; font-size: 13px; font-weight: 600; line-height: 1.4;
            margin: .4rem 0 8px; padding: 0 10px;
        }
        :is(.st-key-restoka_sidebar[data-testid="stVerticalBlock"],
            .st-key-restoka_sidebar[data-testid="stLayoutWrapper"] > [data-testid="stVerticalBlock"]) >
        :is(.st-key-restoka_history, [data-testid="stLayoutWrapper"]:has(.st-key-restoka_history)) {
            grid-row: 2;
            align-self: stretch;
            height: 100% !important;
            min-height: 0;
            overflow-y: auto;
            overscroll-behavior-y: contain;
            scrollbar-width: thin;
        }
        .st-key-restoka_history[data-testid="stVerticalBlock"] { gap: 3px; }
        .st-key-restoka_history button {
            justify-content: flex-start;
            text-align: left;
            font-size: 14px;
            font-weight: 500;
            min-width: 0;
            min-height: 2rem;
            padding: .3rem 10px;
            border: 1px solid transparent;
            border-radius: 8px;
            background: transparent;
            color: #35252C;
        }
        .st-key-restoka_history button:hover {
            background: #ECDEE0;
            border-color: transparent;
        }
        .st-key-restoka_history button[data-testid="stBaseButton-primary"] {
            background: #E9D4D9;
            color: #792B40;
        }
        .st-key-restoka_history button[data-testid="stBaseButton-primary"]:hover {
            background: #E5CFD5;
        }
        .st-key-restoka_history button > div,
        .st-key-restoka_history button > div > div,
        .st-key-restoka_history button [data-testid="stMarkdownContainer"] {
            font: inherit;
            width: 100%;
            min-width: 0;
            text-align: left;
            justify-content: flex-start;
        }
        .st-key-restoka_history button p {
            font: inherit;
            width: 100%;
            text-align: left;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }
        :is(.st-key-restoka_sidebar[data-testid="stVerticalBlock"],
            .st-key-restoka_sidebar[data-testid="stLayoutWrapper"] > [data-testid="stVerticalBlock"]) >
        :is(.st-key-restoka_sidebar_footer, [data-testid="stLayoutWrapper"]:has(.st-key-restoka_sidebar_footer)) {
            grid-row: 3;
        }
        .st-key-restoka_sidebar_footer { container: restoka-sidebar-footer / inline-size; }
        .restoka-footer { position: relative; }
        .restoka-footer > img {
            position: absolute;
            inset-inline-end: 8px;
            top: 50%;
            transform: translateY(-50%);
            opacity: .75;
            pointer-events: none;
        }
        .restoka-footer > img + img {
            inset-inline-end: 75px;
            top: calc(50% - 13px);
            transform: translateY(-50%) rotate(18deg);
            opacity: .60;
        }
        @container restoka-sidebar-footer (width < 228px) {
            .restoka-footer > img + img { display: none; }
        }
        .restoka-salon {
            display: flex; align-items: center; gap: .4rem;
            font-weight: 600; font-size: .875rem; margin-bottom: .2rem;
        }
        .restoka-edition, .restoka-eyebrow { color: #70504b; font-size: .73rem; letter-spacing: .13em; text-transform: uppercase; }
        .restoka-heading h1 { font-size: clamp(2rem, 4vw, 3rem); margin: .45rem 0 .65rem; }
        [class*="st-key-restoka_activity_row_"] { border-left: 1px solid #BF9B65; padding-left: 1.15rem; }
        .restoka-pill {
            display: inline-block; font-size: .78rem; color: #792B40; background: #F0E5E3;
            border-radius: 999px; padding: .2rem .62rem;
        }
        </style>
        """)
