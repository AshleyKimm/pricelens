"""Typed-in receipts (pricelens/manual.py): same checks as AI-read receipts, no model involved."""
from datetime import date

import pytest

from pricelens import db
from pricelens.errors import DuplicateReceiptError
from pricelens.manual import ManualLine as L
from pricelens.manual import add, build

TODAY = date(2026, 11, 30)


@pytest.fixture
def conn():
    return db.connect(":memory:")


def groceries(**kw):
    args = dict(store="Freshway", day="2026-11-28", currency="USD",
                lines=[L("Milk", "3.49"), L("Chips", "4.00"), L("Chips coupon", "-1.00", "discount"),
                       L("", ""), L("Bag fee", "0.10", "fee")],
                subtotal="6.49", tax=["0.52", ""], total="7.11")
    return build(**(args | kw))


def test_correct_receipt_is_verified_and_saved(conn):
    out = add(conn, groceries(), today=TODAY)
    assert out.result.status == "verified" and out.receipt_id is not None
    row = db.get_receipt(conn, out.receipt_id)
    assert (row["model"], row["total_cents"], row["source"]) == ("manual", 711, "private")
    assert row["image_sha256"].startswith("manual:")


def test_form_rows_become_receipt_lines(conn):
    ext = groceries()
    assert [(l.description, l.kind, l.section) for l in ext.lines] == [
        ("Milk", "item", "items"), ("Chips", "item", "items"), ("Chips coupon", "discount", "items"),
        ("Bag fee", "fee", "after_subtotal")]                    # the blank row is skipped
    assert ext.lines[2].applies_to_line == 2                     # the discount belongs to the item above it
    assert ext.tax_lines == ["0.52"]


def test_typo_is_caught_by_the_same_checks_and_not_saved(conn):
    out = add(conn, groceries(lines=[L("Milk", "3.94"), L("Chips", "3.00"), L("Bag fee", "0.10", "fee")]),
              today=TODAY)
    assert out.result.status == "needs_review" and out.receipt_id is None
    assert "V1" in {i.code for i in out.result.issues}
    assert conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 0


def test_flagged_receipt_can_be_kept_for_review(conn):
    out = add(conn, groceries(total="9.99"), today=TODAY, save_if_flagged=True)
    assert out.receipt_id is not None and db.get_receipt(conn, out.receipt_id)["status"] == "needs_review"


def test_missing_store_and_bad_amount_are_reported(conn):
    out = add(conn, groceries(store="  ", lines=[L("Milk", "three")]), today=TODAY)
    codes = {i.code for i in out.result.issues}
    assert "V6" in codes and out.receipt_id is None


def test_same_receipt_twice_is_a_duplicate(conn):
    add(conn, groceries(), today=TODAY)
    with pytest.raises(DuplicateReceiptError):
        add(conn, groceries(), today=TODAY)


def test_other_currency_is_flagged(conn):
    assert add(conn, groceries(currency="EUR"), today=TODAY).result.status == "needs_review"


def test_card_number_typed_into_a_description_is_scrubbed(conn):
    out = add(conn, groceries(lines=[L("Milk 4111111111111111", "3.49"), L("Chips", "4.00"),
                                     L("Chips coupon", "-1.00", "discount"), L("Bag fee", "0.10", "fee")]),
              today=TODAY, save_if_flagged=True)
    stored = conn.execute("SELECT description, raw_text FROM line_items WHERE receipt_id = ? AND line_no = 1",
                          (out.receipt_id,)).fetchone()
    assert "4111111111111111" not in stored["description"] + stored["raw_text"]
    assert "4111111111111111" not in db.get_receipt(conn, out.receipt_id)["extraction_json"]
