"""Small builders so each test shows only what it is about."""
from pricelens.models import ExtractedLine, ExtractedReceipt


def line(raw="ITEM 1.00", total="1.00", kind="item", section="items", qty=None, unit=None,
         unit_price=None, desc=None, applies_to=None) -> ExtractedLine:
    return ExtractedLine(raw_text=raw, description=desc or raw.rsplit(" ", 1)[0], kind=kind, section=section,
                         quantity=qty, unit=unit, unit_price=unit_price, line_total=total,
                         applies_to_line=applies_to)


def receipt(lines, subtotal="1.00", tax=(), total="1.00", store="TEST MART", date_raw="11/18/2026",
            date_iso="2026-11-18", legibility="good", currency="USD") -> ExtractedReceipt:
    return ExtractedReceipt(store_name=store, date_raw=date_raw, date_iso=date_iso, currency=currency,
                            subtotal=subtotal, tax_lines=list(tax), total=total, legibility=legibility,
                            lines=lines)


def receipt_ocr(im):
    """Fake OCR result for a receipt whose payment section WAS found: a price line, then TOTAL.
    (Blank test images have no text; without this, the redaction gate rightly refuses to send them.)"""
    from pricelens.redact import Word
    return [Word("MILK", 2, 2, 20, 8, (1, 1, 1)), Word("1.00", 30, 2, 10, 8, (1, 1, 1)),
            Word("TOTAL", 2, 14, 20, 8, (1, 1, 2)), Word("1.00", 30, 14, 10, 8, (1, 1, 2))]


def signed_in(client, username="tester", password="password123"):
    """Local mode needs a login (Layer 6). Signs up (the first account owns the fixture's receipts) or logs in."""
    r = client.post("/register", data={"username": username, "display_name": username.title(),
                                       "password": password, "password2": password}, follow_redirects=False)
    if r.status_code != 303:   # already exists: log in instead
        r = client.post("/login", data={"username": username, "password": password}, follow_redirects=False)
    assert r.status_code == 303 and "pl_session" in r.headers.get("set-cookie", ""), r.text[:300]
    return client
