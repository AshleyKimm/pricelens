"""Food type quiz pages. The quiz and the 16 type pages exist in both modes.

Local mode: the quiz form posts here; the result is saved on your account and shown as a tag on your profile
picture. Demo (and the static export, which has no server to post to): static/foodtype.js scores the answers in
the browser and opens the matching type page. Nothing is saved.
"""
from __future__ import annotations

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse

from .. import accounts, foodtype
from .splitting import back, read_form


def register(app, *, conn, page, writable: bool, me_id) -> None:
    def people_with(c, code: str | None = None):
        where, args = ("WHERE food_type = ?", (code,)) if code else ("WHERE food_type IS NOT NULL", ())
        return c.execute(f"SELECT * FROM users {where} ORDER BY display_name COLLATE NOCASE", args).fetchall()

    @app.get("/food-type", response_class=HTMLResponse)
    def quiz(request: Request, err: str = ""):
        return page(request, "food_quiz.html", questions=foodtype.QUESTIONS, types=foodtype.TYPES, err=err,
                    axes=foodtype.AXES)

    @app.get("/food-types", response_class=HTMLResponse)
    def gallery(request: Request):
        c = conn()
        try:
            counts: dict[str, int] = {}
            for u in people_with(c):
                counts[u["food_type"]] = counts.get(u["food_type"], 0) + 1
        finally:
            c.close()
        return page(request, "food_types.html", types=[foodtype.describe(code) for code in foodtype.TYPES],
                    counts=counts, axes=foodtype.AXES, hints=foodtype.AXIS_HINT)

    @app.get("/food-types/{code}", response_class=HTMLResponse)
    def type_page(request: Request, code: str, msg: str = ""):
        t = foodtype.describe(code)
        if t is None or code != t["code"]:
            raise HTTPException(404, "no such food type")
        c = conn()
        try:
            people = people_with(c, t["code"])
        finally:
            c.close()
        return page(request, "food_type.html", t=t, people=people, msg=msg)

    if not writable:
        return

    @app.post("/food-type")
    async def take(request: Request):
        form = await read_form(request, 2 * len(foodtype.QUESTIONS))
        answers = {q.id: form.get(q.id, [""])[0] for q in foodtype.QUESTIONS}
        try:
            code = foodtype.score(answers)
        except foodtype.QuizError as e:
            return back("/food-type", err=str(e))
        c = conn()
        try:
            accounts.set_food_type(c, me_id(request), code)
        finally:
            c.close()
        return back(f"/food-types/{code}", msg="You're this type! It now shows on your profile picture.")

    @app.post("/food-type/remove")
    async def remove(request: Request):
        c = conn()
        try:
            accounts.set_food_type(c, me_id(request), None)
        finally:
            c.close()
        return back("/settings", msg="Food type taken off your profile.")
