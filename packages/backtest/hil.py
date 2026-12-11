from __future__ import annotations

import math
import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from packages.adapters.football_data_co_uk import HistoricalMatchRow
from packages.backtest.walk_forward import (
    CALIBRATION_BINS,
    LOG_EPSILON,
    CalibrationBin,
    market_had_quote,
)
from packages.domain.enums import MarketType, Side
from packages.ledger.metrics import clv as raw_clv
from packages.ledger.metrics import max_drawdown
from packages.models.dixon_coles import (
    DEFAULT_K_REST,
    DEFAULT_RHO,
    V4_MODEL_VERSION,
    V4_PURE_MODEL_VERSION,
    DcEloPrediction,
    DcGlmRatings,
    DcMatchObservation,
    fit_dc_glm_v4_observations,
    power_devig_two_way,
    predict_dc_elo_had,
)
from packages.payoff.kelly import kelly_fraction
from packages.payoff.returns import (
    ReturnDistribution,
    ReturnOutcome,
    expected_value,
    return_distribution,
    return_multiple,
)

HIL_LINE_KEY = "2.5"
INITIAL_BANKROLL = Decimal("10000.00")
MIN_EDGE = Decimal("0.03")
MAX_CREDIBLE_EDGE = Decimal("0.25")
MAX_ODDS = Decimal("4.00")
MIN_WIN_PROBABILITY = Decimal("0.28")
MIN_TEAM_EFFECTIVE_MATCHES = Decimal("5.0")
FULL_SAMPLE_MATCHES = Decimal("8.0")
FRACTIONAL_KELLY = Decimal("0.25")
MAX_STAKE_FRACTION = Decimal("0.02")
MIN_STAKE = Decimal("1.00")
DEFAULT_VALIDATION_SEASON = 2024
DEFAULT_HOLDOUT_SEASON = 2025
VARIANT_V4_PURE = "dc-elo-v4-pure"
VARIANT_V4_HAD_ANCHORED = "dc-elo-v4-had-anchored"
VARIANT_V4_PURE_NO_RHO = "dc-elo-v4-pure-no-rho"
HIL_VARIANTS: tuple[str, ...] = (
    VARIANT_V4_PURE,
    VARIANT_V4_HAD_ANCHORED,
    VARIANT_V4_PURE_NO_RHO,
)
_Z_95 = Decimal("1.959963984540054")
_MONEY_QUANTUM = Decimal("0.01")
_ZERO = Decimal(0)
_ONE = Decimal(1)


@dataclass(frozen=True, slots=True)
class HilQuote:
    bookmaker: str
    over_odds: Decimal
    under_odds: Decimal
    p_over: Decimal
    p_under: Decimal
    overround: Decimal


@dataclass(frozen=True, slots=True)
class HilBetRecord:
    played_on: date
    competition_code: str
    season_start_year: int
    side: Side
    odds: Decimal
    model_prob: Decimal
    ev: Decimal
    kelly: Decimal
    stake_scale: Decimal
    won: bool
    fair_clv: Decimal | None
    raw_clv: Decimal | None


@dataclass(frozen=True, slots=True)
class HilBettingMetrics:
    bookmaker: str
    matches_with_odds: int
    bets_placed: int
    over_bets: int
    under_bets: int
    wins: int
    hit_rate: Decimal | None
    flat_roi: Decimal | None
    flat_roi_ci_95: tuple[Decimal, Decimal] | None
    kelly_roi: Decimal | None
    max_drawdown: Decimal | None
    mean_fair_clv: Decimal | None
    mean_raw_clv: Decimal | None
    clv_sample_count: int
    mean_opening_overround: Decimal | None


@dataclass(frozen=True, slots=True)
class HilSliceMetrics:
    slice_name: str
    matches_evaluated: int
    actual_over_rate: Decimal | None
    pred_over_mean: Decimal | None
    brier_model: Decimal | None
    log_loss_model: Decimal | None
    matches_with_b365_open: int
    brier_b365_open: Decimal | None
    log_loss_b365_open: Decimal | None
    matches_with_ps_open: int
    brier_ps_open: Decimal | None
    log_loss_ps_open: Decimal | None
    matches_with_close: int
    brier_close: Decimal | None
    log_loss_close: Decimal | None
    calibration: tuple[CalibrationBin, ...]
    betting_b365: HilBettingMetrics
    betting_ps: HilBettingMetrics


@dataclass(frozen=True, slots=True)
class HilVariantReport:
    variant: str
    overall: HilSliceMetrics
    validation: HilSliceMetrics
    holdout: HilSliceMetrics
    by_competition: Mapping[str, HilSliceMetrics]


@dataclass(frozen=True, slots=True)
class HilBacktestReport:
    matches_total: int
    matches_evaluated: int
    matches_skipped: int
    min_train: int
    refit_interval_days: int
    validation_season: int
    holdout_season: int
    variants: Mapping[str, HilVariantReport]


@dataclass(frozen=True, slots=True)
class _HilMatchPrediction:
    row: HistoricalMatchRow
    actual_over: bool
    p_over: Decimal
    p_under: Decimal
    score_distribution: Mapping[tuple[int, int], Decimal]
    min_effective_matches: Decimal


def _build_quote(
    bookmaker: str,
    over_odds: Decimal | None,
    under_odds: Decimal | None,
) -> HilQuote | None:
    if over_odds is None or under_odds is None:
        return None
    devig = power_devig_two_way(over_odds, under_odds)
    if devig is None:
        return None
    p_over, p_under = devig
    overround = (_ONE / over_odds) + (_ONE / under_odds) - _ONE
    return HilQuote(
        bookmaker=bookmaker,
        over_odds=over_odds,
        under_odds=under_odds,
        p_over=p_over,
        p_under=p_under,
        overround=overround,
    )


def market_hil_opening_quote(
    row: HistoricalMatchRow,
    bookmaker: Literal["B365", "PS"] = "B365",
) -> HilQuote | None:
    """Return power-devigged opening Over/Under 2.5 quote for B365 or Pinnacle."""
    if bookmaker == "B365":
        return _build_quote("B365", row.b365_over_25, row.b365_under_25)
    if bookmaker == "PS":
        return _build_quote("PS", row.ps_over_25, row.ps_under_25)
    raise ValueError(f"unsupported bookmaker {bookmaker!r}")


def market_hil_closing_quote(row: HistoricalMatchRow) -> HilQuote | None:
    """Return closing O/U 2.5 quote preferring Pinnacle closing over Bet365 closing."""
    ps_pair = (row.ps_close_over_25, row.ps_close_under_25)
    if ps_pair != (None, None):
        return _build_quote("PSC", ps_pair[0], ps_pair[1])
    return _build_quote("B365C", row.b365_close_over_25, row.b365_close_under_25)


def _validate_probability(p_over: Decimal) -> None:
    if not p_over.is_finite() or p_over < _ZERO or p_over > _ONE:
        raise ValueError(f"probability must be finite and in [0, 1], got {p_over}")


def binary_brier(p_over: Decimal, actual_over: bool) -> Decimal:
    _validate_probability(p_over)
    target = _ONE if actual_over else _ZERO
    diff = p_over - target
    return diff * diff


def binary_log_loss(p_over: Decimal, actual_over: bool) -> Decimal:
    _validate_probability(p_over)
    prob = p_over if actual_over else (_ONE - p_over)
    working = max(LOG_EPSILON, prob)
    return -working.ln()


def hil_calibration_bins(
    observations: Iterable[tuple[Decimal, bool]],
) -> tuple[CalibrationBin, ...]:
    predicted_sums: dict[int, Decimal] = {}
    counts: dict[int, int] = {}
    positives: dict[int, int] = {}
    for p_over, actual_over in observations:
        _validate_probability(p_over)
        index = min(int(p_over * Decimal(CALIBRATION_BINS)), CALIBRATION_BINS - 1)
        predicted_sums[index] = predicted_sums.get(index, _ZERO) + p_over
        counts[index] = counts.get(index, 0) + 1
        if actual_over:
            positives[index] = positives.get(index, 0) + 1
    bins: list[CalibrationBin] = []
    for index in sorted(counts):
        count = counts[index]
        hits = positives.get(index, 0)
        bins.append(
            CalibrationBin(
                bin_index=index,
                count=count,
                positives=hits,
                predicted_mean=predicted_sums[index] / Decimal(count),
                observed_rate=Decimal(hits) / Decimal(count),
            )
        )
    return tuple(bins)


def _score_grid_hil_probs(
    score_distribution: Mapping[tuple[int, int], Decimal],
) -> tuple[Decimal, Decimal]:
    dist = return_distribution(
        score_distribution,
        MarketType.HIL,
        Side.H,
        HIL_LINE_KEY,
        Decimal("2.00"),
    )
    return dist[ReturnOutcome.WIN], dist[ReturnOutcome.LOSS]


def _competition_id(competition_code: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"comp:{competition_code}")


def _team_id(competition_code: str, team_name: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"team:{competition_code}:{team_name}")


def _observation_from_row(row: HistoricalMatchRow) -> DcMatchObservation:
    hour = row.kickoff_time.hour if row.kickoff_time is not None else 12
    minute = row.kickoff_time.minute if row.kickoff_time is not None else 0
    kickoff = datetime(
        row.played_on.year,
        row.played_on.month,
        row.played_on.day,
        hour,
        minute,
        tzinfo=UTC,
    )
    return DcMatchObservation(
        competition_id=_competition_id(row.competition_code),
        season=str(row.season_start_year),
        home_team_id=_team_id(row.competition_code, row.home_team),
        away_team_id=_team_id(row.competition_code, row.away_team),
        home_goals_90=row.home_goals_90,
        away_goals_90=row.away_goals_90,
        kickoff_at=kickoff,
    )


def _expected_kelly_growth(
    distribution: ReturnDistribution,
    odds: Decimal,
    kelly: Decimal,
) -> float:
    frac = float(kelly * FRACTIONAL_KELLY)
    if frac <= 0.0:
        return 0.0
    total = 0.0
    for outcome, probability in distribution.items():
        if probability <= 0:
            continue
        ret = float(return_multiple(outcome, odds))
        if 1.0 + frac * ret <= 0.0:
            return -1e9
        total += float(probability) * math.log1p(frac * ret)
    return total


def _mean_ci_95(values: Sequence[Decimal]) -> tuple[Decimal, Decimal] | None:
    if len(values) < 2:
        return None
    n = Decimal(len(values))
    mean = sum(values, _ZERO) / n
    variance = sum(((v - mean) ** 2 for v in values), _ZERO) / Decimal(len(values) - 1)
    margin = _Z_95 * (variance / n).sqrt()
    return mean - margin, mean + margin


def _select_hil_bet(
    pred: _HilMatchPrediction,
    quote: HilQuote,
    closing: HilQuote | None,
) -> HilBetRecord | None:
    if pred.min_effective_matches < MIN_TEAM_EFFECTIVE_MATCHES:
        return None

    candidates: list[tuple[Side, Decimal, Decimal, Decimal, Decimal, float]] = []
    for side, odds in ((Side.H, quote.over_odds), (Side.L, quote.under_odds)):
        if odds > MAX_ODDS:
            continue
        dist = return_distribution(
            pred.score_distribution,
            MarketType.HIL,
            side,
            HIL_LINE_KEY,
            odds,
        )
        win_prob = dist[ReturnOutcome.WIN]
        if win_prob < MIN_WIN_PROBABILITY:
            continue
        ev = expected_value(dist, odds)
        if ev < MIN_EDGE or ev > MAX_CREDIBLE_EDGE:
            continue
        kelly = kelly_fraction(dist, odds)
        if kelly <= _ZERO:
            continue
        growth = _expected_kelly_growth(dist, odds, kelly)
        candidates.append((side, odds, win_prob, ev, kelly, growth))

    if not candidates:
        return None

    side, odds, win_prob, ev, kelly, _ = max(candidates, key=lambda item: item[5])
    stake_scale = _ONE
    if pred.min_effective_matches < FULL_SAMPLE_MATCHES:
        stake_scale = pred.min_effective_matches / FULL_SAMPLE_MATCHES

    won = pred.actual_over if side is Side.H else (not pred.actual_over)
    fair_clv_val: Decimal | None = None
    raw_clv_val: Decimal | None = None
    if closing is not None:
        close_prob = closing.p_over if side is Side.H else closing.p_under
        close_odds = closing.over_odds if side is Side.H else closing.under_odds
        fair_clv_val = close_prob * odds - _ONE
        raw_clv_val = raw_clv(odds, close_odds)

    return HilBetRecord(
        played_on=pred.row.played_on,
        competition_code=pred.row.competition_code,
        season_start_year=pred.row.season_start_year,
        side=side,
        odds=odds,
        model_prob=win_prob,
        ev=ev,
        kelly=kelly,
        stake_scale=stake_scale,
        won=won,
        fair_clv=fair_clv_val,
        raw_clv=raw_clv_val,
    )


def _simulate_betting(
    predictions: Sequence[_HilMatchPrediction],
    bookmaker: Literal["B365", "PS"],
) -> HilBettingMetrics:
    matches_with_odds = 0
    overround_sum = _ZERO
    bets: list[HilBetRecord] = []

    for pred in predictions:
        quote = market_hil_opening_quote(pred.row, bookmaker)
        if quote is None:
            continue
        matches_with_odds += 1
        overround_sum += quote.overround
        closing = market_hil_closing_quote(pred.row)
        record = _select_hil_bet(pred, quote, closing)
        if record is not None:
            bets.append(record)

    mean_overround = (
        overround_sum / Decimal(matches_with_odds) if matches_with_odds > 0 else None
    )
    if not bets:
        return HilBettingMetrics(
            bookmaker=bookmaker,
            matches_with_odds=matches_with_odds,
            bets_placed=0,
            over_bets=0,
            under_bets=0,
            wins=0,
            hit_rate=None,
            flat_roi=None,
            flat_roi_ci_95=None,
            kelly_roi=None,
            max_drawdown=None,
            mean_fair_clv=None,
            mean_raw_clv=None,
            clv_sample_count=0,
            mean_opening_overround=mean_overround,
        )

    over_bets = sum(1 for b in bets if b.side is Side.H)
    under_bets = len(bets) - over_bets
    wins = sum(1 for b in bets if b.won)
    flat_returns = [(b.odds - _ONE) if b.won else Decimal(-1) for b in bets]
    flat_roi = sum(flat_returns, _ZERO) / Decimal(len(bets))
    flat_ci = _mean_ci_95(flat_returns)

    bankroll = INITIAL_BANKROLL
    equity_curve: list[Decimal] = [bankroll]
    total_kelly_stake = _ZERO
    total_kelly_payout = _ZERO
    for b in bets:
        if bankroll <= _ZERO:
            break
        raw_stake = min(
            bankroll * b.kelly * FRACTIONAL_KELLY * b.stake_scale,
            bankroll * MAX_STAKE_FRACTION,
        )
        stake = raw_stake.quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_UP)
        if stake < MIN_STAKE or stake > bankroll:
            continue
        payout = (stake * b.odds).quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_UP) if b.won else _ZERO
        total_kelly_stake += stake
        total_kelly_payout += payout
        bankroll = bankroll - stake + payout
        equity_curve.append(bankroll)

    kelly_roi = (
        (total_kelly_payout - total_kelly_stake) / total_kelly_stake
        if total_kelly_stake > _ZERO
        else None
    )
    mdd = max_drawdown(equity_curve) if len(equity_curve) > 1 else None

    fair_clvs = [b.fair_clv for b in bets if b.fair_clv is not None]
    raw_clvs = [b.raw_clv for b in bets if b.raw_clv is not None]

    return HilBettingMetrics(
        bookmaker=bookmaker,
        matches_with_odds=matches_with_odds,
        bets_placed=len(bets),
        over_bets=over_bets,
        under_bets=under_bets,
        wins=wins,
        hit_rate=Decimal(wins) / Decimal(len(bets)),
        flat_roi=flat_roi,
        flat_roi_ci_95=flat_ci,
        kelly_roi=kelly_roi,
        max_drawdown=mdd,
        mean_fair_clv=sum(fair_clvs, _ZERO) / Decimal(len(fair_clvs)) if fair_clvs else None,
        mean_raw_clv=sum(raw_clvs, _ZERO) / Decimal(len(raw_clvs)) if raw_clvs else None,
        clv_sample_count=len(fair_clvs),
        mean_opening_overround=mean_overround,
    )


def _evaluate_slice(
    slice_name: str,
    predictions: Sequence[_HilMatchPrediction],
) -> HilSliceMetrics:
    n = len(predictions)
    if n == 0:
        empty_b365 = _simulate_betting([], "B365")
        empty_ps = _simulate_betting([], "PS")
        return HilSliceMetrics(
            slice_name=slice_name,
            matches_evaluated=0,
            actual_over_rate=None,
            pred_over_mean=None,
            brier_model=None,
            log_loss_model=None,
            matches_with_b365_open=0,
            brier_b365_open=None,
            log_loss_b365_open=None,
            matches_with_ps_open=0,
            brier_ps_open=None,
            log_loss_ps_open=None,
            matches_with_close=0,
            brier_close=None,
            log_loss_close=None,
            calibration=(),
            betting_b365=empty_b365,
            betting_ps=empty_ps,
        )

    over_hits = 0
    pred_sum = _ZERO
    brier_model_sum = _ZERO
    ll_model_sum = _ZERO

    b365_n = 0
    brier_b365_sum = _ZERO
    ll_b365_sum = _ZERO

    ps_n = 0
    brier_ps_sum = _ZERO
    ll_ps_sum = _ZERO

    close_n = 0
    brier_close_sum = _ZERO
    ll_close_sum = _ZERO

    cal_obs: list[tuple[Decimal, bool]] = []
    for pred in predictions:
        if pred.actual_over:
            over_hits += 1
        pred_sum += pred.p_over
        brier_model_sum += binary_brier(pred.p_over, pred.actual_over)
        ll_model_sum += binary_log_loss(pred.p_over, pred.actual_over)
        cal_obs.append((pred.p_over, pred.actual_over))

        q_b365 = market_hil_opening_quote(pred.row, "B365")
        if q_b365 is not None:
            b365_n += 1
            brier_b365_sum += binary_brier(q_b365.p_over, pred.actual_over)
            ll_b365_sum += binary_log_loss(q_b365.p_over, pred.actual_over)

        q_ps = market_hil_opening_quote(pred.row, "PS")
        if q_ps is not None:
            ps_n += 1
            brier_ps_sum += binary_brier(q_ps.p_over, pred.actual_over)
            ll_ps_sum += binary_log_loss(q_ps.p_over, pred.actual_over)

        q_close = market_hil_closing_quote(pred.row)
        if q_close is not None:
            close_n += 1
            brier_close_sum += binary_brier(q_close.p_over, pred.actual_over)
            ll_close_sum += binary_log_loss(q_close.p_over, pred.actual_over)

    dec_n = Decimal(n)
    return HilSliceMetrics(
        slice_name=slice_name,
        matches_evaluated=n,
        actual_over_rate=Decimal(over_hits) / dec_n,
        pred_over_mean=pred_sum / dec_n,
        brier_model=brier_model_sum / dec_n,
        log_loss_model=ll_model_sum / dec_n,
        matches_with_b365_open=b365_n,
        brier_b365_open=brier_b365_sum / Decimal(b365_n) if b365_n > 0 else None,
        log_loss_b365_open=ll_b365_sum / Decimal(b365_n) if b365_n > 0 else None,
        matches_with_ps_open=ps_n,
        brier_ps_open=brier_ps_sum / Decimal(ps_n) if ps_n > 0 else None,
        log_loss_ps_open=ll_ps_sum / Decimal(ps_n) if ps_n > 0 else None,
        matches_with_close=close_n,
        brier_close=brier_close_sum / Decimal(close_n) if close_n > 0 else None,
        log_loss_close=ll_close_sum / Decimal(close_n) if close_n > 0 else None,
        calibration=hil_calibration_bins(cal_obs),
        betting_b365=_simulate_betting(predictions, "B365"),
        betting_ps=_simulate_betting(predictions, "PS"),
    )


def _predict_variant(
    variant: str,
    ratings: DcGlmRatings,
    row: HistoricalMatchRow,
    as_of: datetime,
) -> DcEloPrediction:
    comp_id = _competition_id(row.competition_code)
    home_id = _team_id(row.competition_code, row.home_team)
    away_id = _team_id(row.competition_code, row.away_team)

    if variant == VARIANT_V4_PURE:
        return predict_dc_elo_had(
            ratings,
            home_id,
            away_id,
            odds=None,
            competition_id=comp_id,
            kickoff_at=as_of,
            k_rest=DEFAULT_K_REST,
            rho=DEFAULT_RHO,
            model_version=V4_PURE_MODEL_VERSION,
        )
    if variant == VARIANT_V4_HAD_ANCHORED:
        had_quote = market_had_quote(row)
        had_odds: Mapping[Side, Decimal] | None = None
        if had_quote is not None:
            had_odds = {
                Side.H: had_quote.odds[0],
                Side.D: had_quote.odds[1],
                Side.A: had_quote.odds[2],
            }
        return predict_dc_elo_had(
            ratings,
            home_id,
            away_id,
            odds=had_odds,
            competition_id=comp_id,
            kickoff_at=as_of,
            k_rest=DEFAULT_K_REST,
            rho=DEFAULT_RHO,
            model_version=V4_MODEL_VERSION,
        )
    if variant == VARIANT_V4_PURE_NO_RHO:
        return predict_dc_elo_had(
            ratings,
            home_id,
            away_id,
            odds=None,
            competition_id=comp_id,
            kickoff_at=as_of,
            k_rest=DEFAULT_K_REST,
            rho=0.0,
            model_version=f"{V4_PURE_MODEL_VERSION}-norho",
        )
    raise ValueError(f"unknown HIL variant {variant!r}")


def _build_variant_report(
    variant: str,
    predictions: Sequence[_HilMatchPrediction],
    *,
    validation_season: int,
    holdout_season: int,
) -> HilVariantReport:
    val_preds = [p for p in predictions if p.row.season_start_year == validation_season]
    hold_preds = [p for p in predictions if p.row.season_start_year == holdout_season]
    by_comp_map: dict[str, list[_HilMatchPrediction]] = defaultdict(list)
    for pred in predictions:
        by_comp_map[pred.row.competition_code].append(pred)
    by_comp = {
        code: _evaluate_slice(code, by_comp_map[code])
        for code in sorted(by_comp_map)
    }
    return HilVariantReport(
        variant=variant,
        overall=_evaluate_slice("overall", predictions),
        validation=_evaluate_slice(f"validation:{validation_season}", val_preds),
        holdout=_evaluate_slice(f"holdout:{holdout_season}", hold_preds),
        by_competition=by_comp,
    )


def run_hil_backtest(
    rows: Iterable[HistoricalMatchRow],
    *,
    min_train: int = 50,
    refit_interval_days: int = 1,
    validation_season: int = DEFAULT_VALIDATION_SEASON,
    holdout_season: int = DEFAULT_HOLDOUT_SEASON,
) -> HilBacktestReport:
    """Run leakage-safe walk-forward HIL (O/U 2.5) backtest using dc-elo-v4."""
    if min_train < 0:
        raise ValueError("min_train must be non-negative")
    if refit_interval_days < 1:
        raise ValueError("refit_interval_days must be at least 1")

    ordered = sorted(
        rows,
        key=lambda row: (
            row.played_on,
            row.competition_code,
            row.home_team,
            row.away_team,
        ),
    )
    total = len(ordered)
    if total == 0:
        empty = {
            variant: _build_variant_report(
                variant,
                [],
                validation_season=validation_season,
                holdout_season=holdout_season,
            )
            for variant in HIL_VARIANTS
        }
        return HilBacktestReport(
            matches_total=0,
            matches_evaluated=0,
            matches_skipped=0,
            min_train=min_train,
            refit_interval_days=refit_interval_days,
            validation_season=validation_season,
            holdout_season=holdout_season,
            variants=empty,
        )

    grouped_by_date: dict[date, list[HistoricalMatchRow]] = defaultdict(list)
    for row in ordered:
        grouped_by_date[row.played_on].append(row)

    prior_observations: list[DcMatchObservation] = []
    predictions_by_variant: dict[str, list[_HilMatchPrediction]] = {
        variant: [] for variant in HIL_VARIANTS
    }
    evaluated = 0
    cached_ratings: DcGlmRatings | None = None
    last_refit_date: date | None = None

    for played_on in sorted(grouped_by_date):
        day_rows = grouped_by_date[played_on]
        if len(prior_observations) >= min_train:
            as_of = datetime(
                played_on.year,
                played_on.month,
                played_on.day,
                0,
                0,
                tzinfo=UTC,
            )
            if (
                cached_ratings is None
                or last_refit_date is None
                or (played_on - last_refit_date).days >= refit_interval_days
            ):
                cached_ratings = fit_dc_glm_v4_observations(prior_observations, as_of=as_of)
                last_refit_date = played_on
            ratings = cached_ratings
            for row in day_rows:
                actual_over = (row.home_goals_90 + row.away_goals_90) > 2
                evaluated += 1
                for variant in HIL_VARIANTS:
                    dc_pred = _predict_variant(variant, ratings, row, as_of)
                    p_over, p_under = _score_grid_hil_probs(
                        dc_pred.prediction.score_distribution
                    )
                    predictions_by_variant[variant].append(
                        _HilMatchPrediction(
                            row=row,
                            actual_over=actual_over,
                            p_over=p_over,
                            p_under=p_under,
                            score_distribution=dc_pred.prediction.score_distribution,
                            min_effective_matches=dc_pred.min_effective_matches,
                        )
                    )
        for row in day_rows:
            prior_observations.append(_observation_from_row(row))

    variants = {
        variant: _build_variant_report(
            variant,
            predictions_by_variant[variant],
            validation_season=validation_season,
            holdout_season=holdout_season,
        )
        for variant in HIL_VARIANTS
    }
    return HilBacktestReport(
        matches_total=total,
        matches_evaluated=evaluated,
        matches_skipped=total - evaluated,
        min_train=min_train,
        refit_interval_days=refit_interval_days,
        validation_season=validation_season,
        holdout_season=holdout_season,
        variants=variants,
    )
