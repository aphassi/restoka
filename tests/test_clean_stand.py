import os
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from tokenizers import Tokenizer
from tokenizers.models import WordLevel

from database.database import make_engine, make_session_factory, session_scope
from database.import_salon import ImportError, initialize_clean_stand
from database.models import (
    Appointment, ApprovalRequest, BusinessEvent, ConsumptionRule, Conversation, Inventory,
    OrganizationPolicy, PurchaseOrder, STOCK_ID, Supplier, SupplierOffer,
)
from database.stand import STAND_ID, check_stand, is_local_database
from llm.clients import ChatCompletionsClient
from runtime.model import DEEPSEEK_MODEL, DEFAULT_MODE
from web.backend import ORGANIZATION_ID, create_backend
from web.services import DataUnavailable


@pytest.fixture
def clean_database():
    raw = os.getenv("RESTOKA_WEB_DATABASE_URL")
    if not raw:
        pytest.skip("Set RESTOKA_WEB_DATABASE_URL for local PostgreSQL integration checks")
    url = make_url(raw)
    if not is_local_database(url):
        pytest.fail("The clean stand test requires local PostgreSQL")
    name = "restoka_web_clean_" + uuid4().hex
    admin = make_engine(url.set(database="postgres").render_as_string(hide_password=False),
                        isolation_level="AUTOCOMMIT")
    engine = make_engine(url.set(database=name).render_as_string(hide_password=False))
    try:
        with admin.connect() as conn:
            conn.exec_driver_sql(f'CREATE DATABASE "{name}"')
        initialize_clean_stand(engine)
        yield engine
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.dispose()


@pytest.mark.parametrize(("model_mode", "mail_mode"), [
    (DEFAULT_MODE, "simulated"), ("deepseek", "simulated"), ("deepseek", "smtp"),
])
def test_clean_stand_model_and_transport_matrix(clean_database, monkeypatch, tmp_path, model_mode, mail_mode):
    factory = make_session_factory(clean_database)
    with session_scope(factory) as session:
        counts = {table: session.scalar(select(func.count()).select_from(table)) for table in (
            Appointment, Inventory, ConsumptionRule, Supplier, SupplierOffer, PurchaseOrder, ApprovalRequest, Conversation,
        )}
        assert [counts[t] for t in (Appointment, Inventory, ConsumptionRule, Supplier, SupplierOffer)] == [104, 20, 44, 3, 60]
        assert [counts[t] for t in (PurchaseOrder, ApprovalRequest, Conversation)] == [0, 0, 0]
        assert session.get(OrganizationPolicy, ORGANIZATION_ID).monthly_budget_remaining_rub > 0
        assert set(session.scalars(select(BusinessEvent.id))) == {STAND_ID, STOCK_ID}
        supplier_id = session.scalar(select(Supplier.id).order_by(Supplier.id).limit(1))
    with pytest.raises(ImportError, match="empty database"):
        initialize_clean_stand(clean_database)

    local_tokenizer = tmp_path / "tokenizer.json"
    Tokenizer(WordLevel({"[UNK]": 0}, unk_token="[UNK]")).save(str(local_tokenizer))
    monkeypatch.setenv("RESTOKA_TOKENIZER_PATH", str(local_tokenizer))
    monkeypatch.delenv("RESTOKA_LLM_MODEL", raising=False)
    monkeypatch.delenv("RESTOKA_LLM_MODEL_VERSION", raising=False)
    monkeypatch.setenv("RESTOKA_LLM_API_KEY", "offline-test-key")
    monkeypatch.setenv("RESTOKA_LLM_TIMEOUT_SECONDS", "12")
    monkeypatch.setenv("RESTOKA_MAX_COMPLETION_TOKENS", "256")
    monkeypatch.setenv("RESTOKA_LLM_MAX_RETRIES", "0")
    monkeypatch.setenv("RESTOKA_MAIL_MODE", mail_mode)
    monkeypatch.setenv("RESTOKA_LANGFUSE_ENABLED", "0")
    for key, value in {
        "MAIL_ORG": ORGANIZATION_ID, "MAIL_ACCOUNT": "buyer@example.test",
        "MAIL_SUPPLIERS": '{"' + supplier_id + '":"supplier@example.test"}',
        "MAIL_MANAGER": "manager@example.test", "MAIL_AUTHSERV_ID": "mx.example.test",
        "MAIL_SENT_FOLDER": "Sent", "MAIL_PASSWORD": "offline-test-password",
        "SMTP_HOST": "smtp.example.test", "IMAP_HOST": "imap.example.test",
    }.items():
        monkeypatch.setenv(key, value)

    def no_external(*args, **kwargs):
        pytest.fail("Configuring the stand must not contact external services")

    monkeypatch.setattr(ChatCompletionsClient, "complete", no_external)
    monkeypatch.setattr("runtime.supplier_mail.smtplib.SMTP_SSL", no_external)
    monkeypatch.setattr("runtime.supplier_mail.imaplib.IMAP4_SSL", no_external)
    service = create_backend(clean_database.url.render_as_string(hide_password=False), model_mode=model_mode)
    try:
        runner = service._runtime._runner
        if model_mode == "deepseek":
            assert runner.model == runner.model_version == DEEPSEEK_MODEL
            assert isinstance(runner.client, ChatCompletionsClient)
            assert runner.client.timeout_seconds == 12 and runner.client.max_retries == 0
            assert runner.client.max_completion_tokens == 256
            assert runner.token_counter("offline verification") > 0
        assert service._runtime._external_mode == ("mail" if mail_mode == "smtp" else "simulated")
        assert not service.list_conversations() and not service.list_reviews() and not service.list_approvals()
    finally:
        service.close()
    with pytest.raises(ValueError, match="change external mode"):
        check_stand(factory, ORGANIZATION_ID, "smtp" if mail_mode == "simulated" else "simulated", clean=True)
    monkeypatch.setenv("RESTOKA_MAIL_MODE", "smtp" if mail_mode == "simulated" else "simulated")
    with pytest.raises(DataUnavailable, match="режим почты"):
        create_backend(clean_database.url.render_as_string(hide_password=False), model_mode=model_mode)
