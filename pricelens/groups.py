"""Expense-splitter storage: groups, people, which receipts are in a group, and how each line is split.

The math lives in split.py (pure functions); this module only reads and writes SQLite and checks that a
write makes sense (verified receipt, same currency, people in the group) before it happens.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .split import ASSIGNABLE, Line, LineSplit, Payment, ReceiptSplit, SplitError, balances, line_amounts, \
    settle, split_line, split_receipt

CURRENCIES = ("USD", "CAD")
MAX_NAME = 60


def _clean_name(name: str, what: str) -> str:
    name = " ".join((name or "").split())
    if not name:
        raise SplitError(f"{what} can't be empty")
    if len(name) > MAX_NAME:
        raise SplitError(f"{what} is too long (max {MAX_NAME} characters)")
    return name


def create_group(conn, name: str, currency: str, created_by: int | None = None) -> int:
    """created_by: the account making it, who also becomes its first member."""
    name = _clean_name(name, "group name")
    if currency not in CURRENCIES:
        raise SplitError("a group's currency must be USD or CAD")
    with conn:
        gid = conn.execute("INSERT INTO split_groups(name, currency, created_by) VALUES (?, ?, ?)",
                           (name, currency, created_by)).lastrowid
    if created_by is not None:
        add_user_member(conn, gid, created_by)
    return gid


def person_for_user(conn, user_id: int) -> int:
    """The split-bill person that is this account (created on first use). Keyed by @username, not by name, so
    two accounts both called "Sam" stay two people."""
    row = conn.execute("SELECT id FROM people WHERE user_id = ?", (user_id,)).fetchone()
    if row:
        return row["id"]
    u = conn.execute("SELECT username, display_name FROM users WHERE id = ?", (user_id,)).fetchone()
    if u is None:
        raise SplitError("no such account")
    with conn:
        return conn.execute("INSERT INTO people(name, name_key, user_id) VALUES (?, ?, ?)",
                            (u["display_name"], "@" + u["username"], user_id)).lastrowid


def add_user_member(conn, group_id: int, user_id: int) -> int:
    _group(conn, group_id)
    pid = person_for_user(conn, user_id)
    with conn:
        conn.execute("INSERT OR IGNORE INTO group_members(group_id, person_id) VALUES (?, ?)", (group_id, pid))
    return pid


def link_member(conn, group_id: int, person_id: int, user_id: int) -> int:
    """Turn a typed-in member ("Sam") into an account (@sam) in this group: their lines and the receipts they
    paid move over in one transaction. Other groups that use the same name are left alone."""
    _require_member(conn, group_id, person_id)
    current = conn.execute("SELECT user_id FROM people WHERE id = ?", (person_id,)).fetchone()
    if current["user_id"] is not None:
        raise SplitError("that member is already an account")
    target = person_for_user(conn, user_id)
    if conn.execute("SELECT 1 FROM group_members WHERE group_id = ? AND person_id = ?",
                    (group_id, target)).fetchone():
        raise SplitError("that account is already in this group")
    with conn:
        conn.execute("INSERT INTO group_members(group_id, person_id) VALUES (?, ?)", (group_id, target))
        conn.execute("UPDATE group_receipts SET payer_id = ? WHERE group_id = ? AND payer_id = ?",
                     (target, group_id, person_id))
        conn.execute("UPDATE line_split_parts SET person_id = ? WHERE group_id = ? AND person_id = ?",
                     (target, group_id, person_id))
        conn.execute("DELETE FROM group_members WHERE group_id = ? AND person_id = ?", (group_id, person_id))
    return target


def can_access(conn, group_id: int, user_id: int) -> bool:
    """Groups are visible to their creator and to members who are accounts."""
    return conn.execute(
        """SELECT 1 FROM split_groups g WHERE g.id = ? AND (g.created_by = ? OR EXISTS (
               SELECT 1 FROM group_members gm JOIN people p ON p.id = gm.person_id
               WHERE gm.group_id = g.id AND p.user_id = ?))""", (group_id, user_id, user_id)).fetchone() is not None


def add_member(conn, group_id: int, name: str) -> int:
    """Adds a person to the group (creating them if new). People are matched by name, ignoring case."""
    name = _clean_name(name, "name")
    if name.startswith("@"):
        # "@sam" is how account people are keyed (person_for_user): a typed name must never match one, or typing
        # "@sam" would put the account in a group without the consent check on adding accounts.
        raise SplitError("names can't start with @ (to add an account, choose them from the list)")
    _group(conn, group_id)
    with conn:
        key = name.lower()
        row = conn.execute("SELECT id FROM people WHERE name_key = ?", (key,)).fetchone()
        pid = row["id"] if row else conn.execute(
            "INSERT INTO people(name, name_key) VALUES (?, ?)", (name, key)).lastrowid
        conn.execute("INSERT OR IGNORE INTO group_members(group_id, person_id) VALUES (?, ?)", (group_id, pid))
    return pid


def add_receipt(conn, group_id: int, receipt_id: int, payer_id: int) -> None:
    g = _group(conn, group_id)
    r = conn.execute("SELECT id, status, currency, review_reasons FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
    if r is None:
        raise SplitError(f"no receipt #{receipt_id}")
    if r["status"] != "verified":
        raise SplitError(f"receipt #{receipt_id} is {r['status'].replace('_', ' ')}: only verified receipts can be "
                         "split, because their numbers have passed the checks")
    if r["currency"] != g["currency"]:
        raise SplitError(f"receipt #{receipt_id} is in {r['currency']} but this group uses {g['currency']}")
    _require_member(conn, group_id, payer_id)
    with conn:
        conn.execute("""INSERT INTO group_receipts(group_id, receipt_id, payer_id) VALUES (?, ?, ?)
                        ON CONFLICT(group_id, receipt_id) DO UPDATE SET payer_id = excluded.payer_id""",
                     (group_id, receipt_id, payer_id))


def remove_receipt(conn, group_id: int, receipt_id: int) -> None:
    with conn:
        conn.execute("""DELETE FROM line_splits WHERE group_id = ? AND line_item_id IN
                        (SELECT id FROM line_items WHERE receipt_id = ?)""", (group_id, receipt_id))
        conn.execute("DELETE FROM group_receipts WHERE group_id = ? AND receipt_id = ?", (group_id, receipt_id))


def set_split(conn, group_id: int, line_item_id: int, split: LineSplit) -> None:
    """Saves how one line is split. Checked against the line's amount now, so a bad split is never stored."""
    line = conn.execute(
        """SELECT li.id, li.receipt_id, li.kind FROM line_items li
           JOIN group_receipts gr ON gr.receipt_id = li.receipt_id AND gr.group_id = ?
           WHERE li.id = ?""", (group_id, line_item_id)).fetchone()
    if line is None:
        raise SplitError("that line isn't on a receipt in this group")
    if line["kind"] not in ASSIGNABLE:
        raise SplitError(f"a {line['kind']} line isn't split directly: discounts follow their item, and tax, "
                         "fees and coupons are shared in proportion")
    for person, _ in split.parts:
        _require_member(conn, group_id, person)
    amount = line_amounts(_lines(conn, line["receipt_id"]))[line_item_id]
    split_line(amount, split)                          # raises SplitError with a readable message
    with conn:
        conn.execute("DELETE FROM line_splits WHERE group_id = ? AND line_item_id = ?", (group_id, line_item_id))
        conn.execute("INSERT INTO line_splits(group_id, line_item_id, mode) VALUES (?, ?, ?)",
                     (group_id, line_item_id, split.mode))
        conn.executemany(
            "INSERT INTO line_split_parts(group_id, line_item_id, person_id, value) VALUES (?, ?, ?, ?)",
            [(group_id, line_item_id, p, v) for p, v in split.parts])


def clear_split(conn, group_id: int, line_item_id: int) -> None:
    with conn:
        conn.execute("DELETE FROM line_splits WHERE group_id = ? AND line_item_id = ?", (group_id, line_item_id))


# --- reading -------------------------------------------------------------------------------------------

@dataclass
class GroupReceipt:
    receipt: object                       # sqlite3.Row from receipts
    payer_id: int
    lines: list[Line]
    splits: dict[int, LineSplit]
    result: ReceiptSplit | None = None    # None when left out (see `problem`)
    problem: str | None = None


@dataclass
class GroupView:
    id: int
    name: str
    currency: str
    members: dict[int, str]
    receipts: list[GroupReceipt] = field(default_factory=list)
    balances: dict[int, int] = field(default_factory=dict)
    payments: list[Payment] = field(default_factory=list)
    accounts: dict[int, dict] = field(default_factory=dict)   # person id -> account (username, avatar, e-Transfer)

    @property
    def complete(self) -> bool:
        return all(r.result is not None and r.result.complete for r in self.receipts)


def list_groups(conn, user_id: int | None = None):
    """All groups (demo), or only the ones this account can see."""
    where, args = ("", ()) if user_id is None else (
        """WHERE g.created_by = ? OR g.id IN (SELECT gm2.group_id FROM group_members gm2
           JOIN people p2 ON p2.id = gm2.person_id WHERE p2.user_id = ?)""", (user_id, user_id))
    return conn.execute(
        f"""SELECT g.id, g.name, g.currency, COUNT(DISTINCT gm.person_id) AS people,
                  COUNT(DISTINCT gr.receipt_id) AS receipts
           FROM split_groups g LEFT JOIN group_members gm ON gm.group_id = g.id
           LEFT JOIN group_receipts gr ON gr.group_id = g.id
           {where} GROUP BY g.id ORDER BY g.id DESC""", args).fetchall()


def addable_receipts(conn, group_id: int):
    """Verified receipts in the group's currency that aren't in the group yet."""
    g = _group(conn, group_id)
    return conn.execute(
        """SELECT r.id, r.store_name_raw, r.purchase_date, r.total_cents, r.currency FROM receipts r
           WHERE r.status = 'verified' AND r.currency = ?
             AND r.id NOT IN (SELECT receipt_id FROM group_receipts WHERE group_id = ?)
           ORDER BY r.purchase_date DESC, r.id DESC""", (g["currency"], group_id)).fetchall()


def receipt_choices(conn, group_id: int, owner_id: int | None = None) -> list[dict]:
    """Every saved receipt, newest first, each with `reason` = None if it can be added to this group, or a
    short reason why not. Showing the ones that can't be added (and why) beats hiding them: otherwise a
    receipt that needs review just seems to be missing."""
    g = _group(conn, group_id)
    in_group = {r[0] for r in conn.execute("SELECT receipt_id FROM group_receipts WHERE group_id = ?", (group_id,))}
    out = []
    mine = "" if owner_id is None else "WHERE owner_id = ?"          # with accounts: only your own receipts
    for r in conn.execute(f"""SELECT id, store_name_raw, purchase_date, total_cents, currency, status FROM receipts
                              {mine} ORDER BY purchase_date DESC, id DESC""", () if owner_id is None else (owner_id,)):
        if r["id"] in in_group:
            reason = "already in this group"
        elif r["status"] != "verified":
            reason = "needs review first"
        elif r["currency"] != g["currency"]:
            reason = f"in {r['currency']}, this group is {g['currency']}"
        else:
            reason = None
        out.append(dict(r) | {"reason": reason})
    return out


def group_view(conn, group_id: int) -> GroupView:
    g = _group(conn, group_id)
    members = {r["id"]: r["name"] for r in conn.execute(
        """SELECT p.id, p.name FROM people p JOIN group_members gm ON gm.person_id = p.id
           WHERE gm.group_id = ? ORDER BY p.name_key""", (group_id,))}
    view = GroupView(g["id"], g["name"], g["currency"], members)
    view.accounts = {r["pid"]: dict(r) for r in conn.execute(
        """SELECT p.id AS pid, u.id, u.username, u.display_name, u.avatar_sha256, u.etransfer
           FROM group_members gm JOIN people p ON p.id = gm.person_id JOIN users u ON u.id = p.user_id
           WHERE gm.group_id = ?""", (group_id,))}
    rows = conn.execute(
        """SELECT r.*, gr.payer_id FROM group_receipts gr JOIN receipts r ON r.id = gr.receipt_id
           WHERE gr.group_id = ? ORDER BY r.purchase_date, r.id""", (group_id,)).fetchall()
    for r in rows:
        lines = _lines(conn, r["id"])
        gr = GroupReceipt(r, r["payer_id"], lines, _splits(conn, group_id, r["id"]))
        if r["status"] != "verified":
            # e.g. corrected or re-checked after it was added: never split numbers that failed a check
            gr.problem = f"now {r['status'].replace('_', ' ')}, so it's left out until it's verified again"
        else:
            try:
                gr.result = split_receipt(lines, r["total_cents"], r["payer_id"], gr.splits)
            except SplitError as e:
                gr.problem = str(e)
        view.receipts.append(gr)
    view.balances = balances([gr.result for gr in view.receipts if gr.result is not None])
    view.payments = settle(view.balances) if view.balances else []
    return view


# --- helpers -------------------------------------------------------------------------------------------

def _group(conn, group_id: int):
    g = conn.execute("SELECT * FROM split_groups WHERE id = ?", (group_id,)).fetchone()
    if g is None:
        raise SplitError(f"no group #{group_id}")
    return g


def _require_member(conn, group_id: int, person_id: int) -> None:
    if conn.execute("SELECT 1 FROM group_members WHERE group_id = ? AND person_id = ?",
                    (group_id, person_id)).fetchone() is None:
        raise SplitError("that person isn't in this group")


def _lines(conn, receipt_id: int) -> list[Line]:
    return [Line(r["id"], r["line_no"], r["kind"], r["line_total_cents"] or 0, r["applies_to_line"],
                 r["description"] or r["raw_text"])
            for r in conn.execute("SELECT * FROM line_items WHERE receipt_id = ? ORDER BY line_no", (receipt_id,))]


def _splits(conn, group_id: int, receipt_id: int) -> dict[int, LineSplit]:
    out: dict[int, list] = {}
    modes = {}
    for r in conn.execute(
            """SELECT ls.line_item_id, ls.mode, p.person_id, p.value FROM line_splits ls
               JOIN line_items li ON li.id = ls.line_item_id
               JOIN line_split_parts p ON p.group_id = ls.group_id AND p.line_item_id = ls.line_item_id
               WHERE ls.group_id = ? AND li.receipt_id = ? ORDER BY p.person_id""", (group_id, receipt_id)):
        modes[r["line_item_id"]] = r["mode"]
        out.setdefault(r["line_item_id"], []).append((r["person_id"], r["value"]))
    return {lid: LineSplit(modes[lid], tuple(parts)) for lid, parts in out.items()}
