"""The pre-computed public demo: rebuilt from committed files only, with zero API calls.

  demo/extractions/<sha>.json  - real model output for each synthetic receipt (saved during live runs)
  demo/images/<sha>.jpg        - the redacted image that was sent (fake data, safe to commit)
  demo/labels.json             - Layer 2 labels from the live run, including human corrections

`export` writes those files from a working database; `build` replays them through the real
verify-and-store code into data/demo.db.
"""
from __future__ import annotations

import json
import shutil
from datetime import date
from pathlib import Path

from . import db
from .extract import ReplayExtractor
from .pipeline import add_receipt
from .redact import PreparedImage, sha256_file

# Verification is relative to "today" (future / too-old date checks). Pin it so the demo is the
# same no matter when it's built.
DEMO_AS_OF = date(2026, 11, 21)
LABEL_FIELDS = ("description_key", "description", "normalized_name", "variety", "category", "confidence",
                "needs_review", "review_reasons", "source", "model", "prompt_version",
                "pack_quantity", "pack_unit", "pack_base_qty", "pack_base_unit")


def export(conn, root: Path) -> dict:
    demo = root / "demo"
    (demo / "images").mkdir(parents=True, exist_ok=True)
    copied = 0
    for (sha,) in conn.execute("SELECT image_sha256 FROM receipts WHERE source = 'public'"):
        src = root / "data" / "redacted" / f"{sha}.jpg"
        if src.exists():
            shutil.copyfile(src, demo / "images" / f"{sha}.jpg")
            copied += 1
    rows = conn.execute(f"""SELECT s.name AS store, {', '.join('l.' + f for f in LABEL_FIELDS)}
                            FROM item_labels l JOIN stores s ON s.id = l.store_id
                            WHERE l.store_id IN (SELECT store_id FROM receipts WHERE source = 'public')
                            ORDER BY s.name, l.description_key""").fetchall()
    (demo / "labels.json").write_text(json.dumps([dict(r) for r in rows], indent=1), encoding="utf-8")
    return {"images": copied, "labels": len(rows)}


def build(root: Path, out: Path) -> dict:
    demo = root / "demo"
    fixtures = demo / "extractions"
    if out.exists():
        out.unlink()
    conn = db.connect(out)
    # Throwaway database, rebuilt from scratch every time: no rollback journal file per transaction (hundreds of
    # small writes; on some Windows setups each new journal file is scanned, which made builds crawl).
    conn.execute("PRAGMA journal_mode = MEMORY")
    conn.execute("PRAGMA synchronous = OFF")
    added = 0
    # add_receipt() saves a copy of the image it "sent"; keep that out of the repo (the web app serves
    # demo/images directly, by hash).
    scratch = out.parent / ".demo_build"
    for path in sorted((root / "evals" / "synthetic" / "receipts").glob("*.png")):
        sha = sha256_file(path)
        image = demo / "images" / f"{sha}.jpg"
        if not (fixtures / f"{sha}.json").exists() or not image.exists():
            continue
        add_receipt(path, conn=conn, extractor=ReplayExtractor(fixtures), redacted_dir=scratch,
                    prepare_fn=lambda p, sha=sha, image=image: PreparedImage(sha, image.read_bytes(), [], 0),
                    today=DEMO_AS_OF, allow_uncertain_redaction=True)  # already-redacted committed images
        added += 1
    shutil.rmtree(scratch, ignore_errors=True)
    labels = json.loads((demo / "labels.json").read_text(encoding="utf-8")) if (demo / "labels.json").exists() else []
    with conn:
        for l in labels:
            store = conn.execute("SELECT id FROM stores WHERE name = ?", (l["store"],)).fetchone()
            if store is None:
                continue
            conn.execute(f"""INSERT INTO item_labels(store_id, {', '.join(LABEL_FIELDS)})
                             VALUES (?, {', '.join('?' * len(LABEL_FIELDS))})""",
                         (store[0], *(l.get(f) for f in LABEL_FIELDS)))  # .get: older exports lack newer fields
    n_labels = conn.execute("SELECT COUNT(*) FROM item_labels").fetchone()[0]
    users = demo_users(conn, out.parent / "demo_avatars")
    group_receipts = demo_group(conn, users)
    social = demo_social(conn, users, out.parent / "demo_media")
    conn.close()
    return {"receipts": added, "labels": n_labels, "group_receipts": group_receipts, "users": len(users)} | social


DEMO_PEOPLE = ("Alex", "Sam", "Jordan")   # fake names: the demo never holds real people's names
# Fake accounts (Layer 6): can't log in (password "!"), example.com addresses only, generated pictures.
DEMO_USERS = (
    ("alex", "Alex", "Deal hunter. Will walk two blocks for cheaper eggs.", "alex@example.com"),
    ("sam", "Sam", "Cooks for four on weeknights. Big fan of sheet-pan dinners.", "sam@example.com"),
    ("jordan", "Jordan", "Learning to bake bread, one dense loaf at a time.", "jordan@example.com"),
    ("riley", "Riley", "Plant-based, budget-minded, always meal-prepping.", "riley@example.com"),
)
DEMO_FOOD_TYPES = {"alex": "VRHE", "sam": "VRMC", "jordan": "SRME"}   # riley hasn't taken it: the quiz is optional
DEMO_FOLLOWS = (("alex", "sam"), ("sam", "alex"), ("alex", "jordan"), ("jordan", "alex"), ("jordan", "riley"),
                ("riley", "alex"), ("sam", "riley"), ("riley", "sam"))


def demo_users(conn, avatars_dir: Path) -> dict[str, int]:
    from . import accounts, avatars
    if avatars_dir.exists():
        shutil.rmtree(avatars_dir)
    ids = {}
    for slot, (username, name, bio, etransfer) in enumerate(DEMO_USERS):
        uid = accounts.create_user(conn, username, "", name, password_hash=accounts.NO_LOGIN, bio=bio,
                                   etransfer=etransfer)
        accounts.set_avatar(conn, uid, avatars.save(avatars.generated(name, slot), avatars_dir))
        if username in DEMO_FOOD_TYPES:
            accounts.set_food_type(conn, uid, DEMO_FOOD_TYPES[username])
        ids[username] = uid
    for a, b in DEMO_FOLLOWS:
        accounts.follow(conn, ids[a], ids[b])
    return ids


def demo_group(conn, users: dict[str, int] | None = None, n_receipts: int = 3) -> int:
    """One read-only example of the expense splitter, over verified synthetic receipts. Deterministic:
    payers rotate, and lines are shared by a fixed pattern (everyone, one person each, then a 2:1 split)."""
    from .groups import add_member, add_receipt, add_user_member, create_group, set_split
    from .split import ASSIGNABLE, LineSplit

    rows = conn.execute("""SELECT id FROM receipts WHERE status = 'verified' AND currency = 'USD'
                           ORDER BY purchase_date, id LIMIT ?""", (n_receipts,)).fetchall()
    if not rows:
        return 0
    gid = create_group(conn, "Roommates, November", "USD", created_by=(users or {}).get("alex"))
    people = [add_user_member(conn, gid, users[n.lower()]) if users else add_member(conn, gid, n)
              for n in DEMO_PEOPLE]
    everyone = LineSplit("shares", tuple((p, 1) for p in people))
    patterns = [everyone] + [LineSplit("shares", ((p, 1),)) for p in people] + \
               [LineSplit("shares", ((people[0], 2), (people[1], 1)))]
    for k, (rid,) in enumerate(rows):
        add_receipt(conn, gid, rid, people[k % len(people)])
        lines = conn.execute("SELECT id, kind FROM line_items WHERE receipt_id = ? ORDER BY line_no", (rid,))
        for i, (lid, kind) in enumerate(l for l in lines if l["kind"] in ASSIGNABLE):
            set_split(conn, gid, lid, patterns[(i + k) % len(patterns)])
    return len(rows)


# --- Layer 7: fake posts, recipes, reactions and comments --------------------------------------------------

def food_picture(seed: int) -> bytes:
    """A stylised plate of food for demo posts (no real photos in the demo). Deterministic per seed."""
    import io
    import random

    from PIL import Image, ImageDraw, ImageFilter
    rnd = random.Random(seed)
    w, h = 960, 720
    tables = [(214, 178, 140), (120, 90, 70), (232, 220, 200), (70, 80, 92), (190, 205, 190)]
    im = Image.new("RGB", (w, h), tables[seed % len(tables)])
    d = ImageDraw.Draw(im)
    for _ in range(18):                                   # table grain
        y = rnd.randrange(h)
        d.line([(0, y), (w, y + rnd.randrange(-40, 40))], fill=tuple(max(0, c - 14) for c in im.getpixel((0, y))),
               width=rnd.randrange(2, 6))
    cx, cy, r = w // 2 + rnd.randrange(-40, 40), h // 2 + rnd.randrange(-20, 20), 280
    im = im.filter(ImageFilter.GaussianBlur(3))                                           # soften the grain
    shadow = Image.new("L", (w, h), 0)                                                    # soft drop shadow
    ImageDraw.Draw(shadow).ellipse([cx - r - 6, cy - r + 14, cx + r + 6, cy + r + 30], fill=110)
    im.paste((40, 28, 20), mask=shadow.filter(ImageFilter.GaussianBlur(26)))
    d = ImageDraw.Draw(im)
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(250, 250, 247))                    # plate
    d.ellipse([cx - r + 46, cy - r + 46, cx + r - 46, cy + r - 46], outline=(232, 230, 224), width=4)
    palette = [(233, 196, 106), (231, 111, 81), (42, 157, 143), (244, 162, 97), (138, 177, 125), (255, 241, 208),
               (190, 80, 60), (110, 160, 80)]
    for _ in range(rnd.randrange(9, 16)):                 # food
        fr = rnd.randrange(28, 80)
        fx = cx + rnd.randrange(-150, 150)
        fy = cy + rnd.randrange(-150, 150)
        color = palette[rnd.randrange(len(palette))]
        d.ellipse([fx - fr, fy - int(fr * rnd.uniform(.6, 1)), fx + fr, fy + int(fr * rnd.uniform(.6, 1))], fill=color)
    for _ in range(30):                                   # herbs
        hx, hy = cx + rnd.randrange(-170, 170), cy + rnd.randrange(-170, 170)
        d.ellipse([hx - 5, hy - 3, hx + 5, hy + 3], fill=(60, 130, 60))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=86)
    return out.getvalue()


DEMO_RECIPES = (
    ("alex", "Breakfast tacos", 2, 15, [("4", "tortillas"), ("4", "eggs"), ("1/2 cup", "cheese"), ("1", "avocado"),
                                        ("to taste", "hot sauce")],
     "Warm the tortillas in a dry pan.\nScramble the eggs softly with a pinch of salt.\n"
     "Fill with eggs, cheese and sliced avocado.\nFinish with hot sauce."),
    ("sam", "Sheet-pan chicken and rice", 4, 40, [("1.5 lb", "chicken breast"), ("2 cups", "rice"),
                                                  ("2 tbsp", "olive oil"), ("1", "lemon"), ("1 tsp", "paprika")],
     "Cook the rice.\nToss the chicken with olive oil, paprika and salt.\nRoast at 425°F for 20-25 minutes.\n"
     "Slice and serve over the rice with lemon."),
    ("jordan", "Weekend French toast", 2, 20, [("4 slices", "bread"), ("3", "eggs"), ("1/2 cup", "milk"),
                                               ("1 tbsp", "butter"), ("for serving", "bananas")],
     "Whisk the eggs and milk.\nSoak the bread for 20 seconds a side.\nFry in butter until golden.\n"
     "Top with sliced bananas."),
    ("riley", "Peanut butter banana oats", 1, 5, [("1/2 cup", "oats"), ("1 cup", "milk"), ("1 tbsp", "peanut butter"),
                                                  ("1", "bananas")],
     "Simmer the oats in the milk for 4 minutes.\nStir in the peanut butter.\nTop with banana."),
)

DEMO_POSTS = (   # (author, caption, recipe title or None, grocery names to link (Alex only: he owns the receipts), date)
    ("alex", "Breakfast tacos before work. Eggs were 30¢ each at Maple Lane, best price this month.",
     "Breakfast tacos", ("eggs", "tortillas", "cheese", "avocado"), "2026-11-29 08:12:00"),
    ("sam", "Sheet-pan night again. Four servings, one pan, almost no dishes.", "Sheet-pan chicken and rice", (),
     "2026-11-28 19:40:00"),
    ("jordan", "First French toast that didn't fall apart. Thick bread is the trick.", "Weekend French toast", (),
     "2026-11-27 10:05:00"),
    ("riley", "Meal-prepped five jars of oats for the week, about $1.20 a jar.", "Peanut butter banana oats", (),
     "2026-11-26 21:15:00"),
    ("alex", "Guac with the avocados that were on sale. Chips from Freshway.", None, ("avocado", "tortilla chips"),
     "2026-11-24 18:30:00"),
)
DEMO_REACTIONS = ((0, "sam", "yum"), (0, "jordan", "love"), (0, "riley", "fire"), (1, "alex", "yum"),
                  (1, "riley", "love"), (2, "alex", "clap"), (2, "sam", "love"), (2, "riley", "yum"),
                  (3, "sam", "fire"), (3, "alex", "clap"), (4, "sam", "yum"), (4, "jordan", "fire"))
DEMO_COMMENTS = ((0, "sam", "Those eggs prices are wild. Going to Maple Lane tomorrow.", "2026-11-29 09:01:00"),
                 (0, "alex", "Stock up, the 30-pack is the best deal.", "2026-11-29 09:20:00"),
                 (2, "riley", "Saving this one for Sunday!", "2026-11-27 11:30:00"),
                 (3, "jordan", "How long do they keep in the fridge?", "2026-11-27 08:00:00"),
                 (3, "riley", "Four or five days is fine.", "2026-11-27 08:40:00"))


def demo_social(conn, users: dict[str, int], media_dir: Path) -> dict:
    from . import avatars, social
    if media_dir.exists():
        shutil.rmtree(media_dir)
    recipes = {}
    for n, (author, title, serves, minutes, ingredients, steps) in enumerate(DEMO_RECIPES):
        photo = avatars.save(food_picture(100 + n), media_dir)
        recipes[title] = social.create_recipe(conn, users[author], title=title, servings=serves, minutes=minutes,
                                              steps=steps, ingredients=ingredients, photo_sha256=photo,
                                              created_at=f"2026-11-2{n} 12:00:00")
    posts = []
    for n, (author, caption, recipe, grocery, when) in enumerate(DEMO_POSTS):
        items = social.linkable_items(conn, users[author], limit=1000)
        picked = []
        for name in grocery:                       # newest line whose name matches, e.g. "eggs"
            hit = next((i["id"] for i in items if (i["name"] or "").lower() == name), None)
            if hit is not None:
                picked.append(hit)
        posts.append(social.create_post(conn, users[author], body=caption,
                                        photo_sha256=avatars.save(food_picture(n), media_dir),
                                        recipe_id=recipes.get(recipe), item_ids=picked, created_at=when))
    for i, who, kind in DEMO_REACTIONS:
        social.toggle_reaction(conn, posts[i], users[who], kind)
    for i, who, body, when in DEMO_COMMENTS:
        social.add_comment(conn, posts[i], users[who], body, created_at=when)
    return {"posts": len(posts), "recipes": len(recipes)}
