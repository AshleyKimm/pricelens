"""Accounts on the web (Layer 6): log in / sign up, profiles, following, settings and profile pictures.

Reading pages (people, profiles, follower lists) exist in both modes; the demo shows its fake users. Everything
that writes, and the login pages themselves, exist only in local mode.
"""
from __future__ import annotations

import re
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from .. import accounts, avatars
from .splitting import _one, back, read_form

SESSION_COOKIE = "pl_session"
_SHA_JPG = re.compile(r"[0-9a-f]{64}\.jpg")


def safe_next(next_url: str | None) -> str:
    """Only same-site paths: "/x" yes; "//evil.example", "https://..." or "\\\\" tricks no (no open redirect)."""
    n = next_url or "/"
    return n if n.startswith("/") and not n.startswith("//") and "\\" not in n else "/"


def login_response(request: Request, conn, user_id: int, next_url: str) -> RedirectResponse:
    resp = RedirectResponse(safe_next(next_url), status_code=303)
    resp.set_cookie(SESSION_COOKIE, accounts.start_session(conn, user_id), max_age=accounts.SESSION_DAYS * 86400,
                    httponly=True, samesite="lax", secure=request.url.scheme == "https", path="/")
    return resp


def profile_data(c, user, me) -> dict:
    """What a profile page shows. The e-Transfer address only to the person themself and to people who share a
    group with them (the people who'd actually send them money)."""
    show_et = me is not None and (me["id"] == user["id"] or accounts.share_a_group(c, me["id"], user["id"]))
    from ..foodtype import describe
    return {"u": user, "counts": accounts.counts(c, user["id"]), "food": describe(user["food_type"]),
            "etransfer": user["etransfer"] if (show_et or me is None) else None,  # me is None: demo, fake data
            "following_them": me is not None and accounts.is_following(c, me["id"], user["id"]),
            "is_me": me is not None and me["id"] == user["id"]}


def register(app, *, conn, page, writable: bool, avatars_dir: Path, throttle: accounts.LoginThrottle) -> None:
    def me_of(request: Request):
        return getattr(request.state, "user", None)

    @app.get("/avatars/{name}")
    def avatar(name: str):
        # Served by hash from one fixed folder, never from a user-supplied path.
        if not _SHA_JPG.fullmatch(name) or not (avatars_dir / name).is_file():
            raise HTTPException(404)
        return FileResponse(avatars_dir / name, media_type="image/jpeg")

    @app.get("/people", response_class=HTMLResponse)
    def people_list(request: Request):
        me = me_of(request)
        c = conn()
        try:
            rows = c.execute("SELECT * FROM users ORDER BY display_name COLLATE NOCASE").fetchall()
            users = [profile_data(c, u, me) for u in rows]
        finally:
            c.close()
        return page(request, "people.html", users=users, title="People", heading="People")

    def user_or_404(c, username: str):
        u = accounts.by_username(c, username)
        if u is None:
            raise HTTPException(404, "no such account")
        return u

    @app.get("/u/{username}", response_class=HTMLResponse)
    def profile(request: Request, username: str, msg: str = "", err: str = ""):
        me = me_of(request)
        c = conn()
        try:
            data = profile_data(c, user_or_404(c, username), me)
            extra = app.state.profile_extras(c, data["u"], me) if hasattr(app.state, "profile_extras") else {}
        finally:
            c.close()
        return page(request, "profile.html", **data, **extra, msg=msg, err=err)

    @app.get("/u/{username}/{which}", response_class=HTMLResponse)
    def follow_list(request: Request, username: str, which: str):
        if which not in ("followers", "following"):
            raise HTTPException(404)
        me = me_of(request)
        c = conn()
        try:
            u = user_or_404(c, username)
            rows = accounts.followers(c, u["id"]) if which == "followers" else accounts.following(c, u["id"])
            users = [profile_data(c, x, me) for x in rows]
        finally:
            c.close()
        title = f"{'Followers of' if which == 'followers' else 'Followed by'} {u['display_name']}"
        return page(request, "people.html", users=users, title=title, heading=title, owner=u)

    if not writable:  # demo: no logins, no writes
        return

    # --- logging in ----------------------------------------------------------------------------------------

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/"):
        c = conn()
        try:
            first = accounts.first_user_id(c) is None
        finally:
            c.close()
        return page(request, "login.html", mode="register" if first else "login", next=safe_next(next), f={},
                    first=first)

    def register_page(request: Request, invite: str, next_url: str, f: dict, err: str = ""):
        """The sign-up form: for the very first account, or with a valid invite. Otherwise an "ask for an invite"
        page (no form)."""
        c = conn()
        try:
            first = accounts.first_user_id(c) is None
            inv = None if first else accounts.invite_for(c, invite)
        finally:
            c.close()
        if not first and inv is None:
            return page(request, "login.html", mode="need_invite", next=safe_next(next_url), f={}, first=False,
                        err=err or ("That invite link has expired or was already used. Ask for a new one."
                                    if invite else ""))
        return page(request, "login.html", mode="register", next=safe_next(next_url), f=f, first=first,
                    invite=invite if inv else "", inviter=inv, err=err)

    @app.get("/register", response_class=HTMLResponse)
    def register_form(request: Request, next: str = "/", invite: str = ""):
        return register_page(request, invite, next, {})

    @app.post("/login", response_class=HTMLResponse)
    async def login_submit(request: Request):
        form = await read_form(request, 10)
        username, nxt = _one(form, "username").strip().lower(), _one(form, "next", "/")
        wait = throttle.wait(username)
        if wait > 0:
            return page(request, "login.html", mode="login", next=nxt, f={"username": username}, first=False,
                        err=f"Too many wrong passwords. Try again in {int(wait) + 1} seconds.")
        c = conn()
        try:
            user = accounts.authenticate(c, username, _one(form, "password"))
            if user is None:
                throttle.failed(username)
                return page(request, "login.html", mode="login", next=nxt, f={"username": username}, first=False,
                            err="Wrong username or password.")
            throttle.succeeded(username)
            return login_response(request, c, user["id"], nxt)
        finally:
            c.close()

    @app.post("/register", response_class=HTMLResponse)
    async def register_submit(request: Request):
        form = await read_form(request, 10)
        f = {k: _one(form, k) for k in ("username", "display_name")}
        nxt, invite = _one(form, "next", "/"), _one(form, "invite")
        again = lambda err: register_page(request, invite, nxt, f, err)
        if _one(form, "password") != _one(form, "password2"):
            return again("The two passwords don't match.")
        c = conn()
        try:
            try:
                uid = accounts.sign_up(c, f["username"], _one(form, "password"), f["display_name"], invite)
            except accounts.AccountError as e:
                return again(str(e)[:1].upper() + str(e)[1:] + ".")
            return login_response(request, c, uid, "/settings?msg=Welcome!%20Add%20a%20picture%20and%20your%20"
                                  "e-Transfer%20details%20so%20friends%20can%20pay%20you%20back." if nxt == "/" else nxt)
        finally:
            c.close()

    @app.post("/logout")
    async def logout(request: Request):
        c = conn()
        try:
            accounts.end_session(c, request.cookies.get(SESSION_COOKIE))
        finally:
            c.close()
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE, path="/")
        return resp

    # --- following -----------------------------------------------------------------------------------------

    @app.post("/u/{username}/{action}")
    async def follow_action(request: Request, username: str, action: str):
        if action not in ("follow", "unfollow"):
            raise HTTPException(404)
        form = await read_form(request, 5)
        me = me_of(request)
        c = conn()
        try:
            u = user_or_404(c, username)
            try:
                (accounts.follow if action == "follow" else accounts.unfollow)(c, me["id"], u["id"])
            except accounts.AccountError as e:
                return back(f"/u/{u['username']}", err=str(e))
        finally:
            c.close()
        return RedirectResponse(safe_next(_one(form, "next") or f"/u/{u['username']}"), status_code=303)

    # --- settings ------------------------------------------------------------------------------------------

    def settings_page(request: Request, **extra):
        me = me_of(request)
        c = conn()
        try:
            invites = {"open": accounts.open_invites(c, me["id"]), "used": accounts.used_invites(c, me["id"])}
        finally:
            c.close()
        extra.setdefault("msg", "")
        extra.setdefault("err", "")
        return page(request, "settings.html", invites=invites, invite_days=accounts.INVITE_DAYS,
                    max_mb=avatars.MAX_BYTES // (1024 * 1024), **extra)

    @app.get("/settings", response_class=HTMLResponse)
    def settings(request: Request, msg: str = "", err: str = ""):
        return settings_page(request, msg=msg, err=err)

    @app.post("/settings/invites", response_class=HTMLResponse)
    async def invite_create(request: Request):
        """Shown once, on this page (not put in a redirect URL, which would land in the browser history)."""
        c = conn()
        try:
            token = accounts.create_invite(c, me_of(request)["id"])
        except accounts.AccountError as e:
            return back("/settings", err=str(e))
        finally:
            c.close()
        link = f"{str(request.base_url).rstrip('/')}/register?invite={token}"
        return settings_page(request, invite_link=link, msg="Invite link made. Send it to one person.")

    @app.post("/settings/invites/{invite_id:int}/cancel")
    async def invite_cancel(request: Request, invite_id: int):
        c = conn()
        try:
            accounts.cancel_invite(c, invite_id, me_of(request)["id"])
        except accounts.AccountError as e:
            return back("/settings", err=str(e))
        finally:
            c.close()
        return back("/settings", msg="Invite cancelled.")

    @app.post("/settings/profile")
    async def settings_profile(request: Request):
        form = await read_form(request, 10)
        c = conn()
        try:
            accounts.update_profile(c, me_of(request)["id"], display_name=_one(form, "display_name"),
                                    bio=_one(form, "bio"), etransfer=_one(form, "etransfer"))
        except accounts.AccountError as e:
            return back("/settings", err=str(e))
        finally:
            c.close()
        return back("/settings", msg="Profile saved.")

    @app.post("/settings/password")
    async def settings_password(request: Request):
        form = await read_form(request, 10)
        if _one(form, "new") != _one(form, "new2"):
            return back("/settings", err="The two new passwords don't match.")
        me = me_of(request)
        c = conn()
        try:
            accounts.change_password(c, me["id"], _one(form, "current"), _one(form, "new"))
            return login_response(request, c, me["id"], "/settings?msg=Password%20changed.%20Other%20devices%20"
                                  "were%20logged%20out.")
        except accounts.AccountError as e:
            return back("/settings", err=str(e))
        finally:
            c.close()

    @app.post("/settings/avatar")
    async def settings_avatar(request: Request):
        try:
            form = await request.form(max_files=1, max_fields=5)
        except Exception:
            return back("/settings", err="That upload couldn't be read.")
        upload = form.get("picture")
        data = await upload.read(avatars.MAX_BYTES + 1) if hasattr(upload, "read") else b""
        try:
            sha = avatars.save(avatars.clean(data), avatars_dir)
        except avatars.AvatarError as e:
            return back("/settings", err=str(e))
        c = conn()
        try:
            accounts.set_avatar(c, me_of(request)["id"], sha)
        finally:
            c.close()
        return back("/settings", msg="Picture updated.")

    @app.post("/settings/avatar/remove")
    async def settings_avatar_remove(request: Request):
        c = conn()
        try:
            accounts.set_avatar(c, me_of(request)["id"], None)
        finally:
            c.close()
        return back("/settings", msg="Picture removed.")
