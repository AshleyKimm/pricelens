"""Receipts typed in by hand, checked by the same code as AI-read receipts (PLAN.md, Layer 5, L5-1).

The form is turned into an ExtractedReceipt, the same shape the model fills in, then verified by verify().
A typo is caught by V1/V2 exactly like an AI misread. Nothing here calls a model.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date

from . import db
from .models import ExtractedLine, ExtractedReceipt
from .pipeline import likely_duplicate
from .verify import Issue, VerificationResult, scrub_text, verify

KINDS = ("item", "discount", "refund", "coupon", "fee")
AFTER_SUBTOTAL = ("coupon", "fee")      # printed between SUBTOTAL and TOTAL on most receipts
MAX_LINES = 60


@dataclass
class ManualLine:
    description: str
    amount: str               # as typed, e.g. "3.49" or "-1.00"
    kind: str = "item"


@dataclass
class ManualOutcome:
    result: VerificationResult
    receipt_id: int | None    # None when not saved (checks failed and saving anyway wasn't asked for)


def build(store: str, day: str, currency: str, lines: list[ManualLine], subtotal: str, tax: list[str],
          total: str) -> ExtractedReceipt:
    """Form fields -> ExtractedReceipt. Blank rows are skipped. A discount applies to the closest item above it."""
    out, last_item = [], None
    for l in lines[:MAX_LINES]:
        desc, amount = " ".join((l.description or "").split()), (l.amount or "").strip()
        if not desc and not amount:
            continue
        kind = l.kind if l.kind in KINDS else "item"
        no = len(out) + 1
        out.append(ExtractedLine(
            raw_text=f"{desc} {amount}".strip(), description=desc or None, kind=kind,
            section="after_subtotal" if kind in AFTER_SUBTOTAL else "items", quantity=None, unit=None,
            unit_price=None, line_total=amount or None,
            applies_to_line=last_item if kind == "discount" else None))
        if kind == "item":
            last_item = no
    day = (day or "").strip()
    return ExtractedReceipt(
        store_name=" ".join((store or "").split()) or None, date_raw=day or None, date_iso=day or None,
        currency=currency, subtotal=(subtotal or "").strip() or None,
        tax_lines=[t.strip() for t in tax if t and t.strip()], total=(total or "").strip() or None,
        legibility="good", lines=out)


def add(conn, ext: ExtractedReceipt, *, today: date | None = None, save_if_flagged: bool = False,
        owner_id: int | None = None) -> ManualOutcome:
    """Verify, then save if it passed (or if asked to keep a flagged one for review). owner_id: the account."""
    result = verify(ext, today=today)
    rec = result.receipt                    # same backstop as AI receipts: no card/loyalty-like numbers stored
    rec.store_name = scrub_text(rec.store_name) if rec.store_name else rec.store_name
    for line in rec.lines:
        line.raw_text = scrub_text(line.raw_text)
        line.description = scrub_text(line.description) if line.description else line.description
    if result.status != "verified" and not save_if_flagged:
        return ManualOutcome(result, None)
    if (dup := likely_duplicate(conn, result, owner_id)) is not None:
        result.issues.append(Issue("D1", f"possible duplicate of receipt #{dup}: same store, date and total"))
    raw = scrub_text(json.dumps(ext.model_dump(), sort_keys=True))
    # The same bill typed by two different people is two receipts; typed twice by one person, a duplicate.
    key = raw if owner_id is None else f"{raw}|owner:{owner_id}"
    rid = db.save_receipt(conn, sha256="manual:" + hashlib.sha256(key.encode()).hexdigest(), redacted_path=None,
                          result=result, model="manual", prompt_version="manual", extraction_json=raw,
                          source="private", owner_id=owner_id)
    return ManualOutcome(result, rid)
