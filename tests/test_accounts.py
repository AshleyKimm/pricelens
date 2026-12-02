"""Accounts (Layer 6): passwords, sessions, profiles, follows, throttling, avatars. No network, no API calls."""
import io
from datetime import datetime, timedelta, timezone

import pytest
from helpers import line, receipt
from PIL import Image

from pricelens import accounts as A
from pricelens import avatars, db
from pricelens.verify import verify


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


# --- passwords ---------------------------------------------------------------------------------------------

def test_password_hash_is_salted_scrypt_and_checks():
    h1, h2 = A.hash_password("correct horse"), A.hash_password("correct horse")
    assert h1.startswith("scrypt$16384$8$1$") and h1 != h2                # random salt per hash
    assert A.check_password("correct horse", h1) and not A.check_password("correct hors", h1)
    assert "correct horse" not in h1


@pytest.mark.parametrize("stored", ["!", "", "md5$abc", "scrypt$1$2"])
def test_unusable_hashes_never_match(stored):
    assert not A.check_password("anything at all", stored)


@pytest.mark.parametrize("pw", ["short", "x" * 201])
def test_password_length_rules(pw):
    with pytest.raises(A.AccountError):
        A.hash_password(pw)


# --- users -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw,clean", [("Alex", "alex"), ("@sam_1", "sam_1"), ("  jo  ", "jo_x")])
def test_usernames_are_normalized(raw, clean):
    if clean == "jo_x":
        with pytest.raises(A.AccountError):
            A.clean_username(raw)                                         # too short
    else:
        assert A.clean_username(raw) == clean


@pytest.mark.parametrize("bad", ["a b", "émile", "x" * 21, "../etc", "<b>"])
def test_bad_usernames_refused(bad):
    with pytest.raises(A.AccountError):
        A.clean_username(bad)


def test_create_and_authenticate(conn):
    uid = A.create_user(conn, "Alex", "password123", "Alex K")
    assert A.authenticate(conn, "ALEX", "password123")["id"] == uid       # usernames ignore case
    assert A.authenticate(conn, "alex", "password124") is None
    assert A.authenticate(conn, "nobody", "password123") is None
    with pytest.raises(A.AccountError, match="taken"):
        A.create_user(conn, "alex", "password123")


def test_demo_users_cannot_log_in(conn):
    A.create_user(conn, "riley", "", password_hash=A.NO_LOGIN)
    assert A.authenticate(conn, "riley", "") is None and A.authenticate(conn, "riley", "!") is None


def test_first_account_takes_over_existing_receipts_and_groups(conn):
    from pricelens.groups import create_group
    r = receipt([line("MILK 3.49", "3.49")], subtotal="3.49", total="3.49")
    rid = db.save_receipt(conn, sha256="a" * 64, redacted_path=None, result=verify(r), model="fake",
                          prompt_version="fake", extraction_json="{}")
    gid = create_group(conn, "Old group", "USD")
    first = A.create_user(conn, "alex", "password123")
    A.create_user(conn, "sam", "password123")
    assert conn.execute("SELECT owner_id FROM receipts WHERE id = ?", (rid,)).fetchone()[0] == first
    assert conn.execute("SELECT created_by FROM split_groups WHERE id = ?", (gid,)).fetchone()[0] == first


@pytest.mark.parametrize("raw,clean", [("sam@example.com", "sam@example.com"), ("(416) 555-0199", "416-555-0199"),
                                       ("+1 416 555 0199", "416-555-0199"), ("", None)])
def test_etransfer_accepts_email_or_phone(raw, clean):
    assert A.clean_etransfer(raw) == clean


@pytest.mark.parametrize("bad", ["sam", "555-0199", "sam@", "javascript:alert(1)"])
def test_etransfer_refuses_anything_else(bad):
    with pytest.raises(A.AccountError):
        A.clean_etransfer(bad)


def test_profile_update_renames_the_linked_split_person(conn):
    uid = A.create_user(conn, "alex", "password123", "Alex")
    conn.execute("INSERT INTO people(name, name_key, user_id) VALUES ('Alex', '@alex', ?)", (uid,))
    A.update_profile(conn, uid, display_name="Alex Kim", bio="hi", etransfer="alex@example.com")
    assert conn.execute("SELECT name FROM people WHERE user_id = ?", (uid,)).fetchone()[0] == "Alex Kim"
    assert A.get_user(conn, uid)["etransfer"] == "alex@example.com"


def test_changing_password_logs_out_other_sessions(conn):
    uid = A.create_user(conn, "alex", "password123")
    token = A.start_session(conn, uid)
    with pytest.raises(A.AccountError):
        A.change_password(conn, uid, "wrong-password", "newpassword1")
    A.change_password(conn, uid, "password123", "newpassword1")
    assert A.session_user(conn, token) is None and A.authenticate(conn, "alex", "newpassword1")


# --- sessions ----------------------------------------------------------------------------------------------

def test_session_token_is_stored_only_as_a_hash(conn):
    uid = A.create_user(conn, "alex", "password123")
    token = A.start_session(conn, uid)
    stored = conn.execute("SELECT token_sha256 FROM sessions").fetchone()[0]
    assert token not in stored and len(stored) == 64
    assert A.session_user(conn, token)["id"] == uid


def test_sessions_expire_and_end(conn):
    uid = A.create_user(conn, "alex", "password123")
    t0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
    token = A.start_session(conn, uid, now=t0)
    assert A.session_user(conn, token, now=t0 + timedelta(days=29))
    assert A.session_user(conn, token, now=t0 + timedelta(days=30)) is None
    token2 = A.start_session(conn, uid)
    A.end_session(conn, token2)
    assert A.session_user(conn, token2) is None
    assert A.session_user(conn, "not-a-token") is None and A.session_user(conn, None) is None


# --- follows -----------------------------------------------------------------------------------------------

def test_follow_unfollow_counts(conn):
    a, b, c = (A.create_user(conn, n, "password123") for n in ("alex", "sam", "jordan"))
    A.follow(conn, a, b), A.follow(conn, a, b), A.follow(conn, c, b), A.follow(conn, b, a)   # repeat is a no-op
    assert A.counts(conn, b) == {"followers": 2, "following": 1}
    assert [u["username"] for u in A.followers(conn, b)] == ["alex", "jordan"]
    A.unfollow(conn, a, b)
    assert not A.is_following(conn, a, b) and A.counts(conn, b)["followers"] == 1
    with pytest.raises(A.AccountError):
        A.follow(conn, a, a)
    with pytest.raises(A.AccountError):
        A.follow(conn, a, 999)


# --- throttling --------------------------------------------------------------------------------------------

def test_login_throttle_slows_guessing_then_resets():
    now = [100.0]
    t = A.LoginThrottle(clock=lambda: now[0])
    for _ in range(5):
        assert t.wait("alex") == 0
        t.failed("alex")
    assert t.wait("ALEX") == pytest.approx(2.0)       # 6th try: wait 2 s (case-insensitive)
    now[0] += 2
    t.failed("alex")
    assert t.wait("alex") == pytest.approx(4.0)       # then 4 s, 8 s ...
    assert t.wait("sam") == 0                         # per username
    t.succeeded("alex")
    assert t.wait("alex") == 0


def test_login_throttle_caps_the_wait():
    t = A.LoginThrottle(clock=lambda: 0.0)
    for _ in range(40):
        t.failed("alex")
    assert t.wait("alex") == 900.0


# --- avatars -----------------------------------------------------------------------------------------------

def _jpeg_with_gps(size=(800, 600)) -> bytes:
    im = Image.new("RGB", size, (200, 30, 30))
    exif = Image.Exif()
    exif[0x8825] = {2: (43.0, 39.0, 0.0), 4: (79.0, 23.0, 0.0)}   # GPSInfo: a location in Toronto
    exif[0x010F] = "PhoneMaker"
    out = io.BytesIO()
    im.save(out, "JPEG", exif=exif)
    return out.getvalue()


def test_avatar_is_cropped_resized_and_stripped_of_metadata():
    raw = _jpeg_with_gps()
    assert b"PhoneMaker" in raw
    clean = avatars.clean(raw)
    with Image.open(io.BytesIO(clean)) as im:
        assert im.size == (256, 256) and im.format == "JPEG"
        assert not im.getexif() and "exif" not in im.info
    assert b"PhoneMaker" not in clean


def test_avatar_accepts_png_with_transparency():
    out = io.BytesIO()
    Image.new("RGBA", (300, 120), (0, 0, 0, 0)).save(out, "PNG")
    with Image.open(io.BytesIO(avatars.clean(out.getvalue()))) as im:
        assert im.size == (256, 256) and im.mode == "RGB"


@pytest.mark.parametrize("data,msg", [(b"", "choose"), (b"<script>alert(1)</script>", "isn't a picture"),
                                      (b"\x89PNG\r\n\x1a\n" + b"\0" * 50, "isn't a picture"),
                                      (b"x" * (5 * 1024 * 1024 + 1), "over 5 MB")])
def test_avatar_refuses_non_images_and_big_files(data, msg):
    with pytest.raises(avatars.AvatarError, match=msg):
        avatars.clean(data)


def test_avatar_refuses_decompression_bombs():
    out = io.BytesIO()
    Image.new("1", (8000, 6000)).save(out, "PNG")       # tiny file, 48 million pixels
    assert len(out.getvalue()) < avatars.MAX_BYTES
    with pytest.raises(avatars.AvatarError, match="too large"):
        avatars.clean(out.getvalue())


def test_avatar_saved_by_hash(tmp_path):
    data = avatars.clean(_jpeg_with_gps())
    sha = avatars.save(data, tmp_path)
    assert (tmp_path / f"{sha}.jpg").read_bytes() == data and avatars.save(data, tmp_path) == sha


def test_generated_demo_avatar_is_a_real_square_jpeg():
    with Image.open(io.BytesIO(avatars.generated("a", 0))) as im:
        assert im.size == (256, 256) and im.format == "JPEG"


def test_cli_reset_password(tmp_path, monkeypatch, capsys):
    from pricelens import cli
    path = tmp_path / "x.db"
    c = db.connect(path)
    uid = A.create_user(c, "alex", "password123")
    token = A.start_session(c, uid)
    c.close()
    monkeypatch.setenv("PRICELENS_DB", str(path))
    answers = iter(["brand-new-pass", "brand-new-pass"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    assert cli.main(["user", "reset-password", "alex"]) == 0
    c = db.connect(path)
    assert A.authenticate(c, "alex", "brand-new-pass") and A.session_user(c, token) is None
    c.close()
    assert cli.main(["user", "reset-password", "nobody"]) == 2
    assert cli.main(["user", "list"]) == 0 and "@alex" in capsys.readouterr().out
