"""Property tests for the account figures.

What is stored reads back unchanged, no stored text breaks the figures, and the two loss
buffers are plain differences: they add up, and they never shrink when the account is
worth more. The only formulas repeated here are the two subtractions that define the
buffers; everything else states what the numbers must satisfy.
"""

import dataclasses
import json
import math

from hypothesis import given, settings
from hypothesis import strategies as st

from propbot.notify.format import fmt_money, fmt_signed_money
from propbot.risk.account import (
    AccountFigures,
    DeclaredDailyLoss,
    FigureSource,
    ManualSnapshot,
    TotalLossBuffer,
    account_figures,
    declared_daily_loss,
    parse_snapshot,
    snapshot_text,
    total_loss_buffer,
)
from propbot.risk.loader import load_venue_profile
from propbot.risk.venue import DailyLossBasis, DailyReset, VenueProfile
from support.paths import CONFIG_FIXTURES

BASE_VENUE = load_venue_profile(CONFIG_FIXTURES / "valid" / "venues" / "sample_2step.yaml")
HOUR_MS = 3_600_000
# The longest prop day: 25 hours, when the reset zone leaves summer time.
LONGEST_PROP_DAY_MS = 25 * HOUR_MS
# Far below a cent, far above what a few float operations on account-sized amounts lose.
TOLERANCE = 1e-6

# 1 000.00 .. 1 000 000.00 in cents.
BALANCES = st.integers(100_000, 100_000_000).map(lambda cents: cents / 100)
# 0.01 % .. 99.99 %: what the profile schema accepts, in hundredths of a percent.
PERCENTS = st.integers(1, 9_999).map(lambda n: n / 100)
RESETS = st.sampled_from(
    [
        DailyReset(tz="Europe/Prague", time="00:00"),
        DailyReset(tz="America/New_York", time="17:00"),
        DailyReset(tz="UTC", time="22:30"),
        DailyReset(tz="Europe/Istanbul", time="00:00"),
    ]
)
# Any float an account of that size can show, not only whole cents.
AMOUNTS = st.floats(min_value=0.01, max_value=10_000_000.0)
# Everything the snapshot format accepts as an amount.
POSITIVE = st.floats(min_value=0, exclude_min=True, allow_nan=False, allow_infinity=False)
# Instants a clock can hand out: 2000-01-01 .. 2100-01-01 UTC, epoch milliseconds.
INSTANTS = st.integers(946_684_800_000, 4_102_444_800_000)
WAITS_MS = st.integers(0, 3 * 24 * HOUR_MS)
SNAPSHOTS = st.builds(
    ManualSnapshot,
    balance=POSITIVE,
    equity=POSITIVE,
    day_start_balance=st.none() | POSITIVE,
    entered_at_ms=st.integers(),
)
# The text the panel stores: a snapshot stamped by a clock.
VALID_TEXTS = st.builds(
    ManualSnapshot,
    balance=POSITIVE,
    equity=POSITIVE,
    day_start_balance=st.none() | POSITIVE,
    entered_at_ms=INSTANTS,
).map(snapshot_text)
# The same text with one amount replaced by a number that is no amount: the values that
# would break the figures if a refusal went missing, drawn often enough to be noticed.
NOT_AMOUNTS = st.sampled_from([0, 0.0, -0.0, -1, -0.01, math.nan, math.inf, -math.inf])
NON_AMOUNT_TEXTS = st.builds(
    lambda text, field, value: json.dumps(json.loads(text) | {field: value}),
    VALID_TEXTS,
    st.sampled_from(["balance", "equity", "day_start_balance"]),
    NOT_AMOUNTS,
)
# What a damaged field may hold otherwise. Integers stay where a float can hold them and,
# for `entered_at_ms`, where a clock can be. Beyond that the text is not refused as
# unreadable: an integer too large for a float raises OverflowError inside
# `parse_snapshot`, and an instant outside datetime's range raises (OverflowError, or
# ValueError for the year) when its prop day is looked up, exactly as in the panel before
# the arithmetic moved. That is an open finding, not a property, so no such text is drawn.
DAMAGED_VALUES = (
    st.none() | st.booleans() | st.integers(-(10**15), 10**15) | st.floats() | st.text(max_size=5)
)
DAMAGED_INSTANTS = st.none() | st.booleans() | st.floats() | st.text(max_size=5) | INSTANTS
CURRENCIES = st.sampled_from(["USD", "EUR", "GBP", "TRY"])


@st.composite
def venues(draw: st.DrawFn) -> VenueProfile:
    """The fixture profile with other numbers; the daily limit stays below the max loss."""
    daily, total = sorted(draw(st.lists(PERCENTS, min_size=2, max_size=2, unique=True)))
    return BASE_VENUE.model_copy(
        update={
            "initial_balance": draw(BALANCES),
            "daily_loss_limit_pct": daily,
            "max_loss_pct": total,
            "daily_loss_basis": draw(st.sampled_from(DailyLossBasis)),
            "daily_reset": draw(RESETS),
        }
    )


@st.composite
def damaged_texts(draw: st.DrawFn) -> str:
    """A stored snapshot with one or two fields dropped or holding something else."""
    document = json.loads(draw(VALID_TEXTS))
    fields = st.lists(st.sampled_from(sorted(document)), min_size=1, max_size=2, unique=True)
    for field in draw(fields):
        if draw(st.booleans()):
            del document[field]
        else:
            document[field] = draw(DAMAGED_INSTANTS if field == "entered_at_ms" else DAMAGED_VALUES)
    return json.dumps(document)


# Anything the state table could hold: arbitrary text, what the panel wrote, and near misses.
STORED_TEXTS = st.one_of(st.text(), VALID_TEXTS, NON_AMOUNT_TEXTS, damaged_texts())


def declared(venue: VenueProfile, *, day_start: float, equity: float) -> DeclaredDailyLoss:
    snapshot = ManualSnapshot(
        balance=day_start, equity=equity, day_start_balance=day_start, entered_at_ms=0
    )
    result = declared_daily_loss(venue, snapshot)
    assert result is not None
    return result


def buffer(venue: VenueProfile, *, balance: float, equity: float) -> TotalLossBuffer:
    result = total_loss_buffer(venue, balance, equity)
    assert result is not None
    return result


# --- the stored snapshot and the figures read from it -----------------------------------------


@given(snapshot=SNAPSHOTS)
def test_a_stored_snapshot_reads_back_unchanged(snapshot: ManualSnapshot) -> None:
    assert parse_snapshot(snapshot_text(snapshot)) == snapshot


# The values that must be refused are a small share of what is drawn, and they come in
# clusters: more examples than the default, so that almost every run holds each of them.
@settings(max_examples=300)
@given(venue=venues(), text=STORED_TEXTS, now_ms=INSTANTS)
def test_no_stored_text_breaks_the_figures(venue: VenueProfile, text: str, now_ms: int) -> None:
    figures = account_figures(venue, text, now_ms)

    assert math.isfinite(figures.balance)
    assert figures.balance > 0
    assert math.isfinite(figures.equity)
    assert figures.equity > 0
    if figures.source is FigureSource.DEFAULT:
        # A text was stored, so the default can only mean that it could not be read.
        assert figures == AccountFigures(
            balance=venue.initial_balance,
            equity=venue.initial_balance,
            source=FigureSource.DEFAULT,
            snapshot=None,
            stale=False,
            unreadable=True,
        )
    else:
        snapshot = parse_snapshot(text)
        assert dataclasses.replace(figures, stale=False) == AccountFigures(
            balance=snapshot.balance,
            equity=snapshot.equity,
            source=FigureSource.MANUAL,
            snapshot=snapshot,
            stale=False,
            unreadable=False,
        )
        day_start = snapshot.day_start_balance
        assert day_start is None or (math.isfinite(day_start) and day_start > 0)
        assert type(snapshot.entered_at_ms) is int


@given(venue=venues(), entered_at_ms=INSTANTS, waits=st.tuples(WAITS_MS, WAITS_MS).map(sorted))
def test_a_snapshot_is_fresh_when_entered_and_stays_stale_once_stale(
    venue: VenueProfile, entered_at_ms: int, waits: list[int]
) -> None:
    text = snapshot_text(
        ManualSnapshot(balance=1.0, equity=1.0, day_start_balance=None, entered_at_ms=entered_at_ms)
    )
    sooner = account_figures(venue, text, entered_at_ms + waits[0]).stale
    later = account_figures(venue, text, entered_at_ms + waits[1]).stale

    assert not account_figures(venue, text, entered_at_ms).stale
    assert later or not sooner
    if waits[1] >= LONGEST_PROP_DAY_MS:
        assert later


# --- total (max) loss buffer ------------------------------------------------------------------


@given(venue=venues(), balance=AMOUNTS, equity=AMOUNTS)
def test_total_loss_buffer_is_the_lower_of_balance_and_equity_above_one_floor(
    venue: VenueProfile, balance: float, equity: float
) -> None:
    result = buffer(venue, balance=balance, equity=equity)

    assert result.remaining == min(balance, equity) - result.floor
    assert 0 < result.allowance < venue.initial_balance
    assert math.isclose(
        result.floor + result.allowance, venue.initial_balance, rel_tol=0.0, abs_tol=TOLERANCE
    )
    # Not clamped: the fraction keeps the sign and the size of what is left.
    assert (result.fraction < 0) == (result.remaining < 0)
    assert (result.fraction > 1) == (result.remaining > result.allowance)


@given(venue=venues(), balance=AMOUNTS, equities=st.tuples(AMOUNTS, AMOUNTS).map(sorted))
def test_total_loss_buffer_never_shrinks_when_the_equity_is_higher(
    venue: VenueProfile, balance: float, equities: list[float]
) -> None:
    lower = buffer(venue, balance=balance, equity=equities[0])
    higher = buffer(venue, balance=balance, equity=equities[1])

    assert lower.remaining <= higher.remaining
    assert lower.fraction <= higher.fraction
    assert (lower.allowance, lower.floor) == (higher.allowance, higher.floor)


@given(venue=venues(), balances=st.tuples(AMOUNTS, AMOUNTS).map(sorted), equity=AMOUNTS)
def test_total_loss_buffer_never_shrinks_when_the_balance_is_higher(
    venue: VenueProfile, balances: list[float], equity: float
) -> None:
    lower = buffer(venue, balance=balances[0], equity=equity)
    higher = buffer(venue, balance=balances[1], equity=equity)

    assert lower.remaining <= higher.remaining
    assert lower.fraction <= higher.fraction


# --- declared daily loss ----------------------------------------------------------------------


@given(venue=venues(), day_start=AMOUNTS, equity=AMOUNTS)
def test_declared_loss_and_what_remains_add_up_to_the_limit(
    venue: VenueProfile, day_start: float, equity: float
) -> None:
    result = declared(venue, day_start=day_start, equity=equity)

    assert result.loss == day_start - equity
    assert 0 < result.limit < venue.initial_balance
    assert math.isclose(
        result.remaining + result.loss, result.limit, rel_tol=0.0, abs_tol=TOLERANCE
    )
    # Not clamped: a gain is a negative loss, a loss beyond the limit is more than all of it.
    assert (result.used_fraction < 0) == (equity > day_start)
    assert (result.used_fraction > 1) == (result.loss > result.limit)
    assert result.upper_bound == (
        venue.daily_loss_basis is DailyLossBasis.MAX_BALANCE_EQUITY_AT_RESET
    )


@given(venue=venues(), day_start=AMOUNTS, equities=st.tuples(AMOUNTS, AMOUNTS).map(sorted))
def test_declared_remaining_buffer_never_shrinks_when_the_equity_is_higher(
    venue: VenueProfile, day_start: float, equities: list[float]
) -> None:
    lower = declared(venue, day_start=day_start, equity=equities[0])
    higher = declared(venue, day_start=day_start, equity=equities[1])

    assert lower.remaining <= higher.remaining
    assert lower.loss >= higher.loss
    assert lower.used_fraction >= higher.used_fraction
    assert lower.limit == higher.limit


# --- signed money (notify.format) -------------------------------------------------------------


@given(cents=st.integers(-(10**12), 10**12), currency=CURRENCIES)
def test_signed_money_marks_exactly_the_negative_amounts(cents: int, currency: str) -> None:
    amount = cents / 100

    text = fmt_signed_money(amount, currency)

    assert text.startswith("−") == (amount < 0)
    assert text.removeprefix("−") == fmt_money(abs(amount), currency)
    assert "-" not in text
    assert "+" not in text
