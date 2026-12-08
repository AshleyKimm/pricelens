"""Accounts on the web (Layer 6): login gate, private receipts, profiles, follows, avatars, e-Transfer copy,
linking split-bill people to accounts. No network, no API calls."""
import io
import re
import shutil

import pytest
from fastapi.testclient import TestClient
from helpers import line, receipt, signed_in
from PIL import Image

from pricelens import db
from pricelens.verify import verify
from pricelens.web.app import create_app


def _save(conn, sha, store="A MART", owner=None, total="3.49"):
    r = receipt([line(f"MILK 1GAL {total}", total, desc="MILK 1GAL")], subtotal=total, total=total, store=store)
    return db.save_receipt(conn, sha256=sha * 64, redacted_path=None, result=verify(r), model="fake",
                           prompt_version="fake", extraction_json="{}", source="public", owner_id=owner)


@pytest.fixture
def root(tmp_path):
    conn = db.connect(tmp_path / "data" / "pricelens.db")
    _save(conn, "a")                                    # made before accounts: goes to the first account
    conn.close()
    return tmp_path


@pytest.fixture
def app(root):
    return create_app("local", root=root)


@pytest.fixture
def alex(app):
    return signed_in(TestClient(app), "alex")


@pytest.fixture
def sam(app, alex):                                     # alex first, so alex owns receipt #1
    return signed_in(TestClient(app), "sam")


def gid_of(r):
    return int(re.search(r"/groups/(\d+)", str(r.url)).group(1))


# --- the login gate ----------------------------------------------------------------------------------------

def test_local_mode_needs_a_login(app):
    c = TestClient(app)
    r = c.get("/receipts?x=1", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=%2Freceipts%3Fx%3D1"
    assert c.post("/groups", data={"name": "x"}, follow_redirects=False).headers["location"] == "/login"
    assert "Set up PriceLens" in c.get("/login").text                     # no accounts yet: sign up first
    assert c.get("/static/style.css").status_code == 200                  # the login page still has its styles


def test_register_sets_a_safe_session_cookie_and_logs_out(app):
    c = TestClient(app)
    r = c.post("/register", data={"username": "alex", "display_name": "Alex", "password": "password123",
                                  "password2": "password123"}, follow_redirects=False)
    cookie = r.headers["set-cookie"].lower()
    assert r.status_code == 303 and "httponly" in cookie and "samesite=lax" in cookie
    assert "@alex" in c.get("/settings").text
    old = c.cookies.get("pl_session")
    c.post("/logout")
    c2 = TestClient(app, cookies={"pl_session": old})                      # the old token no longer works
    assert c2.get("/settings", follow_redirects=False).status_code == 303


def test_register_errors_are_shown(app, alex):
    from pricelens import accounts
    conn = db.connect(app.state.db_path)
    inv = accounts.create_invite(conn, accounts.first_user_id(conn))
    conn.close()
    c = TestClient(app)
    reg = lambda **d: c.post("/register", data=d | {"invite": inv}).text
    t = reg(username="alex", password="password123", password2="password123")
    assert "taken" in t and f'value="{inv}"' in t                       # the form keeps the invite for a retry
    assert "don&#39;t match" in reg(username="sam", password="password123", password2="different1")
    assert "at least 8 characters" in reg(username="sam", password="short", password2="short")


def test_wrong_password_then_throttled(app, alex):
    c = TestClient(app)
    for _ in range(5):
        assert "Wrong username or password" in c.post("/login", data={"username": "alex", "password": "nope"}).text
    t = c.post("/login", data={"username": "alex", "password": "password123"}).text
    assert "Too many wrong passwords" in t                                # even the right one waits now


@pytest.mark.parametrize("bad", ["//evil.example", "https://evil.example", r"/\evil.example"])
def test_login_next_cannot_leave_the_site(app, alex, bad):
    c = TestClient(app)
    r = c.post("/login", data={"username": "alex", "password": "password123", "next": bad}, follow_redirects=False)
    assert r.headers["location"] == "/"


# --- private receipts, pooled prices -----------------------------------------------------------------------

def test_receipts_are_private_but_prices_are_pooled(alex, sam):
    assert "A MART" in alex.get("/receipts").text and alex.get("/receipts/1").status_code == 200
    assert "A MART" not in sam.get("/receipts").text
    assert sam.get("/receipts/1").status_code == 404 and sam.get("/receipts/1/image").status_code == 404
    assert "$3.49" in sam.get("/product", params={"name": "MILK 1GAL"}).text   # the price, not whose it was


def test_receipt_shared_through_a_group_becomes_visible(alex, sam):
    gid = gid_of(alex.post("/groups", data={"name": "Trip", "currency": "USD"}))
    alex.post("/u/sam/follow"), sam.post("/u/alex/follow")           # friends: both follow
    alex.post(f"/groups/{gid}/members", data={"username": "sam"})
    page = alex.get(f"/groups/{gid}").text
    alex_pid = re.search(r'<option value="(\d+)">Alex</option>', page).group(1)
    alex.post(f"/groups/{gid}/receipts", data={"receipt_id": "1", "payer_id": alex_pid})
    assert sam.get("/receipts/1").status_code == 200 and "Trip" in sam.get("/groups").text


def test_groups_are_invisible_to_non_members(alex, sam):
    gid = gid_of(alex.post("/groups", data={"name": "Secret", "currency": "USD"}))
    assert "Secret" not in sam.get("/groups").text
    assert sam.get(f"/groups/{gid}").status_code == 404
    assert sam.post(f"/groups/{gid}/members", data={"name": "Mallory"}).status_code == 404


def test_you_can_only_add_your_own_receipts(alex, sam):
    gid = gid_of(sam.post("/groups", data={"name": "Mine", "currency": "USD"}))
    pid = re.search(r'<option value="(\d+)">Sam</option>', sam.get(f"/groups/{gid}").text).group(1)
    t = sam.post(f"/groups/{gid}/receipts", data={"receipt_id": "1", "payer_id": pid}).text
    assert "only add your own receipts" in t


# --- profiles and following --------------------------------------------------------------------------------

def test_follow_and_profile_pages(alex, sam):
    alex.post("/u/sam/follow"), sam.post("/u/alex/follow")           # friends: both follow
    t = sam.get("/u/sam").text
    assert "<strong>1</strong> follower" in t and "Edit profile" in t
    assert "Following ✓" in alex.get("/u/sam").text
    assert "Alex" in alex.get("/u/sam/followers").text and "Sam" in alex.get("/u/alex/following").text
    alex.post("/u/sam/unfollow")
    assert "<strong>0</strong> followers" in sam.get("/u/sam").text
    assert alex.get("/u/nobody").status_code == 404 and alex.get("/u/sam/blocked").status_code == 404
    assert "you can&#39;t follow yourself" in alex.post("/u/alex/follow").text


def test_people_directory_lists_accounts(alex, sam):
    t = alex.get("/people").text
    assert "@alex" in t and "@sam" in t and 'action="/u/sam/follow"' in t and 'action="/u/alex/follow"' not in t


# --- profile pictures --------------------------------------------------------------------------------------

def _png(size=(400, 300)):
    out = io.BytesIO()
    Image.new("RGB", size, (20, 140, 90)).save(out, "PNG")
    return out.getvalue()


def test_upload_profile_picture(alex, root):
    r = alex.post("/settings/avatar", files={"picture": ("me.png", _png(), "image/png")})
    assert "Picture updated" in r.text
    sha = re.search(r'/avatars/([0-9a-f]{64})\.jpg', alex.get("/u/alex").text).group(1)
    img = alex.get(f"/avatars/{sha}.jpg")
    assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg"
    with Image.open(io.BytesIO(img.content)) as im:
        assert im.size == (256, 256)
    assert (root / "data" / "avatars" / f"{sha}.jpg").exists()
    assert "Picture removed" in alex.post("/settings/avatar/remove").text
    assert "/avatars/" not in alex.get("/u/alex").text


def test_upload_refuses_non_images(alex):
    r = alex.post("/settings/avatar", files={"picture": ("x.png", b"<html><script>alert(1)</script>", "image/png")})
    assert "isn&#39;t a picture" in r.text


@pytest.mark.parametrize("name", ["../pricelens.db", "x.jpg", "a" * 64 + ".png"])
def test_avatar_route_serves_only_hash_names(alex, name):
    assert alex.get(f"/avatars/{name}").status_code == 404


# --- e-Transfer --------------------------------------------------------------------------------------------

def _set_etransfer(client, value, name="Sam"):
    return client.post("/settings/profile", data={"display_name": name, "bio": "", "etransfer": value})


def test_etransfer_shown_with_copy_only_to_people_who_share_a_group(app, alex, sam):
    assert "Profile saved" in _set_etransfer(sam, "sam@example.com").text
    assert "sam@example.com" in sam.get("/u/sam").text                    # yourself
    assert "sam@example.com" not in alex.get("/u/sam").text               # a stranger
    gid = gid_of(alex.post("/groups", data={"name": "Trip", "currency": "USD"}))
    alex.post("/u/sam/follow"), sam.post("/u/alex/follow")           # friends: both follow
    alex.post(f"/groups/{gid}/members", data={"username": "sam"})
    t = alex.get("/u/sam").text
    assert "sam@example.com" in t and 'data-copy="sam@example.com"' in t


def test_settle_up_has_copy_buttons_for_the_payee(alex, sam, root):
    _set_etransfer(sam, "(416) 555-0199")
    gid = gid_of(alex.post("/groups", data={"name": "Trip", "currency": "USD"}))
    alex.post("/u/sam/follow"), sam.post("/u/alex/follow")           # friends: both follow
    alex.post(f"/groups/{gid}/members", data={"username": "sam"})
    page = alex.get(f"/groups/{gid}").text
    sam_pid = re.search(r'<option value="(\d+)">Sam</option>', page).group(1)
    alex_pid = re.search(r'<option value="(\d+)">Alex</option>', page).group(1)
    conn = db.connect(root / "data" / "pricelens.db")
    rid = _save(conn, "c", owner=1, total="10.00")
    conn.close()
    alex.post(f"/groups/{gid}/receipts", data={"receipt_id": str(rid), "payer_id": sam_pid})
    lid = re.search(r'action="/groups/\d+/lines/(\d+)"', alex.get(f"/groups/{gid}/receipts/{rid}").text).group(1)
    alex.post(f"/groups/{gid}/lines/{lid}", data={"receipt_id": str(rid), "action": "even", f"p_{alex_pid}": "1"})
    t = alex.get(f"/groups/{gid}").text
    assert "Alex</strong> pays <strong>Sam" in t
    assert 'data-copy="416-555-0199"' in t and 'data-copy="10.00"' in t and "Copy number" in t
    assert '<script src="/static/copy.js' in t


def test_bad_etransfer_is_refused(sam):
    assert "e-Transfer needs an email address" in _set_etransfer(sam, "call me").text


# --- syncing split-bill people with accounts -------------------------------------------------------------

def test_link_typed_member_to_an_account_moves_their_payments(alex, sam, root):
    gid = gid_of(alex.post("/groups", data={"name": "Trip", "currency": "USD"}))
    alex.post(f"/groups/{gid}/members", data={"name": "Sammy"})            # typed before Sam had an account
    page = alex.get(f"/groups/{gid}").text
    sammy = re.search(r'<option value="(\d+)">Sammy</option>', page).group(1)
    alex.post(f"/groups/{gid}/receipts", data={"receipt_id": "1", "payer_id": sammy})
    alex.post("/u/sam/follow"), sam.post("/u/alex/follow")           # friends: both follow
    assert f'action="/groups/{gid}/members/{sammy}/link"' in alex.get(f"/groups/{gid}").text
    t = alex.post(f"/groups/{gid}/members/{sammy}/link", data={"username": "sam"}).text
    assert "Linked to @sam" in t and "Sammy" not in t and 'href="/u/sam"' in t
    conn = db.connect(root / "data" / "pricelens.db")
    payer = conn.execute("""SELECT p.user_id FROM group_receipts gr JOIN people p ON p.id = gr.payer_id
                            WHERE gr.group_id = ?""", (gid,)).fetchone()[0]
    conn.close()
    assert payer == 2                                                      # the receipt is now paid by @sam


# --- the demo ----------------------------------------------------------------------------------------------

def test_demo_has_profiles_but_no_login_or_writes(root, alex):
    shutil.copy(root / "data" / "pricelens.db", root / "data" / "demo.db")
    demo = TestClient(create_app("demo", root=root))
    assert "@alex" in demo.get("/people").text and demo.get("/u/alex").status_code == 200
    assert demo.get("/login").status_code == 404 and demo.get("/settings").status_code == 404
    assert demo.post("/u/alex/follow").status_code in (404, 405)
    assert "<form" not in demo.get("/u/alex").text


def test_duplicate_note_never_points_at_someone_elses_receipt(tmp_path):
    """D1 compares with your own receipts only: the note "possible duplicate of #1" would otherwise tell Sam that
    Alex bought the same total at the same store that day."""
    from pricelens import accounts
    from pricelens.pipeline import likely_duplicate
    conn = db.connect(tmp_path / "x.db")
    alex = accounts.create_user(conn, "alex", "password123")
    sam = accounts.create_user(conn, "sam", "password123")
    rid = _save(conn, "d", owner=alex)
    again = verify(receipt([line("MILK 1GAL 3.49", "3.49", desc="MILK 1GAL")], subtotal="3.49", total="3.49",
                           store="A MART"))
    assert likely_duplicate(conn, again, alex) == rid
    assert likely_duplicate(conn, again, sam) is None
    assert likely_duplicate(conn, again) == rid                 # the command line (owner unknown) still checks all
    conn.close()


def test_oversized_upload_refused_before_reading(alex):
    big = b"x" * (6 * 1024 * 1024 + 1)
    r = alex.post("/settings/avatar", files={"picture": ("big.png", big, "image/png")})
    assert r.status_code == 413
