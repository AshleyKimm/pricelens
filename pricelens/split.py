"""Expense splitting: pure functions, integer cents only, no database.

Rules (PLAN.md, Layer 5, L5-3/L5-4):
- Assignable lines are items and refunds. An item discount follows its item (`applies_to_line`).
- Each assigned line is split by its parts: shares, percent (basis points) or exact amounts (cents).
- Extras = printed total - assigned lines (tax, fees, after-subtotal coupons). They are shared in proportion
  to what each person was assigned, or evenly if that is zero for everyone.
- Rounding: largest remainder, ties broken by person id, so results never depend on input order.
- Invariant: per receipt, the shares add up exactly to the printed total. Checked, not assumed.
"""
from __future__ import annotations

from dataclasses import dataclass, field

MODES = ("shares", "percent", "amount")
ASSIGNABLE = ("item", "refund")


class SplitError(ValueError):
    """A split that can't be applied, with a message a person can act on."""


@dataclass(frozen=True)
class Line:
    id: int
    line_no: int                 # 1-based position on the receipt
    kind: str                    # item | discount | coupon | refund | fee
    cents: int                   # signed: discounts, coupons and refunds are negative
    applies_to_line: int | None = None
    description: str = ""


@dataclass(frozen=True)
class LineSplit:
    mode: str                    # shares | percent | amount
    parts: tuple[tuple[int, int], ...]   # (person_id, value): shares | basis points (100% = 10000) | cents


@dataclass
class ReceiptSplit:
    total: int
    payer: int
    shares: dict[int, int] = field(default_factory=dict)    # person -> cents owed for this receipt
    extras: int = 0                                         # tax + fees + receipt-level coupons
    unassigned: list[Line] = field(default_factory=list)    # assignable lines with no split yet

    @property
    def complete(self) -> bool:
        return not self.unassigned


@dataclass(frozen=True)
class Payment:
    from_person: int
    to_person: int
    cents: int


def largest_remainder(total: int, weights: dict[int, int]) -> dict[int, int]:
    """Split `total` cents by non-negative integer weights so the parts sum exactly to `total`.

    Each part gets the floor of its exact share; the leftover cents go one each to the largest
    remainders (ties: lower id first). A negative total is split by magnitude, then negated.
    """
    if any(w < 0 for w in weights.values()):
        raise SplitError("weights can't be negative")
    wsum = sum(weights.values())
    if wsum == 0:
        raise SplitError("nobody to split between")
    sign, amount = (-1, -total) if total < 0 else (1, total)
    base = {p: amount * w // wsum for p, w in weights.items()}
    left = amount - sum(base.values())
    order = sorted(weights, key=lambda p: (-(amount * weights[p] % wsum), p))
    for p in order[:left]:
        base[p] += 1
    return {p: sign * v for p, v in base.items()}


def split_line(amount: int, split: LineSplit) -> dict[int, int]:
    """Split one line's amount between people."""
    if split.mode not in MODES:
        raise SplitError(f"unknown split mode {split.mode!r}")
    if not split.parts:
        raise SplitError("choose at least one person")
    people = [p for p, _ in split.parts]
    if len(set(people)) != len(people):
        raise SplitError("a person appears twice in one split")
    values = dict(split.parts)
    if split.mode == "amount":
        if sum(values.values()) != amount:
            raise SplitError(f"exact amounts add up to {sum(values.values())}¢ but the line is {amount}¢")
        return values
    if any(v <= 0 for v in values.values()):
        raise SplitError("shares and percentages must be positive")
    if split.mode == "percent" and sum(values.values()) != 10000:
        raise SplitError(f"percentages add up to {sum(values.values()) / 100:g}%, not 100%")
    return largest_remainder(amount, values)


def line_amounts(lines: list[Line]) -> dict[int, int]:
    """Assignable line id -> its amount, with item discounts folded into the item they reduce."""
    by_no = {l.line_no: l for l in lines}
    amounts = {l.id: l.cents for l in lines if l.kind in ASSIGNABLE}
    for l in lines:
        if l.kind == "discount" and l.applies_to_line in by_no and by_no[l.applies_to_line].id in amounts:
            amounts[by_no[l.applies_to_line].id] += l.cents
    return amounts


def split_receipt(lines: list[Line], total: int, payer: int, splits: dict[int, LineSplit]) -> ReceiptSplit:
    """Shares for one receipt. Incomplete (some line unassigned) receipts get no shares."""
    amounts = line_amounts(lines)
    out = ReceiptSplit(total=total, payer=payer)
    out.unassigned = [l for l in lines if l.id in amounts and l.id not in splits]
    if out.unassigned:
        return out
    assigned: dict[int, int] = {}
    for line_id, amount in amounts.items():
        for person, cents in split_line(amount, splits[line_id]).items():
            assigned[person] = assigned.get(person, 0) + cents
    out.extras = total - sum(amounts.values())
    if out.extras and assigned:
        weights = {p: max(c, 0) for p, c in assigned.items()}
        if sum(weights.values()) == 0:          # e.g. only free items: share extras evenly
            weights = {p: 1 for p in assigned}
        for person, cents in largest_remainder(out.extras, weights).items():
            assigned[person] += cents
    elif out.extras:
        raise SplitError("this receipt has no items to assign, so its tax and fees can't be shared")
    out.shares = assigned
    if sum(out.shares.values()) != total:      # the invariant; a failure here is a bug, not bad input
        raise AssertionError(f"shares sum to {sum(out.shares.values())}, total is {total}")
    return out


def balances(receipts: list[ReceiptSplit]) -> dict[int, int]:
    """Person -> paid minus owed, over complete receipts. Positive: is owed money. Sums to 0."""
    bal: dict[int, int] = {}
    for r in receipts:
        if not r.complete:
            continue
        bal[r.payer] = bal.get(r.payer, 0) + r.total
        for person, cents in r.shares.items():
            bal[person] = bal.get(person, 0) - cents
    return bal


def settle(bal: dict[int, int]) -> list[Payment]:
    """Payments that bring every balance to zero: at most n - 1 of them for n people with a balance.

    Greedy: the person owed most is paid by the person who owes most. Each step clears at least one person.
    This is not always the fewest possible payments (finding that is NP-hard in general).
    """
    if sum(bal.values()) != 0:
        raise SplitError("balances don't sum to zero")
    owed = {p: c for p, c in bal.items() if c > 0}
    owes = {p: -c for p, c in bal.items() if c < 0}
    payments = []
    while owed and owes:
        to = min(owed, key=lambda p: (-owed[p], p))
        frm = min(owes, key=lambda p: (-owes[p], p))
        cents = min(owed[to], owes[frm])
        payments.append(Payment(frm, to, cents))
        owed[to] -= cents
        owes[frm] -= cents
        if owed[to] == 0:
            del owed[to]
        if owes[frm] == 0:
            del owes[frm]
    return payments
