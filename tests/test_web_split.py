"""Expense-splitter pages and the typed-in receipt form. No API calls."""
import re
import shutil
from datetime import date

import pytest
from fastapi.testclient import TestClient
from helpers import line, receipt

from pricelens import db
from pricelens.groups import add_member, add_receipt, create_group, set_split
from pricelens.split import LineSplit
from pricelens.verify import verify
from pricelens.web.app import create_app

TODAY = date(2026, 11, 30)


@pytest.fixture
def root(tmp_path):
    """One verified receipt (MILK 3.49, CHIPS 4.00 - 1.00, WINE 12.00, tax 1.21) and one flagged one."""
    conn = db.connect(tmp_path / "data" / "pricelens.db")
    ok = receipt([line("MILK 3.49", "3.49"), line("CHIPS 4.00", "4.00"),
                  line("CHIPS DISC 1.00-", "-1.00", kind="discount", applies_to=2), line("WINE 12.00", "12.00")],
                 subtotal="18.49", tax=["1.21"], total="19.70", store="FRESHWAY")
    db.save_receipt(conn, sha256="a" * 64, redacted_path=None, result=verify(ok, TODAY), model="fake",
                    prompt_version="fake", extraction_json="{}", source="public")
    bad = receipt([line("BREAD 2.00", "2.00")], subtotal="9.99", total="9.99", store="FRESHWAY")
    db.save_receipt(conn, sha256="b" * 64, redacted_path=None, result=verify(bad, TODAY), model="fake",
                    prompt_version="fake", extraction_json="{}", source="public")
    conn.close()
    return tmp_path


@pytest.fixture
def local(root):
    return TestClient(create_app("local", root=root))


def ids(root):
    conn = db.connect(root / "data" / "pricelens.db")
    try:
        return {r["description"]: r["id"] for r in conn.execute("SELECT id, description FROM line_items")}
    finally:
        conn.close()


def test_create_group_add_people_receipt_split_and_settle(local, root):
    r = local.post("/groups", data={"name": "Cabin trip", "currency": "USD"})
    gid = int(re.search(r"/groups/(\d+)", str(r.url)).group(1))
    assert "Group created" in r.text
    for name in ("Alex", "Sam", "Jordan"):
        assert f"Added {name}" in local.post(f"/groups/{gid}/members", data={"name": name}).text
    page = local.get(f"/groups/{gid}").text
    assert "#2" not in page                                        # the flagged receipt isn't offered
    alex, sam, jordan = (re.search(rf'value="(\d+)">{n}<', page).group(1) for n in ("Alex", "Sam", "Jordan"))
    r = local.post(f"/groups/{gid}/receipts", data={"receipt_id": "1", "payer_id": alex})
    assert "Now say who shares each line" in r.text and r.text.count("not assigned") == 3
    lid = ids(root)
    url = f"/groups/{gid}/lines/"
    local.post(url + str(lid["MILK"]), data={"receipt_id": "1", "action": "even", f"p_{alex}": "1"})
    local.post(url + str(lid["CHIPS"]), data={"receipt_id": "1", "action": "even", f"p_{alex}": "1", f"p_{sam}": "1"})
    r = local.post(url + str(lid["WINE"]), data={"receipt_id": "1", "action": "custom", "mode": "percent",
                                                 f"v_{sam}": "50", f"v_{jordan}": "50%"})
    assert "Saved." in r.text and "Each person's share" in r.text and "$19.70" in r.text
    page = local.get(f"/groups/{gid}").text
    assert "✓ all" in page and "Jordan</strong> pays <strong>Alex" in page and "Sam</strong> pays <strong>Alex" in page


def test_bad_custom_split_shows_a_message_and_saves_nothing(local, root):
    conn = db.connect(root / "data" / "pricelens.db")
    gid = create_group(conn, "G", "USD")
    a, b = add_member(conn, gid, "Alex"), add_member(conn, gid, "Sam")
    add_receipt(conn, gid, 1, a)
    conn.close()
    chips = ids(root)["CHIPS"]
    r = local.post(f"/groups/{gid}/lines/{chips}", data={"receipt_id": "1", "action": "custom", "mode": "amount",
                                                         f"v_{a}": "2.00", f"v_{b}": "0.50"})
    assert "250¢ but the line is 300¢" in r.text
    r = local.post(f"/groups/{gid}/lines/{chips}", data={"receipt_id": "1", "action": "even"})
    assert "tick at least one person" in r.text
    assert r.text.count("not assigned") == 3


def test_flagged_receipt_cannot_be_added_through_the_form(local, root):
    conn = db.connect(root / "data" / "pricelens.db")
    gid = create_group(conn, "G", "USD")
    a = add_member(conn, gid, "Alex")
    conn.close()
    r = local.post(f"/groups/{gid}/receipts", data={"receipt_id": "2", "payer_id": str(a)})
    assert "only verified receipts can be split" in r.text


def test_names_are_escaped(local):
    r = local.post("/groups", data={"name": "<script>x</script>", "currency": "USD"})
    assert "<script>x" not in r.text and "&lt;script&gt;" in r.text


def test_typed_in_receipt_is_checked_then_saved(local):
    form = {"rows": "3", "store": "Corner Shop", "day": "2026-11-29", "currency": "USD",
            "d_0": "Milk", "k_0": "item", "a_0": "3.49", "d_1": "Bread", "k_1": "item", "a_1": "2.50",
            "d_2": "", "k_2": "item", "a_2": "", "subtotal": "5.99", "tax1": "0.30", "tax2": "", "total": "6.29",
            "action": "save"}
    r = local.post("/receipts/new", data=form | {"a_1": "2.05"})          # a typo
    assert "nothing was saved yet" in r.text and "V1" in r.text and 'value="2.05"' in r.text
    r = local.post("/receipts/new", data=form)
    assert r.status_code == 200 and "/receipts/" in str(r.url) and "Corner Shop" in r.text


def test_add_more_rows_keeps_what_was_typed(local):
    r = local.post("/receipts/new", data={"rows": "1", "store": "X", "d_0": "Milk", "a_0": "3.49", "k_0": "item",
                                          "action": "more"})
    assert r.text.count('name="d_') == 6 and 'value="Milk"' in r.text


def test_new_receipt_page_is_not_mistaken_for_a_receipt_id(local):
    assert local.get("/receipts/new").status_code == 200


def test_demo_shows_groups_read_only(root):
    conn = db.connect(root / "data" / "pricelens.db")
    gid = create_group(conn, "Roommates", "USD")
    a, b = add_member(conn, gid, "Alex"), add_member(conn, gid, "Sam")
    add_receipt(conn, gid, 1, a)
    for lid in ids(root).values():
        try:
            set_split(conn, gid, lid, LineSplit("shares", ((a, 1), (b, 1))))
        except Exception:
            pass                                    # discount and flagged-receipt lines aren't splittable
    conn.close()
    shutil.copy(root / "data" / "pricelens.db", root / "data" / "demo.db")
    demo = TestClient(create_app("demo", root=root))
    page = demo.get(f"/groups/{gid}").text
    assert "Sam</strong> pays <strong>Alex" in page and "<form" not in page
    assert "<form" not in demo.get(f"/groups/{gid}/receipts/1").text
    assert "Type in a receipt" not in page
    for path, data in [("/groups", {"name": "x", "currency": "USD"}), (f"/groups/{gid}/members", {"name": "x"}),
                       (f"/groups/{gid}/receipts", {"receipt_id": "1", "payer_id": "1"}),
                       (f"/groups/{gid}/lines/1", {"receipt_id": "1", "action": "clear"}),
                       ("/receipts/new", {"store": "x"})]:
        assert demo.post(path, data=data).status_code in (404, 405)
    assert demo.get("/receipts/new").status_code in (404, 422)


def test_unknown_group_is_404(local):
    assert local.get("/groups/999").status_code == 404


def test_committed_demo_has_a_complete_example_group(tmp_path):
    from pathlib import Path
    from pricelens import demo as demo_mod
    from pricelens.groups import group_view
    out = tmp_path / "demo.db"
    built = demo_mod.build(Path(__file__).resolve().parents[1], out)
    assert built["group_receipts"] == 3
    conn = db.connect(out)
    v = group_view(conn, 1)
    assert set(v.members.values()) == set(demo_mod.DEMO_PEOPLE) and v.complete
    for gr in v.receipts:
        assert sum(gr.result.shares.values()) == gr.receipt["total_cents"]
    assert sum(v.balances.values()) == 0 and 0 < len(v.payments) <= 2
