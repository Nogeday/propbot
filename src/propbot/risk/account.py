"""Account figures the user is shown: balance, profit-target progress and loss buffers.

None of them is measured. Before Faz 3 the bot sends no orders and knows no fills, balance
or P/L (ADR-0009 item 5), so the figures start from one of two sources: the venue
profile's `initial_balance` (the real balance is unknown), or a snapshot the user typed
into the panel, kept as JSON under the state key MANUAL_ACCOUNT. From that balance the
profile's own percentages give the progress towards each phase's profit target, the
buffer left above the total (max) loss floor and, when the user also entered the balance
at the start of the prop day, the declared daily loss. No rule value is written here
(CLAUDE.md invariant 10).

Whoever shows one of these numbers labels it with where it comes from: the source, when a
snapshot was entered, whether it is stale or was unreadable, whether a remaining buffer is
only an upper bound. A default or a declaration must never read as a measurement.

Pure: no formatting, no I/O, no clock. It sits below every layer that shows the figures
(`notify` cannot import `dashboard`, which imports `notify`), so there is one copy of the
arithmetic.
"""

import datetime as dt
import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from propbot.core.clock import ms_from_datetime, utc_from_ms
from propbot.core.propday import prop_day
from propbot.risk.venue import DailyLossBasis, MaxLossType, VenueProfile

_SNAPSHOT_VERSION: Final = 1
_SNAPSHOT_FIELDS: Final = frozenset(
    {"v", "balance", "equity", "day_start_balance", "entered_at_ms"}
)
# The format cannot produce more than about 160 characters (three float literals and one
# stamp). A longer record is not the panel's, and refusing it before decoding keeps the
# decoder's work and its nesting depth small whatever the thread's stack is.
_MAX_SNAPSHOT_CHARS: Final = 256
# The panel's form takes at most twelve digits before the decimal point, so nothing it
# writes reaches this. Up to here a float also keeps every cent apart: two-decimal amounts
# start to collide at 2**46 (about 7e13), where neighbouring floats lie 1/64 apart.
_MAX_AMOUNT: Final = 10**12
# A stored instant must stay this far inside what datetime can hold. Showing it means a
# zone shift (always less than a day; the local mean times of year 1 reach almost 16
# hours) and one prop day in either direction, and that arithmetic overflows at the two
# ends of the range.
_INSTANT_MARGIN: Final = dt.timedelta(days=2)
_MIN_INSTANT_MS: Final = ms_from_datetime(dt.datetime.min.replace(tzinfo=dt.UTC) + _INSTANT_MARGIN)
_MAX_INSTANT_MS: Final = ms_from_datetime(dt.datetime.max.replace(tzinfo=dt.UTC) - _INSTANT_MARGIN)


@dataclass(frozen=True, slots=True, kw_only=True)
class ManualSnapshot:
    balance: float
    equity: float
    day_start_balance: float | None
    entered_at_ms: int


def snapshot_text(snapshot: ManualSnapshot) -> str:
    return json.dumps(
        {
            "v": _SNAPSHOT_VERSION,
            "balance": snapshot.balance,
            "equity": snapshot.equity,
            "day_start_balance": snapshot.day_start_balance,
            "entered_at_ms": snapshot.entered_at_ms,
        },
        allow_nan=False,
        sort_keys=True,
    )


def _amount(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("not a number")
    # Compared before float(): an integer of hundreds of digits overflows the conversion.
    # NaN fails the comparison too.
    if not 0 < value <= _MAX_AMOUNT:
        raise ValueError("not a positive amount of at most 10**12")
    return float(value)


def _members_once(pairs: list[tuple[str, object]]) -> dict[str, object]:
    # json keeps the last value of a repeated name without a word. The panel never repeats
    # one, so a text that does is not the panel's.
    members = dict(pairs)
    if len(members) != len(pairs):
        raise ValueError("snapshot repeats a member")
    return members


def parse_snapshot(text: str) -> ManualSnapshot:
    """Read the stored snapshot; ValueError for anything that is not the panel's format.

    Only ValueError: a record somebody edited by hand must read as unreadable, never take
    down the screen or the command that shows it. The format is strict (length, exactly
    the five members and each of them once, their types and ranges), so whatever is
    returned is safe to compute and to display. A hand edit that keeps the format and
    changes a figure cannot be told from a declaration: it is one.
    """
    if len(text) > _MAX_SNAPSHOT_CHARS:
        raise ValueError("snapshot is longer than the format allows")
    data = json.loads(text, object_pairs_hook=_members_once)
    if not isinstance(data, dict) or set(data) != _SNAPSHOT_FIELDS:
        raise ValueError("unknown snapshot format")
    version = data["v"]
    if isinstance(version, bool) or not isinstance(version, int) or version != _SNAPSHOT_VERSION:
        raise ValueError("unknown snapshot format")
    entered = data["entered_at_ms"]
    if isinstance(entered, bool) or not isinstance(entered, int):
        raise ValueError("entered_at_ms is not an integer")
    if not _MIN_INSTANT_MS <= entered <= _MAX_INSTANT_MS:
        raise ValueError("entered_at_ms is not an instant a clock can show")
    day_start = data["day_start_balance"]
    return ManualSnapshot(
        balance=_amount(data["balance"]),
        equity=_amount(data["equity"]),
        day_start_balance=None if day_start is None else _amount(day_start),
        entered_at_ms=entered,
    )


def current_prop_day(venue: VenueProfile, now_ms: int) -> dt.date:
    reset = venue.daily_reset
    return prop_day(utc_from_ms(now_ms), reset.zone, reset.time_of_day)


class FigureSource(StrEnum):
    DEFAULT = "default"  # the profile's initial_balance; the real balance is unknown
    MANUAL = "manual"  # typed into the panel by the user


@dataclass(frozen=True, slots=True, kw_only=True)
class AccountFigures:
    balance: float
    equity: float
    source: FigureSource
    snapshot: ManualSnapshot | None  # None when source is DEFAULT
    stale: bool  # MANUAL values entered on another prop day than the one `now_ms` lies in
    unreadable: bool  # a stored snapshot could not be parsed, so DEFAULT is used


def _default_figures(venue: VenueProfile, *, unreadable: bool) -> AccountFigures:
    return AccountFigures(
        balance=venue.initial_balance,
        equity=venue.initial_balance,
        source=FigureSource.DEFAULT,
        snapshot=None,
        stale=False,
        unreadable=unreadable,
    )


def account_figures(venue: VenueProfile, manual_text: str | None, now_ms: int) -> AccountFigures:
    """Balance and equity as far as they are known, with the source the caller must name.

    `manual_text` is the stored snapshot, None when the user entered nothing. Text that
    `parse_snapshot` refuses gives the default figures, marked `unreadable`.
    """
    if manual_text is None:
        return _default_figures(venue, unreadable=False)
    try:
        snapshot = parse_snapshot(manual_text)
    except ValueError:
        return _default_figures(venue, unreadable=True)
    return AccountFigures(
        balance=snapshot.balance,
        equity=snapshot.equity,
        source=FigureSource.MANUAL,
        snapshot=snapshot,
        stale=current_prop_day(venue, snapshot.entered_at_ms) != current_prop_day(venue, now_ms),
        unreadable=False,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class TargetProgress:
    phase: int  # 1 or 2
    target_pct: float  # from the profile's profit_target_pct
    target_amount: float  # target_pct % of initial_balance
    gained: float  # balance - initial_balance (negative when below the start)
    fraction: float  # gained / target_amount, not clamped: below 0 and above 1 are possible


def target_progress(venue: VenueProfile, balance: float) -> tuple[TargetProgress, ...]:
    """Progress towards each phase's profit target, in phase order.

    A phase without a target (`phase2` is null for single-phase programs) has no entry.
    """
    initial = venue.initial_balance
    gained = balance - initial
    targets = venue.profit_target_pct
    progress = []
    for phase, pct in ((1, targets.phase1), (2, targets.phase2)):
        if pct is None:
            continue
        target = initial * pct / 100.0
        progress.append(
            TargetProgress(
                phase=phase,
                target_pct=pct,
                target_amount=target,
                gained=gained,
                fraction=gained / target,
            )
        )
    return tuple(progress)


@dataclass(frozen=True, slots=True, kw_only=True)
class TotalLossBuffer:
    allowance: float  # max_loss_pct % of initial_balance
    floor: float  # initial_balance - allowance
    remaining: float  # min(balance, equity) - floor (negative once the floor is breached)
    fraction: float  # remaining / allowance, not clamped


def total_loss_buffer(venue: VenueProfile, balance: float, equity: float) -> TotalLossBuffer | None:
    """What is left above the total (max) loss floor; None when it cannot be computed.

    Only a static floor is computed: the profile holds no formula for the other types.
    """
    if venue.max_loss_type is not MaxLossType.STATIC:
        return None
    allowance = venue.initial_balance * venue.max_loss_pct / 100.0
    floor = venue.initial_balance - allowance
    # The lower of the two: an open loss counts against the floor before it is booked.
    remaining = min(balance, equity) - floor
    return TotalLossBuffer(
        allowance=allowance, floor=floor, remaining=remaining, fraction=remaining / allowance
    )


def daily_loss_limit_amount(venue: VenueProfile) -> float:
    """The firm's daily loss allowance in account currency: a share of the initial balance."""
    return venue.initial_balance * venue.daily_loss_limit_pct / 100.0


@dataclass(frozen=True, slots=True, kw_only=True)
class DeclaredDailyLoss:
    limit: float  # `daily_loss_limit_amount` of the profile
    loss: float  # day_start_balance - equity (negative when up on the day)
    remaining: float  # limit - loss
    used_fraction: float  # loss / limit, not clamped
    remaining_fraction: float  # remaining / limit, not clamped
    upper_bound: bool
    """True for daily_loss_basis max_balance_equity_at_reset: the firm's floor then also
    depends on the equity at the reset, which was not entered. If that was above the
    day-start balance the floor is higher, so `remaining` is only an upper bound."""


def declared_daily_loss(venue: VenueProfile, snapshot: ManualSnapshot) -> DeclaredDailyLoss | None:
    """Today's loss as the user declared it; None when no day-start balance was entered.

    Whether the snapshot still belongs to the current prop day is for the caller to check
    (`AccountFigures.stale`): yesterday's declaration is not today's loss.
    """
    if snapshot.day_start_balance is None:
        return None
    limit = daily_loss_limit_amount(venue)
    loss = snapshot.day_start_balance - snapshot.equity
    return DeclaredDailyLoss(
        limit=limit,
        loss=loss,
        remaining=limit - loss,
        used_fraction=loss / limit,
        remaining_fraction=(limit - loss) / limit,
        upper_bound=venue.daily_loss_basis is DailyLossBasis.MAX_BALANCE_EQUITY_AT_RESET,
    )
