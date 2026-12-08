"""FastAPI app, server-rendered with Jinja2.

Modes (PRICELENS_MODE):
  local - your database, read-write, correction forms. Bind to 127.0.0.1 only.
  demo  - data/demo.db opened READ-ONLY; write routes are not registered at all; no API key used.
"""
from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import sqlite3
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from .. import accounts, db
from ..categories import CATEGORIES, category_label
from ..money import format_amount
from ..units import DEFAULT_SYSTEM, SYSTEMS
from . import foodtypes, people, social, splitting, views

HERE = Path(__file__).parent
CSP = ("default-src 'none'; img-src 'self'; style-src 'self'; script-src 'self'; form-action 'self'; "
       "base-uri 'none'; frame-ancestors {frames}")
THEMES = ("auto", "light", "dark")
MAX_BODY = 6 * 1024 * 1024
# A site allowed to show this app in an iframe: https, a host name, optional port. Nothing else, so the value can't
# smuggle another directive into the header.
_ORIGIN = re.compile(r"https://[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+(:\d{1,5})?")


def when(stamp: str | None) -> str:
    """'2026-11-28 18:30:00' -> 'Nov 28, 2026'. A date, not "3 hours ago", so a static export stays true."""
    from datetime import datetime
    try:
        d = datetime.fromisoformat(str(stamp))
    except ValueError:
        return str(stamp or "")
    return f"{d:%b} {d.day}, {d.year}"


def frame_ancestors(value: str | None) -> list[str]:
    """PRICELENS_FRAME_ANCESTORS: space-separated https origins that may embed the app (e.g. your portfolio site).
    Empty means no one may embed it. A bad entry stops the app at startup rather than being silently dropped."""
    origins = (value or "").lower().split()
    bad = [o for o in origins if not _ORIGIN.fullmatch(o)]
    if bad:
        raise ValueError(f"PRICELENS_FRAME_ANCESTORS: not an https origin: {', '.join(bad)}")
    return origins


def host_allowed(host: str, extra: tuple[str, ...]) -> bool:
    """Local mode answers only to localhost, IP addresses (127.0.0.1, 192.168.x.x with --lan) and names listed in
    PRICELENS_ALLOWED_HOSTS. Against DNS rebinding: a web page on evil.example can make its own name point at
    127.0.0.1, and the browser then treats this app as evil.example's - same origin, so the Origin check passes.
    The Host header still says evil.example, and that is refused here."""
    if host.startswith("["):                                   # IPv6: [::1]:8001
        name = host[1:host.find("]")] if "]" in host else ""
    else:                                                      # name:port or 1.2.3.4:port
        name = host.rsplit(":", 1)[0]
    name = name.lower().rstrip(".")
    if name == "localhost" or name in extra:
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


def connect_readonly(path: Path) -> sqlite3.Connection:
    """The demo DB can't be written through this connection, whatever the code above it does."""
    if not path.exists():
        raise RuntimeError(f"{path} not found: run `python -m pricelens demo build` first")
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    if conn.execute("PRAGMA user_version").fetchone()[0] < 2:
        raise RuntimeError(f"{path} is an old schema: rebuild it with `python -m pricelens demo build`")
    return conn


def create_app(mode: str = "local", db_path: Path | None = None, root: Path | None = None,
               embed_origins: list[str] | None = None, static: bool = False) -> FastAPI:
    """static=True renders pages for the static export (static_site.py): no search box or theme switch, which
    need a live server. Only for the read-only demo."""
    if mode not in ("local", "demo"):
        raise ValueError("mode must be 'local' or 'demo'")
    if static and mode != "demo":
        raise ValueError("only the read-only demo can be exported as a static site")
    if embed_origins is None:
        embed_origins = frame_ancestors(os.environ.get("PRICELENS_FRAME_ANCESTORS"))
    if mode == "local":
        embed_origins = []  # the writable app is never framed by another site (no clickjacking of its forms)
    csp = CSP.format(frames=" ".join(embed_origins) or "'none'")
    extra_hosts = tuple(h.lower() for h in os.environ.get("PRICELENS_ALLOWED_HOSTS", "").split())
    root = (root or Path.cwd()).resolve()
    db_path = Path(db_path or root / "data" / ("demo.db" if mode == "demo" else "pricelens.db"))
    images_dir = (root / "demo" / "images") if mode == "demo" else (root / "data" / "redacted")
    avatars_dir = root / "data" / ("demo_avatars" if mode == "demo" else "avatars")
    media_dir = root / "data" / ("demo_media" if mode == "demo" else "media")
    writable = mode == "local"

    app = FastAPI(title="PriceLens", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.db_path = db_path                     # for the CLI-free admin steps in tests (e.g. making an invite)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")  # autoescape on for .html
    templates.env.filters["money"] = lambda v, cur="USD": format_amount(v, cur)
    templates.env.filters["urlq"] = lambda v: quote(str(v), safe="")
    templates.env.filters["cat"] = category_label
    templates.env.filters["when"] = when
    # ?v=<hash of the stylesheet>: a changed style.css gets a new URL, so browsers never show a stale cached copy.
    css_version = hashlib.sha256((HERE / "static" / "style.css").read_bytes()).hexdigest()[:10]
    js_version = hashlib.sha256((HERE / "static" / "copy.js").read_bytes()
                                + (HERE / "static" / "foodtype.js").read_bytes()).hexdigest()[:10]
    templates.env.globals.update(mode=mode, writable=writable, categories=list(CATEGORIES), css_version=css_version, js_version=js_version,
                                 static=static)

    def conn():
        if writable:
            return db.connect(db_path)
        return connect_readonly(db_path)

    def units_of(request: Request) -> str:
        u = request.cookies.get("units", DEFAULT_SYSTEM)
        return u if u in SYSTEMS else DEFAULT_SYSTEM

    def page(request: Request, name: str, **ctx):
        units = units_of(request)
        ctx.setdefault("units", units)
        theme = request.cookies.get("theme", "auto")
        ctx.setdefault("theme", theme if theme in THEMES else "auto")
        ctx.setdefault("here", request.url.path + (f"?{request.url.query}" if request.url.query else ""))
        ctx.setdefault("price_text", lambda o: views.price_text(o, units))
        ctx.setdefault("me", getattr(request.state, "user", None))
        return templates.TemplateResponse(request, name, ctx)

    def me_id(request: Request) -> int | None:
        """The signed-in account in local mode; None in the demo (no accounts to check against)."""
        u = getattr(request.state, "user", None)
        return u["id"] if u is not None else None

    @app.get("/units")
    def set_units(u: str, next: str = "/"):
        """Display preference only (imperial/metric), stored in a cookie. Allowed in demo mode: it writes nothing."""
        if u not in SYSTEMS:
            raise HTTPException(400, "units must be imperial or metric")
        return remember("units", u, next)

    @app.get("/theme")
    def set_theme(t: str, next: str = "/"):
        """Light, dark, or auto (follow the OS). A display preference in a cookie, like units; no JS needed."""
        if t not in THEMES:
            raise HTTPException(400, "theme must be auto, light or dark")
        return remember("theme", t, next)

    def remember(cookie: str, value: str, next: str):
        # Only same-site paths: "/x" yes; "//evil.example" or "https://..." no (no open redirect).
        if not next.startswith("/") or next.startswith("//") or "\\" in next:
            next = "/"
        resp = RedirectResponse(next, status_code=303)
        # Inside an iframe on another site, a SameSite=Lax cookie is never sent back, so the switch would seem
        # to do nothing. When embedding is allowed, mark it None (which browsers require to be Secure, i.e. https).
        embedded = bool(embed_origins)
        resp.set_cookie(cookie, value, max_age=365 * 24 * 3600, httponly=True,
                        samesite="none" if embedded else "lax", secure=embedded)
        return resp

    # Local mode needs a login (Layer 6). Registered before security_headers, so that one wraps this one and its
    # Origin check and headers apply to the login redirect too.
    open_paths = ("/login", "/register", "/static/", "/units", "/theme")

    @app.middleware("http")
    async def require_login(request: Request, call_next):
        request.state.user = None
        if writable:
            token = request.cookies.get(people.SESSION_COOKIE)
            if token:
                c = conn()
                try:
                    request.state.user = accounts.session_user(c, token)
                finally:
                    c.close()
            path = request.url.path
            if request.state.user is None and not path.startswith(open_paths):
                here = path + (f"?{request.url.query}" if request.url.query else "")
                return RedirectResponse(f"/login?next={quote(here, safe='')}" if request.method == "GET"
                                        else "/login", status_code=303)
        return await call_next(request)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        if writable and not host_allowed(request.headers.get("host", ""), extra_hosts):
            return HTMLResponse("unknown host name (set PRICELENS_ALLOWED_HOSTS to allow it)", status_code=400)
        if request.method == "POST":
            # Browsers mark where a request came from. "same-site" includes other ports on localhost (another
            # dev server you run), which must not post here either. Checked even when Origin is missing.
            if request.headers.get("sec-fetch-site") in ("cross-site", "same-site"):
                return HTMLResponse("cross-origin request refused", status_code=403)
            origin = request.headers.get("origin")
            if origin and urlparse(origin).netloc != request.url.netloc:
                return HTMLResponse("cross-origin request refused", status_code=403)
            # Refuse oversized bodies before reading them (a photo is at most 5 MB; the rest is small form text).
            # Browsers always send Content-Length for forms, so a missing or bad one is refused too.
            size = request.headers.get("content-length", "")
            if not size.isdigit() or int(size) > MAX_BODY:
                return HTMLResponse("that upload is too large (max 5 MB per picture)", status_code=413)
        resp = await call_next(request)
        resp.headers["Content-Security-Policy"] = csp
        resp.headers["X-Content-Type-Options"] = "nosniff"
        # same-origin, not no-referrer: with no-referrer, Chrome and Edge send "Origin: null" on our own form
        # posts, and the check above then refuses them. Other sites still get no referrer at all.
        resp.headers["Referrer-Policy"] = "same-origin"
        return resp

    # Expense splitter (Layer 5): read pages in both modes, write routes only when writable.
    # Registered before /receipts/{receipt_id}, so /receipts/new isn't taken for a receipt id.
    splitting.register(app, conn=conn, page=page, writable=writable, me_id=me_id)
    people.register(app, conn=conn, page=page, writable=writable, avatars_dir=avatars_dir,
                    throttle=accounts.LoginThrottle())
    social.register(app, conn=conn, page=page, writable=writable, media_dir=media_dir, me_id=me_id)
    foodtypes.register(app, conn=conn, page=page, writable=writable, me_id=me_id)

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, q: str = ""):
        c = conn()
        try:
            return page(request, "index.html", q=q, rows=views.search(c, q, units_of(request)))
        finally:
            c.close()

    @app.get("/product", response_class=HTMLResponse)
    def product(request: Request, name: str):
        c = conn()
        try:
            p = views.product(c, name, units_of(request))
        finally:
            c.close()
        if p is None:
            raise HTTPException(404, "no verified purchases of this product")
        return page(request, "product.html", p=p, chart=Markup(p.chart_svg), legend=Markup(p.legend))

    @app.get("/receipts", response_class=HTMLResponse)
    def receipt_list(request: Request):
        c = conn()
        try:
            return page(request, "receipts.html", rows=views.receipts(c, me_id(request)))
        finally:
            c.close()

    @app.get("/receipts/{receipt_id}", response_class=HTMLResponse)
    def receipt_detail(request: Request, receipt_id: int):
        c = conn()
        try:
            uid = me_id(request)
            d = views.receipt(c, receipt_id) if uid is None or db.can_view_receipt(c, receipt_id, uid) else None
        finally:
            c.close()
        if d is None:
            raise HTTPException(404, "no such receipt")
        return page(request, "receipt.html", **d)

    @app.get("/receipts/{receipt_id}/image")
    def receipt_image(request: Request, receipt_id: int):
        # Served by image hash from one fixed folder - never from a stored or user-supplied path.
        c = conn()
        try:
            uid = me_id(request)
            row = c.execute("SELECT image_sha256 FROM receipts WHERE id = ?", (receipt_id,)).fetchone()                 if uid is None or db.can_view_receipt(c, receipt_id, uid) else None
        finally:
            c.close()
        if row is None or not all(ch in "0123456789abcdef" for ch in row[0]):
            raise HTTPException(404)
        path = images_dir / f"{row[0]}.jpg"
        if not path.is_file():
            raise HTTPException(404, "image not available")
        return FileResponse(path, media_type="image/jpeg")

    def can_fix(c, request: Request) -> bool:
        """Product labels are shared by everyone (pooled prices group by them), so only the owner account (the one
        that set the app up) may correct them. Others see them read-only."""
        uid = me_id(request)
        return writable and uid is not None and uid == accounts.first_user_id(c)

    @app.get("/labels", response_class=HTMLResponse)
    def label_list(request: Request, review: bool = False, msg: str = "", err: str = ""):
        c = conn()
        try:
            return page(request, "labels.html", rows=views.labels(c, review), review=review,
                        cases=views.correction_cases(root, c), msg=msg, err=err, can_fix=can_fix(c, request))
        finally:
            c.close()

    if writable:  # In demo mode these routes don't exist, so there's nothing to call.
        @app.post("/labels/fix")
        async def label_fix(request: Request):
            # Parsed with the stdlib instead of FastAPI's Form(), which needs the extra python-multipart package.
            from ..labeling import fix_label
            form = {k: v[0] for k, v in parse_qs((await request.body()).decode("utf-8"), max_num_fields=10).items()}
            missing = [f for f in ("store", "description", "name", "category") if not form.get(f)]
            if missing:
                return RedirectResponse(f"/labels?err={quote('missing ' + ', '.join(missing))}", status_code=303)
            description, name = form["description"], form["name"]
            c = conn()
            try:
                if not can_fix(c, request):
                    raise HTTPException(403, "only the account that set up this app can correct product labels")
                fix_label(c, form["store"], description, name, form["category"], root=root,
                          variety=form.get("variety", ""))
                q = f"msg={quote(f'Saved {description} -> {name}. Recorded as a regression case.')}"
            except ValueError as e:
                q = f"err={quote(str(e))}"
            finally:
                c.close()
            return RedirectResponse(f"/labels?{q}", status_code=303)

    return app
