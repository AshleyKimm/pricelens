"""Food posts, reactions, comments and recipes (Layer 7): storage rules and web pages. No network, no API calls."""
import io
import re
import shutil

import pytest
from fastapi.testclient import TestClient
from helpers import line, receipt, signed_in
from PIL import Image

from pricelens import accounts, db, social
from pricelens.verify import verify
from pricelens.web.app import create_app


def _save(conn, sha, lines, store="A MART", owner=None, status_ok=True):
    total = f"{sum(float(l.line_total) for l in lines):.2f}"
    r = receipt(lines, subtotal=total if status_ok else "99.99", total=total, store=store)
    return db.save_receipt(conn, sha256=sha * 64, redacted_path=None, result=verify(r), model="fake",
                           prompt_version="fake", extraction_json="{}", owner_id=owner)


IDS: dict[str, int] = {}


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    alex = accounts.create_user(c, "alex", "password123", "Alex")
    sam = accounts.create_user(c, "sam", "password123", "Sam")
    _save(c, "a", [line("EGGS 30CT 8.99", "8.99", desc="EGGS 30CT"), line("BREAD 3.49", "3.49", desc="BREAD")],
          owner=alex)
    _save(c, "b", [line("MILK 3.29", "3.29", desc="MILK")], owner=sam)
    _save(c, "c", [line("AVOCADO 1.19", "1.19", desc="AVOCADO")], owner=alex, status_ok=False)  # needs review
    IDS.clear()
    IDS.update(alex=alex, sam=sam)
    yield c
    c.close()


# --- storage -----------------------------------------------------------------------------------------------

def test_linkable_items_are_only_your_own_verified_lines(conn):
    names = [i["name"] for i in social.linkable_items(conn, IDS["alex"])]
    assert sorted(names) == ["BREAD", "EGGS 30CT"]                      # not Sam's milk, not the flagged avocado


def test_post_with_linked_groceries(conn):
    items = {i["name"]: i["id"] for i in social.linkable_items(conn, IDS["alex"])}
    pid = social.create_post(conn, IDS["alex"], body="French toast", item_ids=[items["BREAD"], items["BREAD"]])
    p = social.get_post(conn, pid, IDS["sam"])
    assert [i["name"] for i in p.items] == ["BREAD"] and p.items[0]["line_total_cents"] == 349
    assert p.items[0]["store"] == "A MART"


def test_cannot_link_someone_elses_groceries(conn):
    milk = social.linkable_items(conn, IDS["sam"])[0]["id"]
    with pytest.raises(social.SocialError, match="your own verified receipts"):
        social.create_post(conn, IDS["alex"], body="hi", item_ids=[milk])


@pytest.mark.parametrize("kw,msg", [({"body": "   "}, "add a photo"), ({"body": "x" * 2001}, "too long"),
                                    ({"body": "hi", "recipe_id": 99}, "no such recipe")])
def test_post_validation(conn, kw, msg):
    with pytest.raises(social.SocialError, match=msg):
        social.create_post(conn, IDS["alex"], **kw)


def test_photo_only_post_is_fine(conn):
    pid = social.create_post(conn, IDS["alex"], photo_sha256="f" * 64)
    assert social.get_post(conn, pid, None).photo_sha256 == "f" * 64


def test_reactions_toggle_and_count(conn):
    pid = social.create_post(conn, IDS["alex"], body="tacos")
    assert social.toggle_reaction(conn, pid, IDS["sam"], "yum") is True
    social.toggle_reaction(conn, pid, IDS["alex"], "yum")
    social.toggle_reaction(conn, pid, IDS["sam"], "love")
    p = social.get_post(conn, pid, IDS["sam"])
    assert p.reactions == {"love": 1, "yum": 2, "fire": 0, "clap": 0} and p.mine == {"yum", "love"}
    assert social.toggle_reaction(conn, pid, IDS["sam"], "yum") is False     # second click takes it back
    assert social.get_post(conn, pid, None).reactions["yum"] == 1
    with pytest.raises(social.SocialError):
        social.toggle_reaction(conn, pid, IDS["sam"], "angry")


def test_comments_and_who_may_delete_them(conn):
    pid = social.create_post(conn, IDS["alex"], body="tacos")
    cid = social.add_comment(conn, pid, IDS["sam"], "  looks   great ")
    assert social.get_post(conn, pid, None).comments[0]["body"] == "looks great"
    third = accounts.create_user(conn, "jordan", "password123")
    with pytest.raises(social.SocialError):
        social.delete_comment(conn, cid, third)                           # a stranger can't
    assert social.delete_comment(conn, cid, IDS["alex"]) == pid      # the post's author can
    with pytest.raises(social.SocialError):
        social.add_comment(conn, pid, IDS["sam"], "   ")


def test_feed_following_vs_everyone(conn):
    jordan = accounts.create_user(conn, "jordan", "password123")
    social.create_post(conn, IDS["sam"], body="sam's", created_at="2026-11-01 10:00:00")
    social.create_post(conn, jordan, body="jordan's", created_at="2026-11-02 10:00:00")
    social.create_post(conn, IDS["alex"], body="mine", created_at="2026-11-03 10:00:00")
    accounts.follow(conn, IDS["alex"], IDS["sam"])
    assert [p.body for p in social.feed(conn, IDS["alex"], True)] == ["mine", "sam's"]
    assert [p.body for p in social.feed(conn, IDS["alex"], False)] == ["mine", "jordan's", "sam's"]


def test_only_the_author_deletes_a_post(conn):
    pid = social.create_post(conn, IDS["alex"], body="x")
    with pytest.raises(social.SocialError):
        social.delete_post(conn, pid, IDS["sam"])
    social.delete_post(conn, pid, IDS["alex"])
    assert social.get_post(conn, pid, None) is None


def test_recipe_rules(conn):
    rid = social.create_recipe(conn, IDS["sam"], title="French toast", servings="2", minutes="",
                               ingredients=[("4 slices", "Bread"), ("", ""), ("3", "eggs")], steps="Soak.\nFry.")
    r = social.get_recipe(conn, rid)
    assert [i["item"] for i in r["ingredients"]] == ["Bread", "eggs"] and r["r"]["minutes"] is None
    for kw, msg in [({"title": ""}, "title"), ({"ingredients": [("", "")]}, "at least one"),
                    ({"servings": "0"}, "servings"), ({"minutes": "abc"}, "minutes")]:
        args = dict(title="T", ingredients=[("1", "eggs")]) | kw
        with pytest.raises(social.SocialError, match=msg):
            social.create_recipe(conn, IDS["sam"], **args)
    with pytest.raises(social.SocialError):
        social.delete_recipe(conn, rid, IDS["alex"])


def test_where_to_buy_uses_pooled_prices_and_your_own_history(conn):
    found = social.where_to_buy(conn, "Eggs 30CT", "imperial", IDS["sam"])
    assert found["product"].name == "EGGS 30CT" and found["mine"] is None        # Alex's price, Sam never bought
    mine = social.where_to_buy(conn, "eggs 30ct", "imperial", IDS["alex"])["mine"]
    assert mine["line_total_cents"] == 899 and mine["store"] == "A MART"
    tail = social.where_to_buy(conn, "free-range bread", "imperial", None)       # falls back to a shorter name
    assert tail["product"].name == "BREAD"
    assert social.where_to_buy(conn, "saffron", "imperial", None)["product"] is None


# --- web -----------------------------------------------------------------------------------------------------

@pytest.fixture
def root(tmp_path):
    c = db.connect(tmp_path / "data" / "pricelens.db")
    _save(c, "a", [line("EGGS 30CT 8.99", "8.99", desc="EGGS 30CT"), line("BREAD 3.49", "3.49", desc="BREAD")])
    c.close()
    return tmp_path


@pytest.fixture
def app(root):
    return create_app("local", root=root)


@pytest.fixture
def alex(app):
    return signed_in(TestClient(app), "alex")       # first account: owns the receipt


@pytest.fixture
def sam(app, alex):
    return signed_in(TestClient(app), "sam")


def _jpeg():
    out = io.BytesIO()
    Image.new("RGB", (1600, 900), (200, 120, 40)).save(out, "JPEG")
    return out.getvalue()


def test_new_post_with_photo_and_groceries(alex, root):
    form = alex.get("/posts/new").text
    bread = re.search(r'name="item" value="(\d+)">\s*<span><strong>BREAD', form).group(1)
    r = alex.post("/posts/new", data={"body": "Toast!", "item": [bread]},
                  files={"photo": ("t.jpg", _jpeg(), "image/jpeg")})
    assert "Posted." in r.text and "Toast!" in r.text and "1 grocery linked" in r.text
    sha = re.search(r'/media/([0-9a-f]{64})\.jpg', r.text).group(1)
    with Image.open(io.BytesIO(alex.get(f"/media/{sha}.jpg").content)) as im:
        assert im.size == (1280, 720)                                    # long side capped, shape kept
    assert (root / "data" / "media" / f"{sha}.jpg").exists()


def test_new_post_errors_keep_what_you_typed(alex):
    t = alex.post("/posts/new", data={"body": ""}).text
    assert "Add a photo or write something" in t
    t = alex.post("/posts/new", data={"body": "kept"}, files={"photo": ("x.jpg", b"not an image", "image/jpeg")}).text
    assert "isn&#39;t a picture" in t and ">kept</textarea>" in t


def test_react_comment_and_feed_tabs(alex, sam):
    pid = re.search(r"/posts/(\d+)", str(alex.post("/posts/new", data={"body": "Tacos"}).url)).group(1)
    assert "Tacos" not in sam.get("/feed").text                         # Sam doesn't follow Alex yet
    assert "Tacos" in sam.get("/feed?tab=everyone").text
    sam.post("/u/alex/follow")
    assert "Tacos" in sam.get("/feed").text
    sam.post(f"/posts/{pid}/react", data={"kind": "yum", "next": "/feed"})
    t = sam.get(f"/posts/{pid}").text
    assert 'class="react on"' in t and "😋 <span>1</span>" in t
    sam.post(f"/posts/{pid}/comments", data={"body": "Recipe please!"})
    assert "Recipe please!" in alex.get(f"/posts/{pid}").text
    assert sam.post(f"/posts/{pid}/react", data={"kind": "nope"}).status_code == 400
    assert sam.post("/posts/999/react", data={"kind": "yum"}).status_code == 404
    assert sam.post(f"/posts/{pid}/delete").status_code == 403         # not Sam's post


def test_react_redirect_stays_on_site(alex, sam):
    pid = re.search(r"/posts/(\d+)", str(alex.post("/posts/new", data={"body": "x"}).url)).group(1)
    r = sam.post(f"/posts/{pid}/react", data={"kind": "love", "next": "//evil.example"}, follow_redirects=False)
    assert r.headers["location"].startswith("/#post-")


def test_recipe_page_shows_where_to_buy_and_your_history(alex, sam):
    r = sam.post("/recipes/new", data={"title": "Egg sandwich", "servings": "1", "minutes": "10", "rows": "3",
                                       "amt_0": "2", "ing_0": "eggs 30ct", "amt_1": "2 slices", "ing_1": "bread",
                                       "ing_2": "saffron", "steps": "Fry.\nStack.", "action": "save"})
    assert "Recipe saved." in r.text and "Egg sandwich" in r.text
    rid = re.search(r"/recipes/(\d+)", str(r.url)).group(1)
    t = sam.get(f"/recipes/{rid}").text
    assert "$8.99" in t and "A MART" in t and "no prices yet" in t       # pooled prices from Alex's receipt
    assert "not yet" in t                                               # Sam never bought them
    t = alex.get(f"/recipes/{rid}").text
    assert "$3.49 <span class=\"muted\">at A MART" in t                 # Alex's own last purchase of bread
    assert "Egg sandwich" in sam.get("/recipes").text and "Egg sandwich" in sam.get("/u/sam").text
    assert alex.post(f"/recipes/{rid}/delete").status_code == 403


def test_recipe_form_more_rows_and_errors(alex):
    t = alex.post("/recipes/new", data={"title": "T", "rows": "8", "ing_0": "eggs", "action": "more"}).text
    assert t.count('name="ing_') == 13 and 'value="eggs"' in t
    t = alex.post("/recipes/new", data={"title": "T", "rows": "8", "action": "save"}).text
    assert "Add at least one ingredient" in t


def test_post_can_point_to_a_recipe(alex):
    r = alex.post("/recipes/new", data={"title": "Tacos", "rows": "1", "ing_0": "eggs", "action": "save"})
    rid = re.search(r"/recipes/(\d+)", str(r.url)).group(1)
    assert f'<option value="{rid}" selected>' in alex.get(f"/posts/new?recipe={rid}").text
    t = alex.post("/posts/new", data={"body": "Made it", "recipe_id": rid}).text
    assert f'href="/recipes/{rid}"' in t
    assert "Made it" in alex.get(f"/recipes/{rid}").text                 # shows under "Made it"


@pytest.mark.parametrize("name", ["../pricelens.db", "x.jpg"])
def test_media_route_serves_only_hash_names(alex, name):
    assert alex.get(f"/media/{name}").status_code == 404


def test_social_pages_need_login_and_demo_is_read_only(app, root, alex):
    anon = TestClient(app)
    assert anon.get("/feed", follow_redirects=False).status_code == 303
    alex.post("/posts/new", data={"body": "hello"})
    shutil.copy(root / "data" / "pricelens.db", root / "data" / "demo.db")
    demo = TestClient(create_app("demo", root=root))
    t = demo.get("/feed").text
    assert "hello" in t and "<form" not in t
    assert demo.get("/posts/new").status_code in (404, 422) and demo.post("/posts/1/react").status_code in (404, 405)
    assert demo.get("/recipes").status_code == 200
