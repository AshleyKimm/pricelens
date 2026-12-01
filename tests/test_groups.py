"""Expense-splitter storage (pricelens/groups.py) on an in-memory database. No API calls."""
from datetime import date

import pytest

from helpers import line, receipt
from pricelens import db
from pricelens.groups import (add_member, add_receipt, addable_receipts, clear_split, create_group, group_view,
                              list_groups, remove_receipt, set_split)
from pricelens.split import LineSplit, Payment, SplitError
from pricelens.verify import verify

TODAY = date(2026, 11, 30)


@pytest.fixture
def conn():
    return db.connect(":memory:")


def save(conn, ext, sha):
    return db.save_receipt(conn, sha256=sha, redacted_path=None, result=verify(ext, TODAY), model="fake",
                           prompt_version="fake", extraction_json="{}", source="public")


def groceries(conn, sha="g1", currency="USD"):
    """MILK 3.49, CHIPS 4.00 with a -1.00 discount, WINE 12.00; tax 1.21; total 19.70."""
    ext = receipt([line("MILK 3.49", "3.49"), line("CHIPS 4.00", "4.00"),
                   line("CHIPS DISC 1.00-", "-1.00", kind="discount", applies_to=2), line("WINE 12.00", "12.00")],
                  subtotal="18.49", tax=["1.21"], total="19.70", currency=currency)
    return save(conn, ext, sha)


def line_ids(conn, rid):
    return {r["description"]: r["id"] for r in conn.execute(
        "SELECT id, description FROM line_items WHERE receipt_id = ?", (rid,))}


def even(*people):
    return LineSplit("shares", tuple((p, 1) for p in people))


@pytest.fixture
def trip(conn):
    gid = create_group(conn, "Cabin trip", "USD")
    a, b, c = (add_member(conn, gid, n) for n in ("Alex", "Sam", "Jordan"))
    rid = groceries(conn)
    add_receipt(conn, gid, rid, payer_id=a)
    ids = line_ids(conn, rid)
    return conn, gid, (a, b, c), rid, ids


def test_full_split_and_settle_up(trip):
    conn, gid, (a, b, c), rid, ids = trip
    set_split(conn, gid, ids["MILK"], even(a))
    set_split(conn, gid, ids["CHIPS"], even(a, b))
    set_split(conn, gid, ids["WINE"], even(c))
    v = group_view(conn, gid)
    r = v.receipts[0].result
    assert v.complete and sum(r.shares.values()) == 1970
    assert v.balances[a] == 1970 - r.shares[a] and sum(v.balances.values()) == 0
    assert v.payments == [Payment(c, a, r.shares[c]), Payment(b, a, r.shares[b])]


def test_unassigned_lines_keep_the_group_incomplete(trip):
    conn, gid, (a, b, c), rid, ids = trip
    set_split(conn, gid, ids["MILK"], even(a))
    v = group_view(conn, gid)
    assert not v.complete and len(v.receipts[0].result.unassigned) == 2
    assert v.balances == {} and v.payments == []


def test_only_verified_receipts_can_be_added(conn):
    gid = create_group(conn, "G", "USD")
    a = add_member(conn, gid, "Alex")
    bad = save(conn, receipt([line("MILK 3.49", "3.49")], subtotal="9.99", total="9.99"), "bad")
    with pytest.raises(SplitError, match="needs review"):
        add_receipt(conn, gid, bad, a)
    assert [r["id"] for r in addable_receipts(conn, gid)] == []


def test_currencies_are_never_mixed(conn):
    gid = create_group(conn, "G", "USD")
    a = add_member(conn, gid, "Alex")
    cad = groceries(conn, "c1", currency="CAD")
    with pytest.raises(SplitError, match="CAD but this group uses USD"):
        add_receipt(conn, gid, cad, a)
    with pytest.raises(SplitError, match="USD or CAD"):
        create_group(conn, "G2", "EUR")


def test_payer_and_split_people_must_be_in_the_group(trip):
    conn, gid, (a, b, c), rid, ids = trip
    other = create_group(conn, "Other", "USD")
    stranger = add_member(conn, other, "Pat")
    with pytest.raises(SplitError, match="isn't in this group"):
        add_receipt(conn, gid, rid, stranger)
    with pytest.raises(SplitError, match="isn't in this group"):
        set_split(conn, gid, ids["MILK"], even(stranger))


def test_bad_split_is_never_stored(trip):
    conn, gid, (a, b, c), rid, ids = trip
    with pytest.raises(SplitError, match="but the line is 300¢"):   # chips after the -1.00 discount
        set_split(conn, gid, ids["CHIPS"], LineSplit("amount", ((a, 200), (b, 50))))
    assert group_view(conn, gid).receipts[0].splits == {}


def test_discount_line_is_not_split_directly(trip):
    conn, gid, (a, b, c), rid, ids = trip
    with pytest.raises(SplitError, match="discounts follow their item"):
        set_split(conn, gid, ids["CHIPS DISC"], even(a))


def test_line_from_another_receipt_is_refused(trip):
    conn, gid, (a, b, c), rid, ids = trip
    other = line_ids(conn, groceries(conn, "g2"))
    with pytest.raises(SplitError, match="isn't on a receipt in this group"):
        set_split(conn, gid, other["MILK"], even(a))


def test_resaving_a_split_replaces_it_and_clear_removes_it(trip):
    conn, gid, (a, b, c), rid, ids = trip
    set_split(conn, gid, ids["MILK"], even(a, b))
    set_split(conn, gid, ids["MILK"], LineSplit("percent", ((c, 10000),)))
    assert group_view(conn, gid).receipts[0].splits[ids["MILK"]] == LineSplit("percent", ((c, 10000),))
    clear_split(conn, gid, ids["MILK"])
    assert group_view(conn, gid).receipts[0].splits == {}


def test_same_receipt_split_differently_in_two_groups(trip):
    conn, gid, (a, b, c), rid, ids = trip
    g2 = create_group(conn, "Just us", "USD")
    a2 = add_member(conn, g2, "alex ")           # same person: names match ignoring case and spaces
    assert a2 == a
    add_receipt(conn, g2, rid, a)
    set_split(conn, gid, ids["MILK"], even(a))
    assert group_view(conn, g2).receipts[0].splits == {}


def test_correcting_a_receipt_clears_its_splits(trip):
    conn, gid, (a, b, c), rid, ids = trip
    for name in ("MILK", "CHIPS", "WINE"):
        set_split(conn, gid, ids[name], even(a))
    fixed = receipt([line("MILK 3.49", "3.49"), line("WINE 12.00", "12.00")], subtotal="15.49", tax=["0.51"],
                    total="16.00")
    db.replace_extraction(conn, rid, verify(fixed, TODAY), "{}")
    v = group_view(conn, gid)
    assert v.receipts[0].splits == {} and not v.complete   # new lines: assign again, never reuse stale splits


def test_receipt_that_stops_being_verified_is_left_out(trip):
    conn, gid, (a, b, c), rid, ids = trip
    for name in ("MILK", "CHIPS", "WINE"):
        set_split(conn, gid, ids[name], even(a, b))
    db.set_status(conn, rid, "needs_review")
    v = group_view(conn, gid)
    assert v.receipts[0].result is None and "now needs review" in v.receipts[0].problem
    assert v.balances == {}


def test_remove_receipt_drops_its_splits(trip):
    conn, gid, (a, b, c), rid, ids = trip
    set_split(conn, gid, ids["MILK"], even(a))
    remove_receipt(conn, gid, rid)
    assert group_view(conn, gid).receipts == []
    assert conn.execute("SELECT COUNT(*) FROM line_splits").fetchone()[0] == 0


def test_list_groups_and_names_are_checked(trip):
    conn, gid, *_ = trip
    assert [(g["name"], g["people"], g["receipts"]) for g in list_groups(conn)] == [("Cabin trip", 3, 1)]
    with pytest.raises(SplitError, match="can't be empty"):
        add_member(conn, gid, "   ")
    with pytest.raises(SplitError, match="too long"):
        create_group(conn, "x" * 61, "USD")
