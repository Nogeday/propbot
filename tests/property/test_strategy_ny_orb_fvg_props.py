"""Properties of the NY ORB + FVG port over random-walk days and the committed fixtures.

The random walks are gapless (each bar opens at the previous close) and lie on the MES
tick grid, over several New York days that include the 2026-03-08 DST switch. The costs
are the Pine header's MES profile ($0.50 per side, 1 tick slippage).

"The stop is at least one tick on the loss side of the fill" is a property of the stop the
fill re-pricing sets (SPEC §3.1), not of every stop the engine records as the first one: in
tv_ohlc the engine locks the first stop after the fill bar's whole `on_bar` (ADR-0008), and
the script trails on the fill bar as well. `check_invariants` therefore reads the re-priced
stop from the port and ties the engine's record to it.
"""

import datetime as dt
import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Final
from zoneinfo import ZoneInfo

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from propbot.backtest.engine import run_backtest
from propbot.backtest.model import CostModel, EngineResult, ExitReason, FillModel
from propbot.core.bars import Bar, BarSeries, DataSource
from propbot.core.session import LocalClock
from propbot.data.ohlcv import load_ohlcv
from propbot.data.sessions import session_last_flags
from propbot.strategies.base import Action, Entry, Exit, FillEvent, StrategyContext
from propbot.strategies.indicators import Atr
from propbot.strategies.ny_orb_fvg import NyOrbFvg, NyOrbFvgParams
from support.engine import make_config, mes
from support.paths import REPO_ROOT

NY: Final = ZoneInfo("America/New_York")
TICK: Final = 0.25
POINT_VALUE: Final = 5.0
MES_COSTS: Final = CostModel(commission_per_unit_side=0.5, slippage_ticks=1.0)
FIXTURES: Final = REPO_ROOT / "tests" / "fixtures" / "ohlcv"
# Thursday, Friday and the Monday after the DST switch.
DAYS: Final = (dt.date(2026, 3, 5), dt.date(2026, 3, 6), dt.date(2026, 3, 9))
FIRST_MINUTE: Final = 9 * 60 + 20
LAST_MINUTE: Final = 16 * 60 + 5


@dataclass(eq=False)
class Recorder:
    """Delegates to the port; keeps every (bar, ctx, actions) of `on_bar` and every re-pricing."""

    inner: NyOrbFvg
    calls: list[tuple[Bar, StrategyContext, list[Action]]] = field(default_factory=list)
    # Fill bar -> (fill price, the stop the fill re-pricing set): read right after the call
    # that re-prices (on_fill in the pessimistic model, the fill bar's on_bar in tv_ohlc).
    # The port never changes `in_initial_stop` afterwards; trailing moves `in_trail_stop`.
    repriced: dict[int, tuple[float, float]] = field(default_factory=dict)
    # Fill bar -> the callback that re-priced it: "on_fill" or "on_bar".
    repriced_by: dict[int, str] = field(default_factory=dict)
    _priced: bool = field(default=False, init=False)

    @property
    def strategy_id(self) -> str:
        return self.inner.strategy_id

    @property
    def pyramiding(self) -> int:
        return self.inner.pyramiding

    def _note_repricing(self, bar_index: int, fill_price: float | None, callback: str) -> None:
        stop = self.inner.in_initial_stop
        if stop is None:
            self._priced = False  # flat, or an entry that has not been re-priced yet
        elif not self._priced:
            self._priced = True
            assert fill_price is not None
            self.repriced[bar_index] = (fill_price, stop)
            self.repriced_by[bar_index] = callback

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> Sequence[Action]:
        actions = list(self.inner.on_bar(bar, ctx))
        self.calls.append((bar, ctx, actions))
        self._note_repricing(ctx.bar_index, ctx.position_avg_price, "on_bar")
        return actions

    def on_fill(self, fill: FillEvent, ctx: StrategyContext) -> Sequence[Action]:
        actions = self.inner.on_fill(fill, ctx)
        self._note_repricing(fill.bar_index, fill.price, "on_fill")
        return actions


def random_walk(seed: int, tf_seconds: int) -> BarSeries:
    """Gapless days from 09:20 to 16:05 New York; the walk also runs across the nights."""
    rng = random.Random(seed)
    step_ms = tf_seconds * 1000
    scale = 1 if tf_seconds == 60 else 2
    close = 5000.0
    bars: list[Bar] = []
    for day in DAYS:
        start = dt.datetime(day.year, day.month, day.day, tzinfo=NY)
        first_ms = int(start.timestamp()) * 1000 + FIRST_MINUTE * 60_000
        for i in range((LAST_MINUTE - FIRST_MINUTE) * 60 // tf_seconds):
            open_ = close
            close = open_ + rng.randint(-8 * scale, 8 * scale) * TICK
            high = max(open_, close) + rng.randint(0, 5 * scale) * TICK
            low = min(open_, close) - rng.randint(0, 5 * scale) * TICK
            bars.append(Bar(first_ms + i * step_ms, open_, high, low, close, 1.0))
    source = DataSource(name="walk", format="generic", sha256="", synthetic=True, bar_tz="UTC")
    return BarSeries(symbol="WALK", tf_seconds=tf_seconds, bars=tuple(bars), source=source)


def run_port(
    series: BarSeries, params: NyOrbFvgParams, fill_model: FillModel
) -> tuple[EngineResult, Recorder, tuple[bool, ...]]:
    recorder = Recorder(NyOrbFvg(params))
    flags = session_last_flags(series.bars, series.tf_seconds)
    config = make_config(instrument=mes(), costs=MES_COSTS, fill_model=fill_model)
    return run_backtest(series, recorder, config, session_last=flags), recorder, flags


def check_invariants(
    series: BarSeries,
    params: NyOrbFvgParams,
    result: EngineResult,
    recorder: Recorder,
    flags: Sequence[bool],
    fill_model: FillModel,
) -> int:
    """Assert the port's properties on one run; return the number of entry signals."""
    clock = LocalClock(params.tz)
    sess_end = params.sess_end_hour * 60 + params.sess_end_min

    # The stop the fill re-pricing sets (SPEC §3.1) sits >= 1 tick on the loss side of the
    # fill it was priced from. Every re-pricing is held to that, also the one of a trade that
    # the same `on_bar` then flattens (its re-priced stop never comes into force). And the
    # callback that re-prices is the fill model's own (ADR-0008): `on_fill` at the fill
    # instant when pessimistic, the fill bar's `on_bar` in tv_ohlc.
    by_fill_bar = {trade.entry_bar_index: trade for trade in result.trades}
    callback = "on_fill" if fill_model is FillModel.PESSIMISTIC else "on_bar"
    for index, (fill_price, stop) in recorder.repriced.items():
        trade = by_fill_bar[index]
        assert fill_price == trade.entry_price, trade
        assert (fill_price - stop) * trade.side.sign >= TICK - 1e-9, (trade, stop)
        assert recorder.repriced_by[index] == callback, trade

    for trade in result.trades:
        sign = trade.side.sign
        if fill_model is FillModel.TV_OHLC and trade.exit_bar_index == trade.entry_bar_index:
            # Closed in its fill bar: inside it by the signal bar's bracket, or at its close
            # by the forced flat that the bar's `on_bar` returns after the re-pricing. Either
            # way the engine never locked a first stop (the lot was gone when that batch
            # ended), so the record keeps the signal bar's bracket, the only stop that was in
            # force. It is at least a tick beyond the signal close. The walks open gapless
            # and fill a slippage tick on the other side of that close; the fixtures' gaps
            # do not reach it either.
            assert (trade.entry_price - trade.initial_stop) * sign >= TICK - 1e-9, trade
            continue
        # The first stop the engine locked is the re-priced one. One exception, and only
        # toward the profit: in tv_ohlc the lock follows the fill bar's whole on_bar
        # (ADR-0008), where the script trails too [Pine 489-493, 509-513]. Then the script's
        # own rule held: the fill bar closed trailActR x R in profit, measured from the real
        # fill, and the stop moved by at least the minimum step. A tight trail can carry it
        # to the profit side of the fill that way (open finding 98); nothing may loosen it.
        record = recorder.repriced.get(trade.entry_bar_index)
        assert record is not None, trade  # a trade that outlived its fill bar was re-priced
        stop = record[1]
        tightened = (trade.initial_stop - stop) * sign
        if abs(tightened) > 1e-9:
            assert fill_model is FillModel.TV_OHLC, (trade, stop)
            assert params.use_trail, (trade, stop)
            at = trade.entry_bar_index
            close = series.bars[at].close
            risk = max((trade.entry_price - stop) * sign, TICK)
            profit = (close - trade.entry_price) * sign
            assert profit >= params.trail_act_r * risk - 1e-9, (trade, stop)
            assert tightened >= params.trail_min_step_ticks * TICK - 1e-9, (trade, stop)
            # And the step is the script's candidate at that close [Pine 490, 510], not just
            # any tighter stop: worked out here from the bars alone and compared exactly.
            if params.trail_mode == "Percent step":
                candidate = close * (1 - sign * params.trail_pct / 100)
            elif params.trail_mode == "Swing (1m structure)":
                window = series.bars[max(0, at - params.swing_len + 1) : at + 1]
                assert len(window) == params.swing_len, trade  # a short window gives no swing
                swing = min(b.low for b in window) if sign > 0 else max(b.high for b in window)
                candidate = swing - sign * (params.sl_buf * TICK)
            else:
                atr = Atr(params.atr_len_t)
                value: float | None = None
                for b in series.bars[: at + 1]:
                    value = atr.update(b.high, b.low, b.close)
                assert value is not None, trade
                candidate = close - sign * value * params.atr_mult_t
            assert trade.initial_stop == candidate, (trade, candidate)

    # At most one entry signal per New York calendar day (the script's `newDay`).
    signals: list[tuple[dt.date, Bar, StrategyContext, Entry, Exit]] = []
    for bar, ctx, actions in recorder.calls:
        entries = [a for a in actions if isinstance(a, Entry)]
        if not entries:
            continue
        (entry,) = entries
        exits = [a for a in actions if isinstance(a, Exit) and a.from_entry == entry.id]
        assert exits, "every entry is returned with its bracket"
        assert exits[0].stop is not None
        signals.append((clock.parts(bar.ts_open_ms).date, bar, ctx, entry, exits[0]))
    days = [signal[0] for signal in signals]
    assert len(days) == len(set(days))
    fills_per_day: dict[dt.date, int] = {}
    for record in {(t.seq, t.entry_ts_ms) for t in result.trades}:
        date = clock.parts(record[1]).date
        fills_per_day[date] = fills_per_day.get(date, 0) + 1
    assert all(count <= 1 for count in fills_per_day.values())

    # Risk at the signal never exceeds risk % of the risk base.
    for _, bar, ctx, entry, exit_ in signals:
        assert exit_.stop is not None
        if params.risk_base == "Fixed Balance":
            base = params.fixed_bal
        elif params.risk_base == "Account Equity":
            base = ctx.equity
        else:
            base = ctx.initial_capital
        risk = abs(bar.close - exit_.stop) * entry.qty * POINT_VALUE
        assert risk <= params.risk_pct / 100.0 * base + 1e-6
        assert entry.qty == int(entry.qty)  # whole MES contracts

    # No position survives the forced-close time or the session's last bar.
    if params.close_at_end:
        forced = [
            flags[i] or clock.parts(bar.ts_open_ms).minute_of_day >= sess_end
            for i, bar in enumerate(series.bars)
        ]
        for trade in result.trades:
            assert trade.reason is not ExitReason.END_OF_DATA
            deadline = next(i for i in range(trade.entry_bar_index, len(forced)) if forced[i])
            assert trade.exit_bar_index <= deadline, trade
    return len(signals)


_params = st.builds(
    NyOrbFvgParams,
    break_confirm=st.sampled_from(["Close", "Wick"]),
    risk_base=st.sampled_from(["Initial Capital", "Account Equity", "Fixed Balance"]),
    stop_method=st.sampled_from(["FVG Buffer", "ATR Based"]),
    atr_len_init=st.sampled_from([1, 5, 14]),
    use_trail=st.booleans(),
    trail_mode=st.sampled_from(["Swing (1m structure)", "ATR step", "Percent step"]),
    trail_pct=st.sampled_from([0.05, 0.3]),
    # Below, at and above the script's defaults (1 R, 4 ticks). The property meets these two
    # inputs only at a fill-bar step, which is rare: what pins them is the pair of unit
    # tests on trail_act_r and trail_min_step_ticks in unit/test_strategy_ny_orb_fvg.py.
    trail_act_r=st.sampled_from([0.0, 1.0, 2.0]),
    trail_min_step_ticks=st.sampled_from([1, 4, 8]),
    risk_pct=st.sampled_from([0.5, 2.0]),
    daily_dd_pct=st.sampled_from([0.5, 2.0]),
    min_fvg_ticks=st.integers(0, 4),
    use_ifvg=st.booleans(),
)


@dataclass(frozen=True)
class FillBarStep:
    """A run whose `nth` trade steps its trail at the close of its fill bar."""

    seed: int
    tf_seconds: int
    params: NyOrbFvgParams
    nth: int
    fill: float
    repriced: float  # the stop of the fill re-pricing, in both fill models
    close: float  # of the fill bar
    first_stop: float  # the trail's candidate at that close: what tv_ohlc records


# Open finding 98, as random searches found it: the fill bar closes far enough in profit for
# the trail to step at that close, and tv_ohlc records the stepped stop as the first one. One
# long and one short per trail mode, so that each candidate formula of `check_invariants` runs
# on every test run and not only when the random draw happens to reach it. In the two percent
# rows the 0.05 % trail carries the stop to the profit side of the fill (the old assertion's
# falsifying class); the swing and ATR rows start trailing at 0 R.
FILL_BAR_STEPS: Final = {
    # FVG level 5016.5 (risk 3.0); the fill bar closes exactly 1R up.
    "percent long": FillBarStep(
        seed=63268,
        tf_seconds=300,
        params=NyOrbFvgParams(
            break_confirm="Close",
            risk_base="Initial Capital",
            stop_method="FVG Buffer",
            atr_len_init=1,
            trail_mode="Percent step",
            trail_pct=0.05,
            risk_pct=0.5,
            daily_dd_pct=0.5,
            min_fvg_ticks=0,
            use_ifvg=False,
        ),
        nth=0,
        fill=5019.5,
        repriced=5016.5,
        close=5022.5,
        first_stop=5022.5 * (1 - 0.05 / 100),
    ),
    # FVG level 4983.5 (risk 3.0); the fill bar closes 3.5 down.
    "percent short": FillBarStep(
        seed=1397798503,
        tf_seconds=300,
        params=NyOrbFvgParams(
            break_confirm="Wick",
            risk_base="Fixed Balance",
            stop_method="FVG Buffer",
            atr_len_init=1,
            trail_mode="Percent step",
            trail_pct=0.05,
            risk_pct=2.0,
            daily_dd_pct=0.5,
            min_fvg_ticks=4,
            use_ifvg=True,
        ),
        nth=1,
        fill=4980.5,
        repriced=4983.5,
        close=4977.0,
        first_stop=4977.0 * (1 + 0.05 / 100),
    ),
    # Lowest low of the five bars 5016.5, less the 2-tick buffer.
    "swing long": FillBarStep(
        seed=3009180816,
        tf_seconds=60,
        params=NyOrbFvgParams(
            break_confirm="Wick",
            risk_base="Account Equity",
            stop_method="ATR Based",
            atr_len_init=1,
            trail_mode="Swing (1m structure)",
            trail_act_r=0.0,
            trail_min_step_ticks=8,
            risk_pct=2.0,
            daily_dd_pct=2.0,
            min_fvg_ticks=4,
            use_ifvg=True,
        ),
        nth=0,
        fill=5019.0,
        repriced=5013.75,
        close=5019.0,
        first_stop=5016.0,
    ),
    # Highest high of the five bars 4999.0, plus the 2-tick buffer.
    "swing short": FillBarStep(
        seed=2738618216,
        tf_seconds=300,
        params=NyOrbFvgParams(
            break_confirm="Close",
            risk_base="Account Equity",
            stop_method="ATR Based",
            atr_len_init=14,
            trail_mode="Swing (1m structure)",
            trail_act_r=0.0,
            trail_min_step_ticks=1,
            risk_pct=0.5,
            daily_dd_pct=0.5,
            min_fvg_ticks=4,
            use_ifvg=True,
        ),
        nth=0,
        fill=4995.0,
        repriced=5002.366071428572,
        close=4991.5,
        first_stop=4999.5,
    ),
    # 1.5 x ATR(14) below the close 5010.0.
    "atr long": FillBarStep(
        seed=93327027,
        tf_seconds=300,
        params=NyOrbFvgParams(
            break_confirm="Close",
            risk_base="Fixed Balance",
            stop_method="ATR Based",
            atr_len_init=14,
            trail_mode="ATR step",
            trail_act_r=0.0,
            trail_min_step_ticks=1,
            risk_pct=0.5,
            daily_dd_pct=2.0,
            min_fvg_ticks=1,
            use_ifvg=True,
        ),
        nth=0,
        fill=5008.0,
        repriced=5001.286686154637,
        close=5010.0,
        first_stop=5003.310851429306,
    ),
    # 1.5 x ATR(14) above the close 4946.5.
    "atr short": FillBarStep(
        seed=3194903887,
        tf_seconds=300,
        params=NyOrbFvgParams(
            break_confirm="Close",
            risk_base="Account Equity",
            stop_method="ATR Based",
            atr_len_init=5,
            trail_mode="ATR step",
            trail_act_r=0.0,
            trail_min_step_ticks=1,
            risk_pct=2.0,
            daily_dd_pct=0.5,
            min_fvg_ticks=4,
            use_ifvg=True,
        ),
        nth=1,
        fill=4950.0,
        repriced=4956.888417010453,
        close=4946.5,
        first_stop=4953.5907047283035,
    ),
}


def replaying_the_fill_bar_steps(test: Callable[..., None]) -> Callable[..., None]:
    """An `@example` per row of FILL_BAR_STEPS and fill model."""
    for step in FILL_BAR_STEPS.values():
        for fill_model in FillModel:
            test = example(
                seed=step.seed,
                tf_seconds=step.tf_seconds,
                params=step.params,
                fill_model=fill_model,
            )(test)
    return test


@settings(deadline=None, max_examples=12)
@replaying_the_fill_bar_steps
@given(
    seed=st.integers(0, 2**32 - 1),
    tf_seconds=st.sampled_from([60, 300]),
    params=_params,
    fill_model=st.sampled_from(list(FillModel)),
)
def test_random_walk_days_keep_every_property(
    seed: int, tf_seconds: int, params: NyOrbFvgParams, fill_model: FillModel
) -> None:
    series = random_walk(seed, tf_seconds)
    result, recorder, flags = run_port(series, params, fill_model)  # no EngineError
    check_invariants(series, params, result, recorder, flags, fill_model)


@pytest.mark.parametrize("step", FILL_BAR_STEPS.values(), ids=FILL_BAR_STEPS.keys())
def test_a_trail_step_at_the_fill_bar_close_is_the_first_stop_only_in_tv_ohlc(
    step: FillBarStep,
) -> None:
    # The runs the examples above replay, with their numbers. Both models re-price the stop
    # of the fill to the same level. The fill bar closes far enough in profit for the trail to
    # step there: tv_ohlc locks the first stop after that close and records the stepped stop,
    # the pessimistic model locked the re-priced stop at the fill instant.
    series = random_walk(step.seed, step.tf_seconds)
    sign = 1 if step.repriced < step.fill else -1
    assert (step.first_stop - step.repriced) * sign > 0

    tv, tv_recorder, _ = run_port(series, step.params, FillModel.TV_OHLC)
    first = tv.trades[step.nth]
    assert first.side.sign == sign
    at = first.entry_bar_index
    assert (first.entry_price, series.bars[at].close) == (step.fill, step.close)
    assert tv_recorder.repriced[at] == (step.fill, step.repriced)
    assert first.initial_stop == step.first_stop

    pessimistic, recorder, _ = run_port(series, step.params, FillModel.PESSIMISTIC)
    same = pessimistic.trades[step.nth]
    assert (same.entry_bar_index, same.entry_price) == (at, step.fill)
    assert recorder.repriced[at] == (step.fill, step.repriced)
    assert same.initial_stop == step.repriced


@settings(deadline=None, max_examples=6)
@given(seed=st.integers(0, 2**32 - 1), fill_model=st.sampled_from(list(FillModel)))
def test_the_same_input_gives_the_same_trades(seed: int, fill_model: FillModel) -> None:
    series = random_walk(seed, 60)
    first, _, _ = run_port(series, NyOrbFvgParams(), fill_model)
    second, _, _ = run_port(series, NyOrbFvgParams(), fill_model)
    assert first == second


@pytest.mark.parametrize("name", ["synthetic_5m.csv", "synthetic_1m.csv"])
@pytest.mark.parametrize("fill_model", list(FillModel))
def test_synthetic_fixtures_run_clean_in_both_fill_models(name: str, fill_model: FillModel) -> None:
    series = load_ohlcv(FIXTURES / name)
    params = NyOrbFvgParams()
    result, recorder, flags = run_port(series, params, fill_model)
    signals = check_invariants(series, params, result, recorder, flags, fill_model)
    # 5m: 20 entries in 20 sessions; 1m: 3 in 3 (at Pine defaults, both fill models).
    assert signals == {"synthetic_5m.csv": 20, "synthetic_1m.csv": 3}[name]
    assert len({trade.seq for trade in result.trades}) == signals
    again, _, _ = run_port(series, params, fill_model)
    assert again == result
