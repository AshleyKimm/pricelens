"""Invite-only sign-up and owner-only label fixes. No network, no API calls."""
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from helpers import signed_in

from pricelens import accounts as A
from pricelens import db
from pricelens.web.app import create_app

T0 = datetime(2026, 12, 8, tzinfo=timezone.utc)


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


# --- library -----------------------------------------------------------------------------------------------

def test_first_account_needs_no_invite_and_later_ones_do(conn):
    alex = A.sign_up(conn, "alex", "password123")
    assert alex == A.first_user_id(conn)
    with pytest.raises(A.AccountError, match="invite"):
        A.sign_up(conn, "sam", "password123")
    assert A.by_username(conn, "sam") is None


def test_invite_works_once_and_makes_friends(conn):
    alex = A.sign_up(conn, "alex", "password123")
    token = A.create_invite(conn, alex)
    assert token not in str([tuple(r) for r in conn.execute("SELECT * FROM invites")])   # only the hash is stored
    assert A.invite_for(conn, token)["inviter"] == "alex"
    sam = A.sign_up(conn, "sam", "password123", "Sam", token)
    assert A.are_friends(conn, alex, sam)
    assert A.invite_for(conn, token) is None
    with pytest.raises(A.AccountError, match="expired or was already used"):
        A.sign_up(conn, "jordan", "password123", "", token)
    assert [u["username"] for u in A.used_invites(conn, alex)] == ["sam"]


def test_invite_expires(conn):
    alex = A.sign_up(conn, "alex", "password123")
    token = A.create_invite(conn, alex, now=T0)
    assert A.invite_for(conn, token, now=T0 + timedelta(days=6))
    assert A.invite_for(conn, token, now=T0 + timedelta(days=7)) is None
    with pytest.raises(A.AccountError):
        A.sign_up(conn, "sam", "password123", "", token, now=T0 + timedelta(days=7))


def test_failed_sign_up_does_not_use_up_the_invite(conn):
    alex = A.sign_up(conn, "alex", "password123")
    token = A.create_invite(conn, alex)
    with pytest.raises(A.AccountError, match="taken"):
        A.sign_up(conn, "alex", "password123", "", token)            # rolled back with the failed account
    with pytest.raises(A.AccountError, match="at least 8"):
        A.sign_up(conn, "sam", "short", "", token)
    assert A.invite_for(conn, token) is not None
    assert A.sign_up(conn, "sam", "password123", "", token)


def test_cancel_only_your_own_unused_invites(conn):
    alex = A.sign_up(conn, "alex", "password123")
    t1, t2 = A.create_invite(conn, alex), A.create_invite(conn, alex)
    sam = A.sign_up(conn, "sam", "password123", "", t1)
    open_ = A.open_invites(conn, alex)
    assert len(open_) == 1
    with pytest.raises(A.AccountError):
        A.cancel_invite(conn, open_[0]["id"], sam)                   # not sam's
    used_id = conn.execute("SELECT id FROM invites WHERE used_by = ?", (sam,)).fetchone()[0]
    with pytest.raises(A.AccountError):
        A.cancel_invite(conn, used_id, alex)                         # already used
    A.cancel_invite(conn, open_[0]["id"], alex)
    assert A.invite_for(conn, t2) is None


def test_open_invites_are_capped(conn):
    alex = A.sign_up(conn, "alex", "password123")
    for _ in range(A.MAX_OPEN_INVITES):
        A.create_invite(conn, alex)
    with pytest.raises(A.AccountError, match="unused invites"):
        A.create_invite(conn, alex)


# --- web ---------------------------------------------------------------------------------------------------

@pytest.fixture
def app(tmp_path):
    db.connect(tmp_path / "data" / "pricelens.db").close()
    return create_app("local", root=tmp_path)


def _register(client, username, invite=None):
    data = {"username": username, "password": "password123", "password2": "password123"}
    if invite:
        data["invite"] = invite
    return client.post("/register", data=data, follow_redirects=False)


def test_web_sign_up_without_invite_is_refused(app):
    signed_in(TestClient(app), "alex")
    guest = TestClient(app)
    page = guest.get("/register").text
    assert "Invite only" in page and 'action="/register"' not in page
    assert "invite link" in guest.get("/login").text and 'href="/register' not in guest.get("/login").text
    r = _register(guest, "guest")
    assert r.status_code == 200 and "invite link" in r.text
    assert _register(guest, "guest", "made-up-token").status_code == 200


def test_web_invite_round_trip(app):
    alex = signed_in(TestClient(app), "alex")
    page = alex.post("/settings/invites").text
    link = re.search(r'value="(http://testserver/register\?invite=[^"]+)"', page).group(1)
    assert f'data-copy="{link}"' in page                             # Copy button
    token = link.split("invite=")[1]
    assert token not in alex.get("/settings").text                   # shown once, never again
    sam = TestClient(app)
    form = sam.get(f"/register?invite={token}").text
    assert "Alex (@alex) invited you" in form and f'name="invite" value="{token}"' in form
    r = _register(sam, "sam", token)
    assert r.status_code == 303 and "pl_session" in r.headers["set-cookie"]
    assert "@sam" in alex.get("/settings").text                      # "Joined with your invites"
    assert "Invite only" in TestClient(app).get(f"/register?invite={token}").text   # used up


def test_web_invite_cancel(app):
    alex = signed_in(TestClient(app), "alex")
    alex.post("/settings/invites")
    iid = re.search(r"/settings/invites/(\d+)/cancel", alex.get("/settings").text).group(1)
    sam = signed_in(TestClient(app), "sam")
    assert "err=" in str(sam.post(f"/settings/invites/{iid}/cancel").url)
    assert "msg=" in str(alex.post(f"/settings/invites/{iid}/cancel").url)
    assert f"/settings/invites/{iid}/cancel" not in alex.get("/settings").text


def test_cli_invite(tmp_path, monkeypatch, capsys):
    from pricelens import cli
    path = tmp_path / "x.db"
    monkeypatch.setenv("PRICELENS_DB", str(path))
    assert cli.main(["user", "invite"]) == 2                         # no accounts yet
    c = db.connect(path)
    A.sign_up(c, "alex", "password123")
    c.close()
    assert cli.main(["user", "invite"]) == 0
    token = re.search(r"invite=(\S+)", capsys.readouterr().out).group(1)
    c = db.connect(path)
    assert A.invite_for(c, token)["inviter"] == "alex"
    c.close()
    assert cli.main(["user", "invite", "nobody"]) == 2


# --- labels: owner only ------------------------------------------------------------------------------------

def test_only_the_owner_can_correct_labels(app):
    alex = signed_in(TestClient(app), "alex")
    sam = signed_in(TestClient(app), "sam")
    form = {"store": "A MART", "description": "MILK", "name": "milk", "category": "dairy_eggs"}
    assert sam.post("/labels/fix", data=form).status_code == 403
    assert "only the account that set up this app" in sam.get("/labels").text
    r = alex.post("/labels/fix", data=form)                          # allowed: fails later only on "unknown store"
    assert r.status_code == 200 and "unknown store" in r.text
