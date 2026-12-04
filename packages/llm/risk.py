from __future__ import annotations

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
from packages.llm.research import MainAgentDecision
from packages.payoff.kelly import kelly_fraction
from packages.payoff.returns import ReturnOutcome
from packages.shared.config import get_settings
from packages.shared.time import ensure_utc, utc_now

LLM_ASSISTANT_MODEL_VERSION = "llm-assistant-v3"
LLM_ASSISTANT_STRATEGY_VERSION = "llm-assistant-g2"
LLM_ASSISTANT_LABEL = "llm-assistant-v3"
MAX_SINGLE_BET_FRACTION = Decimal("0.02")
FRACTIONAL_KELLY = Decimal("0.25")
MIN_EDGE = Decimal("0.03")
MAX_CREDIBLE_EDGE = Decimal("0.25")
MAX_ODDS = Decimal("4.00")
MIN_WIN_PROBABILITY = Decimal("0.28")
MIN_STAKE = Decimal("1.00")
_MAX_ODDS_AGE_SECONDS = 600
_MONEY_QUANTUM = Decimal("0.01")
_PROB_QUANTUM = Decimal("0.000001")
_HAD_SIDES = {"H": Side.H, "D": Side.D, "A": Side.A}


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
            "prior": "dc-elo-v4",
            "evidence": "frozen_player_level_v3",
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


def _packet_cutoff(packet: dict[str, Any], fallback: datetime | None = None) -> datetime:
    raw = packet.get("as_of")
    if isinstance(raw, str) and raw.strip():
        try:
            return ensure_utc(datetime.fromisoformat(raw))
        except ValueError:
            pass
    return ensure_utc(fallback or utc_now())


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
    snapshot_raw = market.get("snapshot_id") if isinstance(market, dict) else None
    snapshot_id: uuid.UUID | None = None
    if snapshot_raw:
        try:
            snapshot_id = uuid.UUID(str(snapshot_raw))
        except ValueError:
            snapshot_id = None

    slot_key = f"llm-assistant:{experiment.id}:{match.id}:{stage}"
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
            model_version=LLM_ASSISTANT_MODEL_VERSION,
            prediction_count=pred_count,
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
        existing_log.prediction_count = max(existing_log.prediction_count, pred_count)
        session.flush()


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
    if decision.recommended_side not in _HAD_SIDES:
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
    odds = _decimal(odds_raw.get(decision.recommended_side))
    if odds is None or odds <= Decimal(1):
        return RiskOutcome(False, "selected odds are invalid")
    line_status = market.get("line_status")
    pool_status = market.get("pool_status")
    if isinstance(line_status, dict) and line_status.get(decision.recommended_side) != "AVAILABLE":
        return RiskOutcome(False, "selected line is not available")
    if isinstance(pool_status, dict) and pool_status.get(decision.recommended_side) != "SELLINGSTARTED":
        return RiskOutcome(False, "selected pool is not selling")
    snapshot_raw = market.get("snapshot_id")
    if not snapshot_raw:
        return RiskOutcome(False, "odds snapshot missing")

    selected_prob = Decimal(str(decision.probabilities[decision.recommended_side]))
    ev = selected_prob * odds - Decimal(1)
    if ev < MIN_EDGE:
        return RiskOutcome(
            False,
            f"EV {ev:.4f} below minimum edge {MIN_EDGE}",
            expected_value=ev,
        )
    if ev > MAX_CREDIBLE_EDGE:
        return RiskOutcome(
            False,
            f"EV {ev:.4f} exceeds max credible edge {MAX_CREDIBLE_EDGE}",
            expected_value=ev,
        )
    if odds > MAX_ODDS:
        return RiskOutcome(
            False,
            f"odds {odds} exceed max odds {MAX_ODDS}",
            expected_value=ev,
        )
    if selected_prob < MIN_WIN_PROBABILITY:
        return RiskOutcome(
            False,
            f"win probability {selected_prob:.4f} below minimum {MIN_WIN_PROBABILITY}",
            expected_value=ev,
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
        )

    experiment = llm_research_experiment(session)
    ledger = LedgerService(session, experiment_id=experiment.id)
    available = ledger.available_bankroll()
    if available <= 0:
        return RiskOutcome(
            False,
            "no available bankroll",
            bankroll=available,
            expected_value=ev,
            kelly_fraction=kelly,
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
    if decision.recommended_stake_pct > 0:
        candidates.append(available * decision.recommended_stake_pct)
    stake = min(candidates).quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    if stake < MIN_STAKE:
        return RiskOutcome(
            False,
            "stake below minimum",
            bankroll=available,
            expected_value=ev,
            kelly_fraction=kelly,
        )

    selection = _HAD_SIDES[decision.recommended_side]
    slot_key = f"llm-assistant:{experiment.id}:{match.id}:{stage}"
    intent_key = f"{slot_key}:{MarketType.HAD.value}:0.0:{selection.value}"
    decision_at = _packet_cutoff(packet)
    try:
        bet = ledger.place_bet(
            PlaceBetRequest(
                match_id=match.id,
                market=MarketType.HAD,
                line_key="0.0",
                selection=selection,
                odds_decimal=odds,
                stake=stake,
                analysis_run_key=f"{LLM_ASSISTANT_MODEL_VERSION}:{match.id}:{stage}",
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
        )
    return RiskOutcome(
        True,
        "accepted",
        selection=decision.recommended_side,
        stake=stake,
        odds=odds,
        paper_bet_id=bet.id,
        bankroll=available,
        expected_value=ev,
        kelly_fraction=kelly,
    )


def _decimal(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        parsed = Decimal(str(value))
    except (ValueError, ArithmeticError):
        return None
    return parsed if parsed.is_finite() else None
