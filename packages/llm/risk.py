from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from packages.db.models import (
    BankrollAccount,
    DecisionLog,
    LedgerExperiment,
    Match,
    ModelPrediction,
)
from packages.domain.enums import MarketType, Side
from packages.feedback.service import ensure_model_version, ensure_strategy_version
from packages.ledger.experiments import active_experiment, create_next_experiment
from packages.ledger.service import LedgerService, PlaceBetRequest
from packages.llm.evidence import is_single_half_goal_line
from packages.llm.research import HilDecision, MainAgentDecision
from packages.payoff.kelly import kelly_fraction
from packages.payoff.returns import ReturnOutcome
from packages.shared.config import get_settings
from packages.shared.time import ensure_utc, utc_now

LLM_ASSISTANT_MODEL_VERSION = "llm-assistant-v4"
LLM_ASSISTANT_STRATEGY_VERSION = "llm-assistant-g3"
LLM_ASSISTANT_LABEL = "llm-assistant-v4"
LLM_HIL_LANE = "llm-hil"
LLM_HIL_MODEL_VERSION = "llm-assistant-hil-v2"
LLM_HIL_STRATEGY_VERSION = "llm-assistant-hil-g2"
LLM_HIL_LABEL = "llm-assistant-hil-v2"
MAX_SINGLE_BET_FRACTION = Decimal("0.02")
FRACTIONAL_KELLY = Decimal("0.20")
MIN_EDGE = Decimal("0.015")
MAX_CREDIBLE_EDGE = Decimal("0.25")
MAX_ODDS = Decimal("5.00")
MIN_WIN_PROBABILITY = Decimal("0.22")
HIL_MAX_ODDS = Decimal("4.00")
HIL_MIN_WIN_PROBABILITY = Decimal("0.28")
MIN_STAKE = Decimal("1.00")
_MAX_ODDS_AGE_SECONDS = 600
_MONEY_QUANTUM = Decimal("0.01")
_PROB_QUANTUM = Decimal("0.000001")
_HAD_SIDES = {"H": Side.H, "D": Side.D, "A": Side.A}
_HIL_SIDES = {"H": Side.H, "L": Side.L}


@dataclass(frozen=True, slots=True)
class RiskOutcome:
    accepted: bool
    reason: str
    selection: str | None = None
    stake: Decimal | None = None
    odds: Decimal | None = None
    paper_bet_id: uuid.UUID | None = None
    bankroll: Decimal | None = None
    expected_value: Decimal | None = None
    kelly_fraction: Decimal | None = None
    line: str | None = None


def llm_research_experiment(session: Session) -> LedgerExperiment:
    existing = active_experiment(session, "llm")
    if (
        existing is not None
        and existing.label == LLM_ASSISTANT_LABEL
        and existing.model_version == LLM_ASSISTANT_MODEL_VERSION
        and existing.strategy_version == LLM_ASSISTANT_STRATEGY_VERSION
    ):
        return existing
    _ = ensure_model_version(
        session,
        LLM_ASSISTANT_MODEL_VERSION,
        "llm_hybrid_research_assistant",
        {
            "mode": "assistant_hybrid",
            "roles": 7,
            "prior": "dc-elo-v5",
            "evidence": "frozen_player_level_v5",
        },
        {},
        {},
    )
    _ = ensure_strategy_version(
        session,
        LLM_ASSISTANT_STRATEGY_VERSION,
        LLM_ASSISTANT_MODEL_VERSION,
        {
            "min_edge": str(MIN_EDGE),
            "max_credible_edge": str(MAX_CREDIBLE_EDGE),
            "max_odds": str(MAX_ODDS),
            "min_win_probability": str(MIN_WIN_PROBABILITY),
            "fractional_kelly": str(FRACTIONAL_KELLY),
            "stake_cap": str(MAX_SINGLE_BET_FRACTION),
            "min_stake": str(MIN_STAKE),
            "selection": "hybrid_ev_kelly",
        },
        "research",
    )
    return create_next_experiment(
        session,
        label=LLM_ASSISTANT_LABEL,
        model_version=LLM_ASSISTANT_MODEL_VERSION,
        strategy_version=LLM_ASSISTANT_STRATEGY_VERSION,
        initial_bankroll=get_settings().initial_bankroll,
        lane="llm",
    )


def llm_hil_experiment(session: Session) -> LedgerExperiment:
    """Return or initialize the active paper experiment for the isolated llm-hil lane."""
    existing = active_experiment(session, LLM_HIL_LANE)
    if (
        existing is not None
        and existing.label == LLM_HIL_LABEL
        and existing.model_version == LLM_HIL_MODEL_VERSION
        and existing.strategy_version == LLM_HIL_STRATEGY_VERSION
    ):
        return existing
    _ = ensure_model_version(
        session,
        LLM_HIL_MODEL_VERSION,
        "llm_hybrid_research_assistant_hil",
        {
            "mode": "assistant_hybrid_hil",
            "roles": 7,
            "prior": "dc-elo-v5_and_market_hil_blend",
            "evidence": "frozen_player_level_v5",
        },
        {},
        {},
    )
    _ = ensure_strategy_version(
        session,
        LLM_HIL_STRATEGY_VERSION,
        LLM_HIL_MODEL_VERSION,
        {
            "market": MarketType.HIL.value,
            "line_policy": "main_single_half_goal_only",
            "min_edge": str(MIN_EDGE),
            "max_credible_edge": str(MAX_CREDIBLE_EDGE),
            "max_odds": str(HIL_MAX_ODDS),
            "min_win_probability": str(HIL_MIN_WIN_PROBABILITY),
            "fractional_kelly": str(FRACTIONAL_KELLY),
            "stake_cap": str(MAX_SINGLE_BET_FRACTION),
            "min_stake": str(MIN_STAKE),
            "selection": "hybrid_ev_kelly",
        },
        "research",
    )
    return create_next_experiment(
        session,
        label=LLM_HIL_LABEL,
        model_version=LLM_HIL_MODEL_VERSION,
        strategy_version=LLM_HIL_STRATEGY_VERSION,
        initial_bankroll=get_settings().initial_bankroll,
        lane=LLM_HIL_LANE,
    )


def _packet_cutoff(packet: dict[str, Any], fallback: datetime | None = None) -> datetime:
    raw = packet.get("as_of")
    if isinstance(raw, str) and raw.strip():
        try:
            return ensure_utc(datetime.fromisoformat(raw))
        except ValueError:
            pass
    return ensure_utc(fallback or utc_now())


def _parse_uuid(value: object) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _upsert_decision_log(
    session: Session,
    *,
    experiment: LedgerExperiment,
    match: Match,
    slot_key: str,
    snapshot_id: uuid.UUID | None,
    decision_at: datetime,
    status: str,
    reason: str,
    model_version: str,
    prediction_count: int,
    paper_bet_id: uuid.UUID | None,
) -> None:
    existing_log = session.scalar(
        select(DecisionLog).where(DecisionLog.decision_slot_key == slot_key)
    )
    if existing_log is None:
        candidate = DecisionLog(
            experiment_id=experiment.id,
            match_id=match.id,
            decision_slot_key=slot_key,
            snapshot_id=snapshot_id,
            decision_at=decision_at,
            status=status,
            reason=reason or f"decision {status}",
            model_version=model_version,
            prediction_count=prediction_count,
            paper_bet_id=paper_bet_id,
        )
        try:
            with session.begin_nested():
                session.add(candidate)
                session.flush()
            return
        except IntegrityError:
            existing_log = session.scalar(
                select(DecisionLog).where(DecisionLog.decision_slot_key == slot_key)
            )
    if existing_log is not None:
        if existing_log.paper_bet_id is None and paper_bet_id is not None:
            existing_log.paper_bet_id = paper_bet_id
            existing_log.status = status
            existing_log.reason = reason or f"decision {status}"
        existing_log.prediction_count = max(existing_log.prediction_count, prediction_count)
        session.flush()


def record_assistant_calibration(
    session: Session,
    *,
    experiment: LedgerExperiment,
    match: Match,
    packet: dict[str, Any],
    decision: MainAgentDecision | None,
    stage: str,
    status: str,
    reason: str,
    paper_bet_id: uuid.UUID | None = None,
) -> None:
    """Persist HAD ModelPrediction + DecisionLog rows for LLM calibration tracking."""
    decision_at = _packet_cutoff(packet)
    analysis_run_key = f"{LLM_ASSISTANT_MODEL_VERSION}:{match.id}:{stage}"
    pred_count = 0
    if decision is not None:
        existing_preds = list(
            session.scalars(
                select(ModelPrediction).where(
                    ModelPrediction.analysis_run_key == analysis_run_key,
                    ModelPrediction.market == MarketType.HAD,
                )
            ).all()
        )
        if not existing_preds:
            for side_key, side_enum in _HAD_SIDES.items():
                prob = Decimal(str(decision.probabilities[side_key])).quantize(_PROB_QUANTUM)
                session.add(
                    ModelPrediction(
                        match_id=match.id,
                        market=MarketType.HAD,
                        line_key="0.0",
                        outcome=side_enum,
                        probability=prob,
                        score_distribution={},
                        return_distribution=None,
                        decision_at=decision_at,
                        model_version=LLM_ASSISTANT_MODEL_VERSION,
                        analysis_run_key=analysis_run_key,
                    )
                )
            session.flush()
            pred_count = 3
        else:
            pred_count = len(existing_preds)

    market = packet.get("market") if isinstance(packet.get("market"), dict) else {}
    snapshot_id = _parse_uuid(market.get("snapshot_id") if isinstance(market, dict) else None)
    _upsert_decision_log(
        session,
        experiment=experiment,
        match=match,
        slot_key=f"llm-assistant:{experiment.id}:{match.id}:{stage}",
        snapshot_id=snapshot_id,
        decision_at=decision_at,
        status=status,
        reason=reason,
        model_version=LLM_ASSISTANT_MODEL_VERSION,
        prediction_count=pred_count,
        paper_bet_id=paper_bet_id,
    )


def _hil_market_packet(packet: dict[str, Any]) -> dict[str, Any] | None:
    market = packet.get("market")
    if not isinstance(market, dict):
        return None
    secondary = market.get("secondary_markets")
    if not isinstance(secondary, dict):
        return None
    hil_market = secondary.get("hil")
    return hil_market if isinstance(hil_market, dict) else None


def record_hil_calibration(
    session: Session,
    *,
    experiment: LedgerExperiment,
    match: Match,
    packet: dict[str, Any],
    hil: HilDecision | None,
    stage: str,
    status: str,
    reason: str,
    paper_bet_id: uuid.UUID | None = None,
) -> None:
    """Persist HIL ModelPrediction + DecisionLog rows for isolated llm-hil calibration."""
    decision_at = _packet_cutoff(packet)
    analysis_run_key = f"{LLM_HIL_MODEL_VERSION}:{match.id}:{stage}"
    hil_market = _hil_market_packet(packet)
    line_raw = (
        hil_market.get("line")
        if isinstance(hil_market, dict) and hil_market.get("line")
        else (hil.line if hil is not None else None)
    )
    line_key = str(line_raw).strip() if line_raw else None
    pred_count = 0
    if hil is not None and hil.probabilities is not None and line_key:
        existing_preds = list(
            session.scalars(
                select(ModelPrediction).where(
                    ModelPrediction.analysis_run_key == analysis_run_key,
                    ModelPrediction.market == MarketType.HIL,
                    ModelPrediction.line_key == line_key,
                )
            ).all()
        )
        if not existing_preds:
            for side_key, side_enum in _HIL_SIDES.items():
                prob = Decimal(str(hil.probabilities[side_key])).quantize(_PROB_QUANTUM)
                session.add(
                    ModelPrediction(
                        match_id=match.id,
                        market=MarketType.HIL,
                        line_key=line_key,
                        outcome=side_enum,
                        probability=prob,
                        score_distribution={},
                        return_distribution=None,
                        decision_at=decision_at,
                        model_version=LLM_HIL_MODEL_VERSION,
                        analysis_run_key=analysis_run_key,
                    )
                )
            session.flush()
            pred_count = 2
        else:
            pred_count = len(existing_preds)

    snapshot_id = _parse_uuid(
        hil_market.get("snapshot_id") if isinstance(hil_market, dict) else None
    )
    _upsert_decision_log(
        session,
        experiment=experiment,
        match=match,
        slot_key=f"llm-assistant-hil:{experiment.id}:{match.id}:{stage}",
        snapshot_id=snapshot_id,
        decision_at=decision_at,
        status=status,
        reason=reason,
        model_version=LLM_HIL_MODEL_VERSION,
        prediction_count=pred_count,
        paper_bet_id=paper_bet_id,
    )


def _size_and_place_bet(
    session: Session,
    *,
    experiment: LedgerExperiment,
    match: Match,
    packet: dict[str, Any],
    market_type: MarketType,
    line_key: str,
    selection_key: str,
    selection: Side,
    odds: Decimal,
    selected_prob: Decimal,
    recommended_stake_pct: Decimal,
    snapshot_raw: object,
    analysis_run_key: str,
    slot_key: str,
    line_out: str | None = None,
    max_odds: Decimal = MAX_ODDS,
    min_win_probability: Decimal = MIN_WIN_PROBABILITY,
) -> RiskOutcome:
    ev = selected_prob * odds - Decimal(1)
    if ev < MIN_EDGE:
        return RiskOutcome(
            False,
            f"EV {ev:.4f} below minimum edge {MIN_EDGE}",
            expected_value=ev,
            line=line_out,
        )
    if ev > MAX_CREDIBLE_EDGE:
        return RiskOutcome(
            False,
            f"EV {ev:.4f} exceeds max credible edge {MAX_CREDIBLE_EDGE}",
            expected_value=ev,
            line=line_out,
        )
    if odds > max_odds:
        return RiskOutcome(
            False,
            f"odds {odds} exceed max odds {max_odds}",
            expected_value=ev,
            line=line_out,
        )
    if selected_prob < min_win_probability:
        return RiskOutcome(
            False,
            f"win probability {selected_prob:.4f} below minimum {min_win_probability}",
            expected_value=ev,
            line=line_out,
        )
    distribution = {
        ReturnOutcome.WIN: selected_prob,
        ReturnOutcome.LOSS: Decimal(1) - selected_prob,
    }
    kelly = kelly_fraction(distribution, odds)
    if kelly <= 0:
        return RiskOutcome(
            False,
            "kelly fraction is not positive",
            expected_value=ev,
            kelly_fraction=kelly,
            line=line_out,
        )

    ledger = LedgerService(session, experiment_id=experiment.id)
    available = ledger.available_bankroll()
    if available <= 0:
        return RiskOutcome(
            False,
            "no available bankroll",
            bankroll=available,
            expected_value=ev,
            kelly_fraction=kelly,
            line=line_out,
        )
    account = session.scalar(
        select(BankrollAccount).where(
            BankrollAccount.account_id == experiment.account_id
        )
    )
    reserved = Decimal(str(account.reserved_stake)) if account is not None else Decimal(0)
    exposure_cap = (
        Decimal(str(experiment.initial_bankroll))
        * get_settings().max_total_exposure_fraction
    )
    exposure_room = max(Decimal(0), exposure_cap - reserved)
    kelly_cap = available * kelly * FRACTIONAL_KELLY
    candidates = [
        kelly_cap,
        available * MAX_SINGLE_BET_FRACTION,
        available,
        exposure_room,
    ]
    if recommended_stake_pct > 0:
        candidates.append(available * recommended_stake_pct)
    stake = min(candidates).quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    if stake < MIN_STAKE:
        return RiskOutcome(
            False,
            "stake below minimum",
            bankroll=available,
            expected_value=ev,
            kelly_fraction=kelly,
            line=line_out,
        )

    intent_key = f"{slot_key}:{market_type.value}:{line_key}:{selection.value}"
    decision_at = _packet_cutoff(packet)
    try:
        bet = ledger.place_bet(
            PlaceBetRequest(
                match_id=match.id,
                market=market_type,
                line_key=line_key,
                selection=selection,
                odds_decimal=odds,
                stake=stake,
                analysis_run_key=analysis_run_key,
                decision_slot_key=slot_key,
                bet_intent_key=intent_key,
                decision_at=decision_at,
                odds_snapshot_id=uuid.UUID(str(snapshot_raw)),
            )
        )
    except Exception as exc:  # noqa: BLE001 - risk decisions must be recorded
        return RiskOutcome(
            False,
            f"ledger rejected: {exc}",
            bankroll=available,
            expected_value=ev,
            kelly_fraction=kelly,
            line=line_out,
        )
    return RiskOutcome(
        True,
        "accepted",
        selection=selection_key,
        stake=stake,
        odds=odds,
        paper_bet_id=bet.id,
        bankroll=available,
        expected_value=ev,
        kelly_fraction=kelly,
        line=line_out,
    )


def _expected_binary_kelly_growth(
    prob: Decimal,
    odds: Decimal,
    kelly: Decimal,
) -> float:
    frac = float(kelly * FRACTIONAL_KELLY)
    if frac <= 0.0:
        return 0.0
    p = float(prob)
    ret_win = float(odds) - 1.0
    if 1.0 + frac * ret_win <= 0.0 or 1.0 - frac <= 0.0:
        return -1e9
    return p * math.log1p(frac * ret_win) + (1.0 - p) * math.log1p(-frac)


def _select_best_auto_side(
    *,
    sides: tuple[str, ...],
    probabilities: dict[str, Decimal],
    odds_raw: dict[str, Any],
    line_status: object,
    pool_status: object,
    max_odds: Decimal,
    min_win_probability: Decimal,
    line_out: str | None = None,
) -> tuple[str, Decimal, Decimal] | RiskOutcome:
    """Scan all valid sides and pick the credible candidate with highest Kelly growth."""
    credible: list[tuple[float, Decimal, str, Decimal, Decimal]] = []
    best_raw: tuple[Decimal, Decimal, Decimal, Decimal] | None = None
    for side_key in sides:
        if side_key not in probabilities:
            continue
        if isinstance(line_status, dict) and line_status.get(side_key) != "AVAILABLE":
            continue
        if isinstance(pool_status, dict) and pool_status.get(side_key) != "SELLINGSTARTED":
            continue
        odds = _decimal(odds_raw.get(side_key))
        if odds is None or odds <= Decimal(1):
            continue
        prob = Decimal(str(probabilities[side_key]))
        ev = prob * odds - Decimal(1)
        dist = {ReturnOutcome.WIN: prob, ReturnOutcome.LOSS: Decimal(1) - prob}
        kelly = kelly_fraction(dist, odds)
        if best_raw is None or ev > best_raw[0]:
            best_raw = (ev, odds, prob, kelly)
        if (
            MIN_EDGE <= ev <= MAX_CREDIBLE_EDGE
            and odds <= max_odds
            and prob >= min_win_probability
            and kelly > 0
        ):
            growth = _expected_binary_kelly_growth(prob, odds, kelly)
            credible.append((growth, ev, side_key, odds, prob))

    if credible:
        _g, _ev, pick_key, pick_odds, pick_prob = max(
            credible, key=lambda item: (item[0], item[1])
        )
        return pick_key, pick_odds, pick_prob

    if best_raw is None:
        return RiskOutcome(False, "no available valid odds for any side", line=line_out)
    best_ev, best_odds, best_prob, _best_kelly = best_raw
    if best_ev < MIN_EDGE:
        return RiskOutcome(
            False,
            f"best EV {best_ev:.4f} below minimum edge {MIN_EDGE}",
            expected_value=best_ev,
            line=line_out,
        )
    if best_ev > MAX_CREDIBLE_EDGE:
        return RiskOutcome(
            False,
            f"best EV {best_ev:.4f} exceeds max credible edge {MAX_CREDIBLE_EDGE}",
            expected_value=best_ev,
            line=line_out,
        )
    if best_odds > max_odds:
        return RiskOutcome(
            False,
            f"best side odds {best_odds} exceed max odds {max_odds}",
            expected_value=best_ev,
            line=line_out,
        )
    if best_prob < min_win_probability:
        return RiskOutcome(
            False,
            f"best side win probability {best_prob:.4f} below minimum {min_win_probability}",
            expected_value=best_ev,
            line=line_out,
        )
    return RiskOutcome(False, "no side satisfies LLM risk gates", expected_value=best_ev, line=line_out)


def apply_research_risk(
    session: Session,
    *,
    match: Match,
    packet: dict[str, Any],
    decision: MainAgentDecision,
    stage: str,
) -> RiskOutcome:
    if decision.abstain:
        return RiskOutcome(False, "main agent abstained")
    if decision.recommended_side not in (*_HAD_SIDES, "auto"):
        return RiskOutcome(False, "invalid recommended side")
    if ensure_utc(match.kickoff_at) <= utc_now():
        return RiskOutcome(False, "match already kicked off")

    market = packet.get("market")
    quality = packet.get("quality")
    if not isinstance(market, dict) or not isinstance(quality, dict):
        return RiskOutcome(False, "market evidence missing")
    odds_age = quality.get("odds_age_seconds")
    if not isinstance(odds_age, int) or odds_age > _MAX_ODDS_AGE_SECONDS:
        return RiskOutcome(False, "odds are stale or unavailable")
    odds_raw = market.get("odds")
    if not isinstance(odds_raw, dict):
        return RiskOutcome(False, "odds missing")
    line_status = market.get("line_status")
    pool_status = market.get("pool_status")
    snapshot_raw = market.get("snapshot_id")
    if not snapshot_raw:
        return RiskOutcome(False, "odds snapshot missing")

    if decision.recommended_side == "auto":
        selected = _select_best_auto_side(
            sides=("H", "D", "A"),
            probabilities={k: Decimal(str(v)) for k, v in decision.probabilities.items()},
            odds_raw=odds_raw,
            line_status=line_status,
            pool_status=pool_status,
            max_odds=MAX_ODDS,
            min_win_probability=MIN_WIN_PROBABILITY,
        )
        if isinstance(selected, RiskOutcome):
            return selected
        selection_key, odds, selected_prob = selected
    else:
        selection_key = decision.recommended_side
        odds = _decimal(odds_raw.get(selection_key))
        if odds is None or odds <= Decimal(1):
            return RiskOutcome(False, "selected odds are invalid")
        if isinstance(line_status, dict) and line_status.get(selection_key) != "AVAILABLE":
            return RiskOutcome(False, "selected line is not available")
        if isinstance(pool_status, dict) and pool_status.get(selection_key) != "SELLINGSTARTED":
            return RiskOutcome(False, "selected pool is not selling")
        selected_prob = Decimal(str(decision.probabilities[selection_key]))

    experiment = llm_research_experiment(session)
    return _size_and_place_bet(
        session,
        experiment=experiment,
        match=match,
        packet=packet,
        market_type=MarketType.HAD,
        line_key="0.0",
        selection_key=selection_key,
        selection=_HAD_SIDES[selection_key],
        odds=odds,
        selected_prob=selected_prob,
        recommended_stake_pct=decision.recommended_stake_pct,
        snapshot_raw=snapshot_raw,
        analysis_run_key=f"{LLM_ASSISTANT_MODEL_VERSION}:{match.id}:{stage}",
        slot_key=f"llm-assistant:{experiment.id}:{match.id}:{stage}",
        max_odds=MAX_ODDS,
        min_win_probability=MIN_WIN_PROBABILITY,
    )


def apply_hil_research_risk(
    session: Session,
    *,
    match: Match,
    packet: dict[str, Any],
    hil: HilDecision | None,
    stage: str,
) -> RiskOutcome:
    """Validate and size an isolated llm-hil Over/Under paper bet on main .5 lines."""
    if hil is None or hil.abstain:
        return RiskOutcome(False, "main agent abstained on HIL")
    if hil.recommended_side not in (*_HIL_SIDES, "auto") or hil.probabilities is None:
        return RiskOutcome(False, "invalid HIL recommended side")
    if ensure_utc(match.kickoff_at) <= utc_now():
        return RiskOutcome(False, "match already kicked off")

    hil_market = _hil_market_packet(packet)
    if hil_market is None:
        return RiskOutcome(False, "HIL market evidence missing")
    hil_line_raw = hil_market.get("line")
    hil_line = str(hil_line_raw).strip() if hil_line_raw is not None else ""
    if hil_market.get("is_main") is not True:
        return RiskOutcome(False, "HIL main line required", line=hil_line or None)
    if not is_single_half_goal_line(hil_line):
        return RiskOutcome(
            False,
            "HIL line must be a single half-goal line",
            line=hil_line or None,
        )
    if hil.line and _decimal(hil.line) != _decimal(hil_line):
        return RiskOutcome(
            False,
            f"HIL line mismatch: model={hil.line} market={hil_line}",
            line=hil_line,
        )

    odds_age = hil_market.get("odds_age_seconds")
    if not isinstance(odds_age, int) or odds_age > _MAX_ODDS_AGE_SECONDS:
        return RiskOutcome(False, "HIL odds are stale or unavailable", line=hil_line)
    odds_raw = hil_market.get("odds")
    if not isinstance(odds_raw, dict):
        return RiskOutcome(False, "HIL odds missing", line=hil_line)
    line_status = hil_market.get("line_status")
    pool_status = hil_market.get("pool_status")
    snapshot_raw = hil_market.get("snapshot_id")
    if not snapshot_raw:
        return RiskOutcome(False, "HIL odds snapshot missing", line=hil_line)

    if hil.recommended_side == "auto":
        selected = _select_best_auto_side(
            sides=("H", "L"),
            probabilities={k: Decimal(str(v)) for k, v in hil.probabilities.items()},
            odds_raw=odds_raw,
            line_status=line_status,
            pool_status=pool_status,
            max_odds=HIL_MAX_ODDS,
            min_win_probability=HIL_MIN_WIN_PROBABILITY,
            line_out=hil_line,
        )
        if isinstance(selected, RiskOutcome):
            return selected
        selection_key, odds, selected_prob = selected
    else:
        selection_key = hil.recommended_side
        if selection_key not in hil.probabilities:
            return RiskOutcome(False, "missing HIL selection probability", line=hil_line)
        odds = _decimal(odds_raw.get(selection_key))
        if odds is None or odds <= Decimal(1):
            return RiskOutcome(False, "selected HIL odds are invalid", line=hil_line)
        if isinstance(line_status, dict) and line_status.get(selection_key) != "AVAILABLE":
            return RiskOutcome(False, "selected HIL line is not available", line=hil_line)
        if isinstance(pool_status, dict) and pool_status.get(selection_key) != "SELLINGSTARTED":
            return RiskOutcome(False, "selected HIL pool is not selling", line=hil_line)
        selected_prob = Decimal(str(hil.probabilities[selection_key]))

    experiment = llm_hil_experiment(session)
    return _size_and_place_bet(
        session,
        experiment=experiment,
        match=match,
        packet=packet,
        market_type=MarketType.HIL,
        line_key=hil_line,
        selection_key=selection_key,
        selection=_HIL_SIDES[selection_key],
        odds=odds,
        selected_prob=selected_prob,
        recommended_stake_pct=hil.recommended_stake_pct,
        snapshot_raw=snapshot_raw,
        analysis_run_key=f"{LLM_HIL_MODEL_VERSION}:{match.id}:{stage}",
        slot_key=f"llm-assistant-hil:{experiment.id}:{match.id}:{stage}",
        line_out=hil_line,
        max_odds=HIL_MAX_ODDS,
        min_win_probability=HIL_MIN_WIN_PROBABILITY,
    )


def _decimal(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        parsed = Decimal(str(value))
    except (ValueError, ArithmeticError):
        return None
    return parsed if parsed.is_finite() else None
