from base64 import b64encode
from datetime import date, datetime
from html import escape
from pathlib import Path

import streamlit as st


MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)


def format_date(value: date) -> str:
    return f"{value.day} {MONTHS[value.month - 1]} {value.year}"


def format_time(value: datetime) -> str:
    return f"{format_date(value)} · {value:%H:%M}"


def decorative_svg(filename: str, width: int) -> str:
    svg = (Path(__file__).parent / "assets" / filename).read_bytes()
    encoded = b64encode(svg).decode("ascii")
    return f'<img src="data:image/svg+xml;base64,{encoded}" width="{width}" alt="">'


def bow(width: int) -> str:
    return decorative_svg("bow.svg", width)


def heading(label: str, title: str) -> None:
    st.html(
        f'<div class="restoka-heading"><div class="restoka-eyebrow">{escape(label)}</div>'
        f'<h1>{escape(title)}</h1></div>'
    )


def status(label: str) -> None:
    st.html(f'<span class="restoka-pill">{escape(label)}</span>')
