from __future__ import annotations

import logging
import math
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Final

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from packages.db.models import (
    Competition,
    DecisionLog,
    EvidenceRecord,
    Lineup,
    MarketLine,
    Match,
    ModelPrediction,
    OddsSnapshot,
    PaperBet,
    SourceFetchRun,
)
from packages.domain.enums import (
    FetchRunStatus,
    LineupType,
    MarketType,
    MatchStatus,
    Side,
)
from packages.feedback.service import ensure_model_version, ensure_strategy_version
from packages.ingest.quality import QualityInput, evaluate_quality
from packages.ingest.triggers import bet_intent_key as build_bet_intent_key
from packages.ingest.triggers import decision_slot_key as build_decision_slot_key
from packages.ledger.experiments import active_experiment
from packages.ledger.service import LedgerService, PlaceBetRequest
from packages.models.dixon_coles import (
    DEFAULT_K_REST,
    DEFAULT_MAX_STAT_WEIGHT,
    DEFAULT_XG_WEIGHT,
    V3_MODEL_VERSION,
    V3_PURE_MODEL_VERSION,
    V4_MODEL_VERSION,
    V4_PURE_MODEL_VERSION,
    V5_K_ELO,
    V5_L2_PENALTY,
    V5_MAX_STAT_WEIGHT,
    V5_MODEL_VERSION,
    V5_PURE_MODEL_VERSION,
    V5_SECONDARY_MARKET_WEIGHT,
    V5_STAT_PRIOR_MATCHES,
    extract_team_xg_rates,
    fit_dc_glm_ratings,
    fit_dc_glm_v4_ratings,
    fit_dc_glm_v5_ratings,
    predict_dc_elo_had,
    predict_dc_elo_v5_had,
)
from packages.models.poisson import (
    MODEL_VERSION,
    HadPrediction,
    fit_poisson_ratings,
    predict_had,
    save_had_predictions,
)
from packages.models.shrinkage import (
    CHALLENGER_MODEL_VERSION,
    shrink_had_prediction,
)
from packages.payoff.kelly import kelly_fraction
from packages.payoff.returns import MIN_ODDS, expected_value, return_distribution, return_multiple
from packages.shared.config import get_settings
from packages.shared.time import ensure_utc, utc_now

MIN_EDGE: Final[Decimal] = Decimal("0.03")
FRACTIONAL_KELLY: Final[Decimal] = Decimal("0.25")
MAX_STAKE_FRACTION: Final[Decimal] = Decimal("0.02")
MAX_ODDS_AGE: Final[timedelta] = timedelta(minutes=10)
MIN_STAKE: Final[Decimal] = Decimal("1.00")
STRATEGY_VERSION: Final[str] = "g1"
V3_STRATEGY_VERSION: Final[str] = "g2"
V4_STRATEGY_VERSION: Final[str] = "g3"
V5_STRATEGY_VERSION: Final[str] = "g4"
G2_MIN_EDGE: Final[Decimal] = Decimal("0.03")
G2_MAX_CREDIBLE_EDGE: Final[Decimal] = Decimal("0.25")
G2_MAX_ODDS: Final[Decimal] = Decimal("4.00")
G2_MIN_WIN_PROBABILITY: Final[Decimal] = Decimal("0.28")
G2_MIN_TEAM_EFFECTIVE_MATCHES: Final[Decimal] = Decimal("5.0")
G3_FULL_SAMPLE_MATCHES: Final[Decimal] = Decimal("8.0")
G3_UNCONFIRMED_LINEUP_SCALE: Final[Decimal] = Decimal("0.75")
G4_MIN_EDGE: Final[Decimal] = Decimal("0.02")
G4_MAX_CREDIBLE_EDGE: Final[Decimal] = Decimal("0.25")
G4_MAX_ODDS: Final[Decimal] = Decimal("5.00")
G4_MIN_WIN_PROBABILITY: Final[Decimal] = Decimal("0.22")
G4_MIN_TEAM_EFFECTIVE_MATCHES: Final[Decimal] = Decimal("3.0")
G4_FRACTIONAL_KELLY: Final[Decimal] = Decimal("0.20")
CHALLENGER_LANE: Final[str] = "challenger"
CHALLENGER_WEIGHT: Final[Decimal] = Decimal("0.50")
HAD_LINE_KEY: Final[str] = "0.0"

STATUS_BET: Final[str] = "bet"
STATUS_NO_BET: Final[str] = "no_bet"
STATUS_PREDICTION_ONLY: Final[str] = "prediction_only"
STATUS_SKIPPED: Final[str] = "skipped"

_MONEY_QUANTUM: Final[Decimal] = Decimal("0.01")
_POOL_SELLING_STARTED: Final[str] = "SELLINGSTARTED"
_LINE_AVAILABLE: Final[str] = "AVAILABLE"
_HAD_SIDES: Final[tuple[Side, Side, Side]] = (Side.H, Side.D, Side.A)
_UCL_CODE: Final[str] = "UCL"
_PREDICTION_COMPETITIONS: Final[frozenset[str]] = frozenset(
    {"EPL", "LALIGA", "BUNDESLIGA", "SERIEA", "LIGUE1", "UCL"}
)
_DECISION_TRIGGER: Final[str] = "T-30m"
_DEGRADED_SOURCE_LOOKBACK: Final[timedelta] = timedelta(minutes=30)
_CRITICAL_BETTING_SOURCES: Final[frozenset[str]] = frozenset({"hkjc"})
# An audit log can only move forward through these states. A retry may never
# turn a placed paper bet back into a skip.
_STATUS_RANK: Final[dict[str, int]] = {
    STATUS_SKIPPED: 0,
    STATUS_PREDICTION_ONLY: 1,
    STATUS_NO_BET: 2,
    STATUS_BET: 3,
}
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DecisionResult:
    status: str
    prediction: HadPrediction | None
    selected_side: Side | None
    expected_value: Decimal | None
    kelly_fraction: Decimal | None
    stake: Decimal | None
    paper_bet_id: uuid.UUID | None
    reason: str


def _skipped(reason: str) -> DecisionResult:
    return DecisionResult(
        status=STATUS_SKIPPED,
        prediction=None,
        selected_side=None,
        expected_value=None,
        kelly_fraction=None,
        stake=None,
        paper_bet_id=None,
        reason=reason,
    )


def _paper_competition_codes() -> frozenset[str]:
    configured = get_settings().paper_competitions
    return frozenset(
        code.strip().upper() for code in configured.split(",") if code.strip()
    )


def _load_had_lines(
    session: Session,
    snapshot: OddsSnapshot,
) -> tuple[dict[Side, MarketLine], str | None]:
    rows = session.scalars(
        select(MarketLine).where(
            MarketLine.snapshot_id == snapshot.id,
            MarketLine.odds_type == MarketType.HAD,
            MarketLine.condition_raw == HAD_LINE_KEY,
            MarketLine.side.in_(_HAD_SIDES),
        )
    ).all()
    lines: dict[Side, MarketLine] = {}
    for row in rows:
        if row.side in lines:
            return {}, f"duplicate HAD line for side {row.side.value}"
        lines[row.side] = row
    for side in _HAD_SIDES:
        line = lines.get(side)
        if line is None:
            return {}, f"HAD line missing for side {side.value}"
        if (
            line.pool_status != _POOL_SELLING_STARTED
            or line.line_status != _LINE_AVAILABLE
        ):
            return {}, f"HAD line for side {side.value} is suspended"
        if line.odds_decimal < MIN_ODDS:
            return {}, f"HAD odds for side {side.value} are below {MIN_ODDS}"
    return lines, None


def _side_probability(prediction: HadPrediction, side: Side) -> Decimal:
    if side is Side.H:
        return prediction.p_home
    if side is Side.D:
        return prediction.p_draw
    return prediction.p_away


def _load_two_way_main_line(
    session: Session,
    *,
    match_id: uuid.UUID,
    market: MarketType,
    expected_sides: tuple[Side, Side],
    as_of: datetime,
    max_age: timedelta,
) -> tuple[str | None, tuple[Decimal, Decimal] | None]:
    cutoff = ensure_utc(as_of)
    earliest = cutoff - max_age
    snapshot = session.scalar(
        select(OddsSnapshot)
        .where(
            OddsSnapshot.match_id == match_id,
            OddsSnapshot.market == market,
            OddsSnapshot.snapshot_at <= cutoff,
            OddsSnapshot.snapshot_at >= earliest,
        )
        .order_by(OddsSnapshot.snapshot_at.desc(), OddsSnapshot.id.desc())
        .limit(1)
    )
    if snapshot is None:
        return None, None
    rows = list(
        session.scalars(
            select(MarketLine)
            .where(
                MarketLine.snapshot_id == snapshot.id,
                MarketLine.odds_type == market,
                MarketLine.side.in_(expected_sides),
            )
            .order_by(MarketLine.is_main.desc(), MarketLine.line_index.asc())
        ).all()
    )
    grouped: dict[str, dict[Side, MarketLine]] = {}
    order: list[str] = []
    for row in rows:
        if row.pool_status != _POOL_SELLING_STARTED or row.line_status != _LINE_AVAILABLE:
            continue
        if row.odds_decimal < MIN_ODDS:
            continue
        if row.condition_raw not in grouped:
            grouped[row.condition_raw] = {}
            order.append(row.condition_raw)
        grouped[row.condition_raw][row.side] = row
    for condition_raw in order:
        pair = grouped[condition_raw]
        if expected_sides[0] in pair and expected_sides[1] in pair:
            return condition_raw, (
                pair[expected_sides[0]].odds_decimal,
                pair[expected_sides[1]].odds_decimal,
            )
    return None, None


def _has_confirmed_lineups(
    session: Session,
    match: Match,
    as_of: datetime,
) -> bool:
    cutoff = ensure_utc(as_of)
    rows = session.scalars(
        select(Lineup.team_id).where(
            Lineup.match_id == match.id,
            Lineup.lineup_type == LineupType.STANDARD,
            Lineup.fetched_at <= cutoff,
            or_(Lineup.available_at.is_(None), Lineup.available_at <= cutoff),
        )
    ).all()
    team_ids = set(rows)
    return match.home_team_id in team_ids and match.away_team_id in team_ids


def _evidence_news_count(
    session: Session,
    match_id: uuid.UUID,
    as_of: datetime,
) -> int:
    cutoff = ensure_utc(as_of)
    records = session.scalars(
        select(EvidenceRecord).where(
            EvidenceRecord.match_id == match_id,
            EvidenceRecord.kind == "news",
            EvidenceRecord.available_at <= cutoff,
        )
    ).all()
    count = 0
    for record in records:
        payload = record.payload if isinstance(record.payload, dict) else {}
        items = payload.get("items")
        if isinstance(items, list):
            count += len(items)
    return count


def _expected_kelly_growth(
    distribution: dict | object,
    odds: Decimal,
    kelly: Decimal,
    *,
    fractional_kelly: Decimal = FRACTIONAL_KELLY,
) -> float:
    frac = float(kelly * fractional_kelly)
    if frac <= 0.0:
        return 0.0
    total = 0.0
    for outcome, probability in distribution.items():  # type: ignore[union-attr]
        if probability <= 0:
            continue
        ret = float(return_multiple(outcome, odds))
        if 1.0 + frac * ret <= 0.0:
            return -1e9
        total += float(probability) * math.log1p(frac * ret)
    return total


def _register_experiment_versions(
    session: Session,
    model_version: str,
    strategy_version: str,
) -> None:
    if model_version == V3_MODEL_VERSION:
        _ = ensure_model_version(
            session,
            V3_MODEL_VERSION,
            "dixon_coles_elo_logpool",
            {
                "half_life_days": 180,
                "l2": 0.25,
                "rho": -0.06,
                "k_elo": 0.15,
                "max_stat_weight": 0.5,
                "prior_matches": 8.0,
                "devig": "power",
            },
            {},
            {},
        )
    elif model_version == V3_PURE_MODEL_VERSION:
        _ = ensure_model_version(
            session,
            V3_PURE_MODEL_VERSION,
            "dixon_coles_elo_pure",
            {"half_life_days": 180, "l2": 0.25, "rho": -0.06, "k_elo": 0.15},
            {},
            {},
        )
    elif model_version == V4_MODEL_VERSION:
        _ = ensure_model_version(
            session,
            V4_MODEL_VERSION,
            "dixon_coles_elo_v4_hybrid",
            {
                "half_life_days": 180,
                "l2": 0.25,
                "comp_l2": 15.0,
                "seasonal_reversion": 0.25,
                "rho": -0.06,
                "k_elo": 0.15,
                "k_rest": DEFAULT_K_REST,
                "xg_weight": DEFAULT_XG_WEIGHT,
                "max_stat_weight": 0.5,
                "prior_matches": 8.0,
                "devig": "power+secondary_hdc_hil",
            },
            {},
            {},
        )
    elif model_version == V4_PURE_MODEL_VERSION:
        _ = ensure_model_version(
            session,
            V4_PURE_MODEL_VERSION,
            "dixon_coles_elo_v4_pure",
            {
                "half_life_days": 180,
                "l2": 0.25,
                "comp_l2": 15.0,
                "seasonal_reversion": 0.25,
                "rho": -0.06,
                "k_elo": 0.15,
                "k_rest": DEFAULT_K_REST,
                "xg_weight": DEFAULT_XG_WEIGHT,
            },
            {},
            {},
        )
    elif model_version == V5_MODEL_VERSION:
        _ = ensure_model_version(
            session,
            V5_MODEL_VERSION,
            "dixon_coles_elo_v5_hybrid",
            {
                "half_life_days": 180,
                "l2": V5_L2_PENALTY,
                "comp_l2": 15.0,
                "seasonal_reversion": 0.25,
                "rho": -0.06,
                "k_elo": V5_K_ELO,
                "elo_home_advantage_predict": 0.0,
                "k_rest": DEFAULT_K_REST,
                "xg_weight": DEFAULT_XG_WEIGHT,
                "max_stat_weight": V5_MAX_STAT_WEIGHT,
                "prior_matches": V5_STAT_PRIOR_MATCHES,
                "secondary_market_weight": V5_SECONDARY_MARKET_WEIGHT,
                "devig": "adaptive+exact_ipf_hdc_hil",
            },
            {},
            {},
        )
    elif model_version == V5_PURE_MODEL_VERSION:
        _ = ensure_model_version(
            session,
            V5_PURE_MODEL_VERSION,
            "dixon_coles_elo_v5_pure",
            {
                "half_life_days": 180,
                "l2": V5_L2_PENALTY,
                "comp_l2": 15.0,
                "seasonal_reversion": 0.25,
                "rho": -0.06,
                "k_elo": V5_K_ELO,
                "elo_home_advantage_predict": 0.0,
                "k_rest": DEFAULT_K_REST,
                "xg_weight": DEFAULT_XG_WEIGHT,
            },
            {},
            {},
        )
    if strategy_version in (V3_STRATEGY_VERSION, V4_STRATEGY_VERSION, V5_STRATEGY_VERSION):
        is_g4 = strategy_version == V5_STRATEGY_VERSION
        policy_params: dict[str, object] = {
            "min_edge": str(G4_MIN_EDGE if is_g4 else G2_MIN_EDGE),
            "max_credible_edge": str(G4_MAX_CREDIBLE_EDGE if is_g4 else G2_MAX_CREDIBLE_EDGE),
            "max_odds": str(G4_MAX_ODDS if is_g4 else G2_MAX_ODDS),
            "min_win_probability": str(G4_MIN_WIN_PROBABILITY if is_g4 else G2_MIN_WIN_PROBABILITY),
            "min_team_effective_matches": str(
                G4_MIN_TEAM_EFFECTIVE_MATCHES if is_g4 else G2_MIN_TEAM_EFFECTIVE_MATCHES
            ),
            "fractional_kelly": str(G4_FRACTIONAL_KELLY if is_g4 else FRACTIONAL_KELLY),
            "max_stake_fraction": str(MAX_STAKE_FRACTION),
        }
        if strategy_version in (V4_STRATEGY_VERSION, V5_STRATEGY_VERSION):
            policy_params.update(
                {
                    "ranking": "expected_kelly_growth",
                    "full_sample_matches": str(G3_FULL_SAMPLE_MATCHES),
                    "unconfirmed_lineup_scale": str(G3_UNCONFIRMED_LINEUP_SCALE),
                }
            )
        _ = ensure_strategy_version(
            session,
            strategy_version,
            model_version,
            policy_params,
        )


def _g2_rejection_reason(
    best_ev: Decimal,
    best_kelly: Decimal,
    best_odds: Decimal,
    best_prob: Decimal,
    *,
    min_edge: Decimal = G2_MIN_EDGE,
    max_credible_edge: Decimal = G2_MAX_CREDIBLE_EDGE,
    max_odds: Decimal = G2_MAX_ODDS,
    min_win_probability: Decimal = G2_MIN_WIN_PROBABILITY,
    strategy_label: str = "g2",
) -> str:
    if best_ev < min_edge:
        return f"best EV {best_ev} is below minimum edge {min_edge}"
    if best_ev > max_credible_edge:
        return f"best EV {best_ev} exceeds max credible edge {max_credible_edge}"
    if best_odds > max_odds:
        return f"best side odds {best_odds} exceed max odds {max_odds}"
    if best_prob < min_win_probability:
        return f"best side probability {best_prob} is below minimum {min_win_probability}"
    if best_kelly <= 0:
        return "kelly fraction is not positive"
    return f"no side satisfies {strategy_label} risk gates"


def _decide_match(
    session: Session,
    match: Match,
    snapshot: OddsSnapshot | None,
    *,
    now: datetime | None = None,
    experiment_id: uuid.UUID | None = None,
    experiment_is_legacy: bool = False,
    model_version: str | None = None,
    strategy_version: str = STRATEGY_VERSION,
    market_weight: Decimal | None = None,
) -> DecisionResult:
    """Run the deterministic HAD decision for one T-30m odds snapshot."""
    competition = session.get(Competition, match.competition_id)
    if competition is None or competition.code not in _PREDICTION_COMPETITIONS:
        return _skipped("competition is not supported")
    if match.status != MatchStatus.SCHEDULED:
        return _skipped("match is not scheduled")
    if snapshot is None:
        return _skipped(
            "no odds snapshot available (HKJC link missing or odds fetch skipped)"
        )
    if snapshot.market != MarketType.HAD:
        return _skipped(
            f"odds snapshot is not a HAD snapshot ({snapshot.market.value})"
        )

    decision_at = ensure_utc(snapshot.snapshot_at)
    current = ensure_utc(now) if now is not None else utc_now()
    if current - decision_at > MAX_ODDS_AGE:
        return _skipped(f"odds snapshot is older than {MAX_ODDS_AGE}")
    if match.first_seen_at is None:
        return _skipped("match first_seen_at is missing")
    if ensure_utc(match.first_seen_at) > decision_at:
        return _skipped("match was first seen after the decision time")

    lines, line_error = _load_had_lines(session, snapshot)
    if line_error is not None:
        return _skipped(line_error)

    has_confirmed_lineups = _has_confirmed_lineups(session, match, decision_at)
    xg_stats = extract_team_xg_rates(session, match, as_of=decision_at)
    has_xg = len(xg_stats) == 2
    news_count = _evidence_news_count(session, match.id, decision_at)

    # HAD does not veto on optional auxiliary sources, but truthfully records
    # lineup, xG, and news coverage flags while still failing closed on stale
    # odds and degraded primary sources.
    quality = evaluate_quality(
        QualityInput(
            competition_code=competition.code,
            kickoff_at=match.kickoff_at,
            now=current,
            odds_fetched_at=snapshot.snapshot_at,
            has_standard_lineup=has_confirmed_lineups,
            has_predicted_lineup=False,
            has_xg=has_xg,
            news_item_count=news_count,
            requires_lineup=False,
            requires_xg=False,
            degraded_sources=_degraded_sources(session, current),
        )
    )
    if not quality.can_bet:
        return _skipped(
            "quality gate veto: " + ", ".join(quality.veto_reasons)
        )

    active_model = model_version or MODEL_VERSION
    min_effective_matches: Decimal | None = None
    if active_model in (V5_MODEL_VERSION, V5_PURE_MODEL_VERSION):
        dc_ratings = fit_dc_glm_v5_ratings(session, as_of=decision_at)
        hdc_line, hdc_odds = _load_two_way_main_line(
            session,
            match_id=match.id,
            market=MarketType.HDC,
            expected_sides=(Side.H, Side.A),
            as_of=decision_at,
            max_age=MAX_ODDS_AGE,
        )
        hil_line, hil_odds = _load_two_way_main_line(
            session,
            match_id=match.id,
            market=MarketType.HIL,
            expected_sides=(Side.H, Side.L),
            as_of=decision_at,
            max_age=MAX_ODDS_AGE,
        )
        dc_result = predict_dc_elo_v5_had(
            dc_ratings,
            match.home_team_id,
            match.away_team_id,
            odds={side: lines[side].odds_decimal for side in _HAD_SIDES},
            competition_id=match.competition_id,
            kickoff_at=match.kickoff_at,
            xg_stats=xg_stats,
            hdc_line=hdc_line,
            hdc_odds=hdc_odds,
            hil_line=hil_line,
            hil_odds=hil_odds,
            pure=(active_model == V5_PURE_MODEL_VERSION),
        )
        prediction = dc_result.prediction
        min_effective_matches = dc_result.min_effective_matches
    elif active_model in (V4_MODEL_VERSION, V4_PURE_MODEL_VERSION):
        dc_ratings = fit_dc_glm_v4_ratings(session, as_of=decision_at)
        hdc_line, hdc_odds = _load_two_way_main_line(
            session,
            match_id=match.id,
            market=MarketType.HDC,
            expected_sides=(Side.H, Side.A),
            as_of=decision_at,
            max_age=MAX_ODDS_AGE,
        )
        hil_line, hil_odds = _load_two_way_main_line(
            session,
            match_id=match.id,
            market=MarketType.HIL,
            expected_sides=(Side.H, Side.L),
            as_of=decision_at,
            max_age=MAX_ODDS_AGE,
        )
        if active_model == V4_MODEL_VERSION:
            dc_result = predict_dc_elo_had(
                dc_ratings,
                match.home_team_id,
                match.away_team_id,
                odds={side: lines[side].odds_decimal for side in _HAD_SIDES},
                competition_id=match.competition_id,
                kickoff_at=match.kickoff_at,
                xg_stats=xg_stats,
                hdc_line=hdc_line,
                hdc_odds=hdc_odds,
                hil_line=hil_line,
                hil_odds=hil_odds,
                k_rest=DEFAULT_K_REST,
                xg_weight=DEFAULT_XG_WEIGHT,
                max_stat_weight=DEFAULT_MAX_STAT_WEIGHT,
                model_version=V4_MODEL_VERSION,
            )
        else:
            dc_result = predict_dc_elo_had(
                dc_ratings,
                match.home_team_id,
                match.away_team_id,
                odds=None,
                competition_id=match.competition_id,
                kickoff_at=match.kickoff_at,
                xg_stats=xg_stats,
                k_rest=DEFAULT_K_REST,
                xg_weight=DEFAULT_XG_WEIGHT,
                max_stat_weight=1.0,
                model_version=V4_PURE_MODEL_VERSION,
            )
        prediction = dc_result.prediction
        min_effective_matches = dc_result.min_effective_matches
    elif active_model in (V3_MODEL_VERSION, V3_PURE_MODEL_VERSION):
        dc_ratings = fit_dc_glm_ratings(session, as_of=decision_at)
        if active_model == V3_MODEL_VERSION:
            dc_result = predict_dc_elo_had(
                dc_ratings,
                match.home_team_id,
                match.away_team_id,
                odds={side: lines[side].odds_decimal for side in _HAD_SIDES},
                max_stat_weight=DEFAULT_MAX_STAT_WEIGHT,
                model_version=V3_MODEL_VERSION,
            )
        else:
            dc_result = predict_dc_elo_had(
                dc_ratings,
                match.home_team_id,
                match.away_team_id,
                odds=None,
                max_stat_weight=1.0,
                model_version=V3_PURE_MODEL_VERSION,
            )
        prediction = dc_result.prediction
        min_effective_matches = dc_result.min_effective_matches
    else:
        ratings = fit_poisson_ratings(session, match.competition_id, as_of=decision_at)
        prediction = predict_had(ratings, match.home_team_id, match.away_team_id)
        if active_model == CHALLENGER_MODEL_VERSION:
            shrunken = shrink_had_prediction(
                prediction,
                {side: lines[side].odds_decimal for side in _HAD_SIDES},
                market_weight if market_weight is not None else CHALLENGER_WEIGHT,
            )
            if shrunken is None:
                return _skipped("market shrinkage unavailable")
            prediction = shrunken
    analysis_run_key = f"{prediction.model_version}:{match.id}:{_DECISION_TRIGGER}"
    _ = save_had_predictions(
        session,
        match_id=match.id,
        prediction=prediction,
        decision_at=decision_at,
        analysis_run_key=analysis_run_key,
    )

    if competition.code not in _paper_competition_codes():
        return DecisionResult(
            status=STATUS_PREDICTION_ONLY,
            prediction=prediction,
            selected_side=None,
            expected_value=None,
            kelly_fraction=None,
            stake=None,
            paper_bet_id=None,
            reason="competition is not enabled for paper betting",
        )

    kelly_multiplier = (
        G4_FRACTIONAL_KELLY
        if strategy_version == V5_STRATEGY_VERSION
        else FRACTIONAL_KELLY
    )
    evaluations: list[tuple[Side, Decimal, Decimal, Decimal, Decimal, float]] = []
    for side in _HAD_SIDES:
        line = lines[side]
        distribution = return_distribution(
            prediction.score_distribution,
            MarketType.HAD,
            side,
            HAD_LINE_KEY,
            line.odds_decimal,
        )
        ev = expected_value(distribution, line.odds_decimal)
        kelly = kelly_fraction(distribution, line.odds_decimal)
        evaluations.append(
            (
                side,
                ev,
                kelly,
                line.odds_decimal,
                _side_probability(prediction, side),
                _expected_kelly_growth(
                    distribution,
                    line.odds_decimal,
                    kelly,
                    fractional_kelly=kelly_multiplier,
                ),
            )
        )

    stake_scale = Decimal("1.00")
    if strategy_version in (V3_STRATEGY_VERSION, V4_STRATEGY_VERSION, V5_STRATEGY_VERSION):
        is_g4 = strategy_version == V5_STRATEGY_VERSION
        min_edge_gate = G4_MIN_EDGE if is_g4 else G2_MIN_EDGE
        max_edge_gate = G4_MAX_CREDIBLE_EDGE if is_g4 else G2_MAX_CREDIBLE_EDGE
        max_odds_gate = G4_MAX_ODDS if is_g4 else G2_MAX_ODDS
        min_prob_gate = G4_MIN_WIN_PROBABILITY if is_g4 else G2_MIN_WIN_PROBABILITY
        min_hist_gate = (
            G4_MIN_TEAM_EFFECTIVE_MATCHES if is_g4 else G2_MIN_TEAM_EFFECTIVE_MATCHES
        )
        _, best_raw_ev, best_raw_kelly, best_raw_odds, best_raw_prob, _ = max(
            evaluations,
            key=lambda item: item[1],
        )
        if min_effective_matches is not None and min_effective_matches < min_hist_gate:
            return DecisionResult(
                status=STATUS_NO_BET,
                prediction=prediction,
                selected_side=None,
                expected_value=best_raw_ev,
                kelly_fraction=best_raw_kelly,
                stake=None,
                paper_bet_id=None,
                reason=(
                    f"insufficient team match history "
                    f"({min_effective_matches:.1f} < {min_hist_gate})"
                ),
            )
        credible = [
            item
            for item in evaluations
            if min_edge_gate <= item[1] <= max_edge_gate
            and item[2] > 0
            and item[3] <= max_odds_gate
            and item[4] >= min_prob_gate
        ]
        if not credible:
            return DecisionResult(
                status=STATUS_NO_BET,
                prediction=prediction,
                selected_side=None,
                expected_value=best_raw_ev,
                kelly_fraction=best_raw_kelly,
                stake=None,
                paper_bet_id=None,
                reason=_g2_rejection_reason(
                    best_raw_ev,
                    best_raw_kelly,
                    best_raw_odds,
                    best_raw_prob,
                    min_edge=min_edge_gate,
                    max_credible_edge=max_edge_gate,
                    max_odds=max_odds_gate,
                    min_win_probability=min_prob_gate,
                    strategy_label=strategy_version,
                ),
            )
        rank_index = (
            5 if strategy_version in (V4_STRATEGY_VERSION, V5_STRATEGY_VERSION) else 1
        )
        selected_side, best_ev, best_kelly, selected_odds, _, _ = max(
            credible,
            key=lambda item: item[rank_index],
        )
        if strategy_version in (V4_STRATEGY_VERSION, V5_STRATEGY_VERSION):
            if min_effective_matches is not None and min_effective_matches < G3_FULL_SAMPLE_MATCHES:
                stake_scale *= min_effective_matches / G3_FULL_SAMPLE_MATCHES
            if not has_confirmed_lineups:
                stake_scale *= G3_UNCONFIRMED_LINEUP_SCALE
    else:
        selected_side, best_ev, best_kelly, selected_odds, _, _ = max(
            evaluations,
            key=lambda item: item[1],
        )

        if best_ev < MIN_EDGE:
            return DecisionResult(
                status=STATUS_NO_BET,
                prediction=prediction,
                selected_side=None,
                expected_value=best_ev,
                kelly_fraction=best_kelly,
                stake=None,
                paper_bet_id=None,
                reason=f"best EV {best_ev} is below minimum edge {MIN_EDGE}",
            )
        if best_kelly <= 0:
            return DecisionResult(
                status=STATUS_NO_BET,
                prediction=prediction,
                selected_side=None,
                expected_value=best_ev,
                kelly_fraction=best_kelly,
                stake=None,
                paper_bet_id=None,
                reason="kelly fraction is not positive",
            )

    ledger = LedgerService(session, experiment_id=experiment_id)
    available_bankroll = ledger.available_bankroll()
    stake = min(
        available_bankroll * best_kelly * kelly_multiplier * stake_scale,
        available_bankroll * MAX_STAKE_FRACTION,
    ).quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    if stake < MIN_STAKE:
        return DecisionResult(
            status=STATUS_NO_BET,
            prediction=prediction,
            selected_side=None,
            expected_value=best_ev,
            kelly_fraction=best_kelly,
            stake=None,
            paper_bet_id=None,
            reason=f"stake {stake} is below minimum stake {MIN_STAKE}",
        )

    decision_slot = build_decision_slot_key(
        match.id,
        strategy_version=strategy_version,
        trigger=_DECISION_TRIGGER,
        experiment_id=None if experiment_is_legacy else experiment_id,
    )
    intent_key = build_bet_intent_key(
        decision_slot,
        MarketType.HAD,
        HAD_LINE_KEY,
        selected_side,
    )
    bet = ledger.place_bet(
        PlaceBetRequest(
            match_id=match.id,
            market=MarketType.HAD,
            line_key=HAD_LINE_KEY,
            selection=selected_side,
            odds_decimal=selected_odds,
            stake=stake,
            analysis_run_key=analysis_run_key,
            decision_slot_key=decision_slot,
            bet_intent_key=intent_key,
            decision_at=decision_at,
            odds_snapshot_id=snapshot.id,
        )
    )
    return DecisionResult(
        status=STATUS_BET,
        prediction=prediction,
        selected_side=bet.selection,
        expected_value=best_ev,
        kelly_fraction=best_kelly,
        stake=bet.stake,
        paper_bet_id=bet.id,
        reason="",
    )


def _prediction_count(session: Session, match: Match, prediction: HadPrediction | None) -> int:
    if prediction is None:
        return 0
    analysis_run_key = f"{prediction.model_version}:{match.id}:{_DECISION_TRIGGER}"
    count = session.scalar(
        select(func.count())
        .select_from(ModelPrediction)
        .where(
            ModelPrediction.analysis_run_key == analysis_run_key,
            ModelPrediction.market == MarketType.HAD,
        )
    )
    return int(count or 0)


def _degraded_sources(session: Session, now: datetime) -> tuple[str, ...]:
    """Return critical betting sources whose latest finished run in lookback failed.

    A transient failure followed by a newer SUCCEEDED run is considered recovered
    and must not veto all matches for 30 minutes; non-critical auxiliary sources
    (e.g., fotmob 403 or football-data.org 429) never veto live HKJC HAD bets.
    """
    cutoff = ensure_utc(now) - _DEGRADED_SOURCE_LOOKBACK
    rows = session.execute(
        select(
            SourceFetchRun.source_name,
            SourceFetchRun.status,
            SourceFetchRun.finished_at,
            SourceFetchRun.error_summary,
        )
        .where(
            SourceFetchRun.source_name.in_(_CRITICAL_BETTING_SOURCES),
            SourceFetchRun.finished_at.is_not(None),
            SourceFetchRun.finished_at >= cutoff,
        )
        .order_by(SourceFetchRun.finished_at.desc(), SourceFetchRun.id.desc())
    ).all()
    latest_by_source: dict[str, FetchRunStatus] = {}
    for source_name, status, _finished_at, error_summary in rows:
        if (
            status == FetchRunStatus.FAILED
            and error_summary
            and "not found in matchResults" in error_summary
        ):
            continue
        source_key = str(source_name)
        if source_key not in latest_by_source:
            latest_by_source[source_key] = status
    return tuple(
        sorted(
            source
            for source, status in latest_by_source.items()
            if status == FetchRunStatus.FAILED
        )
    )


def _select_log(session: Session, slot_key: str) -> DecisionLog | None:
    return session.scalar(
        select(DecisionLog).where(DecisionLog.decision_slot_key == slot_key)
    )


def _log_decision(
    session: Session,
    match: Match,
    snapshot: OddsSnapshot | None,
    result: DecisionResult,
    *,
    now: datetime | None,
    experiment_id: uuid.UUID | None = None,
    experiment_is_legacy: bool = False,
    strategy_version: str = STRATEGY_VERSION,
) -> None:
    """Upsert the audit log for one deterministic decision slot."""
    slot_key = build_decision_slot_key(
        match.id,
        strategy_version=strategy_version,
        trigger=_DECISION_TRIGGER,
        experiment_id=None if experiment_is_legacy else experiment_id,
    )
    if snapshot is not None:
        decision_at = ensure_utc(snapshot.snapshot_at)
    elif now is not None:
        decision_at = ensure_utc(now)
    else:
        decision_at = utc_now()
    reason = result.reason.strip()
    if not reason and result.status != STATUS_BET:
        reason = f"decision {result.status}"
    model_version = result.prediction.model_version if result.prediction else None
    prediction_count = _prediction_count(session, match, result.prediction)

    paper_bet_id = result.paper_bet_id
    if paper_bet_id is None:
        paper_bet_id = session.scalar(
            select(PaperBet.id).where(PaperBet.decision_slot_key == slot_key)
        )

    log = _select_log(session, slot_key)
    is_new = log is None
    if log is None:
        candidate = DecisionLog(
            experiment_id=experiment_id,
            match_id=match.id,
            decision_slot_key=slot_key,
            snapshot_id=snapshot.id if snapshot is not None else None,
            decision_at=decision_at,
            status=result.status,
            reason=reason,
            model_version=model_version,
            prediction_count=prediction_count,
            paper_bet_id=paper_bet_id,
        )
        try:
            # A concurrent trigger may insert the same unique slot key first.
            with session.begin_nested():
                session.add(candidate)
                session.flush()
            log = candidate
        except IntegrityError:
            log = _select_log(session, slot_key)
            if log is None:
                raise
            is_new = False

    if not is_new and log.paper_bet_id is not None:
        paper_bet_id = log.paper_bet_id
    if not is_new and _STATUS_RANK.get(result.status, 0) < _STATUS_RANK.get(log.status, 0):
        if log.paper_bet_id is None and paper_bet_id is not None:
            log.paper_bet_id = paper_bet_id
            session.flush()
        return

    log.experiment_id = experiment_id
    log.snapshot_id = snapshot.id if snapshot is not None else None
    log.decision_at = decision_at
    log.status = result.status
    log.reason = reason
    log.model_version = model_version
    log.prediction_count = prediction_count
    log.paper_bet_id = paper_bet_id
    session.flush()


def decide_match(
    session: Session,
    match: Match,
    snapshot: OddsSnapshot | None,
    *,
    now: datetime | None = None,
) -> DecisionResult:
    """Run the deterministic paper HAD decision and record an audit log."""
    experiment = active_experiment(session)
    experiment_id = experiment.id if experiment is not None else None
    experiment_is_legacy = bool(experiment.is_legacy) if experiment is not None else False
    resolved_model = experiment.model_version if experiment is not None else MODEL_VERSION
    resolved_strategy = (
        experiment.strategy_version if experiment is not None else STRATEGY_VERSION
    )
    if (
        resolved_model
        in (
            V3_MODEL_VERSION,
            V3_PURE_MODEL_VERSION,
            V4_MODEL_VERSION,
            V4_PURE_MODEL_VERSION,
        )
        or resolved_strategy in (V3_STRATEGY_VERSION, V4_STRATEGY_VERSION)
    ):
        _register_experiment_versions(session, resolved_model, resolved_strategy)
    result = _decide_match(
        session,
        match,
        snapshot,
        now=now,
        experiment_id=experiment_id,
        experiment_is_legacy=experiment_is_legacy,
        model_version=resolved_model,
        strategy_version=resolved_strategy,
    )
    _log_decision(
        session,
        match,
        snapshot,
        result,
        now=now,
        experiment_id=experiment_id,
        experiment_is_legacy=experiment_is_legacy,
        strategy_version=resolved_strategy,
    )
    try:
        with session.begin_nested():
            decide_challenger_match(session, match, snapshot, now=now)
    except Exception:
        logger.exception("challenger decision failed for match %s", match.id)
    return result


def decide_challenger_match(
    session: Session,
    match: Match,
    snapshot: OddsSnapshot | None,
    *,
    now: datetime | None = None,
) -> DecisionResult | None:
    """Run the active challenger decision alongside the primary lane."""
    experiment = active_experiment(session, CHALLENGER_LANE)
    if experiment is None:
        return None
    resolved_model = experiment.model_version or CHALLENGER_MODEL_VERSION
    resolved_strategy = experiment.strategy_version or STRATEGY_VERSION
    if resolved_model == CHALLENGER_MODEL_VERSION:
        _ = ensure_model_version(
            session,
            CHALLENGER_MODEL_VERSION,
            "poisson_market_shrink",
            {"base": "poisson-v1", "market_weight": "0.5", "devig": "proportional"},
            {},
            {},
        )
    else:
        _register_experiment_versions(session, resolved_model, resolved_strategy)
    result = _decide_match(
        session,
        match,
        snapshot,
        now=now,
        experiment_id=experiment.id,
        experiment_is_legacy=False,
        model_version=resolved_model,
        strategy_version=resolved_strategy,
        market_weight=(
            CHALLENGER_WEIGHT if resolved_model == CHALLENGER_MODEL_VERSION else None
        ),
    )
    _log_decision(
        session,
        match,
        snapshot,
        result,
        now=now,
        experiment_id=experiment.id,
        experiment_is_legacy=False,
        strategy_version=resolved_strategy,
    )
    return result
