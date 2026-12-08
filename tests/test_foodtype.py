"""Food type quiz: scoring, the 16 types, saving on an account, the tag on profile pictures, and the demo."""
import itertools
import re

import pytest
from fastapi.testclient import TestClient
from helpers import signed_in

from pricelens import accounts as A
from pricelens import db, foodtype
from pricelens.web.app import create_app


def answers_for(code: str) -> dict[str, str]:
    """Answer every question toward the letters in `code`."""
    return {q.id: "a" if q.a[1] in code else "b" for q in foodtype.QUESTIONS}


# --- scoring -----------------------------------------------------------------------------------------------

def test_sixteen_distinct_types_with_one_letter_per_axis():
    codes = {"".join(c) for c in itertools.product(*[(x, y) for (x, _), (y, _) in foodtype.AXES])}
    assert set(foodtype.TYPES) == codes and len(codes) == 16
    assert len({t.name for t in foodtype.TYPES.values()}) == 16


def test_each_axis_has_three_questions_and_both_letters():
    for (x, _), (y, _) in foodtype.AXES:
        qs = [q for q in foodtype.QUESTIONS if {q.a[1], q.b[1]} == {x, y}]
        assert len(qs) == 3                                     # odd: an axis can't tie
    assert len(foodtype.QUESTIONS) == 12 and len({q.id for q in foodtype.QUESTIONS}) == 12


@pytest.mark.parametrize("code", sorted(foodtype.TYPES))
def test_every_type_is_reachable(code):
    assert foodtype.score(answers_for(code)) == code


def test_majority_wins_per_axis():
    ans = answers_for("SRHE")
    ans["q1"] = "b"                                             # one savory answer out of three: still S
    assert foodtype.score(ans)[0] == "S"
    ans["q5"] = "b"                                             # two out of three: V
    assert foodtype.score(ans)[0] == "V"


@pytest.mark.parametrize("bad", [{}, {"q1": "a"}, answers_for("SRHE") | {"q7": "c"}])
def test_every_question_must_be_answered(bad):
    with pytest.raises(foodtype.QuizError, match="answer every question"):
        foodtype.score(bad)


def test_describe():
    d = foodtype.describe("vrhe")
    assert d["code"] == "VRHE" and d["words"] == ["Savory", "Rich", "Hot", "Explorer"]
    assert foodtype.describe("XXXX") is None and foodtype.describe(None) is None


def test_set_food_type_validates():
    c = db.connect(":memory:")
    uid = A.create_user(c, "alex", "password123")
    A.set_food_type(c, uid, "VLMC")
    assert A.get_user(c, uid)["food_type"] == "VLMC"
    with pytest.raises(A.AccountError):
        A.set_food_type(c, uid, "ABCD")
    A.set_food_type(c, uid, None)
    assert A.get_user(c, uid)["food_type"] is None


# --- web ---------------------------------------------------------------------------------------------------

@pytest.fixture
def app(tmp_path):
    db.connect(tmp_path / "data" / "pricelens.db").close()
    return create_app("local", root=tmp_path)


def test_take_the_quiz_and_get_a_tag(app):
    alex = signed_in(TestClient(app), "alex")
    page = alex.get("/food-type").text
    assert page.count('type="radio"') == 24 and 'action="/food-type"' in page and "foodtype.js" not in page
    r = alex.post("/food-type", data=answers_for("VRHE"))
    assert r.url.path == "/food-types/VRHE" and "Street Food Hunter" in r.text and "You&#39;re this type" in r.text
    assert '<span class="ftag" title="Food type VRHE">VRHE</span>' in alex.get("/u/alex").text   # on the picture
    assert "Alex" in r.text                                             # listed under "People with this type"
    sam = signed_in(TestClient(app), "sam")
    assert 'class="ftag"' in sam.get("/people").text                   # others see it too
    assert "1 person" in sam.get("/food-types").text


def test_incomplete_quiz_is_refused(app):
    alex = signed_in(TestClient(app), "alex")
    r = alex.post("/food-type", data={"q1": "a"})
    assert r.url.path == "/food-type" and "11 left" in r.text
    assert 'class="ftag"' not in alex.get("/u/alex").text


def test_remove_and_retake(app):
    alex = signed_in(TestClient(app), "alex")
    assert "Take the food type quiz" in alex.get("/u/alex").text       # invitation on your own profile only
    alex.post("/food-type", data=answers_for("SLMC"))
    assert "Retake the quiz" in alex.get("/settings").text
    alex.post("/food-type/remove")
    assert 'class="ftag"' not in alex.get("/u/alex").text


def test_no_quiz_invitation_on_someone_elses_profile(app):
    signed_in(TestClient(app), "alex")
    sam = signed_in(TestClient(app), "sam")
    assert "Take the food type quiz" not in sam.get("/u/alex").text


def test_unknown_type_page_is_404(app):
    alex = signed_in(TestClient(app), "alex")
    assert alex.get("/food-types/XXXX").status_code == 404
    assert alex.get("/food-types/vrhe").status_code == 404             # one canonical URL per type


def test_demo_quiz_scores_in_the_browser(tmp_path):
    from pathlib import Path

    from pricelens import demo
    out = tmp_path / "demo.db"
    demo.build(Path(__file__).resolve().parents[1], out)
    d = TestClient(create_app("demo", root=tmp_path, db_path=out))
    page = d.get("/food-type").text
    assert "data-client" in page and "foodtype.js" in page and 'action="/food-type"' not in page
    assert len(re.findall(r'data-type="[A-Z]{4}"', page)) == 16          # where the script sends you
    assert d.post("/food-type", data=answers_for("VRHE")).status_code in (404, 405)   # nothing to post to
    assert 'title="Food type VRHE"' in d.get("/u/alex").text           # demo users have types
    assert "Nobody yet" not in d.get("/food-types/VRHE").text
    assert d.get("/static/foodtype.js").status_code == 200


def test_food_type_pages_sit_under_the_people_tab(app):
    alex = signed_in(TestClient(app), "alex")
    for url in ("/food-type", "/food-types", "/food-types/VRHE"):
        assert re.search(r'href="/people" aria-current="page"', alex.get(url).text), url
