"""Account figures: the stored snapshot, where balance and equity come from, and the arithmetic
of profit targets, the total loss buffer and the declared daily loss; plus signed money."""

import ast
import dataclasses
import datetime as dt
import json
import math
import re
import sys
from pathlib import Path

import pytest

import propbot.risk
from propbot.core.clock import ms_from_datetime
from propbot.notify.format import ISTANBUL, fmt_clock, fmt_date, fmt_signed_money
from propbot.risk import account as account_module
from propbot.risk.account import (
    AccountFigures,
    DeclaredDailyLoss,
    FigureSource,
    ManualSnapshot,
    TargetProgress,
    TotalLossBuffer,
    account_figures,
    current_prop_day,
    daily_loss_limit_amount,
    declared_daily_loss,
    parse_snapshot,
    snapshot_text,
    target_progress,
    total_loss_buffer,
)
from propbot.risk.loader import load_venue_profile
from propbot.risk.venue import (
    DailyLossBasis,
    DailyReset,
    MaxLossType,
    ProfitTargets,
    VenueProfile,
)
from support.paths import CONFIG_FIXTURES

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
NOW_MS = ms_from_datetime(dt.datetime(2026, 7, 21, 17, 30, tzinfo=dt.UTC))
TODAY = dt.date(2026, 7, 21)
# 100000 USD; targets 10 % and 5 %; daily loss 5 %; max loss 10 %, static; the prop day
# rolls over at 00:00 Prague; daily loss counted from the balance at the reset.
VENUE = load_venue_profile(CONFIG_FIXTURES / "valid" / "venues" / "sample_2step.yaml")
# A second profile that shares no number with the first: 50000, one phase of 8 %, daily
# loss 4 %, max loss 8 %, reset at 17:00 New York, daily loss from the higher of balance and
# equity at the reset.
OTHER = VENUE.model_copy(
    update={
        "initial_balance": 50_000.0,
        "profit_target_pct": ProfitTargets(phase1=8.0, phase2=None),
        "daily_loss_limit_pct": 4.0,
        "max_loss_pct": 8.0,
        "daily_reset": DailyReset(tz="America/New_York", time="17:00"),
        "daily_loss_basis": DailyLossBasis.MAX_BALANCE_EQUITY_AT_RESET,
    }
)
DEFAULT_FIGURES = AccountFigures(
    balance=100_000.0,
    equity=100_000.0,
    source=FigureSource.DEFAULT,
    snapshot=None,
    stale=False,
    unreadable=False,
)

VALID_DOCUMENT: dict[str, object] = {
    "v": 1,
    "balance": 104000.0,
    "equity": 103000.0,
    "day_start_balance": 104500.0,
    "entered_at_ms": NOW_MS,
}
VALID_SNAPSHOT = ManualSnapshot(
    balance=104_000.0, equity=103_000.0, day_start_balance=104_500.0, entered_at_ms=NOW_MS
)


def stored(**changes: object) -> str:
    """The stored text of the valid snapshot with some fields replaced."""
    return json.dumps(VALID_DOCUMENT | changes)


def stored_without(field: str) -> str:
    return json.dumps({name: value for name, value in VALID_DOCUMENT.items() if name != field})


def snapshot(
    *,
    equity: float,
    day_start: float | None,
    balance: float = 104_000.0,
    entered_at_ms: int = NOW_MS,
) -> ManualSnapshot:
    return ManualSnapshot(
        balance=balance, equity=equity, day_start_balance=day_start, entered_at_ms=entered_at_ms
    )


def reset_ms(venue: VenueProfile, day: dt.date) -> int:
    """The instant at which prop day `day` begins, from the profile's own reset."""
    reset = venue.daily_reset
    return ms_from_datetime(dt.datetime.combine(day, reset.time_of_day, tzinfo=reset.zone))


# --- the stored snapshot ----------------------------------------------------------------------


def test_snapshot_text_is_versioned_json_with_sorted_keys() -> None:
    text = snapshot_text(
        ManualSnapshot(
            balance=104_000.0,
            equity=103_000.5,
            day_start_balance=None,
            entered_at_ms=1_784_655_000_000,
        )
    )

    assert text == (
        '{"balance": 104000.0, "day_start_balance": null, "entered_at_ms": 1784655000000, '
        '"equity": 103000.5, "v": 1}'
    )


@pytest.mark.parametrize("day_start", [104_500.0, 0.01, None])
def test_a_snapshot_survives_the_round_trip(day_start: float | None) -> None:
    original = snapshot(equity=103_000.5, day_start=day_start)

    assert parse_snapshot(snapshot_text(original)) == original


def test_whole_numbers_in_the_stored_text_are_read_as_floats() -> None:
    parsed = parse_snapshot(stored(balance=104000, equity=103000, day_start_balance=104500))

    assert parsed == VALID_SNAPSHOT
    assert [type(value) for value in (parsed.balance, parsed.equity, parsed.day_start_balance)] == [
        float,
        float,
        float,
    ]


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_snapshot_text_refuses_a_number_json_cannot_hold(value: float) -> None:
    with pytest.raises(ValueError, match="not JSON compliant"):
        snapshot_text(snapshot(equity=value, day_start=None))


_FORMAT = "unknown snapshot format"
_NOT_A_NUMBER = "not a number"
_NOT_AN_AMOUNT = "not a positive amount of at most 10**12"
_TOO_LONG = "snapshot is longer than the format allows"
# The panel's form takes twelve digits and two decimals; a float keeps cents apart far beyond.
LARGEST_AMOUNT = 1_000_000_000_000.0
LARGEST_TYPED_AMOUNT = 999_999_999_999.99
_NOT_AN_INSTANT = "entered_at_ms is not an integer"
_NOT_SHOWABLE = "entered_at_ms is not an instant a clock can show"
# Two days inside what datetime can hold: 0001-01-03T00:00:00Z and 9999-12-29T23:59:59.999Z.
FIRST_SHOWABLE_MS = -62_135_424_000_000
LAST_SHOWABLE_MS = 253_402_127_999_999
# Far beyond the depth at which the JSON decoder gives up, and far longer than the format.
NESTED_TOO_DEEP = "[" * 100_000


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        pytest.param("[]", _FORMAT, id="a list"),
        pytest.param("null", _FORMAT, id="null"),
        pytest.param("104000", _FORMAT, id="a bare number"),
        pytest.param('"104000"', _FORMAT, id="a bare string"),
        pytest.param(stored(v=2), _FORMAT, id="another version"),
        pytest.param(stored(v="1"), _FORMAT, id="version as text"),
        pytest.param(stored(v=None), _FORMAT, id="version null"),
        pytest.param(stored_without("v"), _FORMAT, id="version missing"),
        pytest.param(stored(balance=True), _NOT_A_NUMBER, id="balance true"),
        pytest.param(stored(equity=False), _NOT_A_NUMBER, id="equity false"),
        pytest.param(stored(day_start_balance=True), _NOT_A_NUMBER, id="day start true"),
        pytest.param(stored(balance="104000"), _NOT_A_NUMBER, id="balance as text"),
        pytest.param(stored(equity="103000.0"), _NOT_A_NUMBER, id="equity as text"),
        pytest.param(stored(day_start_balance="104500"), _NOT_A_NUMBER, id="day start as text"),
        pytest.param(stored(balance=[104000.0]), _NOT_A_NUMBER, id="balance in a list"),
        pytest.param(stored(balance=None), _NOT_A_NUMBER, id="balance null"),
        pytest.param(stored(equity=None), _NOT_A_NUMBER, id="equity null"),
        pytest.param(stored_without("balance"), _FORMAT, id="balance missing"),
        pytest.param(stored_without("equity"), _FORMAT, id="equity missing"),
        pytest.param(stored_without("day_start_balance"), _FORMAT, id="day start missing"),
        pytest.param(stored(pad="x"), _FORMAT, id="a member the panel never writes"),
        pytest.param(stored(v=True), _FORMAT, id="version true"),
        pytest.param(stored(v=1.0), _FORMAT, id="version 1.0"),
        pytest.param(stored(balance=0), _NOT_AN_AMOUNT, id="balance zero"),
        pytest.param(stored(equity=0.0), _NOT_AN_AMOUNT, id="equity zero"),
        pytest.param(stored(day_start_balance=0), _NOT_AN_AMOUNT, id="day start zero"),
        pytest.param(stored(balance=-104000.0), _NOT_AN_AMOUNT, id="balance negative"),
        pytest.param(stored(equity=-0.01), _NOT_AN_AMOUNT, id="equity negative"),
        pytest.param(stored(day_start_balance=-1), _NOT_AN_AMOUNT, id="day start negative"),
        pytest.param(stored(balance=math.nan), _NOT_AN_AMOUNT, id="balance NaN"),
        pytest.param(stored(equity=math.inf), _NOT_AN_AMOUNT, id="equity Infinity"),
        pytest.param(stored(day_start_balance=-math.inf), _NOT_AN_AMOUNT, id="day start -Infinity"),
        pytest.param(
            '{"v": 1, "balance": 1e999, "equity": 1, "day_start_balance": 1, "entered_at_ms": 1}',
            _NOT_AN_AMOUNT,
            id="balance 1e999",
        ),
        pytest.param(stored(entered_at_ms=1.5), _NOT_AN_INSTANT, id="entered 1.5"),
        pytest.param(stored(entered_at_ms=float(NOW_MS)), _NOT_AN_INSTANT, id="entered as float"),
        pytest.param(stored(entered_at_ms=str(NOW_MS)), _NOT_AN_INSTANT, id="entered as text"),
        pytest.param(stored(entered_at_ms=True), _NOT_AN_INSTANT, id="entered true"),
        pytest.param(stored(entered_at_ms=None), _NOT_AN_INSTANT, id="entered null"),
        pytest.param(stored_without("entered_at_ms"), _FORMAT, id="entered missing"),
        # An integer of 31 digits: far beyond what holds cents, and compared without float().
        pytest.param(stored(balance=10**30), _NOT_AN_AMOUNT, id="balance of 31 digits"),
        pytest.param(stored(equity=10**30), _NOT_AN_AMOUNT, id="equity of 31 digits"),
        pytest.param(stored(day_start_balance=10**30), _NOT_AN_AMOUNT, id="day start of 31 digits"),
        pytest.param(
            stored(balance=math.nextafter(LARGEST_AMOUNT, math.inf)),
            _NOT_AN_AMOUNT,
            id="balance one float above the largest amount",
        ),
        # An integer of 401 digits overflows float(); the text is too long before that matters.
        pytest.param(stored(balance=10**400), _TOO_LONG, id="balance of 401 digits"),
        pytest.param(stored(entered_at_ms=10**400), _TOO_LONG, id="entered of 401 digits"),
        pytest.param(stored(entered_at_ms=10**17), _NOT_SHOWABLE, id="entered in year 3170843"),
        pytest.param(
            stored(entered_at_ms=-(10**17)), _NOT_SHOWABLE, id="entered long before year 1"
        ),
        pytest.param(stored(entered_at_ms=10**30), _NOT_SHOWABLE, id="entered of 31 digits"),
        pytest.param(
            stored(entered_at_ms=LAST_SHOWABLE_MS + 1), _NOT_SHOWABLE, id="entered 1 ms too late"
        ),
        pytest.param(
            stored(entered_at_ms=FIRST_SHOWABLE_MS - 1), _NOT_SHOWABLE, id="entered 1 ms too early"
        ),
    ],
)
def test_parse_snapshot_refuses_what_the_panel_did_not_write(text: str, reason: str) -> None:
    with pytest.raises(ValueError, match=f"^{re.escape(reason)}$"):
        parse_snapshot(text)


@pytest.mark.parametrize(
    "text",
    [
        '{"v": 2, "v": 1, "balance": 104000.0, "equity": 103000.0, "day_start_balance": null,'
        ' "entered_at_ms": 1}',
        '{"v": 1, "balance": 1e999, "balance": 104000.0, "equity": 103000.0,'
        ' "day_start_balance": null, "entered_at_ms": 1}',
        '{"v": 1, "balance": 104000.0, "equity": 103000.0, "equity": 103000.0,'
        ' "day_start_balance": null, "entered_at_ms": 1}',
    ],
    ids=["another version first", "an unusable amount first", "the same value twice"],
)
def test_parse_snapshot_refuses_a_member_that_is_written_twice(text: str) -> None:
    # The decoder would keep the last value without a word and the five names would still be
    # there: a version 2, or an amount nobody validated, would pass unseen.
    with pytest.raises(ValueError, match=r"^snapshot repeats a member$"):
        parse_snapshot(text)


def test_the_document_the_refusals_start_from_is_itself_accepted() -> None:
    # Each refused text above differs from this one in a single field.
    assert parse_snapshot(stored()) == VALID_SNAPSHOT
    assert parse_snapshot(stored(day_start_balance=None)) == dataclasses.replace(
        VALID_SNAPSHOT, day_start_balance=None
    )


@pytest.mark.parametrize("text", ["", "not json", "{", "{'v': 1}", stored()[:-1]])
def test_parse_snapshot_refuses_text_that_is_not_json(text: str) -> None:
    with pytest.raises(json.JSONDecodeError):
        parse_snapshot(text)


@pytest.mark.parametrize(
    "text",
    [
        NESTED_TOO_DEEP,
        '{"v": 1, "balance": ' + NESTED_TOO_DEEP,
        stored() + " " * (257 - len(stored())),
        stored(pad="x" * 300),
    ],
    ids=["nested without end", "nested inside a field", "one character too long", "padded"],
)
def test_parse_snapshot_refuses_a_text_longer_than_the_format(text: str) -> None:
    # Before decoding: nesting this deep makes the decoder raise RecursionError, which the
    # callers do not expect, and a padded record would be decoded on every refresh.
    with pytest.raises(ValueError, match=f"^{re.escape(_TOO_LONG)}$"):
        parse_snapshot(text)


def test_the_longest_text_the_format_allows_is_256_characters() -> None:
    padded = stored() + " " * (256 - len(stored()))

    assert len(padded) == 256
    assert parse_snapshot(padded) == VALID_SNAPSHOT


def test_the_format_itself_stays_far_below_that_length() -> None:
    # The longest float literals there are (23 characters) and the longest stamp.
    longest = ManualSnapshot(
        balance=2.2250738585072014e-308,
        equity=2.2250738585072014e-308,
        day_start_balance=2.2250738585072014e-308,
        entered_at_ms=FIRST_SHOWABLE_MS,
    )

    assert len(snapshot_text(longest)) == 159
    assert parse_snapshot(snapshot_text(longest)) == longest


def test_the_largest_amount_a_snapshot_may_carry() -> None:
    assert LARGEST_AMOUNT == 10**12
    assert parse_snapshot(stored(balance=LARGEST_AMOUNT)).balance == LARGEST_AMOUNT
    assert parse_snapshot(stored(balance=10**12)).balance == LARGEST_AMOUNT


def test_every_amount_the_panels_form_can_hold_is_accepted_to_the_cent() -> None:
    # Twelve digits and two decimals is the most the form takes. Neighbouring cents are still
    # different floats there; they only start to collide at 2**46 (about 7e13).
    largest = parse_snapshot(stored(balance=LARGEST_TYPED_AMOUNT)).balance
    one_cent_less = parse_snapshot(stored(balance=999_999_999_999.98)).balance

    assert largest == LARGEST_TYPED_AMOUNT
    assert one_cent_less != largest
    assert float("70368744177664.06") == float("70368744177664.07")  # 2**46: cents collide


@pytest.mark.parametrize("entered_at_ms", [FIRST_SHOWABLE_MS, LAST_SHOWABLE_MS])
def test_the_first_and_the_last_instant_a_snapshot_may_carry(entered_at_ms: int) -> None:
    assert parse_snapshot(stored(entered_at_ms=entered_at_ms)).entered_at_ms == entered_at_ms


@pytest.mark.parametrize("entered_at_ms", [FIRST_SHOWABLE_MS, LAST_SHOWABLE_MS])
@pytest.mark.parametrize("time", ["00:00", "23:59"])
@pytest.mark.parametrize(
    "zone",
    [
        "Asia/Manila",
        "America/Metlakatla",
        "Pacific/Kiritimati",
        "Etc/GMT+12",
        "Europe/Prague",
        "America/New_York",
    ],
)
def test_an_accepted_instant_can_be_shown_in_the_farthest_zones(
    zone: str, time: str, entered_at_ms: int
) -> None:
    # Today's map ends at UTC+14 and UTC-12, but the local mean times of year 1 go further:
    # Manila is 15:56 behind UTC there and Metlakatla 15:13 ahead. Whatever parse_snapshot
    # lets through must survive the prop-day lookup and the Istanbul wall clock of the label.
    venue = VENUE.model_copy(update={"daily_reset": DailyReset(tz=zone, time=time)})

    figures = account_figures(venue, stored(entered_at_ms=entered_at_ms), NOW_MS)

    assert figures.source is FigureSource.MANUAL
    assert figures.stale
    assert current_prop_day(venue, entered_at_ms).year in (1, 9999)
    assert fmt_date(entered_at_ms, ISTANBUL)[-5:] in ("01-03", "12-30")
    assert len(fmt_clock(entered_at_ms, ISTANBUL)) == 5


# --- prop day and where the figures come from -------------------------------------------------


@pytest.mark.parametrize("venue", [VENUE, OTHER], ids=["Prague 00:00", "New York 17:00"])
def test_the_prop_day_changes_at_the_profiles_reset(venue: VenueProfile) -> None:
    reset = reset_ms(venue, TODAY)

    assert current_prop_day(venue, reset - 1) == TODAY - dt.timedelta(days=1)
    assert current_prop_day(venue, reset) == TODAY
    assert current_prop_day(venue, reset + DAY_MS - 1) == TODAY


def test_without_a_snapshot_the_figures_are_the_profiles_initial_balance() -> None:
    assert account_figures(VENUE, None, NOW_MS) == DEFAULT_FIGURES
    assert account_figures(OTHER, None, NOW_MS) == dataclasses.replace(
        DEFAULT_FIGURES, balance=50_000.0, equity=50_000.0
    )


def test_a_stored_snapshot_gives_manual_figures() -> None:
    entered = snapshot(equity=103_000.0, day_start=104_500.0, entered_at_ms=NOW_MS - HOUR_MS)

    assert account_figures(VENUE, snapshot_text(entered), NOW_MS) == AccountFigures(
        balance=104_000.0,
        equity=103_000.0,
        source=FigureSource.MANUAL,
        snapshot=entered,
        stale=False,
        unreadable=False,
    )


@pytest.mark.parametrize("venue", [VENUE, OTHER], ids=["Prague 00:00", "New York 17:00"])
@pytest.mark.parametrize(
    ("entered_offset_ms", "now_offset_ms", "stale"),
    [
        pytest.param(-HOUR_MS, -1, False, id="both before the reset"),
        pytest.param(-1, 0, True, id="just before, then the reset itself"),
        pytest.param(-1, 1, True, id="just before, then just after"),
        pytest.param(0, 1, False, id="both after the reset"),
        pytest.param(0, DAY_MS - 1, False, id="the last millisecond of the day"),
        pytest.param(0, DAY_MS, True, id="the next reset"),
        pytest.param(HOUR_MS, -1, True, id="entered on a later prop day than now"),
    ],
)
def test_manual_figures_go_stale_across_the_venues_reset(
    venue: VenueProfile, entered_offset_ms: int, now_offset_ms: int, stale: bool
) -> None:
    # No clock change in either zone within a day of 2026-07-21: the next reset is 24 h on.
    reset = reset_ms(venue, TODAY)
    entered = snapshot(equity=103_000.0, day_start=None, entered_at_ms=reset + entered_offset_ms)

    figures = account_figures(venue, snapshot_text(entered), reset + now_offset_ms)

    assert figures == AccountFigures(
        balance=104_000.0,
        equity=103_000.0,
        source=FigureSource.MANUAL,
        snapshot=entered,
        stale=stale,
        unreadable=False,
    )


def test_staleness_follows_the_real_reset_on_a_25_hour_day() -> None:
    # 2026-10-25 lasts 25 hours in Prague (CEST -> CET at 03:00).
    reset = reset_ms(VENUE, dt.date(2026, 10, 25))
    text = snapshot_text(snapshot(equity=103_000.0, day_start=None, entered_at_ms=reset))

    assert not account_figures(VENUE, text, reset + 25 * HOUR_MS - 1).stale
    assert account_figures(VENUE, text, reset + 25 * HOUR_MS).stale


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not json",
        "[]",
        '{"v": 1, "balance": "lots"}',
        stored(v=2),
        stored(equity=-1),
        stored(entered_at_ms=1.5),
        # A record edited by hand: each of these used to raise instead of being refused.
        stored(balance=10**400),
        stored(entered_at_ms=10**17),
        stored(entered_at_ms=LAST_SHOWABLE_MS + 1),
        NESTED_TOO_DEEP,
    ],
)
def test_unreadable_text_gives_the_default_and_says_so(text: str) -> None:
    assert account_figures(VENUE, text, NOW_MS) == dataclasses.replace(
        DEFAULT_FIGURES, unreadable=True
    )


# --- profit targets ---------------------------------------------------------------------------


def test_progress_towards_both_phase_targets() -> None:
    # 10 % and 5 % of 100000: 4000 gained is 40 % of the first target and 80 % of the second.
    assert target_progress(VENUE, 104_000.0) == (
        TargetProgress(
            phase=1, target_pct=10.0, target_amount=10_000.0, gained=4_000.0, fraction=0.4
        ),
        TargetProgress(
            phase=2, target_pct=5.0, target_amount=5_000.0, gained=4_000.0, fraction=0.8
        ),
    )


def test_a_single_phase_program_has_one_target() -> None:
    # 8 % of 50000.
    assert target_progress(OTHER, 51_000.0) == (
        TargetProgress(
            phase=1, target_pct=8.0, target_amount=4_000.0, gained=1_000.0, fraction=0.25
        ),
    )


@pytest.mark.parametrize(
    ("balance", "gained", "fractions"),
    [
        pytest.param(100_000.0, 0.0, (0.0, 0.0), id="at the start"),
        pytest.param(95_000.0, -5_000.0, (-0.5, -1.0), id="below the start"),
        pytest.param(110_000.0, 10_000.0, (1.0, 2.0), id="on the first target"),
        pytest.param(112_000.0, 12_000.0, (1.2, 2.4), id="above both targets"),
    ],
)
def test_progress_is_signed_and_not_clamped(
    balance: float, gained: float, fractions: tuple[float, float]
) -> None:
    progress = target_progress(VENUE, balance)

    assert [target.gained for target in progress] == [gained, gained]
    assert tuple(target.fraction for target in progress) == fractions


# --- total (max) loss buffer ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("balance", "equity", "remaining", "fraction"),
    [
        pytest.param(104_000.0, 103_000.0, 13_000.0, 1.3, id="equity below balance"),
        pytest.param(95_000.0, 96_000.0, 5_000.0, 0.5, id="equity above balance"),
        pytest.param(90_000.0, 90_000.0, 0.0, 0.0, id="at the floor"),
        pytest.param(91_000.0, 88_000.0, -2_000.0, -0.2, id="below the floor"),
    ],
)
def test_static_total_loss_buffer_counts_the_lower_of_balance_and_equity(
    balance: float, equity: float, remaining: float, fraction: float
) -> None:
    # Max loss 10 % of 100000: the floor is 90000.
    assert total_loss_buffer(VENUE, balance, equity) == TotalLossBuffer(
        allowance=10_000.0, floor=90_000.0, remaining=remaining, fraction=fraction
    )


def test_total_loss_buffer_uses_the_profiles_own_numbers() -> None:
    # Max loss 8 % of 50000: the floor is 46000.
    assert total_loss_buffer(OTHER, 51_000.0, 50_500.0) == TotalLossBuffer(
        allowance=4_000.0, floor=46_000.0, remaining=4_500.0, fraction=1.125
    )


@pytest.mark.parametrize(
    "loss_type", [kind for kind in MaxLossType if kind is not MaxLossType.STATIC]
)
def test_a_loss_type_without_a_formula_has_no_buffer(loss_type: MaxLossType) -> None:
    venue = VENUE.model_copy(update={"max_loss_type": loss_type})

    assert total_loss_buffer(venue, 95_000.0, 95_000.0) is None


# --- declared daily loss ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("venue", "amount"),
    [
        pytest.param(VENUE, 5_000.0, id="5 % of 100000"),
        pytest.param(OTHER, 2_000.0, id="4 % of 50000"),
    ],
)
def test_the_firms_daily_allowance_is_a_share_of_the_initial_balance(
    venue: VenueProfile, amount: float
) -> None:
    assert daily_loss_limit_amount(venue) == amount


def test_the_declared_loss_is_measured_against_that_same_allowance() -> None:
    # One formula for the firm's daily limit: a second copy could drift by a float bit.
    venue = VENUE.model_copy(update={"initial_balance": 123_456.78, "daily_loss_limit_pct": 3.3})

    declared = declared_daily_loss(venue, snapshot(equity=120_000.0, day_start=123_000.0))

    assert declared is not None
    assert declared.limit == daily_loss_limit_amount(venue)
    assert declared.limit == 123_456.78 * 3.3 / 100.0


def test_no_day_start_balance_gives_no_declared_loss() -> None:
    assert declared_daily_loss(VENUE, snapshot(equity=103_000.0, day_start=None)) is None


@pytest.mark.parametrize(
    ("equity", "loss", "remaining", "used_fraction", "remaining_fraction"),
    [
        pytest.param(103_000.0, 1_500.0, 3_500.0, 0.3, 0.7, id="a loss"),
        pytest.param(105_250.0, -750.0, 5_750.0, -0.15, 1.15, id="up on the day"),
        pytest.param(104_500.0, 0.0, 5_000.0, 0.0, 1.0, id="flat"),
        pytest.param(99_500.0, 5_000.0, 0.0, 1.0, 0.0, id="on the limit"),
        pytest.param(98_000.0, 6_500.0, -1_500.0, 1.3, -0.3, id="beyond the limit"),
    ],
)
def test_declared_loss_is_the_day_start_balance_minus_the_equity(
    equity: float, loss: float, remaining: float, used_fraction: float, remaining_fraction: float
) -> None:
    # Daily loss limit 5 % of 100000.
    declared = declared_daily_loss(VENUE, snapshot(equity=equity, day_start=104_500.0))

    assert declared == DeclaredDailyLoss(
        limit=5_000.0,
        loss=loss,
        remaining=remaining,
        used_fraction=used_fraction,
        remaining_fraction=remaining_fraction,
        upper_bound=False,
    )


@pytest.mark.parametrize(
    ("basis", "upper_bound"),
    [
        (DailyLossBasis.BALANCE_AT_RESET, False),
        (DailyLossBasis.MAX_BALANCE_EQUITY_AT_RESET, True),
    ],
)
def test_the_remaining_buffer_is_an_upper_bound_when_the_reset_equity_counts(
    basis: DailyLossBasis, upper_bound: bool
) -> None:
    # Daily loss limit 4 % of 50000.
    venue = OTHER.model_copy(update={"daily_loss_basis": basis})

    declared = declared_daily_loss(venue, snapshot(equity=50_500.0, day_start=52_000.0))

    assert declared == DeclaredDailyLoss(
        limit=2_000.0,
        loss=1_500.0,
        remaining=500.0,
        used_fraction=0.75,
        remaining_fraction=0.25,
        upper_bound=upper_bound,
    )


def test_declared_loss_leaves_staleness_to_the_caller() -> None:
    today = declared_daily_loss(VENUE, snapshot(equity=103_000.0, day_start=104_500.0))
    long_ago = declared_daily_loss(
        VENUE, snapshot(equity=103_000.0, day_start=104_500.0, entered_at_ms=0)
    )

    assert today is not None
    assert long_ago == today


# --- the module's contract --------------------------------------------------------------------


def test_results_are_frozen_and_keyword_only() -> None:
    progress = target_progress(VENUE, 104_000.0)[0]

    with pytest.raises(dataclasses.FrozenInstanceError):
        progress.fraction = 1.0  # type: ignore[misc]
    with pytest.raises(TypeError):
        ManualSnapshot(104_000.0, 103_000.0, None, NOW_MS)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        TotalLossBuffer(10_000.0, 90_000.0, 13_000.0, 1.3)  # type: ignore[call-arg]


def test_the_risk_package_exports_the_account_api() -> None:
    names = [
        "AccountFigures",
        "DeclaredDailyLoss",
        "FigureSource",
        "ManualSnapshot",
        "TargetProgress",
        "TotalLossBuffer",
        "account_figures",
        "current_prop_day",
        "daily_loss_limit_amount",
        "declared_daily_loss",
        "parse_snapshot",
        "snapshot_text",
        "target_progress",
        "total_loss_buffer",
    ]

    for name in names:
        assert name in propbot.risk.__all__
        assert getattr(propbot.risk, name) is getattr(account_module, name)


def test_account_math_imports_no_formatting_storage_or_web_layer() -> None:
    tree = ast.parse(Path(account_module.__file__).read_text(encoding="utf-8"))
    imports = [node for node in ast.walk(tree) if isinstance(node, ast.Import | ast.ImportFrom)]
    imported = {
        (node.module or "") if isinstance(node, ast.ImportFrom) else alias.name
        for node in imports
        for alias in node.names
    }
    internal = {name for name in imported if name.split(".")[0] == "propbot"}

    # A relative import would name a layer without the "propbot." prefix checked below.
    assert all(node.level == 0 for node in imports if isinstance(node, ast.ImportFrom))
    for layer in ("notify", "dashboard", "signals", "store", "backtest"):
        assert not any(name.split(".")[:2] == ["propbot", layer] for name in imported)
    # Pure arithmetic needs the clock conversion, the prop day and the profile; the rest is
    # the standard library.
    assert internal == {"propbot.core.clock", "propbot.core.propday", "propbot.risk.venue"}
    assert {name.split(".")[0] for name in imported - internal} <= sys.stdlib_module_names


# --- signed money (notify.format) -------------------------------------------------------------


@pytest.mark.parametrize(
    ("amount", "currency", "expected"),
    [
        (0.0, "USD", "$0"),
        (250.0, "USD", "$250"),
        (249.5, "USD", "$249.50"),
        (-250.0, "USD", "−$250"),
        (-249.5, "USD", "−$249.50"),
        (0.0, "EUR", "0 EUR"),
        (250.0, "EUR", "250 EUR"),
        (-250.0, "EUR", "−250 EUR"),
        (-1500.25, "EUR", "−1500.25 EUR"),
    ],
)
def test_signed_money(amount: float, currency: str, expected: str) -> None:
    assert fmt_signed_money(amount, currency) == expected


def test_signed_money_uses_a_real_minus_sign_and_no_plus() -> None:
    assert fmt_signed_money(-12.5, "USD")[0] == "−"
    assert "+" not in fmt_signed_money(12.5, "USD")
