"""§8.5 — CUSIP instability, and the exits that never happened.

The offline anchor is the confirmed Teekay fixture: Estabrook Capital Management
held 1,200 shares of TNK through the 2024-10-01 redomiciliation and traded
nothing, yet a CUSIP-keyed diff of its own two filings reports an exit and an
initiation. The cohort scenarios around it are sized and shaped like the real
market data they stand in for, so a failure means the detector cannot separate
the cases rather than that the synthetic data was unrealistic.
"""

from __future__ import annotations

import os
import statistics
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from filingscope.normalize.identifiers import (
    AMBIGUITY_MARGIN,
    CONTINUED,
    EXITED,
    MIN_CONFIDENCE,
    NEW,
    CusipSuccession,
    PeriodPosition,
    SuccessionResolver,
    build_resolver,
    classify_changes,
    create_succession_table,
    detect_successions,
    detect_successions_over_periods,
    diff_positions,
    load_resolver,
    load_successions,
    read_positions,
    store_successions,
)
from filingscope.parse.infotable import parse_infotable
from filingscope.store.db import connect_memory

FIXTURES = Path(__file__).parent / "fixtures"

Q3 = date(2024, 9, 30)
Q4 = date(2024, 12, 31)

# The confirmed fixture. Marshall Islands (CINS block Y) -> Bermuda (block G),
# one-for-one, ticker and NYSE listing continuous.
TNK_OLD = "Y8565N300"
TNK_NEW = "G8726X106"
ESTABROOK = "0001344717"

# Two genuinely different securities of one issuer. Both exist at once, which is
# what makes them different securities rather than one renamed.
GOOG_C = "02079K107"
GOOGL_A = "02079K305"

# A CUSIP change caused by a split, from the same 2024Q3 -> 2024Q4 boundary:
# LAM RESEARCH went 10-for-1 on 2024-10-03 and the issue number moved with it.
# Same issuer base, so this is the flavour Teekay is not.
LAM_OLD = "512807108"
LAM_NEW = "512807306"

# Ordinary, valid, unrelated identifiers for scenarios that must not collect the
# CINS-prefix bonus.
APPLE = "037833100"
MSFT = "594918104"


# --- helpers ---------------------------------------------------------------


def cohort(
    period: date,
    cusip: str,
    ciks: list[str],
    *,
    shares: int = 1_000,
    price: float = 50.0,
    name: str = "TEEKAY TANKERS LTD CL A",
) -> list[PeriodPosition]:
    """A block of managers all holding one security at the same size."""
    return [
        PeriodPosition(
            period=period,
            cik=cik,
            cusip=cusip,
            shares=shares,
            value=int(shares * price),
            issuer_name=name,
        )
        for cik in ciks
    ]


def ciks(start: int, count: int) -> list[str]:
    return [f"{start + i:010d}" for i in range(count)]


def estabrook_positions(fixture: str, period: date) -> list[PeriodPosition]:
    """Estabrook's own filing, reshaped into the detector's input record."""
    holdings = parse_infotable((FIXTURES / fixture).read_bytes())
    return [
        PeriodPosition(
            period=period,
            cik=ESTABROOK,
            cusip=h.cusip or "",
            shares=h.ssh_prnamt or 0,
            value=h.value_raw or 0,
            issuer_name=h.name_of_issuer,
        )
        for h in holdings
        if h.cusip and not h.is_option
    ]


def teekay_succession(confidence: float = 0.85) -> CusipSuccession:
    """The succession the market-wide detector actually produced for Teekay.

    Built here rather than detected, so the fixture test stays a test of the
    suppression and not a second copy of the detection test.
    """
    (found,) = detect_successions(
        cohort(Q3, TNK_OLD, ciks(1, 40)),
        cohort(Q4, TNK_NEW, ciks(1, 36) + ciks(500, 8), price=35.0),
    )
    assert found.confidence >= confidence
    return found


# --- the confirmed fixture -------------------------------------------------


def test_estabrook_traded_nothing_yet_a_cusip_keyed_diff_reports_an_exit_and_a_buy() -> None:
    """The trap itself, from the two real filings and nothing else.

    1,200 shares before, 1,200 shares after, one identifier. The fixture's own
    checksum records 16 exits and 5 new positions from this diff; the Teekay
    pair is one of each and both are false.
    """
    before = estabrook_positions("cusip-change_teekay_2024q3_infotable.xml", Q3)
    after = estabrook_positions("cusip-change_teekay_2024q4_infotable.xml", Q4)

    naive = diff_positions(before, after)
    assert naive.naive_exits == 16
    assert naive.naive_new == 5

    exited = {c.from_cusips[0] for c in naive.exits}
    entered = {c.to_cusips[0] for c in naive.new_positions}
    assert TNK_OLD in exited
    assert TNK_NEW in entered


def test_the_resolver_turns_that_pair_into_one_continued_position() -> None:
    before = estabrook_positions("cusip-change_teekay_2024q3_infotable.xml", Q3)
    after = estabrook_positions("cusip-change_teekay_2024q4_infotable.xml", Q4)
    resolver = build_resolver([teekay_succession()])

    report = diff_positions(before, after, resolver=resolver)

    # Exactly one exit and exactly one initiation suppressed; the other 15 and 4
    # are real and must survive untouched.
    assert len(report.exits) == 15
    assert len(report.new_positions) == 4
    assert report.suppressed_exits == 1
    assert report.suppressed_new == 1

    (teekay,) = report.suppressed
    assert teekay.status == CONTINUED
    assert teekay.cik == ESTABROOK
    assert teekay.from_cusips == (TNK_OLD,)
    assert teekay.to_cusips == (TNK_NEW,)
    assert teekay.from_shares == teekay.to_shares == 1_200
    assert teekay.share_delta == 0
    # Value moved on price alone: $58.25 -> $39.79 implied.
    assert (teekay.from_value, teekay.to_value) == (69_900, 47_748)
    assert teekay.identifier_changed


def test_the_suppressed_position_carries_the_evidence_for_the_claim() -> None:
    """A suppressed exit asserts a corporate action nobody filed with us. The
    reader staring at an unmoved position has to be able to see why."""
    before = estabrook_positions("cusip-change_teekay_2024q3_infotable.xml", Q3)
    after = estabrook_positions("cusip-change_teekay_2024q4_infotable.xml", Q4)
    report = diff_positions(before, after, resolver=build_resolver([teekay_succession()]))

    (teekay,) = report.suppressed
    reasons = "\n".join(teekay.evidence)
    assert "cross_manager_consensus" in reasons
    assert "share_continuity" in reasons
    assert "cins_prefix_change" in reasons
    assert teekay.succession is not None
    assert teekay.succession.evidence.cins_prefix_changed
    assert teekay.succession.evidence.shares_one_for_one


def test_every_other_holding_in_the_filing_is_untouched_by_the_rule() -> None:
    """The correction must be surgical: 348 of Estabrook's Q4 rows are ordinary
    positions and the entity keying must not disturb any of them."""
    before = estabrook_positions("cusip-change_teekay_2024q3_infotable.xml", Q3)
    after = estabrook_positions("cusip-change_teekay_2024q4_infotable.xml", Q4)
    resolver = build_resolver([teekay_succession()])

    naive = {c.entity_id: c for c in classify_changes(before, after)}
    fixed = {c.entity_id: c for c in classify_changes(before, after, resolver)}

    differing = {k for k in naive.keys() | fixed.keys() if naive.get(k) != fixed.get(k)}
    assert differing == {f"E:{TNK_OLD}", f"E:{TNK_NEW}"}


# --- detection from cross-manager consensus --------------------------------


def test_a_cohort_switching_in_lockstep_is_an_identity_change() -> None:
    """Forty managers replacing one identifier with another in the same quarter,
    at unchanged share counts, is a corporate action — no CUSIP-history vendor
    required."""
    before = cohort(Q3, TNK_OLD, ciks(1, 40), shares=1_200, price=58.25)
    after = cohort(Q4, TNK_NEW, ciks(1, 36) + ciks(900, 9), shares=1_200, price=39.79)

    (found,) = detect_successions(before, after)

    assert (found.old_cusip, found.new_cusip) == (TNK_OLD, TNK_NEW)
    assert (found.from_period, found.to_period) == (Q3, Q4)
    assert found.evidence.switching_managers == 36
    assert found.evidence.shares_one_for_one
    assert found.evidence.cins_prefix_changed
    assert found.evidence.check_digits_ok is True
    assert found.confidence >= MIN_CONFIDENCE
    assert found.issuer_base_changed


def test_one_manager_switching_is_noise_and_is_not_enough() -> None:
    """The whole rule rests on consensus. A single manager selling one security
    and buying another is the ordinary case, not a corporate action."""
    before = cohort(Q3, TNK_OLD, ciks(1, 40))
    after = cohort(Q4, TNK_NEW, ciks(1, 1) + ciks(900, 39))

    assert detect_successions(before, after) == ()


def test_stragglers_on_the_old_identifier_do_not_block_detection() -> None:
    """Cutovers are not clean. CIK 0000312069 filed 13F-HR/A amendments for
    period 2025-09-30 still carrying Y8565N300, a year after the event, and the
    real 2024Q4 data has three managers still on the old identifier."""
    before = cohort(Q3, TNK_OLD, ciks(1, 40))
    after = cohort(Q4, TNK_NEW, ciks(1, 34) + ciks(900, 6)) + cohort(Q4, TNK_OLD, ciks(35, 4))

    (found,) = detect_successions(before, after)
    assert found.evidence.straggler_holders == 4


def test_the_ninety_seven_percent_that_did_not_move_is_left_alone() -> None:
    """A quarter of real holdings contains thousands of securities that did not
    change identifier, and none of them may produce a succession."""
    stable = [
        p
        for i, c in enumerate((GOOG_C, "037833100", "594918104"))
        for p in cohort(Q3, c, ciks(1 + i * 100, 50), name=f"ISSUER {i}")
    ]
    stable_after = [
        p
        for i, c in enumerate((GOOG_C, "037833100", "594918104"))
        for p in cohort(Q4, c, ciks(1 + i * 100, 50), name=f"ISSUER {i}")
    ]
    before = cohort(Q3, TNK_OLD, ciks(1, 40)) + stable
    after = cohort(Q4, TNK_NEW, ciks(1, 36) + ciks(900, 9)) + stable_after

    found = detect_successions(before, after)
    assert [(s.old_cusip, s.new_cusip) for s in found] == [(TNK_OLD, TNK_NEW)]


# --- false positives that must survive the rule ----------------------------


def test_two_share_classes_of_one_issuer_are_never_merged() -> None:
    """ALPHABET 02079K107 and 02079K305 share a CUSIP-6 and a name and are held
    by the same managers. They are two tradeable lines, and merging them would
    show a manager holding "Alphabet" in a way that cannot be traded."""
    holders = ciks(1, 60)
    before = cohort(Q3, GOOG_C, holders, name="ALPHABET INC") + cohort(
        Q3, GOOGL_A, holders, name="ALPHABET INC CL A"
    )
    after = cohort(Q4, GOOG_C, holders, name="ALPHABET INC") + cohort(
        Q4, GOOGL_A, holders, name="ALPHABET INC CL A"
    )

    assert detect_successions(before, after) == ()


def test_coexistence_in_one_managers_book_disqualifies_a_candidate_successor() -> None:
    """One security renamed is never held twice at once. When the old and new
    identifiers turn up together in the same manager's book they are coexisting
    securities, and the otherwise-identical evidence must not be enough."""
    switchers = ciks(1, 30)
    before = cohort(Q3, GOOG_C, switchers, name="ALPHABET INC")
    after = cohort(Q4, GOOGL_A, switchers, name="ALPHABET INC")

    # Identical cohort, identical names, identical share counts: detected.
    (found,) = detect_successions(before, after)
    assert (found.old_cusip, found.new_cusip) == (GOOG_C, GOOGL_A)

    # Now let a dozen of them report both lines in the later period. Nothing
    # else changes, and the verdict flips.
    coexisting = after + cohort(Q4, GOOG_C, switchers[:12], name="ALPHABET INC")
    assert detect_successions(before, coexisting) == ()


def test_one_manager_leaving_while_another_arrives_is_not_a_succession() -> None:
    """Two disjoint cohorts. Every holder of A left and every holder of B is new,
    but not one manager did both, so there is no evidence of an identity."""
    before = cohort(Q3, TNK_OLD, ciks(1, 40))
    after = cohort(Q4, TNK_NEW, ciks(900, 40))

    assert detect_successions(before, after) == ()


def test_an_acquisition_does_not_rename_the_target_into_the_acquirer() -> None:
    """When a target is bought, its holders move to the acquirer's CUSIP — which
    already had a large holder base of its own. A successor must be genuinely
    new, or every takeover turns the target into the acquirer."""
    target, acquirer = "398501114", "18452B118"
    before = cohort(Q3, target, ciks(1, 40), name="TARGET CORP") + cohort(
        Q3, acquirer, ciks(500, 200), name="ACQUIRER INC"
    )
    after = cohort(Q4, acquirer, ciks(500, 200) + ciks(1, 34), name="ACQUIRER INC")

    assert detect_successions(before, after) == ()


def test_a_transcription_error_is_not_promoted_to_a_corporate_action() -> None:
    """A CUSIP that fails its own check digit (§8.7) is probably a typo, and the
    "succession" of a typo is a data-entry artefact. Halved rather than vetoed —
    the consensus behind it may still be real — but it must not clear the bar on
    otherwise borderline evidence."""
    typo = TNK_NEW[:8] + "0"  # same eight characters, wrong check digit
    before = cohort(Q3, TNK_OLD, ciks(1, 40))
    after = cohort(Q4, typo, ciks(1, 36) + ciks(900, 9))

    assert detect_successions(before, after) == ()


# --- every gate, one test each ---------------------------------------------
#
# Each of these is written so that exactly one gate decides it. The pattern is a
# pair of inputs either side of the threshold, or an input the default rejects
# and the same input accepted once the gate is relaxed through the keyword
# argument. Widening the constant makes the rejecting half pass; narrowing it
# makes the accepting half fail. A gate with no such test is not covered by
# anything, however many tests name it.


def test_a_minority_of_each_holder_base_switching_is_not_consensus() -> None:
    """MIN_OVERLAP_SHARE. Twelve managers of sixty is a fifth of each side —
    plenty of managers, but not the security moving. Everything else about this
    pair is perfect: identical names, identical share counts, a CINS prefix
    change, an unchanged aggregate value."""
    before = cohort(Q3, TNK_OLD, ciks(1, 60))
    after = cohort(Q4, TNK_NEW, ciks(1, 12) + ciks(900, 48))

    assert detect_successions(before, after) == ()

    # Only the overlap gate stands in the way: relax it and the same evidence is
    # accepted well clear of the confidence bar.
    (found,) = detect_successions(before, after, min_overlap=0.20)
    assert found.evidence.overlap_old == pytest.approx(0.20)
    assert found.confidence >= MIN_CONFIDENCE


def test_three_managers_making_the_same_swap_is_not_a_cohort() -> None:
    """MIN_SWITCHERS. Overlap is a share, so three of twelve holders clears the
    overlap gate outright; the count gate is what refuses to call three managers
    a market consensus."""
    before = cohort(Q3, TNK_OLD, ciks(1, 12))
    after = cohort(Q4, TNK_NEW, ciks(1, 3) + ciks(900, 9))

    assert detect_successions(before, after) == ()

    (found,) = detect_successions(before, after, min_switchers=3)
    assert found.evidence.switching_managers == 3
    assert found.confidence >= MIN_CONFIDENCE


def test_a_security_below_the_holder_floor_is_left_alone() -> None:
    """MIN_HOLDERS. Eight managers moving in perfect lockstep is a unanimous
    cohort and still not evidence — the documented cost of the rule, and the
    reason a micro-cap that reincorporates is silently missed rather than
    guessed at."""
    before = cohort(Q3, TNK_OLD, ciks(1, 8))
    after = cohort(Q4, TNK_NEW, ciks(1, 8))

    assert detect_successions(before, after) == ()

    (found,) = detect_successions(before, after, min_holders=8)
    assert found.evidence.overlap_old == 1.0
    assert found.confidence >= MIN_CONFIDENCE


def test_an_old_identifier_that_keeps_a_sixth_of_its_holders_did_not_go_anywhere() -> None:
    """MAX_STRAGGLER_SHARE, from both sides of it.

    Late filings and amendments keep a dead identifier alive for years, so a
    minority still on it cannot be disqualifying. A *majority* of what is left
    is a different claim: the old line is still trading."""
    before = cohort(Q3, TNK_OLD, ciks(1, 40))
    switched = cohort(Q4, TNK_NEW, ciks(1, 20) + ciks(900, 20))

    # 6 of 40 = 15.0%, exactly the tolerance.
    (found,) = detect_successions(before, switched + cohort(Q4, TNK_OLD, ciks(21, 6)))
    assert found.evidence.straggler_holders == 6

    # 7 of 40 = 17.5%. Nothing else about the pair changed.
    assert detect_successions(before, switched + cohort(Q4, TNK_OLD, ciks(21, 7))) == ()


def test_a_successor_that_already_had_a_holder_base_is_not_genuinely_new() -> None:
    """MAX_PRECURSOR_SHARE, from both sides of it. A few filers running ahead of
    the security master are ordinary; a successor that already carried a real
    holder base is a security in its own right that the old one merged into."""

    def scenario(precursors: int) -> list[PeriodPosition]:
        return cohort(Q3, TNK_OLD, ciks(1, 40)) + cohort(Q3, TNK_NEW, ciks(800, precursors))

    def landed(precursors: int) -> list[PeriodPosition]:
        return cohort(Q4, TNK_NEW, ciks(1, 20) + ciks(800, precursors) + ciks(900, 20))

    # 7 of 47 = 14.9%.
    (found,) = detect_successions(scenario(7), landed(7))
    assert found.evidence.precursor_holders == 7

    # 8 of 48 = 16.7%.
    assert detect_successions(scenario(8), landed(8)) == ()


def test_the_coexistence_veto_alone_rejects_a_pair_that_clears_every_other_gate() -> None:
    """MAX_COEXIST_SHARE, isolated.

    Both inputs here pass the vanished, emerged, switcher-count and overlap
    gates identically: one hundred holders of the old line, ninety of the new,
    fifty switchers, ten managers already on the new identifier in the earlier
    period. The *only* difference is who those ten are. Outsiders are precursors
    and harmless. The same ten drawn from the old line's own holders are holding
    both securities at once, which one security renamed cannot do."""
    old_holders = ciks(1, 100)
    landing = cohort(Q4, GOOGL_A, ciks(1, 50) + ciks(800, 40), name="ALPHABET INC")
    incumbent = cohort(Q3, GOOG_C, old_holders, name="ALPHABET INC")

    outsiders = incumbent + cohort(Q3, GOOGL_A, ciks(700, 10), name="ALPHABET INC")
    (found,) = detect_successions(outsiders, landing)
    assert found.evidence.precursor_holders == 10
    assert found.evidence.coexisting_holders == 0
    assert found.confidence >= MIN_CONFIDENCE

    both_lines = incumbent + cohort(Q3, GOOGL_A, old_holders[:10], name="ALPHABET INC")
    assert detect_successions(both_lines, landing) == ()


def test_two_candidate_successors_that_score_alike_are_both_refused() -> None:
    """AMBIGUITY_MARGIN — the mechanism the module offers against fund families.

    One identifier cannot have become two, so when the runner-up is this close
    the assignment is a coin flip and nothing is recorded. Both candidates score
    above the confidence bar; the margin is what refuses them."""
    third = "G8726X205"
    before = cohort(Q3, TNK_OLD, ciks(1, 40))
    into_b = cohort(Q4, TNK_NEW, ciks(1, 15) + ciks(900, 12))
    into_c = cohort(Q4, third, ciks(16, 14) + ciks(920, 12))

    # Scored on their own, each is a comfortable accept and they are within the
    # margin of one another.
    (b_alone,) = detect_successions(before, into_b)
    (c_alone,) = detect_successions(before, into_c)
    assert min(b_alone.confidence, c_alone.confidence) >= MIN_CONFIDENCE
    assert abs(b_alone.confidence - c_alone.confidence) < AMBIGUITY_MARGIN

    assert detect_successions(before, into_b + into_c) == ()

    # Without the margin the higher score simply wins and the loser is silently
    # discarded — which is exactly what must not happen to a fund shelf.
    (winner,) = detect_successions(before, into_b + into_c, ambiguity_margin=0.0)
    assert winner.new_cusip == TNK_NEW


def test_an_implausible_move_in_position_value_is_not_corroboration() -> None:
    """_value_score. This pair has consensus at the saturation floor, perfect
    share continuity and identical names, which is 0.60 — deliberately short of
    the bar. The value signal is the last 0.08, so it decides, and a seven-fold
    move in one quarter at unchanged share counts must not supply it."""
    switchers, newcomers = ciks(1, 10), ciks(900, 30)
    before = cohort(Q3, APPLE, ciks(1, 40), name="ONE ISSUER INC")

    plausible = cohort(Q4, MSFT, switchers + newcomers, price=55.0, name="ONE ISSUER INC")
    (found,) = detect_successions(before, plausible)
    assert found.evidence.value_ratio == pytest.approx(1.1)
    assert found.confidence >= MIN_CONFIDENCE

    implausible = cohort(Q4, MSFT, switchers + newcomers, price=350.0, name="ONE ISSUER INC")
    assert detect_successions(before, implausible) == ()


# --- the acquisition the holder-share test cannot see -----------------------


def _merger(*, exchange_ratio: float, acquirer_converts: bool) -> tuple[list, list]:
    """A target with a large holder base absorbed by a lightly held acquirer.

    The shape MAX_PRECURSOR_SHARE cannot judge: 200 target holders arriving at a
    25-holder successor make those 25 only 13% of the combined base, so the
    "genuinely new" test passes on a security that is not new at all.
    """
    target, successor = "398501114", "18452B118"
    arrivals = ciks(1, 170)
    incumbents = ciks(5000, 25)
    before = cohort(Q3, target, ciks(1, 200), shares=1_000, price=10.0, name="TARGET CORP") + (
        cohort(Q3, successor, incumbents, shares=1_000, price=25.0, name="ACQUIRER INC")
    )
    after = cohort(
        Q4,
        successor,
        arrivals,
        shares=round(1_000 * exchange_ratio),
        price=25.0,
        name="ACQUIRER INC",
    ) + cohort(
        Q4,
        successor,
        incumbents,
        shares=round(1_000 * exchange_ratio) if acquirer_converts else 1_000,
        price=25.0,
        name="ACQUIRER INC",
    )
    return before, after


def test_a_lightly_held_acquirer_does_not_absorb_the_targets_identity() -> None:
    """The holders who were already on the successor did not convert with the
    arrivals — they kept their share counts straight through an exchange that
    paid everybody else 0.4 — so the successor is a security of its own that the
    target merged into, not the target under a new number."""
    before, after = _merger(exchange_ratio=0.4, acquirer_converts=False)

    assert detect_successions(before, after) == ()


def test_the_holders_already_on_a_reissued_identifier_convert_like_everyone_else() -> None:
    """The other side of that test, so it cannot be satisfied by rejecting every
    successor that had prior holders. Same 200 arrivals, same 25 incumbents,
    same 0.4 ratio — but here the incumbents are early filers of a reissued
    identifier for one security, so the corporate action restates their share
    counts too, and the pair is accepted."""
    before, after = _merger(exchange_ratio=0.4, acquirer_converts=True)

    (found,) = detect_successions(before, after)
    assert found.evidence.carryover_holders == 25
    assert found.evidence.carryover_ratio == pytest.approx(0.4)
    assert found.evidence.conversion_factor == pytest.approx(0.4)


def test_a_merger_at_parity_into_a_lightly_held_acquirer_is_not_detectable() -> None:
    """A documented gap, pinned so it cannot change unnoticed.

    The ratio test above has no power at an exchange ratio of 1.0: converting
    and not converting produce the same share counts, so there is nothing left
    to tell a stock-for-stock merger from a rename. 13F carries no corporate
    action feed, and this is what that costs. The assertion is deliberately of
    the wrong answer."""
    before, after = _merger(exchange_ratio=1.0, acquirer_converts=False)

    (wrong,) = detect_successions(before, after)
    assert (wrong.old_cusip, wrong.new_cusip) == ("398501114", "18452B118")
    assert wrong.confidence == pytest.approx(0.78, abs=0.01)
    assert wrong.evidence.precursor_holders == 25  # 12.8% of the combined base


def test_two_unrelated_micro_caps_can_still_clear_the_bar_on_partial_credit() -> None:
    """The second documented gap, pinned. Also of the wrong answer.

    Nothing here agrees: the managers called the two identifiers different
    things, and their share counts scatter. What clears the bar is consensus at
    saturation plus a plausible value move plus fractional credit from two
    corroborators that individually agree almost not at all — 0.50 + 0.08 and
    change. On the real 2024Q3 -> 2024Q4 boundary that is exactly how the two
    known false positives got in, at 0.669 and 0.674.

    It cannot be closed by raising the bar or by demanding the issuer name
    corroborate in small cohorts: five *genuine* successions on the same
    boundary have zero name agreement, because a SPAC that completes its merger
    really does change its name (ACASTI PHARMA -> GRACE THERAPEUTICS,
    SWIFTMERGE -> ALEANNA, and three more). Every threshold that separates the
    two known-wrong pairs from those five separates them by under one switcher
    or under 0.01 of similarity, which is fitting the rule to the cases rather
    than to the phenomenon.
    """
    switchers = ciks(1, 8)
    before = cohort(Q3, APPLE, switchers + ciks(600, 7), name="ALPHA THERAPEUTICS INC")
    after = [
        PeriodPosition(Q4, cik, MSFT, 700 + 90 * i, 42_000, "OMEGA THERAPEUTICS INC")
        for i, cik in enumerate(switchers)
    ] + cohort(Q4, MSFT, ciks(700, 4), shares=1_100, price=55.0, name="OMEGA THERAPEUTICS INC")

    (wrong,) = detect_successions(before, after)
    assert wrong.evidence.switching_managers == 8
    assert wrong.evidence.name_agreement == 0.0
    assert wrong.evidence.share_ratio_agreement < 0.25
    # In by a hair, on nobody's corroboration in particular.
    assert MIN_CONFIDENCE <= wrong.confidence < MIN_CONFIDENCE + 0.03


# --- a CUSIP change caused by a split ---------------------------------------


def test_a_ten_for_one_split_that_changed_the_cusip_is_not_a_ten_times_purchase() -> None:
    """§8.5 and §8.6 meeting head on.

    Suppressing the exit and the buy without carrying the exchange ratio is
    worse than leaving them alone: an exit next to an initiation is visibly
    suspect, whereas one CONTINUED position reading +900% is not. LAM RESEARCH
    went 10-for-1 and moved 512807108 -> 512807306 in the same quarter."""
    before = cohort(Q3, LAM_OLD, ciks(1, 40), shares=1_000, price=800.0, name="LAM RESEARCH CORP")
    after = cohort(
        Q4,
        LAM_NEW,
        ciks(1, 36) + ciks(900, 8),
        shares=10_000,
        price=80.0,
        name="LAM RESEARCH CORP",
    )

    (found,) = detect_successions(before, after)
    assert found.evidence.conversion_factor == pytest.approx(10.0)
    assert found.evidence.conversion_agreement == 1.0
    assert found.share_factor == 10.0
    assert not found.evidence.shares_one_for_one
    assert "share_conversion" in "\n".join(found.reasons)

    resolver = build_resolver([found])
    holder = ciks(1, 1)[0]
    (unchanged,) = classify_changes(
        [PeriodPosition(Q3, holder, LAM_OLD, 1_000, 800_000, "LAM RESEARCH CORP")],
        [PeriodPosition(Q4, holder, LAM_NEW, 10_000, 800_000, "LAM RESEARCH CORP")],
        resolver,
    )
    assert unchanged.status == CONTINUED
    assert unchanged.split_adjusted
    assert unchanged.share_factor == 10.0
    # As filed on both sides, and no trade between them.
    assert (unchanged.from_shares, unchanged.to_shares) == (1_000, 10_000)
    assert unchanged.adjusted_from_shares == 10_000
    assert unchanged.share_delta == 0

    (bought,) = classify_changes(
        [PeriodPosition(Q3, holder, LAM_OLD, 1_000, 800_000, "LAM RESEARCH CORP")],
        [PeriodPosition(Q4, holder, LAM_NEW, 12_000, 960_000, "LAM RESEARCH CORP")],
        resolver,
    )
    assert bought.share_delta == 2_000  # the real purchase, not 11,000


def test_the_exchange_ratio_is_what_the_cohort_agrees_on_not_its_median() -> None:
    """A corporate action applies one factor to everybody, so the ratio is a
    mode. Here two thirds of the switchers also traded, all in the same
    direction, and the median lands at 9.05 — a number nobody was paid. The
    twelve managers who only converted agree on 10.0, and that is the factor
    the position diff has to use."""
    traded = [
        PeriodPosition(
            Q4, cik, LAM_NEW, round(1_000 * (5.0 + 0.3 * i)), 400_000, "LAM RESEARCH CORP"
        )
        for i, cik in enumerate(ciks(1, 16))
    ]
    converted = cohort(
        Q4, LAM_NEW, ciks(17, 12), shares=10_000, price=80.0, name="LAM RESEARCH CORP"
    )
    before = cohort(Q3, LAM_OLD, ciks(1, 40), shares=1_000, price=800.0, name="LAM RESEARCH CORP")

    (found,) = detect_successions(before, traded + converted)
    ratios = [p.shares / 1_000 for p in traded + converted]
    assert found.evidence.share_ratio == pytest.approx(statistics.median(ratios))
    assert found.evidence.share_ratio < 10.0
    assert found.evidence.conversion_factor == pytest.approx(10.0)
    assert found.evidence.conversion_agreement == pytest.approx(12 / 28)


def test_a_conversion_within_a_whisker_of_parity_does_not_restate_anything() -> None:
    """An exchange ratio of 1.007 — odd lots rounded, cash paid in lieu — is a
    one-for-one conversion, and the module already says so everywhere else. If
    the ratio were applied anyway it would multiply every unchanged position by
    1.007 and either invent a delta or, worse, absorb a real seven-share trade
    into the rounding. Inside the tolerance the factor snaps to exactly 1.0 and
    the share counts are compared as filed."""
    before = cohort(Q3, TNK_OLD, ciks(1, 40), shares=1_000)
    after = cohort(Q4, TNK_NEW, ciks(1, 30) + ciks(900, 10), shares=1_007)

    (found,) = detect_successions(before, after)
    assert found.evidence.conversion_factor == pytest.approx(1.007)
    assert found.evidence.shares_one_for_one
    assert found.share_factor == 1.0

    holder = ciks(1, 1)[0]
    (change,) = classify_changes(
        [PeriodPosition(Q3, holder, TNK_OLD, 1_000, 50_000, "TEEKAY TANKERS LTD CL A")],
        [PeriodPosition(Q4, holder, TNK_NEW, 1_007, 50_350, "TEEKAY TANKERS LTD CL A")],
        build_resolver([found]),
    )
    assert not change.split_adjusted
    assert change.adjusted_from_shares == 1_000
    assert change.share_delta == 7


def test_a_succession_nobody_agrees_a_ratio_on_leaves_share_counts_alone() -> None:
    """No two switchers on the same ratio is not an exchange ratio, and one
    manager's is not either. Rather than restate every position by a number a
    single filer's rounding produced, the succession records none and the diff
    reports the share counts as filed."""
    before = cohort(Q3, TNK_OLD, ciks(1, 40), shares=1_000)
    after = [
        PeriodPosition(Q4, cik, TNK_NEW, 1_000 + 100 * i, 50_000, "TEEKAY TANKERS LTD CL A")
        for i, cik in enumerate(ciks(1, 20))
    ] + cohort(Q4, TNK_NEW, ciks(900, 10))

    (found,) = detect_successions(before, after)
    assert found.evidence.conversion_factor is None
    assert found.evidence.conversion_agreement == 0.0
    assert found.share_factor == 1.0

    holder = ciks(1, 1)[0]
    (change,) = classify_changes(
        [PeriodPosition(Q3, holder, TNK_OLD, 1_000, 50_000, "TEEKAY TANKERS LTD CL A")],
        [PeriodPosition(Q4, holder, TNK_NEW, 1_500, 75_000, "TEEKAY TANKERS LTD CL A")],
        build_resolver([found]),
    )
    assert not change.split_adjusted
    assert change.share_delta == 500


# --- the resolver ----------------------------------------------------------


def test_every_identifier_a_security_ever_had_resolves_to_one_entity() -> None:
    resolver = build_resolver([teekay_succession()])

    assert resolver.entity_id(TNK_OLD) == resolver.entity_id(TNK_NEW)
    assert resolver.current(TNK_OLD) == TNK_NEW
    assert resolver.origin(TNK_NEW) == TNK_OLD
    assert resolver.chain(TNK_NEW) == (TNK_OLD, TNK_NEW)


def test_an_unknown_cusip_resolves_to_itself_so_the_whole_book_can_be_keyed() -> None:
    resolver = build_resolver([teekay_succession()])
    assert resolver.entity_id("037833100") == "E:037833100"
    assert resolver.chain("037833100") == ("037833100",)
    assert resolver.edge_between("037833100", TNK_NEW) is None


def test_a_security_that_changes_identifier_twice_keeps_one_entity_id() -> None:
    """Chains are the normal case over a few years: reincorporate, then reverse
    split. Each hop must extend the chain rather than start a new entity."""
    a, b, c = "Y8565N300", "G8726X106", "G8726X205"
    positions = (
        cohort(date(2024, 9, 30), a, ciks(1, 40))
        + cohort(date(2024, 12, 31), b, ciks(1, 38))
        + cohort(date(2025, 3, 31), c, ciks(1, 37))
    )
    successions = detect_successions_over_periods(positions)
    resolver = build_resolver(successions)

    assert len(successions) == 2
    assert resolver.chain(a) == (a, b, c)
    assert resolver.entity_id(a) == resolver.entity_id(b) == resolver.entity_id(c) == f"E:{a}"
    assert resolver.current(a) == c


def test_the_entity_id_survives_learning_about_a_later_change() -> None:
    """Ingesting another quarter appends successors. Keying on the earliest
    identifier means every id already handed out stays valid; keying on the
    current one would re-id the entity on every corporate action."""
    first = build_resolver([teekay_succession()])
    later = detect_successions(
        cohort(date(2025, 3, 31), TNK_NEW, ciks(1, 40)),
        cohort(date(2025, 6, 30), "G8726X205", ciks(1, 36) + ciks(900, 8)),
    )
    extended = build_resolver([teekay_succession(), *later])

    assert extended.entity_id(TNK_OLD) == first.entity_id(TNK_OLD)
    assert extended.entity_id("G8726X205") == first.entity_id(TNK_OLD)


class BoundedSuccessors(dict):
    """A successor map that fails a walk instead of letting it run forever.

    A timeout would make this test a race with the machine it runs on. Counting
    lookups makes the failure the thing being tested: a walk with no `seen`
    guard revisits nodes without bound, so it trips the ceiling, while a guarded
    one cannot look up more nodes than the map holds.
    """

    limit = 100

    def __init__(self, *args: object) -> None:
        super().__init__(*args)
        self.lookups = 0

    def get(self, key: object, default: object = None) -> object:
        self.lookups += 1
        if self.lookups > self.limit:
            raise AssertionError(f"walked {self.lookups} nodes in a {len(self)}-edge map")
        return super().get(key, default)


def cyclic_resolver() -> SuccessionResolver:
    """A -> B and B -> A, the shape build_resolver used to keep."""
    a_to_b = teekay_succession()
    b_to_a = replace(a_to_b, old_cusip=TNK_NEW, new_cusip=TNK_OLD, confidence=0.70)
    return SuccessionResolver(
        successions=(a_to_b, b_to_a),
        successor=BoundedSuccessors({TNK_OLD: a_to_b, TNK_NEW: b_to_a}),
        predecessor=BoundedSuccessors({TNK_NEW: a_to_b, TNK_OLD: b_to_a}),
    )


def test_a_cycle_in_the_stored_table_cannot_hang_a_walk() -> None:
    """A wrong answer is recoverable and a hang in a pipeline is not.

    classify_changes calls edge_between for every position whose CUSIP set moved,
    so one cycle in ref.cusip_succession — two boundaries that disagree about
    which way a pair went — would stall an entire diff rather than mis-report one
    position. Every walk here carries the same guard, including the two that
    return a number rather than a node."""
    resolver = cyclic_resolver()

    assert resolver.edge_between(TNK_OLD, "037833100") is None
    assert resolver.share_factor(TNK_OLD) == 1.0
    assert resolver.origin(TNK_OLD) in {TNK_OLD, TNK_NEW}
    assert resolver.current(TNK_OLD) in {TNK_OLD, TNK_NEW}
    assert len(resolver.chain(TNK_OLD)) <= 2


def test_a_cycle_is_broken_when_the_resolver_is_built_so_one_security_keeps_one_id() -> None:
    """Mutual agreement between the forward and backward maps is not enough:
    A -> B and B -> A agree with each other. A cycle has no earliest identifier,
    so origin() answers B for A and A for B, and the two identifiers of one
    security get two entity ids with nothing raised. Time runs one way; the
    weaker edge is the wrong one."""
    forward = teekay_succession()
    backward = replace(forward, old_cusip=TNK_NEW, new_cusip=TNK_OLD, confidence=0.70)

    resolver = build_resolver([forward, backward])

    assert resolver.entity_id(TNK_OLD) == resolver.entity_id(TNK_NEW) == f"E:{TNK_OLD}"
    assert resolver.chain(TNK_OLD) == (TNK_OLD, TNK_NEW)
    assert resolver.current(TNK_NEW) == TNK_NEW
    assert len(resolver.successions) == 1


def test_a_manager_reporting_both_identifiers_at_once_is_one_position() -> None:
    """A straggler restating an old quarter can file both. On the entity key
    those are one holding, not a position and a phantom."""
    resolver = build_resolver([teekay_succession()])
    before = [PeriodPosition(Q3, ESTABROOK, TNK_OLD, 1_200, 69_900, "TEEKAY TANKERS LTD")]
    after = [
        PeriodPosition(Q4, ESTABROOK, TNK_OLD, 200, 7_958, "TEEKAY TANKERS LTD"),
        PeriodPosition(Q4, ESTABROOK, TNK_NEW, 1_000, 39_790, "TEEKAY TANKERS LTD"),
    ]

    (change,) = classify_changes(before, after, resolver)
    assert change.status == CONTINUED
    assert change.to_cusips == (TNK_NEW, TNK_OLD)
    assert change.to_shares == 1_200
    assert change.share_delta == 0


# --- naive vs corrected diff ------------------------------------------------


def test_without_a_resolver_the_diff_is_the_broken_one_it_replaces() -> None:
    """The naive path is kept deliberately, so the correction can be measured
    rather than asserted."""
    before = [PeriodPosition(Q3, ESTABROOK, TNK_OLD, 1_200, 69_900, "TEEKAY TANKERS LTD")]
    after = [PeriodPosition(Q4, ESTABROOK, TNK_NEW, 1_200, 47_748, "TEEKAY TANKERS LTD")]

    statuses = sorted(c.status for c in classify_changes(before, after))
    assert statuses == [EXITED, NEW]


def test_two_quarters_on_one_side_of_the_diff_are_refused_rather_than_summed() -> None:
    """The validation detect_successions already had, on the path that produces
    the numbers people read. Handed two periods as `before`, the bucket sums a
    100-share position into 200 and then reports -100 as a sale, from a manager
    who did nothing. Silence here is worse than the exception."""
    two_quarters = [
        PeriodPosition(Q3, ESTABROOK, APPLE, 100, 20_000, "APPLE INC"),
        PeriodPosition(Q4, ESTABROOK, APPLE, 100, 21_000, "APPLE INC"),
    ]
    after = [PeriodPosition(Q4, ESTABROOK, APPLE, 100, 21_000, "APPLE INC")]

    with pytest.raises(ValueError, match="before must contain exactly one period"):
        classify_changes(two_quarters, after)
    with pytest.raises(ValueError, match="after must contain exactly one period"):
        classify_changes(after, two_quarters)
    with pytest.raises(ValueError, match="exactly one period"):
        diff_positions(two_quarters, after)


def test_a_real_exit_stays_an_exit() -> None:
    resolver = build_resolver([teekay_succession()])
    before = [PeriodPosition(Q3, ESTABROOK, "037833100", 5_000, 1_000_000, "APPLE INC")]

    (change,) = classify_changes(before, [], resolver)
    assert change.status == EXITED
    assert change.evidence == ()


def test_a_real_new_position_stays_new() -> None:
    resolver = build_resolver([teekay_succession()])
    after = [PeriodPosition(Q4, ESTABROOK, "037833100", 5_000, 1_000_000, "APPLE INC")]

    (change,) = classify_changes([], after, resolver)
    assert change.status == NEW
    assert change.succession is None


# --- ref.cusip_succession ---------------------------------------------------


def test_the_table_is_created_by_this_module_and_survives_a_second_call() -> None:
    con = connect_memory()
    create_succession_table(con)
    create_succession_table(con)

    schemas = {
        r[0] for r in con.execute("SELECT schema_name FROM information_schema.schemata").fetchall()
    }
    assert "ref" in schemas
    assert con.execute("SELECT count(*) FROM ref.cusip_succession").fetchone()[0] == 0


def test_a_stored_succession_round_trips_with_its_evidence_intact() -> None:
    con = connect_memory()
    original = teekay_succession()
    assert store_successions(con, [original]) == 1

    (loaded,) = load_successions(con)
    assert loaded.old_cusip == original.old_cusip
    assert loaded.new_cusip == original.new_cusip
    assert loaded.from_period == Q3
    assert loaded.to_period == Q4
    assert loaded.evidence == original.evidence
    assert loaded.reasons == original.reasons


def test_rewriting_the_same_boundary_replaces_rather_than_duplicates() -> None:
    """Layer 2 is rebuilt routinely — amendments keep arriving for months — so
    storing the same detection twice must not double the table."""
    con = connect_memory()
    succession = teekay_succession()
    store_successions(con, [succession])
    store_successions(con, [succession])

    assert con.execute("SELECT count(*) FROM ref.cusip_succession").fetchone()[0] == 1


def test_the_resolver_can_be_rebuilt_from_the_stored_table_alone() -> None:
    con = connect_memory()
    store_successions(con, [teekay_succession()])

    resolver = load_resolver(con)
    assert resolver.entity_id(TNK_NEW) == f"E:{TNK_OLD}"


def test_positions_load_from_a_layer_two_table_without_option_legs() -> None:
    """Option `value` is inconsistently premium or notional (§8.4), so an option
    row carries no information about whether a security was renamed."""
    con = connect_memory()
    # CREATE OR REPLACE so this stays a test of the column contract read_positions
    # depends on, whether or not the shared schema already declares the table.
    con.execute(
        "CREATE OR REPLACE TABLE norm.position (cik VARCHAR, period DATE, cusip VARCHAR, "
        "leg VARCHAR, shares BIGINT, value_usd HUGEINT, display_name VARCHAR)"
    )
    con.executemany(
        "INSERT INTO norm.position VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            [ESTABROOK, Q3, TNK_OLD, "EQUITY", 1_200, 69_900, "TEEKAY TANKERS LTD CL A"],
            [ESTABROOK, Q3, TNK_OLD, "CALL", 5_000, 250_000, "TEEKAY TANKERS LTD CL A"],
            [ESTABROOK, Q4, TNK_NEW, "EQUITY", 1_200, 47_748, "TEEKAY TANKERS LTD CL A"],
        ],
    )

    (position,) = read_positions(con, Q3)
    assert (position.cusip, position.shares, position.value) == (TNK_OLD, 1_200, 69_900)
    assert position.issuer_name == "TEEKAY TANKERS LTD CL A"


# --- against the real market ------------------------------------------------


BULK = Path(__file__).resolve().parents[1] / "data" / "bulk"
BULK_WINDOWS = {Q3: BULK / "01sep2024-30nov2024", Q4: BULK / "01dec2024-28feb2025"}

# These read local TSVs and touch no network, so they are *not* marked `network`:
# deselecting that marker is the documented way to run the suite offline, and it
# used to drop the only test that runs the detector against the real market,
# leaving nothing but synthetic cohorts and one two-filing fixture. They skip
# when the windows are not on disk, and FILINGSCOPE_SKIP_BULK_TESTS=1 opts out
# on a machine where reading a few hundred MB is not wanted.
requires_bulk = pytest.mark.skipif(
    not all(d.is_dir() for d in BULK_WINDOWS.values())
    or os.environ.get("FILINGSCOPE_SKIP_BULK_TESTS") == "1",
    reason=(
        "needs the 2024Q3/Q4 bulk windows on disk (fetch with "
        "bulk_13f.download_dataset), and FILINGSCOPE_SKIP_BULK_TESTS unset"
    ),
)


def bulk_positions(cusips: tuple[str, ...]) -> list[PeriodPosition]:
    """Every manager's position in these securities, from the datasets on disk.

    One row per manager per CUSIP: the latest filing for the period, sub-adviser
    lots summed, options excluded. Dates are DD-MON-YYYY strings in these files
    and sort lexicographically, so they are parsed rather than compared.
    """
    import duckdb

    con = duckdb.connect(":memory:")
    positions: list[PeriodPosition] = []
    for period, directory in BULK_WINDOWS.items():
        rows = con.execute(
            """
            WITH s AS (
                SELECT ACCESSION_NUMBER AS acc,
                       lpad(CAST(CIK AS VARCHAR), 10, '0') AS cik,
                       strptime(FILING_DATE, '%d-%b-%Y')::DATE AS filed
                FROM read_csv(?, delim='\t', header=true, all_varchar=true, quote='')
                WHERE upper(SUBMISSIONTYPE) IN ('13F-HR', '13F-HR/A')
                  AND strptime(PERIODOFREPORT, '%d-%b-%Y')::DATE = ?
            ), latest AS (
                SELECT acc, cik FROM (
                    SELECT *, row_number() OVER (
                        PARTITION BY cik ORDER BY filed DESC, acc DESC
                    ) AS rn FROM s
                ) WHERE rn = 1
            )
            SELECT l.cik, upper(trim(i.CUSIP)),
                   SUM(TRY_CAST(i.SSHPRNAMT AS BIGINT)),
                   SUM(TRY_CAST(i.VALUE AS BIGINT)),
                   any_value(i.NAMEOFISSUER)
            FROM read_csv(?, delim='\t', header=true, all_varchar=true, quote='') i
            JOIN latest l ON l.acc = i.ACCESSION_NUMBER
            WHERE upper(trim(i.CUSIP)) IN (SELECT unnest(?))
              AND coalesce(trim(i.PUTCALL), '') = ''
            GROUP BY 1, 2
            """,
            [
                str(directory / "SUBMISSION.tsv"),
                period,
                str(directory / "INFOTABLE.tsv"),
                list(cusips),
            ],
        ).fetchall()
        positions.extend(
            PeriodPosition(period, r[0], r[1], int(r[2] or 0), int(r[3] or 0), r[4]) for r in rows
        )
    return positions


@requires_bulk
def test_the_real_teekay_cohort_is_found_in_the_bulk_datasets() -> None:
    """The numbers this locks in came from the SEC's own quarterly datasets:
    157 managers on Y8565N300 at 2024-09-30, 195 on G8726X106 at 2024-12-31,
    114 of them the same manager."""
    positions = bulk_positions((TNK_OLD, TNK_NEW))

    before = [p for p in positions if p.period == Q3]
    after = [p for p in positions if p.period == Q4]
    (found,) = detect_successions(before, after)

    assert (found.old_cusip, found.new_cusip) == (TNK_OLD, TNK_NEW)
    assert found.evidence.holders_before == 157
    assert found.evidence.holders_after == 195
    assert found.evidence.switching_managers == 114
    assert found.evidence.straggler_holders == 3
    assert found.evidence.shares_one_for_one
    assert found.confidence == pytest.approx(0.848, abs=0.005)
    # A one-for-one conversion: the exchange ratio exists and is 1.0, so nothing
    # is restated and share_delta stays the plain difference.
    assert found.evidence.conversion_factor == pytest.approx(1.0, abs=0.02)
    assert found.share_factor == 1.0

    # Estabrook is in that cohort, and resolves to CONTINUED.
    resolver = build_resolver([found])
    (estabrook,) = [
        c
        for c in classify_changes(before, after, resolver)
        if c.cik == ESTABROOK  # 1,200 shares in all nine quarters
    ]
    assert estabrook.status == CONTINUED
    assert estabrook.from_shares == estabrook.to_shares == 1_200
    assert not estabrook.split_adjusted
    assert estabrook.share_delta == 0


@requires_bulk
def test_the_real_lam_research_split_is_not_read_as_the_market_buying_ten_times() -> None:
    """The interaction of §8.5 and §8.6 on the market that produced it.

    LAM RESEARCH split 10-for-1 on 2024-10-03 and its CUSIP moved with the
    split, so this is a real succession *and* a real split at the same boundary.
    Of the 994 managers who held it either side, exactly one reported an
    unchanged raw share count; restating the earlier side by the exchange ratio
    the cohort agrees on puts 122 of them at a delta of zero, where they belong,
    and turns an aggregate +816.6m phantom purchase into +20.3m of real
    buying."""
    positions = bulk_positions((LAM_OLD, LAM_NEW))
    before = [p for p in positions if p.period == Q3]
    after = [p for p in positions if p.period == Q4]

    (found,) = detect_successions(before, after)
    assert (found.old_cusip, found.new_cusip) == (LAM_OLD, LAM_NEW)
    assert found.evidence.holders_before == 1_301
    assert found.evidence.holders_after == 1_545
    assert found.evidence.switching_managers == 994
    assert not found.evidence.shares_one_for_one
    assert found.evidence.conversion_factor == pytest.approx(10.0)
    assert found.share_factor == 10.0

    changes = classify_changes(before, after, build_resolver([found]))
    switched = [c for c in changes if c.status == CONTINUED and c.split_adjusted]
    assert len(switched) == 994
    assert sum(1 for c in switched if c.to_shares == c.from_shares) == 1
    assert sum(1 for c in switched if c.share_delta == 0) == 122
    assert sum(c.to_shares - c.from_shares for c in switched) == 816_641_183
    assert sum(c.share_delta for c in switched) == 20_261_729


def test_the_carryover_veto_rejects_a_promiscuous_new_identifier() -> None:
    """A newly listed CUSIP pairs with almost any delisted one on overlap alone.

    Measured across three real boundaries, the carryover veto fires on 16, 9 and
    7 candidates and **none of the 32 has a matching issuer name** — they are
    cross-pairings like GUESS INC -> ATAIBECKLEY INC, or LAM RESEARCH CORP ->
    BLACKROCK INC at 808 switchers. The sharpest case is that last one: LAM
    RESEARCH genuinely did reissue that quarter, and the guard still rejects
    BLACKROCK as its successor.

    A known-issues entry proposed softening this to a confidence penalty on the
    theory that it caused false negatives. It does not; it prevents false
    positives, and `AMBIGUITY_MARGIN` means one spurious candidate scoring near
    a real one suppresses both. This pins the veto so that theory cannot be
    acted on without the test failing first.
    """
    old, new = "398501114", "18452B118"
    switchers = ciks(1, 90)
    incumbents = ciks(500, 40)  # already hold `new`, on their own basis

    before = cohort(Q3, old, switchers, name="DELISTED TARGET INC") + cohort(
        Q3, new, incumbents, name="UNRELATED NEWCO INC"
    )
    # Switchers convert 2-for-1; the incumbents do not move at all, which is the
    # signature of two different securities rather than one reissued.
    after = cohort(Q4, new, switchers, name="UNRELATED NEWCO INC", shares=200) + cohort(
        Q4, new, incumbents, name="UNRELATED NEWCO INC"
    )

    found = detect_successions(before, after)
    assert not [s for s in found if s.old_cusip == old and s.new_cusip == new], (
        "a cohort that did not convert with the switchers means these are two "
        "securities, not one renamed"
    )


def test_a_shared_issuer_base_is_credited_as_structural_evidence() -> None:
    """CUSIP 1-6 *is* the issuer; only 7-8 identify the issue.

    Two identifiers sharing that base are two securities of one company -- a
    reverse split or a new class -- which is a structural fact rather than a
    heuristic like a name or a holder overlap. Measured across eight boundaries:
    where the base matches the issuer name also matches 98.4% of the time,
    against 47.8% where it differs.
    """
    old, new = "74754R202", "74754R301"
    switchers = ciks(1, 12)
    before = cohort(Q3, old, switchers, name="QUALIGEN THERAPEUTICS INC")
    after = cohort(Q4, new, switchers, name="QUALIGEN THERAPEUTICS INC")

    found = detect_successions(before, after)
    match = [s for s in found if s.old_cusip == old and s.new_cusip == new]
    assert match, "a same-issuer reissue must be detectable"
    assert match[0].evidence  # scored, not merely matched


def test_the_issuer_base_carries_a_rename_that_the_name_cannot() -> None:
    """The additions this bonus buys that nothing else would.

    VIRIOS THERAPEUTICS -> DOGWOOD THERAPEUTICS and PINEAPPLE ENERGY ->
    SUNATION ENERGY are real successions under an unchanged issuer base, where
    the company simply renamed itself. Name similarity is 0.72 and 0.58, so
    every name-based signal argues against them; the shared CUSIP6 is what
    makes them recoverable.

    Deliberately shaped so the bonus *decides* it: thinned consensus plus
    disagreeing names put the pair below MIN_CONFIDENCE without it. An earlier
    version of this test used a clean cohort, scored 0.85 either way, and let
    both mutants of the bonus survive -- it asserted nothing.
    """
    old, new = "92829J104", "92829J203"
    switchers = ciks(1, 12)
    before = cohort(Q3, old, switchers + ciks(500, 32), name="VIRIOS THERAPEUTICS INC")
    after = cohort(Q4, new, switchers, name="DOGWOOD THERAPEUTICS INC") + cohort(
        Q4, new, ciks(900, 18), name="DOGWOOD THERAPEUTICS INC"
    )

    found = detect_successions(before, after)
    assert [s for s in found if s.old_cusip == old and s.new_cusip == new], (
        "an unchanged issuer base should survive a changed issuer name"
    )


def test_a_de_spac_earns_no_issuer_bonus() -> None:
    """A blank-cheque company merging into a target genuinely changes issuer.

    The bases differ, so the bonus must not apply. Scored twice over identical
    cohorts -- once across an issuer boundary, once within one -- so the
    difference isolates the bonus.

    An earlier version asserted only that two string literals had different
    six-character prefixes, which is true regardless of what `_score_pair` does
    and would have survived changing the comparison to `old[:4]` or deleting
    the guard outright.
    """
    switchers = ciks(1, 14)
    # SWIFTMERGE -> ALEANNA, a real de-SPAC from the 2024Q3->Q4 boundary.
    spac_old, spac_new = "G63836111", "01444V111"
    assert spac_old[:6] != spac_new[:6]

    de_spac = detect_successions(
        cohort(Q3, spac_old, switchers, name="SWIFTMERGE ACQUISITION CORP"),
        cohort(Q4, spac_new, switchers, name="ALEANNA INC"),
    )
    # The same evidence, but within one issuer base.
    reissue = detect_successions(
        cohort(Q3, "01444V103", switchers, name="SWIFTMERGE ACQUISITION CORP"),
        cohort(Q4, spac_new, switchers, name="ALEANNA INC"),
    )
    got = [s for s in de_spac if s.new_cusip == spac_new]
    ref = [s for s in reissue if s.new_cusip == spac_new]
    assert got and ref, "both shapes should score"
    assert ref[0].confidence > got[0].confidence, "only the same-issuer pair may collect the bonus"


def test_a_transcription_typo_does_not_collect_the_issuer_bonus() -> None:
    """A mis-keyed check digit leaves characters 1-6 intact.

    So `same_issuer` is True for essentially every typo pair, and if the bonus
    is merely scaled by the bad-check-digit penalty the result is
    `(base + 0.10) * 0.5 = base*0.5 + 0.05` -- a net *lift* on exactly the class
    §8.7 exists to discount. The bonus is withdrawn before the penalty instead.
    """
    from filingscope.normalize.identifiers import BONUS_SAME_ISSUER, has_valid_check_digit

    good, typo = "037833100", "037833108"
    assert good[:6] == typo[:6], "a typo keeps the issuer base"
    assert has_valid_check_digit(good) is True
    assert has_valid_check_digit(typo) is False

    switchers = ciks(1, 14)
    before = cohort(Q3, good, switchers, name="APPLE INC")
    after = cohort(Q4, typo, switchers, name="APPLE INC")
    found = [s for s in detect_successions(before, after) if s.new_cusip == typo]
    if found:
        # If it still clears the gate, it must not have been *helped* there.
        clean = cohort(Q4, "037833209", switchers, name="APPLE INC")
        ref = [s for s in detect_successions(before, clean) if s.new_cusip == "037833209"]
        assert found[0].confidence < ref[0].confidence, (
            "a bad check digit must score below a clean one, not be lifted toward it"
        )
    assert BONUS_SAME_ISSUER > 0


def test_evidence_survives_a_store_and_load_round_trip() -> None:
    """Every evidence field must come back on the field it went out on.

    `store_successions` writes a positional column list and `load_successions`
    reads positional indices, so inserting a column shifts everything after it.
    Adding `same_issuer_base` did exactly that and silently aliased
    `check_digits_ok` onto it; nothing caught it because no test compared a
    stored succession with the one that was loaded back.
    """
    import duckdb

    from filingscope.normalize.identifiers import (
        load_successions,
        store_successions,
    )

    switchers = ciks(1, 14)
    found = detect_successions(
        cohort(Q3, "74754R202", switchers, name="QUALIGEN THERAPEUTICS INC"),
        cohort(Q4, "74754R301", switchers, name="QUALIGEN THERAPEUTICS INC"),
    )
    assert found, "fixture should produce a succession to round-trip"

    con = duckdb.connect(":memory:")
    store_successions(con, found)
    back = load_successions(con)

    assert len(back) == len(found)
    a, b = found[0], back[0]
    assert a.old_cusip == b.old_cusip and a.new_cusip == b.new_cusip
    assert a.confidence == pytest.approx(b.confidence)
    for field in (
        "same_issuer_base",
        "cins_prefix_changed",
        "check_digits_ok",
        "shares_one_for_one",
        "switching_managers",
        "carryover_holders",
        "carryover_ratio",
    ):
        assert getattr(a.evidence, field) == getattr(b.evidence, field), field
    assert b.evidence.same_issuer_base is True, "74754R202 and 74754R301 share an issuer"


def test_loading_successions_never_writes() -> None:
    """A reader must not need DDL rights.

    `load_calendar` in `splits.py` documents this: the shared store is opened
    read-only by most consumers, and DDL fails there even for `IF NOT EXISTS`.
    `load_successions` had the opposite behaviour and called
    `create_succession_table` first, so a read-only caller got an
    InvalidInputException where an empty result was the right answer.
    """
    import duckdb

    from filingscope.normalize.identifiers import load_successions

    unscanned = duckdb.connect(":memory:")
    assert load_successions(unscanned) == ()
    # And it did not conjure the table into existence on the way past.
    present = unscanned.execute(
        "SELECT count(*) FROM duckdb_tables() WHERE table_name = 'cusip_succession'"
    ).fetchone()[0]
    assert present == 0, "a read path must not create the table it reads"


def _competing() -> tuple[list, list]:
    """One successor, two predecessors: one same-issuer, one not.

    Shaped to the real 2024Q3->Q4 case rather than to convenience. QUALIGEN
    reverse-split 74754R202 -> 74754R301 while SEELOS (81577F406) delisted into
    the same quarter, and the cross-issuer pair *outscored* the true one by
    0.0114 -- inside AMBIGUITY_MARGIN, so both were suppressed and a real
    corporate action was lost.

    The numbers matter: a clean fixture gives the true pair 1.0000 against
    0.8400, a 0.16 gap that the tie-break never touches, and every mutant of it
    survives. Here the false pair leads 0.8400 to 0.8300, so the tie-break is
    what decides the outcome.
    """
    successor, true_old, false_old = "74754R301", "74754R202", "81577F406"
    true_switchers, false_switchers = ciks(1, 9), ciks(100, 11)
    before = cohort(
        Q3, true_old, true_switchers + ciks(700, 21), name="QUALIGEN THERAPEUTICS INC"
    ) + cohort(Q3, false_old, false_switchers + ciks(800, 3), name="SEELOS THERAPEUTICS INC")
    after = cohort(
        Q4, successor, true_switchers + false_switchers, name="QUALIGEN THERAPEUTICS INC"
    )
    return before, after


def test_a_same_issuer_candidate_wins_a_tie_against_a_cross_issuer_one() -> None:
    """CUSIP 1-6 is the issuer, so within the noise margin it decides.

    Two candidates inside `AMBIGUITY_MARGIN` are indistinguishable on score by
    definition. One of them reissuing its own identifier while the other is a
    different company that merely shares holders is not a close call.
    """
    before, after = _competing()
    found = detect_successions(before, after)
    picked = [s for s in found if s.new_cusip == "74754R301"]

    assert picked, "the tie must be resolved, not abandoned"
    assert picked[0].old_cusip == "74754R202", "the same-issuer predecessor is the answer"
    assert picked[0].evidence.same_issuer_base is True


def test_the_tie_break_does_not_overtake_a_clearly_better_rival() -> None:
    """The bump is exactly one margin: enough inside it, never enough outside.

    A same-issuer candidate that is genuinely worse must still lose, or the rule
    stops being a tie-break and becomes a thumb on the scale.
    """
    successor, weak_same, strong_cross = "74754R301", "74754R202", "81577F406"
    before = cohort(Q3, weak_same, ciks(1, 8) + ciks(700, 60), name="QUALIGEN INC") + cohort(
        Q3, strong_cross, ciks(100, 20), name="SEELOS THERAPEUTICS INC"
    )
    after = cohort(Q4, successor, ciks(1, 8) + ciks(100, 20), name="SEELOS THERAPEUTICS INC")

    found = detect_successions(before, after)
    picked = [s for s in found if s.new_cusip == successor]
    if picked:
        assert picked[0].old_cusip == strong_cross, (
            "a same-issuer candidate outside the margin must not be promoted"
        )


def test_the_tie_break_needs_exactly_one_same_issuer_candidate() -> None:
    """Several means the choice is between securities of one issuer.

    That is exactly what `AMBIGUITY_MARGIN` exists for -- a fund family moving
    its whole shelf, where the pairing genuinely is not identifiable from
    holdings -- so the tie-break must stay out of it and let both be refused.

    `min_confidence` is lowered deliberately. Two predecessors merging into one
    successor split its holder base between them, so at the production threshold
    neither candidate clears the gate and this assertion would hold for the
    wrong reason: rejected on score, with the guard never consulted.
    """
    successor = "25461A101"
    left, right = ciks(1, 14), ciks(100, 14)
    before = cohort(Q3, "25461A200", left, name="DIREXION SHARES ETF TRUST") + cohort(
        Q3, "25461A309", right, name="DIREXION SHARES ETF TRUST"
    )
    after = cohort(Q4, successor, left + right, name="DIREXION SHARES ETF TRUST")

    found = detect_successions(before, after, min_confidence=0.3)
    assert not [s for s in found if s.new_cusip == successor], (
        "two same-issuer candidates are still a coin flip; promoting either is a guess"
    )
