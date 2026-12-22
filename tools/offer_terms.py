"""Commercial terms that cannot be represented as a price per unit."""

from database.models import BusinessEvent

QUOTE_PREFIX = "mail-option-"
QUOTE_TYPE = "supplier_quote_option"


def quote_option(session, org, offer_id):
    row = session.get(BusinessEvent, (org, offer_id))
    return row.details if row is not None and row.type == QUOTE_TYPE else None


def active_quote(session, org, terms):
    source = session.get(BusinessEvent, (org, terms["source_event"]))
    return bool(source is not None and source.type == "supplier_email_received"
                and source.details.get("state") == "extracted"
                and source.details.get("supplier_id") == terms["supplier_id"]
                and terms["id"] in source.details.get("option_ids", []))
