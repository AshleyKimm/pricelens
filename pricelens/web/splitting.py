"""Expense-splitter pages (Layer 5). Reading pages work in both modes; every POST route is registered only in
local mode, so the demo has no way to write. Forms are parsed with the stdlib (no python-multipart)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs, quote

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import accounts, groups, manual
from ..errors import DuplicateReceiptError
from ..money import format_amount, parse_amount
from ..split import LineSplit, SplitError, line_amounts

MANUAL_ROWS = 10
BILL_ROWS = 5          # the "Add a bill" form inside a group starts smaller


async def read_form(request: Request, max_fields: int = 500) -> dict[str, list[str]]:
    try:
        return parse_qs((await request.body()).decode("utf-8"), keep_blank_values=True, max_num_fields=max_fields)
    except ValueError:
        raise HTTPException(400, "form too large")


def _one(form, key, default=""):
    return form.get(key, [default])[0]


def _int(value: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise HTTPException(400, "bad number in form")


def back(url: str, *, msg: str = "", err: str = "") -> RedirectResponse:
    q = f"msg={quote(msg)}" if msg else f"err={quote(err)}" if err else ""
    return RedirectResponse(f"{url}?{q}" if q else url, status_code=303)


def describe(split: LineSplit | None, members: dict[int, str], currency: str) -> str:
    """'Alex, Sam (even)', 'Alex 2 · Sam 1 shares', 'Alex 70% · Sam 30%', 'Alex $1.00 · Sam $2.00'."""
    if split is None:
        return "not assigned"
    name = lambda p: members.get(p, "?")
    if split.mode == "shares" and all(v == 1 for _, v in split.parts):
        names = ", ".join(name(p) for p, _ in split.parts)
        return names if len(split.parts) == 1 else f"{names} (even)"
    if split.mode == "shares":
        return " · ".join(f"{name(p)} {v}" for p, v in split.parts) + " shares"
    if split.mode == "percent":
        return " · ".join(f"{name(p)} {Decimal(v) / 100:g}%" for p, v in split.parts)
    return " · ".join(f"{name(p)} {format_amount(v, currency)}" for p, v in split.parts)


def receipt_fields(form, default_rows: int) -> tuple[dict, list[dict]]:
    """The typed-in receipt fields shared by /receipts/new and a group's "Add a bill" form."""
    n = min(_int(_one(form, "rows", str(default_rows))), manual.MAX_LINES)
    rows = [{"description": _one(form, f"d_{i}"), "amount": _one(form, f"a_{i}"),
             "kind": _one(form, f"k_{i}", "item")} for i in range(n)]
    f = {k: _one(form, k) for k in ("store", "day", "currency", "subtotal", "tax1", "tax2", "total", "payer_id")}
    if _one(form, "action") == "more":
        rows += [{"kind": "item"}] * min(5, manual.MAX_LINES - n)
    return f, rows


def build_receipt(f: dict, rows: list[dict], currency: str):
    return manual.build(f["store"], f["day"], currency,
                        [manual.ManualLine(r["description"], r["amount"], r["kind"]) for r in rows],
                        f["subtotal"], [f["tax1"], f["tax2"]], f["total"])


def split_from_form(form, members: dict[int, str], currency: str) -> LineSplit:
    """Even split from ticked boxes, or a custom split from per-person values. Raises SplitError."""
    if _one(form, "action") == "even":
        people = [p for p in members if _one(form, f"p_{p}")]
        if not people:
            raise SplitError("tick at least one person")
        return LineSplit("shares", tuple((p, 1) for p in people))
    mode = _one(form, "mode")
    parts = []
    for p, n in members.items():
        raw = _one(form, f"v_{p}").strip()
        if not raw:
            continue
        if mode == "shares":
            if not raw.isdigit() or int(raw) == 0:
                raise SplitError(f"{n}: shares must be whole numbers like 1 or 2")
            parts.append((p, int(raw)))
        elif mode == "percent":
            try:
                bp = Decimal(raw.rstrip("%")) * 100
            except InvalidOperation:
                raise SplitError(f"{n}: {raw!r} isn't a percentage")
            if bp != bp.to_integral_value():
                raise SplitError(f"{n}: use at most two decimals in a percentage")
            parts.append((p, int(bp)))
        elif mode == "amount":
            cents = parse_amount(raw, currency)
            if cents is None:
                raise SplitError(f"{n}: {raw!r} isn't an amount")
            parts.append((p, cents))
        else:
            raise SplitError("choose shares, percent or exact amounts")
    if not parts:
        raise SplitError("enter a value for at least one person")
    return LineSplit(mode, tuple(parts))


def person_rows(view: groups.GroupView) -> list[dict]:
    """Per person: what they paid, what their shares come to, and the balance (paid - owed)."""
    rows = {p: {"id": p, "name": n, "paid": 0, "owed": 0} for p, n in view.members.items()}
    for gr in view.receipts:
        if gr.result is None or not gr.result.complete:
            continue
        rows[gr.payer_id]["paid"] += gr.result.total
        for p, c in gr.result.shares.items():
            rows[p]["owed"] += c
    for r in rows.values():
        r["balance"] = r["paid"] - r["owed"]
    return list(rows.values())


def receipt_rows(gr: groups.GroupReceipt, members, currency) -> list[dict]:
    amounts = line_amounts(gr.lines)
    by_no = {l.line_no: l for l in gr.lines}
    out = []
    for l in gr.lines:
        split = gr.splits.get(l.id)
        row = {"line": l, "assignable": l.id in amounts, "amount": amounts.get(l.id, l.cents), "split": split,
               "people": {p for p, _ in split.parts} if split else set(),
               "text": describe(split, members, currency)}
        if l.kind == "discount":
            target = by_no.get(l.applies_to_line)
            row["text"] = f"follows {target.description}" if target else "not linked to an item"
        elif not row["assignable"]:
            row["text"] = "shared in proportion"
        out.append(row)
    return out


def register(app, *, conn, page, writable: bool, me_id=lambda request: None) -> None:
    def guard(c, gid: int, request: Request) -> None:
        """With accounts, a group you can't see doesn't exist for you (404, not 403: no hint that it's there)."""
        uid = me_id(request)
        if uid is not None and not groups.can_access(c, gid, uid):
            raise HTTPException(404, "no such group")

    @app.get("/groups", response_class=HTMLResponse)
    def group_list(request: Request, msg: str = "", err: str = ""):
        c = conn()
        try:
            return page(request, "groups.html", rows=groups.list_groups(c, me_id(request)), msg=msg, err=err)
        finally:
            c.close()

    def render_group(request: Request, gid: int, **extra):
        uid = me_id(request)
        c = conn()
        try:
            guard(c, gid, request)
            try:
                v = groups.group_view(c, gid)
            except SplitError:
                raise HTTPException(404, "no such group")
            choices = groups.receipt_choices(c, gid, uid) if writable else []
            linked = {a["id"] for a in v.accounts.values()}
            followed = [u for u in accounts.following(c, uid)
                        if u["id"] not in linked and accounts.is_following(c, u["id"], uid)] if uid else []
        finally:
            c.close()
        extra.setdefault("followed", followed)
        extra.setdefault("bill", {"day": date.today().isoformat()})
        extra.setdefault("bill_rows", [{"kind": "item"}] * BILL_ROWS)
        return page(request, "group.html", v=v, people=person_rows(v), choices=choices, kinds=manual.KINDS,
                    **{"msg": "", "err": "", "issues": [], "bill_open": False} | extra)

    @app.get("/groups/{gid}", response_class=HTMLResponse)
    def group_page(request: Request, gid: int, msg: str = "", err: str = ""):
        return render_group(request, gid, msg=msg, err=err)

    @app.get("/groups/{gid}/receipts/{rid}", response_class=HTMLResponse)
    def group_receipt(request: Request, gid: int, rid: int, msg: str = "", err: str = ""):
        c = conn()
        try:
            guard(c, gid, request)
            try:
                v = groups.group_view(c, gid)
            except SplitError:
                raise HTTPException(404, "no such group")
        finally:
            c.close()
        gr = next((r for r in v.receipts if r.receipt["id"] == rid), None)
        if gr is None:
            raise HTTPException(404, "that receipt isn't in this group")
        return page(request, "group_receipt.html", v=v, gr=gr, rows=receipt_rows(gr, v.members, v.currency),
                    msg=msg, err=err)

    if not writable:  # demo: nothing below exists
        return

    @app.post("/groups")
    async def group_create(request: Request):
        form = await read_form(request, 10)
        c = conn()
        try:
            gid = groups.create_group(c, _one(form, "name"), _one(form, "currency", "USD"), created_by=me_id(request))
        except SplitError as e:
            return back("/groups", err=str(e))
        finally:
            c.close()
        return back(f"/groups/{gid}", msg="Group created. Add people, then receipts.")

    def _consent(c, request: Request, u) -> None:
        """Only friends (you follow each other) can be put in your groups: a group shows its members' e-Transfer
        details to each other, so the other person must have chosen to connect too."""
        uid = me_id(request)
        if uid is not None and not accounts.are_friends(c, uid, u["id"]):
            raise SplitError(f"@{u['username']} has to follow you back before you can add them")

    @app.post("/groups/{gid}/members")
    async def member_add(request: Request, gid: int):
        """Add an account (someone you follow, by @username) or, for people without one, a typed name."""
        form = await read_form(request, 10)
        c = conn()
        try:
            guard(c, gid, request)
            username = _one(form, "username").strip()
            if username:
                u = accounts.by_username(c, username)
                if u is None:
                    return back(f"/groups/{gid}", err=f"no account @{username}")
                _consent(c, request, u)
                groups.add_user_member(c, gid, u["id"])
                added = u["display_name"]
            else:
                groups.add_member(c, gid, _one(form, "name"))
                added = " ".join(_one(form, "name").split())
        except SplitError as e:
            return back(f"/groups/{gid}", err=str(e))
        finally:
            c.close()
        return back(f"/groups/{gid}", msg=f"Added {added}.")

    @app.post("/groups/{gid}/members/{pid}/link")
    async def member_link(request: Request, gid: int, pid: int):
        """Sync a typed-in member with an account: their lines and payments in this group move to the account."""
        form = await read_form(request, 10)
        c = conn()
        try:
            guard(c, gid, request)
            u = accounts.by_username(c, _one(form, "username").strip())
            if u is None:
                return back(f"/groups/{gid}", err="choose an account")
            _consent(c, request, u)
            groups.link_member(c, gid, pid, u["id"])
        except SplitError as e:
            return back(f"/groups/{gid}", err=str(e))
        finally:
            c.close()
        return back(f"/groups/{gid}", msg=f"Linked to @{u['username']}. Their lines and payments moved over.")

    @app.post("/groups/{gid}/receipts")
    async def receipt_add(request: Request, gid: int):
        form = await read_form(request, 10)
        rid = _int(_one(form, "receipt_id"))
        c = conn()
        try:
            guard(c, gid, request)
            uid = me_id(request)
            if uid is not None and c.execute("SELECT 1 FROM receipts WHERE id = ? AND owner_id = ?",
                                             (rid, uid)).fetchone() is None:
                raise SplitError("you can only add your own receipts")
            groups.add_receipt(c, gid, rid, _int(_one(form, "payer_id")))
        except SplitError as e:
            return back(f"/groups/{gid}", err=str(e))
        finally:
            c.close()
        return back(f"/groups/{gid}/receipts/{rid}", msg="Receipt added. Now say who shares each line.")

    @app.post("/groups/{gid}/bills", response_class=HTMLResponse)
    async def bill_add(request: Request, gid: int):
        """Type a bill straight into a group: checked like any receipt, saved only if it passes, then added
        to the group with its payer in the same step."""
        form = await read_form(request, 20 + 3 * manual.MAX_LINES)
        f, rows = receipt_fields(form, BILL_ROWS)
        again = dict(bill=f, bill_rows=rows, bill_open=True)
        if _one(form, "action") == "more":
            return render_group(request, gid, **again)
        c = conn()
        try:
            guard(c, gid, request)
            try:
                v = groups.group_view(c, gid)
            except SplitError:
                raise HTTPException(404, "no such group")
            payer = _int(f["payer_id"] or "0")
            if payer not in v.members:              # checked before saving, so a bad payer leaves nothing behind
                return render_group(request, gid, err="Choose who paid.", **again)
            try:
                out = manual.add(c, build_receipt(f, rows, v.currency), owner_id=me_id(request))
            except DuplicateReceiptError as e:
                return render_group(request, gid, **again, err=f"This exact bill is already saved as receipt "
                                    f"#{e.receipt_id}. Add it from the list instead.")
            if out.receipt_id is None:
                return render_group(request, gid, **again, issues=[i for i in out.result.issues if i.blocking])
            groups.add_receipt(c, gid, out.receipt_id, payer)
        finally:
            c.close()
        return back(f"/groups/{gid}/receipts/{out.receipt_id}",
                    msg="Bill checked, saved and added. Now say who shares each line.")

    @app.post("/groups/{gid}/receipts/{rid}/remove")
    async def receipt_remove(request: Request, gid: int, rid: int):
        c = conn()
        try:
            guard(c, gid, request)
            groups.remove_receipt(c, gid, rid)
        finally:
            c.close()
        return back(f"/groups/{gid}", msg=f"Removed receipt #{rid} and its splits.")

    @app.post("/groups/{gid}/lines/{lid}")
    async def line_split(request: Request, gid: int, lid: int):
        form = await read_form(request, 100)
        rid = _int(_one(form, "receipt_id"))
        url = f"/groups/{gid}/receipts/{rid}"
        c = conn()
        try:
            guard(c, gid, request)
            if _one(form, "action") == "clear":
                groups.clear_split(c, gid, lid)
                return back(url, msg="Cleared.")
            v = groups.group_view(c, gid)
            groups.set_split(c, gid, lid, split_from_form(form, v.members, v.currency))
        except SplitError as e:
            return back(url, err=str(e))
        finally:
            c.close()
        return back(url, msg="Saved.")

    @app.get("/receipts/new", response_class=HTMLResponse)
    def manual_form(request: Request):
        return page(request, "manual.html", f={"currency": "USD", "day": date.today().isoformat()},
                    rows=[{"kind": "item"}] * MANUAL_ROWS, issues=[], kinds=manual.KINDS)

    @app.post("/receipts/new", response_class=HTMLResponse)
    async def manual_submit(request: Request):
        form = await read_form(request, 20 + 3 * manual.MAX_LINES)
        f, rows = receipt_fields(form, MANUAL_ROWS)
        if _one(form, "action") == "more":
            return page(request, "manual.html", f=f, rows=rows, issues=[], kinds=manual.KINDS)
        ext = build_receipt(f, rows, f["currency"] or "USD")
        c = conn()
        try:
            out = manual.add(c, ext, save_if_flagged=bool(_one(form, "keep")), owner_id=me_id(request))
        except DuplicateReceiptError as e:
            return page(request, "manual.html", f=f, rows=rows, kinds=manual.KINDS, issues=[],
                        err=f"This exact receipt is already saved as #{e.receipt_id}.")
        finally:
            c.close()
        if out.receipt_id is None:
            return page(request, "manual.html", f=f, rows=rows, kinds=manual.KINDS,
                        issues=[i for i in out.result.issues if i.blocking])
        return RedirectResponse(f"/receipts/{out.receipt_id}", status_code=303)
