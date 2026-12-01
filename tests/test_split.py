"""Expense splitter math (pricelens/split.py): pure functions, no database, no API."""
import random

import pytest

from pricelens.split import (Line, LineSplit, Payment, SplitError, balances, largest_remainder, line_amounts,
                             settle, split_line, split_receipt)

A, B, C = 1, 2, 3


def even(*people):
    return LineSplit("shares", tuple((p, 1) for p in people))


def only(p):
    return even(p)


# --- largest remainder --------------------------------------------------------------------------------

def test_one_cent_three_ways_goes_to_lowest_id():
    assert largest_remainder(1, {C: 1, A: 1, B: 1}) == {A: 1, B: 0, C: 0}


def test_ten_dollars_three_ways():
    assert largest_remainder(1000, {A: 1, B: 1, C: 1}) == {A: 334, B: 333, C: 333}


def test_leftover_goes_to_largest_remainder_not_lowest_id():
    # 100 by 1:2 -> 33.33 and 66.67: the extra cent goes to B, whose fraction is larger.
    assert largest_remainder(100, {A: 1, B: 2}) == {A: 33, B: 67}


def test_negative_total_is_split_by_magnitude():
    assert largest_remainder(-1000, {A: 1, B: 1, C: 1}) == {A: -334, B: -333, C: -333}


def test_result_does_not_depend_on_input_order():
    w = {A: 3, B: 3, C: 1}
    assert largest_remainder(500, w) == largest_remainder(500, dict(reversed(list(w.items()))))


def test_zero_or_negative_weights_are_refused():
    with pytest.raises(SplitError, match="nobody"):
        largest_remainder(100, {A: 0})
    with pytest.raises(SplitError, match="negative"):
        largest_remainder(100, {A: -1, B: 2})


# --- one line -----------------------------------------------------------------------------------------

def test_shares_two_to_one():
    assert split_line(300, LineSplit("shares", ((A, 2), (B, 1)))) == {A: 200, B: 100}


def test_percent_must_total_100():
    assert split_line(1000, LineSplit("percent", ((A, 7000), (B, 3000)))) == {A: 700, B: 300}
    with pytest.raises(SplitError, match="90%"):
        split_line(1000, LineSplit("percent", ((A, 6000), (B, 3000))))


def test_exact_amounts_must_add_up_to_the_line():
    assert split_line(499, LineSplit("amount", ((A, 400), (B, 99)))) == {A: 400, B: 99}
    with pytest.raises(SplitError, match="498¢ but the line is 499¢"):
        split_line(499, LineSplit("amount", ((A, 400), (B, 98))))


def test_bad_splits_have_clear_messages():
    with pytest.raises(SplitError, match="at least one person"):
        split_line(100, LineSplit("shares", ()))
    with pytest.raises(SplitError, match="twice"):
        split_line(100, LineSplit("shares", ((A, 1), (A, 1))))
    with pytest.raises(SplitError, match="positive"):
        split_line(100, LineSplit("shares", ((A, 0), (B, 1))))
    with pytest.raises(SplitError, match="unknown"):
        split_line(100, LineSplit("half", ((A, 1),)))


# --- one receipt --------------------------------------------------------------------------------------

def receipt_lines():
    # milk 3.49 (A), chips 4.00 with -1.00 discount (A+B), wine 12.00 (C), bag fee 0.10; tax 1.21; total 19.80
    return [Line(10, 1, "item", 349, description="MILK"),
            Line(11, 2, "item", 400, description="CHIPS"),
            Line(12, 3, "discount", -100, applies_to_line=2),
            Line(13, 4, "item", 1200, description="WINE"),
            Line(14, 5, "fee", 10, description="BAG FEE")]


def test_discount_follows_its_item():
    assert line_amounts(receipt_lines()) == {10: 349, 11: 300, 13: 1200}


def test_receipt_shares_sum_to_printed_total():
    r = split_receipt(receipt_lines(), 1980, payer=A, splits={10: only(A), 11: even(A, B), 13: only(C)})
    assert r.complete and sum(r.shares.values()) == 1980
    assert r.extras == 1980 - (349 + 300 + 1200)          # tax 1.21 + bag fee 0.10
    # A had 4.99 of 18.49, B 1.50, C 12.00: extras follow that proportion.
    assert r.shares == {A: 499 + 35, B: 150 + 11, C: 1200 + 85}


def test_unassigned_lines_make_the_receipt_incomplete():
    r = split_receipt(receipt_lines(), 1980, payer=A, splits={10: only(A)})
    assert not r.complete and [l.id for l in r.unassigned] == [11, 13] and r.shares == {}


def test_coupon_larger_than_tax_gives_negative_extras():
    lines = [Line(1, 1, "item", 1000), Line(2, 2, "item", 500), Line(3, 3, "coupon", -300)]
    r = split_receipt(lines, 1250, payer=A, splits={1: only(A), 2: only(B)})   # tax 0.50, coupon -3.00
    assert r.extras == -250 and r.shares == {A: 1000 - 167, B: 500 - 83}


def test_refund_is_assignable_and_negative():
    lines = [Line(1, 1, "item", 800), Line(2, 2, "refund", -300)]
    r = split_receipt(lines, 500, payer=A, splits={1: only(A), 2: only(B)})
    assert r.shares == {A: 800, B: -300}                 # B returned something, so B is owed money back


def test_only_free_items_share_extras_evenly():
    lines = [Line(1, 1, "item", 0), Line(2, 2, "item", 0)]
    r = split_receipt(lines, 11, payer=A, splits={1: only(A), 2: only(B)})
    assert r.shares == {A: 6, B: 5}


def test_receipt_with_nothing_to_assign_is_refused():
    with pytest.raises(SplitError, match="no items"):
        split_receipt([Line(1, 1, "fee", 100)], 100, payer=A, splits={})


# --- balances and settling up -------------------------------------------------------------------------

def test_balances_and_settle_up():
    r1 = split_receipt([Line(1, 1, "item", 900)], 900, payer=A, splits={1: even(A, B, C)})
    r2 = split_receipt([Line(2, 1, "item", 600)], 600, payer=B, splits={2: even(A, B, C)})
    bal = balances([r1, r2])
    assert bal == {A: 900 - 300 - 200, B: 600 - 300 - 200, C: -500}
    assert settle(bal) == [Payment(C, A, 400), Payment(C, B, 100)]


def test_incomplete_receipts_are_left_out_of_balances():
    r = split_receipt([Line(1, 1, "item", 900)], 900, payer=A, splits={})
    assert balances([r]) == {}


def test_settle_refuses_balances_that_dont_sum_to_zero():
    with pytest.raises(SplitError):
        settle({A: 100, B: -99})


def test_settled_group_needs_no_payments():
    assert settle({A: 0, B: 0}) == []


# --- invariants over many random receipts -------------------------------------------------------------

def random_receipt(rng: random.Random, people: list[int], next_id: list[int]):
    lines, splits = [], {}
    for no in range(1, rng.randint(1, 8) + 1):
        next_id[0] += 1
        kind = rng.choice(["item"] * 6 + ["refund", "discount", "coupon", "fee"])
        cents = rng.randint(0, 5000)
        if kind in ("refund", "discount", "coupon"):
            cents = -cents
        target = rng.randint(1, no - 1) if kind == "discount" and no > 1 else None
        lines.append(Line(next_id[0], no, kind, cents, applies_to_line=target))
    amounts = line_amounts(lines)
    if not amounts:
        next_id[0] += 1
        lines.append(Line(next_id[0], len(lines) + 1, "item", rng.randint(1, 5000)))
        amounts = line_amounts(lines)
    for line_id, amount in amounts.items():
        who = rng.sample(people, rng.randint(1, len(people)))
        mode = rng.choice(["shares", "percent", "amount"])
        if mode == "shares":
            splits[line_id] = LineSplit(mode, tuple((p, rng.randint(1, 4)) for p in who))
        elif mode == "percent":
            cuts = sorted(rng.sample(range(1, 10000), len(who) - 1)) if len(who) > 1 else []
            bps = [b - a for a, b in zip([0] + cuts, cuts + [10000])]
            splits[line_id] = LineSplit(mode, tuple(zip(who, bps)))
        else:
            parts = largest_remainder(amount, {p: rng.randint(1, 3) for p in who})
            splits[line_id] = LineSplit(mode, tuple(parts.items()))
    tax = rng.randint(0, 800)
    total = sum(l.cents for l in lines) + tax
    return lines, total, splits


def test_invariants_hold_for_2000_random_receipts():
    rng = random.Random(20261130)
    next_id = [0]
    for _ in range(200):                                  # 200 groups x 10 receipts
        people = list(range(1, rng.randint(2, 7) + 1))
        receipts = []
        for _ in range(10):
            lines, total, splits = random_receipt(rng, people, next_id)
            r = split_receipt(lines, total, payer=rng.choice(people), splits=splits)
            assert sum(r.shares.values()) == total        # shares always add up to the printed total
            receipts.append(r)
        bal = balances(receipts)
        assert sum(bal.values()) == 0                     # money is neither created nor lost
        pays = settle(bal)
        with_balance = sum(1 for c in bal.values() if c)
        assert len(pays) <= max(with_balance - 1, 0)      # at most n - 1 payments
        after = dict(bal)
        for p in pays:
            assert p.cents > 0
            after[p.from_person] += p.cents
            after[p.to_person] -= p.cents
        assert all(c == 0 for c in after.values())        # everyone ends at zero
