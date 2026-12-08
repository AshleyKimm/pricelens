"""Static export of the demo (GitHub Pages): every link resolves, nothing needs a server. No API calls."""
import html
import posixpath
import re
import shutil
import sqlite3

import pytest
from test_web import root  # noqa: F401  (the tiny database fixture)

from pricelens.static_site import export, page_file
from pricelens.web.app import create_app


@pytest.mark.parametrize("url,file", [
    ("/", "index.html"),
    ("/receipts", "receipts/index.html"),
    ("/receipts/8", "receipts/8/index.html"),
    ("/receipts/8/image", "receipts/8/image.jpg"),
    ("/product?name=dog food", "product/name-dog-food/index.html"),
    ("/labels?review=1", "labels/review-1/index.html"),
    ("/groups/1/receipts/3", "groups/1/receipts/3/index.html"),
])
def test_urls_become_folders(url, file):
    assert page_file(url) == file


@pytest.fixture
def site(root, tmp_path):  # noqa: F811
    shutil.copy(root / "data" / "pricelens.db", root / "data" / "demo.db")
    images = root / "demo" / "images"           # the real demo has an image per receipt; the exporter checks
    images.mkdir(parents=True)
    conn = sqlite3.connect(root / "data" / "demo.db")
    for (sha,) in conn.execute("SELECT image_sha256 FROM receipts"):
        (images / f"{sha}.jpg").write_bytes(b"\xff\xd8fake-jpeg")
    conn.close()
    out = tmp_path / "site"
    counts = export(root, out)
    return out, counts


def links(path):
    return [html.unescape(m) for m in re.findall(r'(?:href|src)="([^"]*)"', path.read_text(encoding="utf-8"))]


def test_every_link_in_the_site_points_to_a_file(site):
    out, counts = site
    files = list(out.rglob("*.html"))
    assert counts["pages"] == len(files) > 6 and (out / "metric" / "index.html").exists()
    for f in files:
        here = f.relative_to(out).as_posix()
        for u in links(f):
            u = u.split("#")[0]
            if not u or u.startswith("https://"):
                continue
            assert not u.startswith("/"), f"{here}: absolute link {u} breaks under a sub-folder"
            target = out / posixpath.normpath(posixpath.join(posixpath.dirname(here), u))
            assert (target / "index.html" if target.is_dir() else target).exists(), f"{here}: {u} is missing"


def test_static_pages_need_no_server(site):
    out, _ = site
    for f in out.rglob("*.html"):
        page = f.read_text(encoding="utf-8")
        forms = re.findall(r"<form[^>]*>", page)
        # The only form is the food type quiz, scored in the browser (data-client): nothing posts to a server.
        assert all("data-client" in f and "action=" not in f and "method=" not in f for f in forms), forms
        assert "/theme?" not in page and "/units?" not in page
        assert "Content-Security-Policy" in page                  # no server to send headers, so a meta tag
    assert (out / "static" / "style.css").exists() and (out / ".nojekyll").exists()


def test_units_switch_links_the_two_copies_of_the_same_page(site):
    out, _ = site
    assert 'href="../metric/receipts/"' in (out / "receipts" / "index.html").read_text(encoding="utf-8")
    assert 'href="../../receipts/"' in (out / "metric" / "receipts" / "index.html").read_text(encoding="utf-8")


def test_only_the_demo_can_be_exported(root):  # noqa: F811
    with pytest.raises(ValueError):
        create_app("local", root=root, static=True)


def test_food_type_quiz_works_without_a_server(site):
    """The quiz page's hidden type links (where foodtype.js sends you) point at exported static pages."""
    out, _ = site
    quiz = (out / "food-type" / "index.html").read_text(encoding="utf-8")
    links = re.findall(r'data-type="([A-Z]{4})" href="([^"]+)"', quiz)
    assert len(links) == 16
    for code, href in links:
        assert (out / "food-type" / href / "index.html").resolve() == (out / "food-types" / code / "index.html").resolve()
        assert (out / "food-types" / code / "index.html").exists()
    assert (out / "static" / "foodtype.js").exists()
