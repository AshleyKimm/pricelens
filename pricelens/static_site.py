"""Export the read-only demo as a static website (plain HTML files), for GitHub Pages.

The demo never changes while it runs (fixed fake data, read-only, no API calls), so every page can be rendered ahead
of time. This visits the demo app in-process, starting at "/", follows every internal link, and writes one file per
page, so a broken link fails the export instead of shipping.

  - URLs become folders: /receipts/8 -> receipts/8/index.html, /product?name=dog food -> product/name-dog-food/index.html.
  - Links are rewritten to relative paths, so the folder works at any address (ashleykimm.github.io/pricelens/,
    a sub-folder of another site, or opened from disk).
  - Units: the whole site is rendered twice, imperial at the root and metric under metric/, and the switch links
    between the two copies of the same page.
  - What needs a live server is left out: the search box (the home page already lists every product) and the
    theme switch (the theme follows the visitor's OS setting).
"""
from __future__ import annotations

import html
import posixpath
import re
import shutil
from collections import deque
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

UNITS = (("imperial", ""), ("metric", "metric/"))   # (system, folder prefix)
_ATTR = re.compile(r'(href|src)="([^"]*)"')


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "x"


def page_file(url: str) -> str:
    """Site-relative file for an app URL: '/' -> 'index.html', '/receipts/8/image' -> 'receipts/8/image.jpg'."""
    parts = urlsplit(url)
    path = parts.path.strip("/")
    if path.endswith("/image"):
        return f"{path}.jpg"
    if path.startswith(("static/", "avatars/")) or path.endswith((".jpg", ".css", ".js")):
        return path
    if parts.query:
        path = posixpath.join(path, "-".join(_slug(f"{k} {v}") for k, v in parse_qsl(parts.query)))
    return posixpath.join(path, "index.html") if path else "index.html"


def _shared(url: str) -> bool:
    """Files that are the same in both unit systems, so they're written once, outside metric/."""
    path = urlsplit(url).path
    return path.startswith(("/static/", "/avatars/", "/media/")) or path.endswith("/image")


def _internal(url: str) -> bool:
    return url.startswith("/") and not url.startswith("//")


def _target(url: str, prefix: str) -> str | None:
    """The site-relative file a link should point to, or None to leave the link as it is (external, anchor)."""
    if not _internal(url):
        return None
    parts = urlsplit(url)
    if parts.path == "/units":
        q = dict(parse_qsl(parts.query))
        other = dict(UNITS).get(q.get("u"), "")
        return other + page_file(q.get("next", "/"))
    if _shared(url):
        return page_file(parts.path)          # static/style.css: drop ?v=, each export is a fresh copy
    return prefix + page_file(url)


def _relative(from_file: str, to_file: str) -> str:
    rel = posixpath.relpath(to_file, posixpath.dirname(from_file) or ".")
    return rel[:-len("index.html")] if rel.endswith("index.html") else rel   # "receipts/" not "receipts/index.html"


def rewrite(page: str, this_file: str, prefix: str, found: list[str]) -> str:
    """Point every internal href/src at its static file, relative to this page. Collects the app URLs to visit."""
    def fix(m: re.Match) -> str:
        url = html.unescape(m.group(2))
        target = _target(url, prefix)
        if target is None:
            return m.group(0)
        frag = "#" + urlsplit(url).fragment if urlsplit(url).fragment else ""
        if urlsplit(url).path != "/units":
            found.append(url.split("#")[0])
        return f'{m.group(1)}="{html.escape(_relative(this_file, target) + frag)}"'
    return _ATTR.sub(fix, page)


def export(root: Path, out: Path) -> dict:
    """Render the demo (data/demo.db, built by `demo build`) into `out`. Returns page/image counts."""
    from fastapi.testclient import TestClient

    from .web.app import create_app

    app = create_app("demo", root=root, static=True)
    if out.exists():
        shutil.rmtree(out)
    pages = images = 0
    for system, prefix in UNITS:
        client = TestClient(app, cookies={"units": system})
        queue, seen = deque(["/"]), set()
        while queue:
            url = queue.popleft()
            if url in seen:
                continue
            seen.add(url)
            r = client.get(url)
            if r.status_code != 200:
                raise RuntimeError(f"{url} returned {r.status_code} (linked from another page)")
            local = page_file(url)
            dest = out / (local if _shared(url) else prefix + local)
            if dest.exists():                 # a shared file, already written by the first pass
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            if r.headers["content-type"].startswith("text/html"):
                found: list[str] = []
                dest.write_text(rewrite(r.text, prefix + local, prefix, found), encoding="utf-8")
                queue.extend(u for u in found if u not in seen)
                pages += 1
            else:
                dest.write_bytes(r.content)
                images += urlsplit(url).path.endswith("/image")
    (out / ".nojekyll").write_text("")   # serve files as they are (GitHub Pages would skip some otherwise)
    return {"pages": pages, "images": images}
