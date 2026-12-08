"""Food posts, reactions, comments and recipes (Layer 7). Plain SQL; checks happen before any write.

Groceries linked to a post are single lines from the poster's *own verified* receipts, chosen one by one; the post
shows those lines only (item, store, price, date), never the rest of the receipt.
"""
from __future__ import annotations

from dataclasses import dataclass, field

REACTIONS = {"love": "❤️", "yum": "😋", "fire": "🔥", "clap": "👏"}
MAX_BODY, MAX_COMMENT, MAX_TITLE, MAX_STEPS = 2000, 280, 100, 8000
MAX_INGREDIENTS, MAX_LINKED = 40, 20


class SocialError(ValueError):
    pass


def _text(value: str, what: str, limit: int, *, required: bool = False, keep_lines: bool = False) -> str:
    value = (value or "").replace("\r\n", "\n").strip()
    if not keep_lines:
        value = " ".join(value.split())
    if required and not value:
        raise SocialError(f"{what} can't be empty")
    if len(value) > limit:
        raise SocialError(f"{what} is too long (max {limit} characters)")
    return value


# --- posts ---------------------------------------------------------------------------------------------------

def linkable_items(conn, user_id: int, limit: int = 60):
    """Lines from your own verified receipts, newest first: what a post may link to."""
    return conn.execute(
        """SELECT li.id, COALESCE(il.normalized_name, li.description, li.raw_text) AS name, li.line_total_cents,
                  r.purchase_date, r.currency, COALESCE(s.name, r.store_name_raw) AS store
           FROM line_items li JOIN receipts r ON r.id = li.receipt_id
           LEFT JOIN stores s ON s.id = r.store_id
           LEFT JOIN item_labels il ON il.store_id = r.store_id AND il.description_key = li.description_key
           WHERE r.owner_id = ? AND r.status = 'verified' AND li.kind = 'item'
           ORDER BY r.purchase_date DESC, r.id DESC, li.line_no LIMIT ?""", (user_id, limit)).fetchall()


def create_post(conn, user_id: int, *, body: str = "", photo_sha256: str | None = None, recipe_id: int | None = None,
                item_ids: list[int] = (), created_at: str | None = None) -> int:
    body = _text(body, "the caption", MAX_BODY, keep_lines=True)
    if not body and not photo_sha256:
        raise SocialError("add a photo or write something")
    item_ids = list(dict.fromkeys(item_ids))                      # ticked twice still counts once
    if len(item_ids) > MAX_LINKED:
        raise SocialError(f"link at most {MAX_LINKED} items")
    allowed = {r["id"] for r in linkable_items(conn, user_id, limit=100000)}
    if any(i not in allowed for i in item_ids):
        raise SocialError("you can only link items from your own verified receipts")
    if recipe_id is not None and conn.execute("SELECT 1 FROM recipes WHERE id = ?", (recipe_id,)).fetchone() is None:
        raise SocialError("no such recipe")
    with conn:
        pid = conn.execute(
            "INSERT INTO posts(user_id, body, photo_sha256, recipe_id, created_at) "
            "VALUES (?, ?, ?, ?, COALESCE(?, datetime('now')))",
            (user_id, body, photo_sha256, recipe_id, created_at)).lastrowid
        conn.executemany("INSERT INTO post_items(post_id, line_item_id) VALUES (?, ?)", [(pid, i) for i in item_ids])
    return pid


def delete_post(conn, post_id: int, user_id: int) -> None:
    with conn:
        if conn.execute("DELETE FROM posts WHERE id = ? AND user_id = ?", (post_id, user_id)).rowcount == 0:
            raise SocialError("you can only delete your own posts")


def toggle_reaction(conn, post_id: int, user_id: int, kind: str) -> bool:
    """Adds the reaction, or removes it if it's already there. Returns True if it's now on."""
    if kind not in REACTIONS:
        raise SocialError("unknown reaction")
    if conn.execute("SELECT 1 FROM posts WHERE id = ?", (post_id,)).fetchone() is None:
        raise SocialError("no such post")
    with conn:
        if conn.execute("DELETE FROM reactions WHERE post_id = ? AND user_id = ? AND kind = ?",
                        (post_id, user_id, kind)).rowcount:
            return False
        conn.execute("INSERT INTO reactions(post_id, user_id, kind) VALUES (?, ?, ?)", (post_id, user_id, kind))
        return True


def add_comment(conn, post_id: int, user_id: int, body: str, created_at: str | None = None) -> int:
    body = _text(body, "a comment", MAX_COMMENT, required=True)
    if conn.execute("SELECT 1 FROM posts WHERE id = ?", (post_id,)).fetchone() is None:
        raise SocialError("no such post")
    with conn:
        return conn.execute("INSERT INTO comments(post_id, user_id, body, created_at) "
                            "VALUES (?, ?, ?, COALESCE(?, datetime('now')))",
                            (post_id, user_id, body, created_at)).lastrowid


def delete_comment(conn, comment_id: int, user_id: int) -> int:
    """Your own comment, or any comment on your own post. Returns the post id."""
    row = conn.execute("""SELECT c.post_id FROM comments c JOIN posts p ON p.id = c.post_id
                          WHERE c.id = ? AND (c.user_id = ? OR p.user_id = ?)""",
                       (comment_id, user_id, user_id)).fetchone()
    if row is None:
        raise SocialError("you can't delete that comment")
    with conn:
        conn.execute("DELETE FROM comments WHERE id = ?", (comment_id,))
    return row["post_id"]


@dataclass
class Post:
    id: int
    author: dict
    body: str
    photo_sha256: str | None
    created_at: str
    recipe: dict | None
    items: list[dict]
    reactions: dict[str, int]                 # kind -> count, every kind present
    mine: set[str]                            # kinds the viewer has added
    comment_count: int
    comments: list[dict] = field(default_factory=list)


def _posts(conn, where: str, args: tuple, viewer_id: int | None, limit: int, with_comments: bool = False) -> list[Post]:
    rows = conn.execute(
        f"""SELECT p.*, u.username, u.display_name, u.avatar_sha256, u.food_type, r.title AS recipe_title
            FROM posts p JOIN users u ON u.id = p.user_id LEFT JOIN recipes r ON r.id = p.recipe_id
            WHERE {where} ORDER BY p.created_at DESC, p.id DESC LIMIT ?""", (*args, limit)).fetchall()
    out = []
    for p in rows:
        counts = dict.fromkeys(REACTIONS, 0)
        for r in conn.execute("SELECT kind, COUNT(*) AS n FROM reactions WHERE post_id = ? GROUP BY kind", (p["id"],)):
            counts[r["kind"]] = r["n"]
        mine = {r[0] for r in conn.execute("SELECT kind FROM reactions WHERE post_id = ? AND user_id = ?",
                                           (p["id"], viewer_id))} if viewer_id else set()
        items = [dict(r) for r in conn.execute(
            """SELECT COALESCE(il.normalized_name, li.description, li.raw_text) AS name, li.line_total_cents,
                      r.purchase_date, r.currency, COALESCE(s.name, r.store_name_raw) AS store
               FROM post_items pi JOIN line_items li ON li.id = pi.line_item_id
               JOIN receipts r ON r.id = li.receipt_id LEFT JOIN stores s ON s.id = r.store_id
               LEFT JOIN item_labels il ON il.store_id = r.store_id AND il.description_key = li.description_key
               WHERE pi.post_id = ? ORDER BY li.id""", (p["id"],))]
        n_comments = conn.execute("SELECT COUNT(*) FROM comments WHERE post_id = ?", (p["id"],)).fetchone()[0]
        post = Post(p["id"], {"username": p["username"], "display_name": p["display_name"],
                              "avatar_sha256": p["avatar_sha256"], "food_type": p["food_type"]},
                    p["body"], p["photo_sha256"], p["created_at"],
                    {"id": p["recipe_id"], "title": p["recipe_title"]} if p["recipe_id"] else None,
                    items, counts, mine, n_comments)
        if with_comments:
            post.comments = [dict(c) for c in conn.execute(
                """SELECT c.id, c.body, c.created_at, c.user_id, u.username, u.display_name, u.avatar_sha256
                   FROM comments c JOIN users u ON u.id = c.user_id WHERE c.post_id = ? ORDER BY c.id""",
                (p["id"],))]
        out.append(post)
    return out


def feed(conn, viewer_id: int | None, following_only: bool, limit: int = 50) -> list[Post]:
    """Everyone's posts, or yours plus the people you follow. viewer None (demo): everyone."""
    if following_only and viewer_id is not None:
        return _posts(conn, "p.user_id = ? OR p.user_id IN (SELECT followee_id FROM follows WHERE follower_id = ?)",
                      (viewer_id, viewer_id), viewer_id, limit)
    return _posts(conn, "1 = 1", (), viewer_id, limit)


def posts_by(conn, user_id: int, viewer_id: int | None, limit: int = 60) -> list[Post]:
    return _posts(conn, "p.user_id = ?", (user_id,), viewer_id, limit)


def get_post(conn, post_id: int, viewer_id: int | None) -> Post | None:
    found = _posts(conn, "p.id = ?", (post_id,), viewer_id, 1, with_comments=True)
    return found[0] if found else None


# --- recipes -------------------------------------------------------------------------------------------------

def _int_or_none(value, what: str, lo: int, hi: int) -> int | None:
    value = (str(value) if value is not None else "").strip()
    if not value:
        return None
    if not value.isdigit() or not lo <= int(value) <= hi:
        raise SocialError(f"{what} must be a whole number from {lo} to {hi}")
    return int(value)


def create_recipe(conn, user_id: int, *, title: str, servings="", minutes="", steps: str = "",
                  ingredients: list[tuple[str, str]], photo_sha256: str | None = None,
                  created_at: str | None = None) -> int:
    """ingredients: (amount, item) pairs; blank rows are skipped."""
    title = _text(title, "the title", MAX_TITLE, required=True)
    rows = [(_text(a, "an amount", 40), _text(i, "an ingredient", 80)) for a, i in ingredients]
    rows = [(a, i) for a, i in rows if i]
    if not rows:
        raise SocialError("add at least one ingredient")
    if len(rows) > MAX_INGREDIENTS:
        raise SocialError(f"at most {MAX_INGREDIENTS} ingredients")
    with conn:
        rid = conn.execute(
            "INSERT INTO recipes(user_id, title, servings, minutes, steps, photo_sha256, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, COALESCE(?, datetime('now')))",
            (user_id, title, _int_or_none(servings, "servings", 1, 100), _int_or_none(minutes, "minutes", 1, 10000),
             _text(steps, "the steps", MAX_STEPS, keep_lines=True), photo_sha256, created_at)).lastrowid
        conn.executemany("INSERT INTO recipe_ingredients(recipe_id, position, amount, item) VALUES (?, ?, ?, ?)",
                         [(rid, n, a, i) for n, (a, i) in enumerate(rows, 1)])
    return rid


def delete_recipe(conn, recipe_id: int, user_id: int) -> None:
    with conn:
        if conn.execute("DELETE FROM recipes WHERE id = ? AND user_id = ?", (recipe_id, user_id)).rowcount == 0:
            raise SocialError("you can only delete your own recipes")


def list_recipes(conn, user_id: int | None = None):
    where, args = ("WHERE r.user_id = ?", (user_id,)) if user_id is not None else ("", ())
    return conn.execute(
        f"""SELECT r.*, u.username, u.display_name, u.avatar_sha256,
                   (SELECT COUNT(*) FROM recipe_ingredients i WHERE i.recipe_id = r.id) AS n_ingredients
            FROM recipes r JOIN users u ON u.id = r.user_id {where}
            ORDER BY r.created_at DESC, r.id DESC""", args).fetchall()


def get_recipe(conn, recipe_id: int):
    r = conn.execute("""SELECT r.*, u.username, u.display_name, u.avatar_sha256 FROM recipes r
                        JOIN users u ON u.id = r.user_id WHERE r.id = ?""", (recipe_id,)).fetchone()
    if r is None:
        return None
    ingredients = conn.execute("SELECT amount, item FROM recipe_ingredients WHERE recipe_id = ? ORDER BY position",
                               (recipe_id,)).fetchall()
    return {"r": dict(r), "ingredients": [dict(i) for i in ingredients]}


def search_term(item: str) -> str:
    """An ingredient as typed, lower-cased and single-spaced ("Large  Eggs" -> "large eggs")."""
    return " ".join(item.lower().split())


def where_to_buy(conn, item: str, units: str, viewer_id: int | None) -> dict:
    """For one ingredient: the cheapest latest price across stores (pooled, verified receipts) and, for the
    viewer, the last time they bought it. Tries the whole name, then shorter tails ("free-range eggs" -> "eggs")."""
    from .web import views
    words = search_term(item).split()
    product, mine = None, None
    for k in range(len(words)):
        q = " ".join(words[k:])
        if len(q) < 3:
            continue
        rows = views.search(conn, q, units)
        if rows:
            # prefer an exact product name, then the most widely sold match
            product = next((r for r in rows if r.name == q), None) or rows[0]
            break
    if product is not None and viewer_id is not None:
        mine = conn.execute(
            """SELECT r.purchase_date, COALESCE(s.name, r.store_name_raw) AS store, li.line_total_cents, r.currency
               FROM line_items li JOIN receipts r ON r.id = li.receipt_id LEFT JOIN stores s ON s.id = r.store_id
               LEFT JOIN item_labels il ON il.store_id = r.store_id AND il.description_key = li.description_key
               WHERE r.owner_id = ? AND r.status = 'verified' AND li.kind = 'item'
                 AND (il.normalized_name = ? OR lower(li.description) LIKE ?)
               ORDER BY r.purchase_date DESC LIMIT 1""",
            (viewer_id, product.name, f"%{product.name}%")).fetchone()
    return {"product": product, "mine": dict(mine) if mine else None}
