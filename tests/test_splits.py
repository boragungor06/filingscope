"""§8.6 — split detection and split-adjusted deltas.

The population scenarios are shaped like the real 2024-03-31 -> 2024-06-30
boundary: a split leaves a spike of holders on the factor and almost nobody on
"unchanged", while a quarter of ordinary buying leaves the spike at 1.0. The
SoftBank/NVIDIA filings are the real thing, parsed from the saved fixtures.
"""

from __future__ import annotations

import json
import time
from datetime import date
from fractions import Fraction
from functools import lru_cache
from pathlib import Path

import duckdb
import pytest

from filingscope.derive.deltas import MIN_SPLIT_CONFIDENCE
from filingscope.normalize import splits
from filingscope.normalize.splits import (
    ADDED,
    EXITED,
    HELD,
    MAX_OLD_BASIS_SHARE,
    NEW,
    NO_ACTION,
    REVERSE_SPLIT,
    SPLIT,
    TRIMMED,
    CorporateAction,
    HolderPair,
    HolderPosition,
    SplitCalendar,
    SplitEvidence,
    classify_delta,
    ensure_tables,
    infer_split,
    load_calendar,
    pair_boundary,
    pair_positions,
    positions_from_holdings,
    record_actions,
    record_scan,
    scan_boundary,
    simple_ratio_candidates,
    snap_to_simple_ratio,
)
from filingscope.parse.infotable import parse_infotable
from filingscope.parse.models import Holding
from filingscope.store.db import connect_memory

FIXTURES = Path(__file__).parent / "fixtures"
BULK = Path(__file__).resolve().parents[1] / "data" / "bulk"

Q1, Q2 = date(2024, 3, 31), date(2024, 6, 30)
NVDA = "67066G104"
SOFTBANK_CIK = "0001065521"

# From tests/fixtures/split-nvda_meta.json — the confirmed numbers.
SOFTBANK_NVDA_BEFORE = 1_051_232
SOFTBANK_NVDA_AFTER = 10_512_320


# ---------------------------------------------------------------------------
# Synthetic populations
# ---------------------------------------------------------------------------


def _population(
    ratio: float,
    *,
    holders: int = 200,
    price_before: float = 900.0,
    price_move: float = 1.2,
    value_scales_with_shares: bool = False,
    traded_share: float = 0.0,
    base_shares: int = 100_000,
) -> list[HolderPair]:
    """A cross-section of managers holding one security across a boundary.

    `ratio` is what each manager's raw share count does. In a split the value
    column does not follow it — the price divides by the same factor — which is
    what `value_scales_with_shares` switches off to build the false-positive
    case: managers who genuinely bought more.
    """
    price_after = price_before * price_move
    if not value_scales_with_shares:
        price_after /= ratio

    pairs: list[HolderPair] = []
    traded = int(holders * traded_share)
    for i in range(holders):
        shares_before = base_shares + i * 137
        # A slice of the population also traded during the quarter, which is what
        # blurs a real boundary: exact multiples are the minority even for NVDA.
        drift = 1.0 + (0.03 * ((i % 7) - 3)) if i < traded else 1.0
        shares_after = shares_before * ratio * drift
        pairs.append(
            HolderPair(
                cik=f"{i:010d}",
                cusip=NVDA,
                shares_before=shares_before,
                shares_after=shares_after,
                value_before=shares_before * price_before,
                value_after=shares_after * price_after,
            )
        )
    return pairs


def _infer(pairs: list[HolderPair], **kwargs: object) -> CorporateAction:
    return infer_split(pairs, cusip=NVDA, period_before=Q1, period_after=Q2, **kwargs)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# The candidate ratio space
# ---------------------------------------------------------------------------


def test_candidate_ratios_are_generated_not_listed() -> None:
    candidates = simple_ratio_candidates()
    for ratio in (Fraction(10), Fraction(50), Fraction(3, 2), Fraction(1, 30), Fraction(6, 5)):
        assert ratio in candidates
    assert Fraction(1) not in candidates  # 1:1 is not a corporate action
    assert Fraction(149, 99) not in candidates  # nor is a quarter of accumulation


def test_a_median_ratio_snaps_to_the_ratio_a_board_would_declare() -> None:
    # 5/151 is nearer to this real median (CUSIP 654110105) than 1/30 is, and is
    # not a ratio any issuer has ever declared.
    assert snap_to_simple_ratio(0.03314285714285714) == Fraction(1, 30)
    assert snap_to_simple_ratio(10.00381679389313) == Fraction(10)
    assert snap_to_simple_ratio(1.50426) == Fraction(3, 2)


def test_a_ratio_no_issuer_would_declare_snaps_to_nothing() -> None:
    assert snap_to_simple_ratio(1.07) is None
    assert snap_to_simple_ratio(0.0) is None
    assert snap_to_simple_ratio(float("nan")) is None


@pytest.mark.parametrize(
    ("median", "expected"),
    [
        (1 / 50, Fraction(1, 50)),  # 1-for-50 reverse, not 1/49
        (60.0, Fraction(60)),  # not 59
        (75.0, Fraction(75)),  # not 74
        (100.0, Fraction(100)),  # not 99
        (150.0, Fraction(150)),  # not 148
        (200.0, Fraction(200)),  # not 197
        (1 / 151, Fraction(1, 151)),  # not 1/148 — the docstring's own example
        (49.75, Fraction(50)),  # a real median: some holders trimmed on top
    ],
)
def test_a_large_factor_is_not_shaved_down_to_the_next_integer(
    median: float, expected: Fraction
) -> None:
    """Ranking purely on numerator + denominator gets large factors wrong.

    Every candidate near a large N has a neighbour one integer smaller sitting
    inside the +/-2% window, and it always wins on "fewest total sides". A
    1-for-50 reverse split then reports as 1-for-49: a 2% error in `adjust()`,
    a wrong label, and an exact-multiple share that collapses to zero while the
    action is still reported as detected. Distressed micro-caps do 1-for-50 and
    1-for-100 routinely, so this is a wrong answer on ordinary filings.
    """
    assert snap_to_simple_ratio(median) == expected


def test_fit_and_simplicity_are_both_load_bearing_when_ranking_candidates() -> None:
    # Nearest alone is wrong: 5/151 fits this real median (CUSIP 654110105)
    # better than 1/30 does, and no issuer has ever declared it.
    real_median = 0.03314285714285714
    assert snap_to_simple_ratio(real_median) == Fraction(1, 30)
    assert snap_to_simple_ratio(real_median, simplicity_weight=0.0) == Fraction(5, 151)
    # Simplest alone is wrong: charge complexity hard enough and an exact
    # 100-for-1 gives way to 99, which is what the +/-2% window always contains.
    assert snap_to_simple_ratio(100.0) == Fraction(100)
    assert snap_to_simple_ratio(100.0, simplicity_weight=100.0) == Fraction(99)


def test_the_stock_dividends_a_board_declares_are_in_the_candidate_space() -> None:
    # §8.6 defect: a shape filter of "one side <= 5" excludes every stock
    # dividend below 20%, so a 10% dividend was classified as ADDED for every
    # holder of every US bank and REIT that declared one.
    candidates = simple_ratio_candidates()
    for ratio in (Fraction(11, 10), Fraction(9, 8), Fraction(6, 5), Fraction(5, 4)):
        assert ratio in candidates
    assert snap_to_simple_ratio(1.1) == Fraction(11, 10)
    assert snap_to_simple_ratio(1.125) == Fraction(9, 8)
    # Forward only. A 10/11 "reverse dividend" is not a corporate action, and
    # admitting it would let an ordinary quarter of trimming snap onto a ratio.
    assert Fraction(10, 11) not in candidates
    assert snap_to_simple_ratio(0.909) is None


def test_a_five_percent_stock_dividend_is_a_declared_blind_spot() -> None:
    """Known decline, not a wrong answer — see the module docstring.

    21/20 would claim every median from 1.029 to 1.071 at the +/-2% snap
    tolerance, which is what an ordinary quarter of accumulation looks like.
    Buying 5% dividends at that price would cost far more than it returns, so
    the module declines and says which class of action it is missing.
    """
    assert snap_to_simple_ratio(1.05) is None
    action = _infer(_population(1.05, holders=200))
    assert action.action_type == NO_ACTION
    assert action.method == "no-simple-factor"


# ---------------------------------------------------------------------------
# Consensus detection
# ---------------------------------------------------------------------------


def test_two_hundred_managers_reporting_the_same_tenfold_jump_is_a_split() -> None:
    action = _infer(_population(10.0, traded_share=0.4))

    assert action.action_type == SPLIT
    assert (action.numerator, action.denominator) == (10, 1)
    assert action.label == "10-for-1"
    assert action.method == "cross-manager-consensus"
    assert action.confidence > 0.8
    assert action.evidence.unchanged_share == 0.0


def test_one_manager_alone_cannot_prove_a_split() -> None:
    # The same 10x, from a single filer. Could be a purchase; nothing here says
    # otherwise, and the answer must be "not enough evidence", not "no split".
    action = _infer(_population(10.0, holders=1))

    assert action.action_type == NO_ACTION
    assert action.method == "insufficient-holders"
    assert action.evidence.holders == 1


def test_a_coordinated_buying_wave_is_not_a_split_because_value_scaled_with_shares() -> None:
    # 200 managers each doubling their position while the price stays put: the
    # share ratios cluster exactly as hard as a real 2-for-1 would. Only the
    # value column separates the two cases.
    action = _infer(_population(2.0, value_scales_with_shares=True, price_move=1.05))

    assert action.action_type == NO_ACTION
    assert action.method == "price-control-rejected"
    assert action.evidence.support_share > 0.9  # the consensus gate passed
    assert action.evidence.median_price_ratio == pytest.approx(1.05, rel=1e-6)
    assert "implied_price_did_not_divide_by_2" in action.flags[0]


def test_a_reverse_split_is_a_factor_below_one() -> None:
    action = _infer(_population(0.1, price_before=0.40, price_move=0.5, traded_share=0.3))

    assert action.action_type == REVERSE_SPLIT
    assert action.ratio == Fraction(1, 10)
    assert action.label == "1-for-10"
    assert action.adjust(3_000_000) == 300_000


def test_a_three_for_two_split_is_detected_as_a_fractional_factor() -> None:
    action = _infer(_population(1.5, traded_share=0.3))

    assert action.action_type == SPLIT
    assert action.ratio == Fraction(3, 2)
    assert action.adjust(1_000) == 1_500


def test_a_split_the_value_column_cannot_see_is_left_undecided() -> None:
    """A known blind spot, asserted so it stays known.

    A 3-for-2 in a quarter when the split-adjusted price also rose 50% leaves the
    implied price exactly where it started. "Everyone bought 50% more at a flat
    price" and "the issuer split 3-for-2 into a 50% rally" are then the same two
    columns of numbers, and the detector declines rather than guessing. Missing a
    split overstates buying for one security; inventing one erases real trades
    for every holder of it.
    """
    action = _infer(_population(1.5, price_move=1.5, traded_share=0.2))

    assert action.action_type == NO_ACTION
    assert action.method == "price-control-rejected"
    assert action.evidence.median_price_ratio == pytest.approx(1.0)


def test_a_negative_verdict_still_reports_what_was_seen() -> None:
    # "We looked and found nothing" has to be checkable, so the evidence record
    # is populated whether or not the answer is yes.
    action = _infer(_population(10.0, holders=3))

    assert action.method == "insufficient-holders"
    assert action.evidence.holders == 3
    assert action.evidence.median_share_ratio == pytest.approx(10.0)
    assert action.evidence.median_price_ratio == pytest.approx(0.12)


def test_a_quarter_where_nothing_happened_yields_no_action() -> None:
    action = _infer(_population(1.0, price_move=1.4, traded_share=0.5))

    assert action.action_type == NO_ACTION
    assert action.method == "no-consensus"
    assert not action.detected
    assert action.factor == 1.0


def test_managers_drifting_apart_do_not_add_up_to_a_corporate_action() -> None:
    # Every manager's ratio is different — the shape of ordinary trading. The
    # median may land near something simple; the cluster around it never does.
    pairs = [
        HolderPair(
            cik=f"{i:010d}",
            cusip=NVDA,
            shares_before=100_000,
            shares_after=100_000 * (1.2 + 0.02 * i),
            value_before=100_000 * 50.0,
            value_after=100_000 * (1.2 + 0.02 * i) * 52.0,
        )
        for i in range(60)
    ]
    action = infer_split(pairs, period_before=Q1, period_after=Q2)

    assert action.action_type == NO_ACTION
    assert action.method in ("consensus-too-weak", "no-simple-factor")


def test_a_split_hidden_among_managers_who_also_traded_is_still_found() -> None:
    action = _infer(_population(4.0, holders=120, traded_share=0.8))

    assert action.action_type == SPLIT
    assert action.ratio == Fraction(4)
    # Most of the population traded on top of the split, so exact multiples are
    # a minority. The verdict must not depend on them.
    assert action.evidence.exact_multiple_share < 0.5


def test_a_thin_consensus_says_so_instead_of_pretending_to_be_certain() -> None:
    thin = _infer(_population(2.0, holders=10))
    broad = _infer(_population(2.0, holders=400))

    assert thin.action_type == SPLIT
    assert any(f.startswith("thin_consensus") for f in thin.flags)
    assert thin.confidence < broad.confidence


def test_a_split_with_no_value_column_is_believed_but_never_fully_trusted() -> None:
    priced = _population(2.0, holders=200)
    unpriced = [HolderPair(p.cik, p.cusip, p.shares_before, p.shares_after) for p in priced]

    action = _infer(unpriced)

    assert action.action_type == SPLIT
    assert action.confidence <= 0.6
    assert "price_control_unavailable_confidence_capped" in action.flags
    assert _infer(priced).confidence > action.confidence


def _mixed(
    movers: int,
    ratio: float,
    others: int,
    other_ratio: float,
    *,
    price_before: float = 40.0,
    price_move: float = 1.0,
    base_shares: int = 100_000,
) -> list[HolderPair]:
    """Part of the population scales by `ratio`; the rest does something else.

    The shape of a coordinated purchase: some managers move together, the rest
    stay where they were. A split has no "rest" — the issuer rebases everyone.
    `price_move` is the *split-adjusted* move, so the raw implied price divides
    by `ratio` exactly as it would across a real split.
    """
    price_after = price_before * price_move / ratio
    pairs: list[HolderPair] = []
    for i in range(movers):
        before = base_shares + i * 137
        after = before * ratio
        pairs.append(
            HolderPair(f"M{i:08d}", NVDA, before, after, before * price_before, after * price_after)
        )
    for i in range(others):
        before = base_shares + 91 + i * 311
        after = before * other_ratio
        pairs.append(
            HolderPair(f"O{i:08d}", NVDA, before, after, before * price_before, after * price_after)
        )
    return pairs


def test_a_cluster_that_cannot_beat_the_unchanged_spike_is_refused() -> None:
    """Gate (4): the spike at the candidate must beat the spike at 1.0.

    Forty managers reporting an unchanged count is not what a 2-for-1 looks
    like — an issuer does not leave 40% of its holders on the old count. The
    median still lands on 2.0, so nothing before this gate objects.
    """
    action = _infer(_mixed(60, 2.0, 40, 1.0))

    assert action.action_type == NO_ACTION
    assert action.method == "consensus-too-weak"
    assert action.evidence.support_share == pytest.approx(0.6)
    assert action.evidence.unchanged_share == pytest.approx(0.4)
    assert action.evidence.support_dominance == pytest.approx(1.5)
    assert "does_not_beat_the_unchanged_spike" in action.flags[0]


def test_a_population_still_sitting_on_the_old_basis_is_not_a_split() -> None:
    """The gate that rejects what the implied-price control provably cannot.

    Eight index-like trackers double while four other managers do not, and the
    price halves. That is a dilutive secondary or an index reweighting, and the
    price control *endorses* it — `|log r| - |log(r*f)|` is maximal exactly at
    r = 1/f, so an inversely-moving price is the most favourable input it can
    receive. Only the population separates the two: an issuer rebases every
    holder at once, so a third of them still reading flat refutes the split.
    """
    action = _infer(_mixed(8, 2.0, 4, 1.0))

    assert action.action_type == NO_ACTION
    assert action.method == "population-not-rebased"
    assert action.evidence.old_basis_share == pytest.approx(1 / 3)
    # The price control was delighted: it is not what did the rejecting.
    assert action.evidence.price_improvement is not None
    assert action.evidence.price_improvement > 0.5
    assert action.evidence.adjusted_price_move == pytest.approx(1.0)


def test_a_wholly_coordinated_purchase_into_a_falling_price_cannot_be_separated() -> None:
    """The honest limit, pinned so it stays known.

    When *every* holder scales by f and the price moves by exactly 1/f, the
    split and the purchase predict identical share and value columns — there is
    nothing left in a 13F to tell them apart. The module says so on the action
    instead of pretending the price control settled it.
    """
    action = _infer(_mixed(200, 2.0, 0, 1.0))

    assert action.action_type == SPLIT
    assert "price_column_cannot_exclude_a_coordinated_purchase" in action.flags
    # And it is charged for it: the same consensus with a raw price move nobody
    # would have bought into earns more.
    decisive = _infer(_population(10.0, holders=200))
    assert decisive.evidence.price_is_decisive
    assert not action.evidence.price_is_decisive
    assert decisive.confidence > action.confidence


def test_confidence_does_not_peak_where_the_two_hypotheses_coincide() -> None:
    # improvement = |log r| - |log(r*f)| is maximal at r = 1/f, so scoring it
    # awarded full marks to the single most ambiguous input there is. What earns
    # price confidence is the size of the *unadjusted* move: a security that
    # reads as -86% if you believe the raw counts was not being bought.
    ambiguous = _infer(_mixed(200, 2.0, 0, 1.0))
    extreme = _infer(_mixed(200, 10.0, 0, 1.0))

    assert (
        ambiguous.evidence.price_improvement
        == pytest.approx(extreme.evidence.price_improvement, rel=0.5)
        or ambiguous.evidence.price_improvement < extreme.evidence.price_improvement
    )
    assert ambiguous.confidence < extreme.confidence


def test_an_empty_unchanged_bucket_is_not_infinite_evidence() -> None:
    """With eight holders, nobody landing exactly flat is chance, not proof.

    `support_share / unchanged_share` is infinite whenever the unchanged bucket
    is empty, which handed the full contrast term to any thin population for
    free. A zero is worth one holder's resolution, no more.
    """
    thin = _infer(_mixed(8, 2.0, 0, 1.0))
    broad = _infer(_mixed(200, 2.0, 0, 1.0))

    assert thin.evidence.unchanged_share == 0.0
    assert thin.evidence.support_dominance == pytest.approx(8.0)  # 1.0 / (1/8)
    assert broad.evidence.support_dominance == pytest.approx(200.0)
    assert thin.confidence < broad.confidence


def test_a_median_a_hair_off_flat_is_still_a_quarter_where_nothing_happened() -> None:
    # The early exit has to fire on "nearly flat", not only on "exactly 1.0".
    action = _infer(_population(1.01, holders=200))

    assert action.action_type == NO_ACTION
    assert action.method == "no-consensus"
    assert action.evidence.median_share_ratio == pytest.approx(1.01)


def test_every_threshold_can_be_tightened_by_the_caller() -> None:
    # A caller who does not trust a consensus drawn from eight holders must not
    # have to edit the module to say so.
    pairs = _population(2.0, holders=12)

    assert _infer(pairs).action_type == SPLIT
    assert _infer(pairs, min_holders=50).method == "insufficient-holders"
    assert _infer(pairs, min_supporting_holders=13).method == "consensus-too-weak"
    assert _infer(pairs, min_support_dominance=1e9).method == "consensus-too-weak"
    assert _infer(pairs, max_old_basis_share=-1.0).method == "population-not-rebased"


def test_a_boundary_handed_over_backwards_is_a_caller_bug() -> None:
    # A ratio restates the earlier count on the later basis. Reversed, it would
    # invert every factor in silence.
    with pytest.raises(ValueError, match="must precede"):
        infer_split(_population(10.0), cusip=NVDA, period_before=Q2, period_after=Q1)


def test_an_unresolved_thousands_scale_cannot_masquerade_as_a_split() -> None:
    """What the implied-price plausibility band is actually for (§8.1).

    A boundary where one side is still filed in thousands puts every implied
    price on that side out by 1000x. The improvement test is delighted —
    removing a factor always drags an absurd ratio closer to 1.0 — and only the
    "that price move is impossible" band notices. It rejected 0 of the 8,393
    real securities on the 2024Q1->Q2 boundary, because that boundary is
    internally consistent: it is a guard on the input, not a discriminator.
    """
    split = _population(2.0, holders=200, price_before=90.0)
    later_in_thousands = [
        HolderPair(
            p.cik,
            p.cusip,
            p.shares_before,
            p.shares_after,
            p.value_before,
            (p.value_after or 0.0) / 1000.0,
        )
        for p in split
    ]
    action = _infer(later_in_thousands)

    assert action.action_type == NO_ACTION
    assert action.method == "price-control-rejected"
    assert "impossible_price_move" in action.flags[0]

    # The mirror image: the *earlier* side in thousands, across a reverse split.
    reverse = _population(0.1, holders=200, price_before=0.4, price_move=0.9)
    earlier_in_thousands = [
        HolderPair(
            p.cik,
            p.cusip,
            p.shares_before,
            p.shares_after,
            (p.value_before or 0.0) / 1000.0,
            p.value_after,
        )
        for p in reverse
    ]
    mirrored = _infer(earlier_in_thousands)

    assert mirrored.method == "price-control-rejected"
    assert "impossible_price_move" in mirrored.flags[0]


def test_the_exact_multiple_share_counts_the_holders_it_says_it_counts() -> None:
    # Reported in the evidence and written to ref.corporate_action, so it has to
    # be the right way up: shares_after == shares_before * num / den.
    pairs = _mixed(3, 1.5, 9, 1.51)
    action = _infer(pairs, min_support_share=0.2)

    assert action.ratio == Fraction(3, 2)
    assert action.evidence.exact_multiple_share == pytest.approx(0.25)
    assert action.evidence.supporting_holders == 12  # 1.51 is inside the cluster
    assert "exact_multiple_share: 25.0%" in action.flags


def test_an_impossible_implied_price_move_rejects_the_factor() -> None:
    # Share counts pile up on 50x while the implied price barely moves: that
    # would mean the security lost 98% and every holder bought 50x into it.
    action = _infer(_population(50.0, value_scales_with_shares=True, price_move=1.0))

    assert action.action_type == NO_ACTION
    assert action.method == "price-control-rejected"


def test_scanning_a_boundary_returns_only_the_securities_that_moved() -> None:
    split = _population(10.0, traded_share=0.3)
    quiet = _population(1.0, traded_share=0.6)
    bought = _population(2.0, value_scales_with_shares=True, price_move=1.1)
    by_cusip = {
        NVDA: split,
        "037833100": [HolderPair("x", "037833100", *p[2:]) for p in map(_fields, quiet)],
        "594918104": [HolderPair("y", "594918104", *p[2:]) for p in map(_fields, bought)],
    }

    actions = scan_boundary(by_cusip, period_before=Q1, period_after=Q2)
    assert [a.cusip for a in actions] == [NVDA]

    everything = scan_boundary(by_cusip, period_before=Q1, period_after=Q2, include_undetected=True)
    assert len(everything) == 3


def _fields(p: HolderPair) -> tuple[object, ...]:
    return (p.cik, p.cusip, p.shares_before, p.shares_after, p.value_before, p.value_after)


# ---------------------------------------------------------------------------
# Building pairs out of filings
# ---------------------------------------------------------------------------


def _holding(row: int, cusip: str, shares: int, value: int, **kw: object) -> Holding:
    return Holding(
        row_num=row,
        name_of_issuer="NVIDIA CORP",
        title_of_class="COM",
        cusip=cusip,
        value_raw=value,
        ssh_prnamt=shares,
        ssh_prnamt_type=kw.pop("ssh_prnamt_type", "SH"),  # type: ignore[arg-type]
        **kw,  # type: ignore[arg-type]
    )


def test_sub_adviser_lots_are_summed_into_one_vote_per_manager() -> None:
    rows = [
        _holding(1, NVDA, 1_000, 120_000),
        _holding(2, NVDA, 2_500, 300_000),
        _holding(3, NVDA, 500, 60_000),
    ]
    positions = positions_from_holdings(SOFTBANK_CIK, rows)

    assert len(positions) == 1
    assert positions[0].shares == 4_000
    assert positions[0].value == 480_000


def test_option_and_principal_rows_never_enter_the_split_evidence() -> None:
    # §8.4: an option row's sshPrnamt is underlying shares and its value may be
    # premium or notional, so both the ratio and the implied price are junk.
    # PRN rows are priced per unit of face value, not per share.
    rows = [
        _holding(1, NVDA, 1_000, 120_000),
        _holding(2, NVDA, 900_000, 1_000, put_call="Call"),
        _holding(3, NVDA, 5_000, 5_000, ssh_prnamt_type="PRN"),
    ]
    positions = positions_from_holdings(SOFTBANK_CIK, rows)

    assert [(p.shares, p.value) for p in positions] == [(1_000, 120_000)]


def test_only_managers_present_in_both_quarters_carry_ratio_information() -> None:
    before = [
        HolderPosition("A", NVDA, 100, 1000.0),
        HolderPosition("B", NVDA, 200, 2000.0),
    ]
    after = [
        HolderPosition("A", NVDA, 1000, 1200.0),
        HolderPosition("C", NVDA, 50, 600.0),
    ]

    paired = pair_positions(before, after)

    assert list(paired) == [NVDA]
    assert [p.cik for p in paired[NVDA]] == ["A"]
    assert paired[NVDA][0].share_ratio == 10.0


def test_a_manager_who_filed_twice_for_one_period_is_dropped_not_doubled() -> None:
    """§8.2: an original plus an unreplayed amendment is two rows, one manager.

    Summing them doubles that manager's count on one side of the boundary and
    votes for a 2x nobody declared. One manager, one security, one period end is
    one position; two of them is an unresolved input, and a fabricated vote is
    worse than a missing one.
    """
    before = [
        HolderPosition("A", NVDA, 100, 1000.0),
        HolderPosition("A", NVDA, 100, 1000.0),  # re-filed original
        HolderPosition("B", NVDA, 200, 2000.0),
    ]
    after = [HolderPosition("A", NVDA, 100, 900.0), HolderPosition("B", NVDA, 200, 1800.0)]

    boundary = pair_boundary(before, after)

    assert boundary.ambiguous_filers == (("A", NVDA),)
    assert boundary.ambiguous_cusips == frozenset({NVDA})
    assert [p.cik for p in boundary.pairs[NVDA]] == ["B"]
    assert pair_positions(before, after) == boundary.pairs


def test_a_double_filed_manager_cannot_inject_a_spurious_factor() -> None:
    # Sixteen managers who did nothing, eight of whom filed twice. Summed, those
    # eight read as an exact 2x and the median lands on 2.0.
    before = [HolderPosition(f"{i:03d}", NVDA, 1_000 + i, 40_000.0) for i in range(16)]
    doubled = before + [p for p in before[:8]]
    after = [HolderPosition(f"{i:03d}", NVDA, 1_000 + i, 36_000.0) for i in range(16)]

    pairs = pair_positions(doubled, after)[NVDA]
    ratios = sorted(p.share_ratio or 0.0 for p in pairs)

    assert len(pairs) == 8  # the eight ambiguous managers are gone
    assert ratios[len(ratios) // 2] == pytest.approx(1.0)


def test_value_scale_is_applied_before_prices_are_compared() -> None:
    # §8.1: a filing staged in thousands and its successor staged in dollars
    # would otherwise show the implied price multiplying by 1000.
    thousands = positions_from_holdings("A", [_holding(1, NVDA, 1_000, 120)], value_scale=1000)
    dollars = positions_from_holdings("A", [_holding(1, NVDA, 1_000, 120_000)])

    assert thousands[0].value == dollars[0].value


# ---------------------------------------------------------------------------
# The real filings: SoftBank / NVIDIA
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def softbank() -> dict[str, tuple[HolderPosition, ...]]:
    """SoftBank's 2024Q1 and 2024Q2 books, parsed from the saved fixtures."""
    out = {}
    for tag, name in (("before", "2024q1"), ("after", "2024q2")):
        holdings = parse_infotable(
            (FIXTURES / f"split-nvda_softbank_{name}_infotable.xml").read_bytes()
        )
        out[tag] = positions_from_holdings(SOFTBANK_CIK, holdings)
    return out


@pytest.fixture(scope="module")
def softbank_meta() -> dict:
    return json.loads((FIXTURES / "split-nvda_meta.json").read_text("utf-8"))


def test_the_fixtures_still_carry_the_share_counts_the_case_was_built_on(
    softbank: dict[str, tuple[HolderPosition, ...]],
) -> None:
    before = {p.cusip: p for p in softbank["before"]}
    after = {p.cusip: p for p in softbank["after"]}

    assert before[NVDA].shares == SOFTBANK_NVDA_BEFORE
    assert after[NVDA].shares == SOFTBANK_NVDA_AFTER
    assert after[NVDA].shares / before[NVDA].shares == 10.0


def test_softbanks_untouched_nvda_position_reads_as_a_900_percent_buy_unadjusted() -> None:
    naive = classify_delta(SOFTBANK_NVDA_BEFORE, SOFTBANK_NVDA_AFTER, hold_band_pct=5.0)

    assert naive.classification == ADDED
    assert naive.share_delta == 9_461_088
    assert naive.share_delta_pct == pytest.approx(900.0)


def test_softbanks_nvda_position_is_exactly_unchanged_once_the_split_is_applied() -> None:
    delta = classify_delta(
        SOFTBANK_NVDA_BEFORE, SOFTBANK_NVDA_AFTER, factor=Fraction(10), hold_band_pct=5.0
    )

    assert delta.shares_before_adjusted == 10_512_320
    assert delta.share_delta == 0
    assert delta.share_delta_pct == 0.0
    assert delta.classification == HELD
    assert delta.raw_classification == ADDED
    assert delta.split_corrupted


def test_softbanks_own_implied_price_divides_by_the_split_factor(
    softbank: dict[str, tuple[HolderPosition, ...]],
) -> None:
    before = {p.cusip: p for p in softbank["before"]}[NVDA]
    after = {p.cusip: p for p in softbank["after"]}[NVDA]
    pair = HolderPair(
        cik=SOFTBANK_CIK,
        cusip=NVDA,
        shares_before=before.shares,
        shares_after=after.shares,
        value_before=before.value,
        value_after=after.value,
    )

    assert pair.price_before == pytest.approx(903.56, abs=0.01)
    assert pair.price_after == pytest.approx(123.54, abs=0.01)
    # The whole §8.6 argument in one number: undo the 10x and the price move is
    # an ordinary +36.7% quarter instead of an 86% collapse.
    assert pair.price_ratio == pytest.approx(0.13673, abs=1e-5)
    assert pair.adjusted_price_move(10) == pytest.approx(1.3673, abs=1e-4)


def test_softbank_is_one_of_the_managers_the_consensus_is_built_from(
    softbank: dict[str, tuple[HolderPosition, ...]],
) -> None:
    """The real filing, dropped into a population shaped like the real boundary."""
    before = {p.cusip: p for p in softbank["before"]}[NVDA]
    after = {p.cusip: p for p in softbank["after"]}[NVDA]
    peers = _population(10.0, holders=199, traded_share=0.5)
    peers.append(
        HolderPair(
            cik=SOFTBANK_CIK,
            cusip=NVDA,
            shares_before=before.shares,
            shares_after=after.shares,
            value_before=before.value,
            value_after=after.value,
        )
    )

    action = infer_split(peers, cusip=NVDA, period_before=Q1, period_after=Q2)

    assert action.action_type == SPLIT
    assert action.ratio == Fraction(10)
    assert action.adjust(before.shares) == after.shares
    assert (
        classify_delta(before.shares, after.shares, action=action, hold_band_pct=5.0).classification
        == HELD
    )


def test_the_split_adjustment_leaves_every_other_softbank_position_alone(
    softbank: dict[str, tuple[HolderPosition, ...]],
    softbank_meta: dict,
) -> None:
    """Fifteen of SoftBank's positions are unchanged to the share across the
    boundary. A split adjustment that touches any of them is wrong."""
    calendar = SplitCalendar((_nvda_action(),))
    paired = pair_positions(softbank["before"], softbank["after"])
    controls = softbank_meta["control_positions_identical_in_both_quarters"]
    checked = 0

    for cusip, pairs in paired.items():
        pair = pairs[0]
        delta = classify_delta(
            pair.shares_before,
            pair.shares_after,
            factor=calendar.ratio(cusip, Q1, Q2),
            hold_band_pct=5.0,
        )
        expected = [v for k, v in controls.items() if k.startswith(cusip)]
        if not expected:
            continue
        checked += 1
        assert delta.classification == HELD
        assert delta.share_delta == 0
        assert delta.factor == 1.0  # untouched by the NVDA action

    assert checked == 15


def test_the_genuine_trades_in_the_same_two_filings_still_classify_as_trades(
    softbank: dict[str, tuple[HolderPosition, ...]],
) -> None:
    before = {p.cusip: p.shares for p in softbank["before"]}
    after = {p.cusip: p.shares for p in softbank["after"]}
    calendar = SplitCalendar((_nvda_action(),))

    def classify(cusip: str) -> str:
        return classify_delta(
            before.get(cusip),
            after.get(cusip),
            factor=calendar.ratio(cusip, Q1, Q2),
            hold_band_pct=5.0,
        ).classification

    assert classify("46222L108") == TRIMMED  # IONQ 2,633,795 -> 1,868,246
    assert classify("872590104") == TRIMMED  # T-MOBILE, three lots, one cut
    assert classify("00951K104") == EXITED  # AIRSPAN NETWORKS
    assert classify("88023B103") == NEW  # TEMPUS AI
    # +4.4% is a real purchase and still inside the +/-5% HELD band. The band is
    # a display decision, not a claim that nothing was bought.
    assert classify("35969L108") == HELD


def _nvda_action() -> CorporateAction:
    """The NVDA 10-for-1 as the consensus detector reports it."""
    return infer_split(
        _population(10.0, traded_share=0.4), cusip=NVDA, period_before=Q1, period_after=Q2
    )


# ---------------------------------------------------------------------------
# Delta classification
# ---------------------------------------------------------------------------


def test_a_position_opened_this_quarter_is_new() -> None:
    assert classify_delta(None, 500, hold_band_pct=5.0).classification == NEW
    assert classify_delta(0, 500, hold_band_pct=5.0).classification == NEW


def test_a_position_gone_this_quarter_is_exited() -> None:
    delta = classify_delta(500, None, factor=Fraction(10), hold_band_pct=5.0)

    assert delta.classification == EXITED
    assert delta.share_delta_pct == -100.0
    # Exited on the adjusted basis: 500 pre-split shares were 5,000 post-split.
    assert delta.shares_before_adjusted == 5_000


def test_classifying_a_position_held_in_neither_quarter_is_a_caller_bug() -> None:
    with pytest.raises(ValueError, match="no position in either period"):
        classify_delta(0, None)


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (1_000, 1_050, HELD),  # exactly +5%, the band is inclusive
        (1_000, 1_051, ADDED),
        (1_000, 950, HELD),  # exactly -5%
        (1_000, 949, TRIMMED),
        (1_000, 1_000, HELD),
    ],
)
def test_the_hold_band_edges_are_where_settings_puts_them(
    before: int, after: int, expected: str
) -> None:
    assert classify_delta(before, after, hold_band_pct=5.0).classification == expected


def test_the_hold_band_defaults_to_the_configured_setting() -> None:
    from filingscope.normalize.splits import default_hold_band_pct

    band = default_hold_band_pct()
    assert band > 0
    just_inside = 1_000 * (1 + (band - 0.5) / 100)
    just_outside = 1_000 * (1 + (band + 0.5) / 100)

    assert classify_delta(1_000, just_inside).classification == HELD
    assert classify_delta(1_000, just_outside).classification == ADDED


def test_a_reverse_split_makes_a_shrinking_share_count_an_unchanged_position() -> None:
    # 1-for-10: 5,000,000 shares become 500,000 with nothing traded.
    delta = classify_delta(5_000_000, 500_000, factor=Fraction(1, 10), hold_band_pct=5.0)

    assert delta.classification == HELD
    assert delta.share_delta == 0
    assert delta.raw_classification == TRIMMED
    assert delta.split_corrupted


def test_a_genuine_purchase_across_a_split_is_still_a_purchase() -> None:
    # Held 1,000,000 pre-split, so 10,000,000 adjusted, and finished with
    # 12,000,000. The split is not an excuse to call that flat.
    delta = classify_delta(1_000_000, 12_000_000, factor=Fraction(10), hold_band_pct=5.0)

    assert delta.classification == ADDED
    assert delta.share_delta == 2_000_000
    assert delta.share_delta_pct == pytest.approx(20.0)
    assert delta.raw_classification == ADDED
    assert not delta.split_corrupted


def test_a_negative_factor_is_refused() -> None:
    with pytest.raises(ValueError, match="must be positive"):
        classify_delta(100, 200, factor=-2)


# ---------------------------------------------------------------------------
# ref.corporate_action
# ---------------------------------------------------------------------------


def test_actions_survive_a_round_trip_through_the_store() -> None:
    con = connect_memory()
    action = _nvda_action()

    assert record_actions(con, [action]) == 1
    calendar = load_calendar(con)

    assert len(calendar.actions) == 1
    restored = calendar.actions[0]
    assert restored.cusip == NVDA
    assert restored.ratio == Fraction(10)
    assert restored.action_type == SPLIT
    assert restored.period_before == Q1 and restored.period_after == Q2
    assert restored.confidence == pytest.approx(action.confidence)
    assert restored.evidence.holders == action.evidence.holders
    assert restored.evidence.median_price_ratio == pytest.approx(action.evidence.median_price_ratio)
    assert restored.flags == action.flags
    con.close()


def test_rebuilding_a_boundary_replaces_its_verdict_rather_than_duplicating_it() -> None:
    con = connect_memory()
    record_actions(con, [_nvda_action()])
    record_actions(con, [_nvda_action()])

    rows = con.execute("SELECT count(*) FROM ref.corporate_action").fetchone()
    assert rows is not None and rows[0] == 1
    con.close()


def test_undetected_boundaries_are_not_written_as_factors() -> None:
    con = connect_memory()
    quiet = _infer(_population(1.0))

    assert record_actions(con, [quiet]) == 0
    assert load_calendar(con).actions == ()
    con.close()


def test_the_table_is_created_by_this_module_and_is_safe_to_re_create() -> None:
    con = connect_memory()
    ensure_tables(con)
    ensure_tables(con)

    found = con.execute(
        "SELECT count(*) FROM information_schema.tables "
        "WHERE table_schema = 'ref' AND table_name = 'corporate_action'"
    ).fetchone()
    assert found is not None and found[0] == 1
    con.close()


def test_the_calendar_can_be_read_from_a_store_opened_read_only(tmp_path: Path) -> None:
    # Every consumer opens the shared store read-only, and DuckDB refuses DDL
    # there — so reading factors must not try to create the table.
    from filingscope.store.db import connect

    path = tmp_path / "filingscope.duckdb"
    con = connect(path)
    con.close()

    reader = connect(path, read_only=True)
    assert load_calendar(reader).actions == ()  # never scanned: no factors
    reader.close()

    writer = connect(path)
    record_actions(writer, [_nvda_action()])
    writer.close()

    reader = connect(path, read_only=True)
    assert load_calendar(reader).factor(NVDA, Q1, Q2) == 10.0
    reader.close()


def test_a_low_confidence_action_can_be_held_back_from_the_calendar() -> None:
    con = connect_memory()
    thin = _infer(_population(2.0, holders=10))
    record_actions(con, [thin])

    assert load_calendar(con, min_confidence=0.0).actions
    assert load_calendar(con, min_confidence=0.95).actions == ()
    con.close()


def test_factors_compose_across_boundaries_so_a_yearly_delta_still_works() -> None:
    q3, q4 = date(2024, 9, 30), date(2024, 12, 31)
    first = _nvda_action()
    second = CorporateAction(
        cusip=NVDA,
        period_before=q3,
        period_after=q4,
        action_type=SPLIT,
        numerator=2,
        denominator=1,
        confidence=0.9,
        method="cross-manager-consensus",
        evidence=first.evidence,
    )
    calendar = SplitCalendar((first, second))

    assert calendar.factor(NVDA, Q1, Q2) == 10.0
    assert calendar.factor(NVDA, q3, q4) == 2.0
    assert calendar.factor(NVDA, Q1, q4) == 20.0
    assert calendar.adjust(1_051_232, NVDA, Q1, q4) == 21_024_640
    # Nothing recorded for another security, at any span.
    assert calendar.factor("037833100", Q1, q4) == 1.0


Q3, Q4 = date(2024, 9, 30), date(2024, 12, 31)
ALL_BOUNDARIES = ((Q1, Q2), (Q2, Q3), (Q3, Q4))


def _action(period_before: date, period_after: date, num: int, den: int = 1) -> CorporateAction:
    return CorporateAction(
        cusip=NVDA,
        period_before=period_before,
        period_after=period_after,
        action_type=SPLIT if num > den else REVERSE_SPLIT,
        numerator=num,
        denominator=den,
        confidence=0.9,
        method="cross-manager-consensus",
        evidence=_evidence(),
    )


@lru_cache(maxsize=1)
def _evidence() -> SplitEvidence:
    return _nvda_action().evidence


def test_the_same_split_recorded_over_two_spans_is_still_one_split() -> None:
    """A 2-for-1 found on Q1->Q2 and again on the wider Q1->Q4 is one action.

    Multiplying every action inside the span double-counts it — factor 4 for a
    security that split once — and a year-over-year delta built on that reports
    every holder as having halved. Actions chain end to end instead, and the
    span that overlaps one already used is reported rather than folded in.
    """
    calendar = SplitCalendar((_action(Q1, Q2, 2), _action(Q1, Q4, 2)), ALL_BOUNDARIES)

    span = calendar.span(NVDA, Q1, Q4)
    assert span.factor == 2.0
    assert [a.period_after for a in span.actions] == [Q2]
    assert [a.period_after for a in span.overlapping] == [Q4]
    assert calendar.factor(NVDA, Q1, Q4) == 2.0


def test_two_real_splits_in_one_year_still_compose() -> None:
    # The chaining must not swallow genuinely consecutive actions.
    calendar = SplitCalendar((_action(Q1, Q2, 10), _action(Q3, Q4, 2)), ALL_BOUNDARIES)

    span = calendar.span(NVDA, Q1, Q4)
    assert span.factor == 20.0
    assert span.verified
    assert span.overlapping == ()


def test_a_span_nobody_scanned_is_not_a_span_with_no_split() -> None:
    """ "No action" and "never looked" are the same number and different claims.

    A calendar holding only the Q3->Q4 action reports 2.0 for the whole year,
    which is the right factor only if someone checked Q1->Q2 and Q2->Q3 and
    found nothing. Whether anyone did is now on the record.
    """
    unscanned = SplitCalendar((_action(Q3, Q4, 2),))
    scanned = SplitCalendar((_action(Q3, Q4, 2),), ALL_BOUNDARIES)

    blind = unscanned.span(NVDA, Q1, Q4)
    assert blind.factor == 2.0
    assert not blind.covered
    assert not blind.verified
    assert blind.gaps == ((Q1, Q4),)

    known = scanned.span(NVDA, Q1, Q4)
    assert known.factor == 2.0
    assert known.covered and known.verified

    partial = SplitCalendar((_action(Q3, Q4, 2),), ((Q1, Q2), (Q3, Q4)))
    assert partial.span(NVDA, Q1, Q4).gaps == ((Q2, Q3),)
    assert partial.span(NVDA, Q3, Q4).covered  # the boundary that was scanned


def test_a_span_handed_over_backwards_is_a_caller_bug() -> None:
    calendar = SplitCalendar((_action(Q1, Q2, 10),), ALL_BOUNDARIES)

    with pytest.raises(ValueError, match="must not follow"):
        calendar.factor(NVDA, Q2, Q1)


def test_which_boundaries_were_scanned_survives_the_store() -> None:
    con = connect_memory()
    record_actions(con, [_nvda_action()])
    record_scan(con, period_before=Q1, period_after=Q2, securities=8_393)

    calendar = load_calendar(con)

    assert calendar.boundaries == ((Q1, Q2),)
    assert calendar.span(NVDA, Q1, Q2).verified
    assert not calendar.span(NVDA, Q1, Q4).covered
    con.close()


def test_a_scanned_boundary_with_no_detections_is_still_recorded() -> None:
    con = connect_memory()
    quiet = _infer(_population(1.0))

    assert record_actions(con, [quiet]) == 0
    record_scan(con, period_before=Q1, period_after=Q2, securities=1)

    calendar = load_calendar(con)
    span = calendar.span(NVDA, Q1, Q2)

    assert span.factor == 1.0  # nothing happened...
    assert span.covered  # ...and that is a checked claim, not an absence
    con.close()


def test_looking_a_cusip_up_does_not_rescan_the_whole_calendar() -> None:
    """One lookup per paired position, 1.5M of them per real boundary.

    A linear rescan of the action tuple costs 0.2 ms against a 5,000-action
    calendar — minutes of pure searching per quarter, growing with history.
    """
    actions = tuple(_action(Q1, Q2, 2) if i % 2 else _action(Q3, Q4, 3) for i in range(5_000)) + (
        _action(Q1, Q2, 10),
    )
    calendar = SplitCalendar(actions, ALL_BOUNDARIES)

    started = time.perf_counter()
    for _ in range(20_000):
        calendar.for_cusip("037833100")
    elapsed = time.perf_counter() - started

    assert calendar.for_cusip("037833100") == ()
    assert elapsed < 1.0, f"20,000 lookups took {elapsed:.2f}s — the index is gone"


# ---------------------------------------------------------------------------
# The real population, out of the bulk datasets
# ---------------------------------------------------------------------------

_BULK_WINDOWS = {
    Q1: BULK / "01mar2024-31may2024",
    Q2: BULK / "01jun2024-31aug2024",
}


@pytest.mark.skipif(
    not all(p.exists() for p in _BULK_WINDOWS.values()),
    reason=(
        "needs the bulk 13F datasets for both windows on disk; fetch them with "
        "bulk_13f.download_dataset (one HTTP request each, not a crawl)"
    ),
)
def test_the_real_nvda_population_votes_ten_for_one() -> None:
    """The whole institutional universe, not a synthetic one.

    Reads local TSVs and touches no network, so it is *not* marked `network`:
    the documented `-m 'not network'` deselect would otherwise drop the only
    real-data assertion this module has. It skips loudly when the datasets are
    not on disk.

    3,973 managers held NVDA at both quarter ends, their median share ratio was
    10.0038, 614 of them (15.5%) sat inside +/-1% of 10x, 24 of them (0.6%)
    reported an unchanged raw count, and the median implied price ratio was
    0.1367.
    """
    import duckdb

    con = duckdb.connect(":memory:")
    frames = {}
    for period, directory in _BULK_WINDOWS.items():
        # DD-MON-YYYY, because these TSVs sort lexicographically, not by date.
        stamp = f"{period:%d-%b-%Y}".upper()
        frames[period] = con.execute(
            f"""
            SELECT lpad(CAST(s.CIK AS VARCHAR), 10, '0') AS cik,
                   sum(TRY_CAST(i.SSHPRNAMT AS DOUBLE)) AS shares,
                   sum(TRY_CAST(i.VALUE AS DOUBLE))     AS value
            FROM read_csv('{directory / "INFOTABLE.tsv"}', delim='\t', header=true,
                          all_varchar=true, quote='', escape='') i
            JOIN read_csv('{directory / "SUBMISSION.tsv"}', delim='\t', header=true,
                          all_varchar=true, quote='', escape='') s
              ON s.ACCESSION_NUMBER = i.ACCESSION_NUMBER
            WHERE upper(trim(i.CUSIP)) = '{NVDA}'
              AND upper(s.SUBMISSIONTYPE) = '13F-HR'
              AND upper(s.PERIODOFREPORT) = '{stamp}'
              AND upper(coalesce(i.SSHPRNAMTTYPE, 'SH')) = 'SH'
              AND coalesce(trim(i.PUTCALL), '') = ''
            GROUP BY 1
            HAVING sum(TRY_CAST(i.SSHPRNAMT AS DOUBLE)) > 0
            """
        ).fetchall()

    positions = {
        period: [HolderPosition(cik, NVDA, shares, value) for cik, shares, value in rows]
        for period, rows in frames.items()
    }
    pairs = pair_positions(positions[Q1], positions[Q2])[NVDA]
    action = infer_split(pairs, cusip=NVDA, period_before=Q1, period_after=Q2)

    assert action.action_type == SPLIT
    assert action.ratio == Fraction(10)
    assert action.evidence.holders > 3_000
    assert action.evidence.median_share_ratio == pytest.approx(10.0, rel=1e-3)
    assert action.evidence.support_share > 0.10
    assert action.evidence.unchanged_share < 0.01
    assert action.confidence > 0.85
    # The whole population moved onto the new basis: 2.5% of holders still read
    # as if nothing happened, against the 25% that refutes a split.
    assert action.evidence.old_basis_share < 0.05
    # And the unadjusted reading — the stock lost 86% while every institution
    # piled in — is extreme enough that the value column settles it here.
    assert action.evidence.price_is_decisive
    # SoftBank is in there, and does not move once the factor is applied.
    softbank = next(p for p in pairs if p.cik == SOFTBANK_CIK)
    assert softbank.shares_before == SOFTBANK_NVDA_BEFORE
    assert (
        classify_delta(
            softbank.shares_before, softbank.shares_after, action=action, hold_band_pct=5.0
        ).share_delta
        == 0
    )
    con.close()


# ---------------------------------------------------------------------------
# The consensus gates, each isolated
#
# `_population` blurs holders with a drift pattern, which is realistic but gives
# no exact control over how many land on the candidate. These gates are numeric
# thresholds, so pinning them needs a population built to an exact support count.
# ---------------------------------------------------------------------------


def _tuned_population(
    *,
    holders: int,
    supporting: int,
    ratio: float = 2.0,
    price_before: float = 100.0,
    price_move: float = 1.2,
) -> list[HolderPair]:
    """`supporting` holders land exactly on `ratio`; the rest miss it.

    The misses are placed symmetrically either side, far enough out to fall
    outside CLUSTER_TOLERANCE but never at 1.0 — so the median still snaps to
    the candidate and the unchanged spike stays empty, leaving the support
    gates as the only thing that can reject the population.
    """
    price_after = price_before * price_move / ratio
    pairs: list[HolderPair] = []
    misses = holders - supporting
    for i in range(holders):
        if i < supporting:
            own = ratio
        else:
            # Alternate above and below so the median is unmoved.
            step = 0.05 + 0.01 * ((i - supporting) // 2)
            own = ratio + step if (i - supporting) % 2 == 0 else ratio - step
        shares_before = 100_000 + i * 137
        shares_after = shares_before * own
        pairs.append(
            HolderPair(
                cik=f"{i:010d}",
                cusip=NVDA,
                shares_before=shares_before,
                shares_after=shares_after,
                value_before=shares_before * price_before,
                value_after=shares_after * price_after,
            )
        )
    assert misses >= 0
    return pairs


def test_a_thin_cluster_in_a_large_population_is_refused() -> None:
    """MIN_SUPPORT_SHARE. Five holders out of a hundred agreeing on a factor is
    not a corporate action, however exactly they agree.

    Enough holders support it to clear MIN_SUPPORTING_HOLDERS, so only the share
    threshold can reject this — which is what makes it a test of that gate
    rather than of the count beside it.
    """
    pairs = _tuned_population(holders=100, supporting=5)
    action = _infer(pairs)

    assert action.action_type == NO_ACTION
    assert action.method == "consensus-too-weak"
    assert action.evidence.supporting_holders == 5
    assert action.evidence.support_share == pytest.approx(0.05)

    # The same population is accepted once the share floor is removed, which is
    # what the default is there to prevent.
    assert _infer(pairs, min_support_share=0.0).action_type == SPLIT


def test_a_handful_of_holders_agreeing_is_refused_however_large_the_share() -> None:
    """MIN_SUPPORTING_HOLDERS. Three managers out of twenty is 15% — past the
    share floor — but three managers are not a consensus about anything."""
    pairs = _tuned_population(holders=20, supporting=3)
    action = _infer(pairs)

    assert action.action_type == NO_ACTION
    assert action.method == "consensus-too-weak"
    assert action.evidence.supporting_holders == 3
    assert action.evidence.support_share >= 0.10

    assert _infer(pairs, min_supporting_holders=1).action_type == SPLIT


def test_a_genuine_split_clears_both_support_gates() -> None:
    """The control: the same construction with a real cluster is accepted, so
    the two tests above are rejecting for the stated reason and not because the
    fixture cannot produce a split at all."""
    action = _infer(_tuned_population(holders=100, supporting=30))
    assert action.action_type == SPLIT
    assert action.evidence.support_share == pytest.approx(0.30)


# ---------------------------------------------------------------------------
# Stock dividends, end to end
#
# The candidate space contains 11/10, 9/8, 6/5 and 5/4, and `snap_to_simple_ratio`
# was tested directly. That tests a component: it says nothing about whether a
# dividend-shaped population survives the consensus and price gates, which is the
# claim anyone reading the module actually relies on.
# ---------------------------------------------------------------------------


def _rebased(
    ratio: float,
    *,
    holders: int = 200,
    support: float = 0.35,
    price_before: float = 100.0,
    price_move: float = 1.0,
    purchase: bool = False,
) -> list[HolderPair]:
    """A population that moved by `ratio`.

    `purchase=True` leaves the price where it was — managers bought more of the
    same thing. Otherwise the price rebases by the factor, which is what an
    issuer distributing shares does and what separates the two cases.
    """
    price_after = price_before * price_move
    if not purchase:
        price_after /= ratio
    pairs: list[HolderPair] = []
    supporting = int(holders * support)
    for i in range(holders):
        if i < supporting:
            own = ratio
        else:
            step = 0.04 + 0.004 * ((i - supporting) // 2)
            own = ratio + step if (i - supporting) % 2 == 0 else ratio - step
        before = 100_000 + i * 137
        pairs.append(
            HolderPair(
                cik=f"{i:010d}",
                cusip=NVDA,
                shares_before=before,
                shares_after=before * own,
                value_before=before * price_before,
                value_after=before * own * price_after,
            )
        )
    return pairs


@pytest.mark.parametrize(
    ("label", "ratio", "expected"),
    [
        ("10% stock dividend", 1.1, Fraction(11, 10)),
        ("12.5% stock dividend", 1.125, Fraction(9, 8)),
        ("20% stock dividend", 1.2, Fraction(6, 5)),
        ("25% stock dividend", 1.25, Fraction(5, 4)),
        ("3-for-2", 1.5, Fraction(3, 2)),
    ],
)
def test_a_stock_dividend_survives_every_gate(label: str, ratio: float, expected: Fraction) -> None:
    """Not just the snap: the whole pipeline, ending in a verdict.

    US banks and REITs distribute shares at these rates routinely, and without
    this every holder of one is reported as having added to the position.
    """
    action = _infer(_rebased(ratio))
    assert action.action_type == SPLIT, f"{label} was refused: {action.method}"
    assert Fraction(action.numerator, action.denominator) == expected


def test_an_accumulation_wave_at_dividend_scale_is_not_a_dividend() -> None:
    """The reason small ratios are dangerous.

    A 10% increase across a population is an ordinary quarter of buying, and it
    is only distinguishable from a 10% distribution by what the price did: an
    issuer distributing shares rebases the price, a wave of buyers does not.
    """
    dividend = _infer(_rebased(1.1))
    buying = _infer(_rebased(1.1, purchase=True))

    assert dividend.action_type == SPLIT
    assert buying.action_type == NO_ACTION
    assert buying.method == "price-control-rejected"


def test_a_five_percent_move_is_declined_rather_than_guessed() -> None:
    """The documented gap, pinned so it cannot change silently.

    21/20 is not in the candidate space: at the snap tolerance it would claim
    every median from roughly 1.03 to 1.07, which is an ordinary quarter of
    accumulation. Buying that coverage would cost more than it returns.
    """
    action = _infer(_rebased(1.05))
    assert action.action_type == NO_ACTION
    assert action.method == "no-simple-factor"


def _store_with_action(
    confidence: float, *, action_type: str = SPLIT, cusip: str = "ZZZ111111"
) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(":memory:")
    splits.ensure_tables(con)
    con.execute(
        "INSERT INTO ref.corporate_action (cusip, period_before, period_after, action_type, "
        "factor_num, factor_den, factor, confidence, method, holders, priced_holders, "
        "supporting_holders, support_share, unchanged_share, exact_multiple_share, "
        "old_basis_share) VALUES "
        "(?, DATE '2026-03-31', DATE '2026-06-30', ?, 10, 1, 10.0, ?, "
        "'consensus', 40, 30, 34, 0.85, 0.0, 0.9, 0.05)",
        [cusip, action_type, confidence],
    )
    con.execute(
        "INSERT INTO ref.corporate_action_scan (period_before, period_after) "
        "VALUES (DATE '2026-03-31', DATE '2026-06-30')"
    )
    return con


def test_a_confidence_filter_does_not_make_a_span_look_action_free() -> None:
    """Filtering an action out must not read as "scanned, and nothing here".

    `covered` exists so that "nobody looked" cannot masquerade as "no split".
    A confidence filter reintroduced exactly that failure one level up: the
    boundary stayed in the scan list while its action was dropped, so the span
    came back ratio 1.0, covered, verified. The caller cannot tell that from a
    genuinely uneventful quarter, and a year-over-year delta built on it is
    silently wrong by a factor of ten.
    """
    con = _store_with_action(0.85)
    before, after = date(2026, 3, 31), date(2026, 6, 30)

    shown = splits.load_calendar(con, min_confidence=0.0).span("ZZZ111111", before, after)
    assert shown.ratio == Fraction(10, 1)
    assert shown.verified

    hidden = splits.load_calendar(con, min_confidence=0.9).span("ZZZ111111", before, after)
    assert hidden.ratio == Fraction(1, 1), "the action is withheld, so the ratio is neutral"
    assert hidden.covered, "the boundary really was scanned — this is not a gap"
    assert hidden.suppressed == ((before, after),)
    assert not hidden.verified, "withheld is not the same claim as absent"


def test_suppression_is_scoped_to_the_security_it_happened_to() -> None:
    """Withholding one security's action says nothing about any other."""
    con = _store_with_action(0.85)
    cal = splits.load_calendar(con, min_confidence=0.9)
    other = cal.span("AAA000000", date(2026, 3, 31), date(2026, 6, 30))
    assert other.suppressed == ()
    assert other.verified


def test_nothing_is_suppressed_when_no_filter_is_applied() -> None:
    """The default path must not pay for a feature it does not use."""
    con = _store_with_action(0.95)
    cal = splits.load_calendar(con)
    assert cal.suppressed == ()
    assert cal.span("ZZZ111111", date(2026, 3, 31), date(2026, 6, 30)).verified


@pytest.mark.parametrize(
    ("factor", "expect_saturated"),
    [(2.0, False), (3.0, True), (10.0, True)],
)
def test_price_credit_saturates_at_the_decisive_move(factor: float, expect_saturated: bool) -> None:
    """Pins the curve that `docs/KNOWN-ISSUES.md` describes.

    That entry once claimed a sub-3-for-1 split earned *no* price credit; it
    earns 0.631, capping confidence at 0.889 rather than excluding it.

    Calls the real scorer. An earlier version of this test re-implemented the
    formula in the test body and asserted against its own arithmetic, so it
    would have stayed green through any change to the production curve or
    weights — the exact drift its docstring claimed to prevent.
    """
    perfect = SplitEvidence(
        holders=200,
        priced_holders=200,
        median_share_ratio=factor,
        supporting_holders=200,
        support_share=1.0,
        unchanged_share=0.0,
        exact_multiple_share=1.0,
        median_price_ratio=1 / factor,
        adjusted_price_move=0.0,
        price_improvement=1.0,
    )
    got = splits._confidence(perfect, priced_available=True)

    assert got >= MIN_SPLIT_CONFIDENCE, "a clean action must always clear the gate"
    if expect_saturated:
        assert got == pytest.approx(1.0, abs=1e-3), "3x and above reach full confidence"
    else:
        assert 0.85 < got < 1.0, "a 2-for-1 is capped below 1.0 by the price term, but not excluded"


def test_max_old_basis_share_still_clears_every_action_ever_detected() -> None:
    """The gate must stay at or above the true class's observed ceiling.

    Measured across eight real boundaries (2024-03-31 -> 2026-03-31, 115
    accepted actions) the positive class tops out at 0.250 — a 1-for-6 reverse
    split, `003009107`, sitting on the threshold with no margin at all.
    Lowering `MAX_OLD_BASIS_SHARE` below that starts rejecting genuine
    corporate actions immediately: 0.20 loses one, 0.15 loses five.

    Forward splits are a different population entirely (max 0.174), which is
    why this is expressed as a floor on the constant rather than a range.
    """
    observed_ceiling = 0.250
    assert observed_ceiling <= MAX_OLD_BASIS_SHARE, (
        f"{MAX_OLD_BASIS_SHARE} would reject a real 1-for-6 reverse split; "
        "see docs/KNOWN-ISSUES.md for the eight-boundary measurement"
    )


def test_a_withheld_reverse_split_is_reported_as_suppressed() -> None:
    """The stored value is `REVERSE-SPLIT`; a literal `'REVERSE_SPLIT'` matches nothing.

    The first version of the suppression query hand-typed the action types with
    an underscore, so no reverse split was ever reported as withheld — leaving
    the exact "withheld looks like absent" bug this feature exists to prevent
    live for the class with the *largest* ratio distortion. A 1-for-10 held back
    by a confidence filter came back ratio 1.0, covered, verified.
    """
    con = _store_with_action(0.85, action_type=REVERSE_SPLIT)
    before, after = date(2026, 3, 31), date(2026, 6, 30)

    span = splits.load_calendar(con, min_confidence=0.9).span("ZZZ111111", before, after)
    assert span.suppressed == ((before, after),)
    assert not span.verified


def test_the_suppression_query_honours_cusip_and_period_scoping() -> None:
    """Scoping must filter, not decorate the ORDER BY.

    The first version appended `AND cusip = ?` after `ORDER BY`, which DuckDB
    accepts — it reads `cusip AND cusip = ?` as a boolean sort key — so the
    filter silently disappeared and the statement blew up with a cast error only
    once a row came back. Two securities, ask for one.
    """
    con = _store_with_action(0.85, cusip="AAA111111")
    con.execute(
        "INSERT INTO ref.corporate_action (cusip, period_before, period_after, action_type, "
        "factor_num, factor_den, factor, confidence, method, holders, priced_holders, "
        "supporting_holders, support_share, unchanged_share, exact_multiple_share, "
        "old_basis_share) VALUES "
        "('BBB222222', DATE '2026-03-31', DATE '2026-06-30', 'SPLIT', 10, 1, 10.0, 0.85, "
        "'consensus', 40, 30, 34, 0.85, 0.0, 0.9, 0.05)"
    )

    scoped = splits.load_calendar(con, cusip="AAA111111", min_confidence=0.9)
    assert {c for c, _, _ in scoped.suppressed} == {"AAA111111"}

    by_period = splits.load_calendar(con, period_after=date(2026, 6, 30), min_confidence=0.9)
    assert {c for c, _, _ in by_period.suppressed} == {"AAA111111", "BBB222222"}


def test_suppressed_lookup_does_not_rescan_the_whole_calendar() -> None:
    """`span()` runs once per paired position — 1.5M on a real boundary.

    A linear scan of `suppressed` per lookup reintroduces the minutes-per-quarter
    of pure searching that `_index` exists to avoid. Asserted structurally rather
    than by timing: the index must key every withheld CUSIP, so a lookup is a
    dict hit rather than a walk.
    """
    con = _store_with_action(0.85, cusip="AAA111111")
    for cu in ("BBB222222", "ccc333333"):  # lower-case on purpose
        con.execute(
            "INSERT INTO ref.corporate_action (cusip, period_before, period_after, "
            "action_type, factor_num, factor_den, factor, confidence, method, holders, "
            "priced_holders, supporting_holders, support_share, unchanged_share, "
            "exact_multiple_share, old_basis_share) VALUES "
            "(?, DATE '2026-03-31', DATE '2026-06-30', 'SPLIT', 10, 1, 10.0, 0.85, "
            "'consensus', 40, 30, 34, 0.85, 0.0, 0.9, 0.05)",
            [cu],
        )
    cal = splits.load_calendar(con, min_confidence=0.9)
    assert set(cal._suppressed_index) == {"AAA111111", "BBB222222", "CCC333333"}

    # Built directly rather than through the loader, because the loader already
    # canonicalises. `_index` keys are upper-cased, so a calendar constructed
    # with a raw cusip must canonicalise `suppressed` too or the two disagree
    # and a withheld action silently stops being reported.
    direct = splits.SplitCalendar(
        actions=(),
        boundaries=((date(2026, 3, 31), date(2026, 6, 30)),),
        suppressed=(("  ddd444444 ", date(2026, 3, 31), date(2026, 6, 30)),),
    )
    assert set(direct._suppressed_index) == {"DDD444444"}
    span = direct.span("DDD444444", date(2026, 3, 31), date(2026, 6, 30))
    assert span.suppressed == ((date(2026, 3, 31), date(2026, 6, 30)),)
    assert not span.verified
