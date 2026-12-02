"""Feed, posts, reactions, comments and recipes on the web (Layer 7).

Reading pages exist in both modes (the demo shows fake posts); creating, reacting, commenting and deleting exist
only in local mode, behind the login. Photo uploads use the same cleaning as profile pictures.
"""
from __future__ import annotations

import re
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from .. import avatars, social
from .people import safe_next
from .splitting import _one, back, read_form

_SHA_JPG = re.compile(r"[0-9a-f]{64}\.jpg")
RECIPE_ROWS = 8


async def _multipart(request: Request, max_fields: int):
    try:
        return await request.form(max_files=1, max_fields=max_fields)
    except Exception:
        raise HTTPException(400, "that form couldn't be read")


async def _photo(form, media_dir: Path) -> str | None:
    """The cleaned, saved photo's hash, None if no file was chosen. Raises AvatarError."""
    upload = form.get("photo")
    if not hasattr(upload, "read"):
        return None
    data = await upload.read(avatars.MAX_BYTES + 1)
    if not data:
        return None
    return avatars.save(avatars.photo(data), media_dir)


def register(app, *, conn, page, writable: bool, media_dir: Path, me_id) -> None:
    @app.get("/media/{name}")
    def media(name: str):
        # By hash, from one fixed folder; never a user-supplied path.
        if not _SHA_JPG.fullmatch(name) or not (media_dir / name).is_file():
            raise HTTPException(404)
        return FileResponse(media_dir / name, media_type="image/jpeg")

    @app.get("/feed", response_class=HTMLResponse)
    def feed(request: Request, tab: str = "following", msg: str = "", err: str = ""):
        uid = me_id(request)
        following = tab != "everyone" and uid is not None
        c = conn()
        try:
            posts = social.feed(c, uid, following_only=following)
        finally:
            c.close()
        return page(request, "feed.html", posts=posts, tab="following" if following else "everyone",
                    reactions=social.REACTIONS, msg=msg, err=err)

    @app.get("/posts/{post_id:int}", response_class=HTMLResponse)
    def post_page(request: Request, post_id: int, msg: str = "", err: str = ""):
        c = conn()
        try:
            p = social.get_post(c, post_id, me_id(request))
        finally:
            c.close()
        if p is None:
            raise HTTPException(404, "no such post")
        return page(request, "post.html", p=p, reactions=social.REACTIONS, msg=msg, err=err)

    @app.get("/recipes", response_class=HTMLResponse)
    def recipes(request: Request, msg: str = ""):
        c = conn()
        try:
            rows = social.list_recipes(c)
        finally:
            c.close()
        return page(request, "recipes.html", rows=rows, msg=msg)

    @app.get("/recipes/{recipe_id:int}", response_class=HTMLResponse)
    def recipe_page(request: Request, recipe_id: int, msg: str = "", err: str = ""):
        units = request.cookies.get("units", "imperial")
        c = conn()
        try:
            data = social.get_recipe(c, recipe_id)
            if data is None:
                raise HTTPException(404, "no such recipe")
            uid = me_id(request)
            shopping = [ing | social.where_to_buy(c, ing["item"], units, uid) for ing in data["ingredients"]]
            posts = social._posts(c, "p.recipe_id = ?", (recipe_id,), uid, 12)
        finally:
            c.close()
        return page(request, "recipe.html", **data, shopping=shopping, posts=posts, reactions=social.REACTIONS,
                    msg=msg, err=err)

    # profile pages show the person's posts (hook read by people.profile)
    def profile_extras(c, user, me):
        posts = social.posts_by(c, user["id"], me["id"] if me else None)
        return {"posts": posts, "post_count": len(posts), "reactions": social.REACTIONS,
                "user_recipes": social.list_recipes(c, user["id"])}
    app.state.profile_extras = profile_extras

    if not writable:
        return

    # --- posts ---------------------------------------------------------------------------------------------

    def new_post_page(request: Request, **extra):
        uid = me_id(request)
        c = conn()
        try:
            items = social.linkable_items(c, uid)
            my_recipes = social.list_recipes(c, uid)
            all_recipes = social.list_recipes(c)
        finally:
            c.close()
        extra.setdefault("f", {})
        extra.setdefault("picked", set())
        return page(request, "post_new.html", items=items, my_recipes=my_recipes, all_recipes=all_recipes, **extra)

    @app.get("/posts/new", response_class=HTMLResponse)
    def post_form(request: Request, recipe: int | None = None):
        return new_post_page(request, f={"recipe_id": str(recipe or "")})

    @app.post("/posts/new", response_class=HTMLResponse)
    async def post_create(request: Request):
        form = await _multipart(request, 120)
        f = {"body": str(form.get("body") or ""), "recipe_id": str(form.get("recipe_id") or "")}
        try:
            picked = {int(v) for v in form.getlist("item")}
        except ValueError:
            raise HTTPException(400, "bad item")
        try:
            sha = await _photo(form, media_dir)
        except avatars.AvatarError as e:
            return new_post_page(request, f=f, picked=picked, err=str(e))
        c = conn()
        try:
            pid = social.create_post(c, me_id(request), body=f["body"], photo_sha256=sha,
                                     recipe_id=int(f["recipe_id"]) if f["recipe_id"].isdigit() else None,
                                     item_ids=sorted(picked))
        except social.SocialError as e:
            return new_post_page(request, f=f, picked=picked, err=str(e)[:1].upper() + str(e)[1:] + ".")
        finally:
            c.close()
        return back(f"/posts/{pid}", msg="Posted.")

    @app.post("/posts/{post_id:int}/react")
    async def react(request: Request, post_id: int):
        form = await read_form(request, 5)
        c = conn()
        try:
            social.toggle_reaction(c, post_id, me_id(request), _one(form, "kind"))
        except social.SocialError as e:
            raise HTTPException(404 if "no such" in str(e) else 400, str(e))
        finally:
            c.close()
        nxt = safe_next(_one(form, "next") or f"/posts/{post_id:int}")
        return RedirectResponse(f"{nxt}#post-{post_id}" if "#" not in nxt else nxt, status_code=303)

    @app.post("/posts/{post_id:int}/comments")
    async def comment(request: Request, post_id: int):
        form = await read_form(request, 5)
        c = conn()
        try:
            social.add_comment(c, post_id, me_id(request), _one(form, "body"))
        except social.SocialError as e:
            if "no such" in str(e):
                raise HTTPException(404, str(e))
            return back(f"/posts/{post_id:int}", err=str(e))
        finally:
            c.close()
        return RedirectResponse(f"/posts/{post_id}#comments", status_code=303)

    @app.post("/comments/{comment_id:int}/delete")
    async def comment_delete(request: Request, comment_id: int):
        c = conn()
        try:
            pid = social.delete_comment(c, comment_id, me_id(request))
        except social.SocialError as e:
            raise HTTPException(403, str(e))
        finally:
            c.close()
        return back(f"/posts/{pid}", msg="Comment deleted.")

    @app.post("/posts/{post_id:int}/delete")
    async def post_delete(request: Request, post_id: int):
        c = conn()
        try:
            social.delete_post(c, post_id, me_id(request))
        except social.SocialError as e:
            raise HTTPException(403, str(e))
        finally:
            c.close()
        return back("/feed", msg="Post deleted.")

    # --- recipes -------------------------------------------------------------------------------------------

    def recipe_form_page(request: Request, f=None, rows=None, err=""):
        return page(request, "recipe_new.html", f=f or {}, rows=rows or [{}] * RECIPE_ROWS, err=err)

    @app.get("/recipes/new", response_class=HTMLResponse)
    def recipe_form(request: Request):
        return recipe_form_page(request)

    @app.post("/recipes/new", response_class=HTMLResponse)
    async def recipe_create(request: Request):
        form = await _multipart(request, 20 + 2 * social.MAX_INGREDIENTS)
        f = {k: str(form.get(k) or "") for k in ("title", "servings", "minutes", "steps")}
        n = min(int(form.get("rows") or RECIPE_ROWS) if str(form.get("rows") or "").isdigit() else RECIPE_ROWS,
                social.MAX_INGREDIENTS)
        rows = [{"amount": str(form.get(f"amt_{i}") or ""), "item": str(form.get(f"ing_{i}") or "")} for i in range(n)]
        if form.get("action") == "more":
            return recipe_form_page(request, f, rows + [{}] * min(5, social.MAX_INGREDIENTS - n))
        try:
            sha = await _photo(form, media_dir)
        except avatars.AvatarError as e:
            return recipe_form_page(request, f, rows, str(e))
        c = conn()
        try:
            rid = social.create_recipe(c, me_id(request), title=f["title"], servings=f["servings"],
                                       minutes=f["minutes"], steps=f["steps"], photo_sha256=sha,
                                       ingredients=[(r["amount"], r["item"]) for r in rows])
        except social.SocialError as e:
            return recipe_form_page(request, f, rows, str(e)[:1].upper() + str(e)[1:] + ".")
        finally:
            c.close()
        return back(f"/recipes/{rid}", msg="Recipe saved.")

    @app.post("/recipes/{recipe_id:int}/delete")
    async def recipe_delete(request: Request, recipe_id: int):
        c = conn()
        try:
            social.delete_recipe(c, recipe_id, me_id(request))
        except social.SocialError as e:
            raise HTTPException(403, str(e))
        finally:
            c.close()
        return back("/recipes", msg="Recipe deleted.")
