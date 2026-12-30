from __future__ import annotations

import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from packages.db.models import (
    LlmEvidencePacket,
    LlmResearchFinding,
    LlmResearchRun,
    Match,
)
from packages.ledger.experiments import active_experiment
from packages.ledger.service import LedgerService
from packages.llm.evidence import build_evidence_packet
from packages.llm.prompts.registry import PromptRegistry
from packages.llm.providers import LlmProvider, normalize_json_content
from packages.llm.research import (
    ROLE_AGENTS,
    MainAgentDecision,
    ResearchFinding,
)
from packages.llm.risk import (
    LLM_ASSISTANT_MODEL_VERSION,
    LLM_HIL_LANE,
    MAX_SINGLE_BET_FRACTION,
    apply_hil_research_risk,
    apply_research_risk,
    llm_hil_experiment,
    llm_research_experiment,
    record_assistant_calibration,
    record_hil_calibration,
)
from packages.shared.config import get_settings
from packages.shared.time import ensure_utc, utc_now

PROMPT_VERSION = "research-v5"
MIN_ACTIVE_FINDINGS = 2
_DEFAULT_PROMPT_DIR = Path(__file__).resolve().parents[2] / "prompts" / "llm" / "research_v5"
_PERCENT_STYLE_STAKE_THRESHOLD = Decimal("0.10")


def _normalize_stake_pct(requested: Decimal) -> Decimal:
    """Normalize LLM stake fractions without crushing 3%-10% decimal fractions."""
    if requested <= MAX_SINGLE_BET_FRACTION:
        return requested
    if requested > _PERCENT_STYLE_STAKE_THRESHOLD:
        return min(requested / Decimal(100), MAX_SINGLE_BET_FRACTION)
    return MAX_SINGLE_BET_FRACTION


def _role_slice(
    agent_id: str,
    packet: dict[str, Any],
    allowed_refs: set[str],
) -> tuple[dict[str, Any], set[str]]:
    """Build a focused, un-anchored view of the packet for each specialist role."""
    sliced: dict[str, Any] = {
        "match": packet.get("match"),
        "as_of": packet.get("as_of"),
        "stage": packet.get("stage"),
        "quality": packet.get("quality"),
        "source_audit": packet.get("source_audit"),
    }
    evidence = packet.get("evidence") if isinstance(packet.get("evidence"), dict) else {}
    if agent_id == "market_agent":
        sliced["market"] = packet.get("market")
        sliced["quantitative_model"] = packet.get("quantitative_model")
        return sliced, set(allowed_refs)

    role_refs = {ref for ref in allowed_refs if not ref.startswith("odds:")}
    if agent_id == "availability_agent":
        sliced["lineups"] = packet.get("lineups")
        sliced["availability"] = packet.get("availability")
        sliced["recent_matches_all"] = packet.get("recent_matches_all")
        if "news" in evidence:
            sliced["evidence"] = {"news": evidence["news"]}
    elif agent_id == "environment_agent":
        sliced["schedule_context"] = packet.get("schedule_context")
        sliced["recent_matches_all"] = packet.get("recent_matches_all")
        if "weather" in evidence:
            sliced["evidence"] = {"weather": evidence["weather"]}
    elif agent_id == "form_agent":
        sliced["recent_matches"] = packet.get("recent_matches")
        sliced["recent_matches_all"] = packet.get("recent_matches_all")
        sliced["schedule_context"] = packet.get("schedule_context")
        sub = {k: evidence[k] for k in ("xg", "standings") if k in evidence}
        if sub:
            sliced["evidence"] = sub
    elif agent_id == "tactical_agent":
        sliced["lineups"] = packet.get("lineups")
        sliced["recent_matches"] = packet.get("recent_matches")
        sliced["recent_matches_all"] = packet.get("recent_matches_all")
        sub = {k: evidence[k] for k in ("xg", "standings") if k in evidence}
        if sub:
            sliced["evidence"] = sub
    elif agent_id == "news_agent":
        sub = {k: evidence[k] for k in ("news", "standings") if k in evidence}
        if sub:
            sliced["evidence"] = sub
    elif agent_id == "base_rate_agent":
        sliced["recent_matches"] = packet.get("recent_matches")
        sliced["recent_matches_all"] = packet.get("recent_matches_all")
        if "standings" in evidence:
            sliced["evidence"] = {"standings": evidence["standings"]}
    return sliced, role_refs


class ResearchAssistantError(RuntimeError):
    pass


def _role_user_prompt(
    role_prompt: str,
    packet: dict[str, Any],
    allowed_refs: set[str],
) -> str:
    schema = """{
  "agent_id": "string",
  "summary": "string",
  "key_findings": ["string"],
  "confidence": 0.0,
  "direction": "H|D|A|neutral|abstain",
  "totals_direction": "H|L|neutral|abstain",
  "evidence_refs": ["string"],
  "uncertainties": ["string"],
  "abstain": false,
  "abstain_reason": null
}"""
    return (
        f"{role_prompt}\n\n"
        f"EVIDENCE_PACKET:\n{json.dumps(packet, sort_keys=True, default=str)}\n\n"
        f"ALLOWED_EVIDENCE_REFS:\n{json.dumps(sorted(allowed_refs))}\n\n"
        f"OUTPUT_SCHEMA:\n{schema}\n\n"
        "Return JSON only. Role agents must not output H/D/A or Over/Under probabilities or stake."
    )


def _main_user_prompt(
    prompt: str,
    packet: dict[str, Any],
    findings: list[dict[str, Any]],
    available_bankroll: Decimal,
    available_hil_bankroll: Decimal,
) -> str:
    schema = """{
  "report": {
    "summary": "string",
    "key_findings": ["string"],
    "market_view": "string",
    "risks": ["string"],
    "reasoning": "string"
  },
  "probabilities": {"H": 0.0, "D": 0.0, "A": 0.0},
  "recommended_side": "H|D|A|auto|abstain",
  "recommended_stake_pct": 0.0,
  "confidence": 0.0,
  "evidence_refs": ["string"],
  "abstain": false,
  "abstain_reason": null,
  "hil": {
    "line": "2.5",
    "probabilities": {"H": 0.5, "L": 0.5},
    "recommended_side": "H|L|auto|abstain",
    "recommended_stake_pct": 0.0,
    "confidence": 0.0,
    "reasoning": "string",
    "abstain": false,
    "abstain_reason": null
  }
}"""
    return (
        f"{prompt}\n\n"
        f"EVIDENCE_PACKET:\n{json.dumps(packet, sort_keys=True, default=str)}\n\n"
        f"ROLE_FINDINGS:\n{json.dumps(findings, sort_keys=True, default=str)}\n\n"
        f"LLM_BANKROLL_AVAILABLE: {available_bankroll}\n"
        f"LLM_HIL_BANKROLL_AVAILABLE: {available_hil_bankroll}\n"
        "HARD_SAFETY_RULES: recommended_stake_pct is a decimal FRACTION of "
        "available bankroll (0.005 = 0.5%, 0.01 = 1%); never send percentage "
        "points such as 0.5 or 1.0 for 0.5% or 1%; the value must not exceed "
        "0.02 (2%); no bets after kickoff; odds must be fresh; minimum stake "
        "1.00 HKD; risk layer may cap or reject your recommendation.\n\n"
        f"OUTPUT_SCHEMA:\n{schema}\n\n"
        "Return JSON only. You are the only component allowed to produce final H/D/A and HIL Over/Under probabilities."
    )


def _role_call(
    provider: LlmProvider,
    *,
    agent_id: str,
    system: str,
    user: str,
) -> tuple[str, Any, str | None, int]:
    started = time.perf_counter()
    try:
        response = provider.complete_json(system, user)
        latency_ms = int((time.perf_counter() - started) * 1000)
        return agent_id, response, None, latency_ms
    except Exception as exc:  # noqa: BLE001 - persist per-role failure
        latency_ms = int((time.perf_counter() - started) * 1000)
        return agent_id, None, str(exc), latency_ms


def _parse_finding(
    agent_id: str,
    response: Any,
    allowed_refs: set[str],
) -> ResearchFinding:
    content = normalize_json_content(response.content)
    payload = json.loads(content)
    if not isinstance(payload, dict):
        raise TypeError("role finding must be a JSON object")

    payload.setdefault("agent_id", agent_id)
    if payload.get("abstain") is True or payload.get("direction") == "abstain":
        payload["abstain"] = True
        payload["direction"] = "abstain"
        if payload.get("totals_direction") is None:
            payload["totals_direction"] = "abstain"
    elif payload.get("totals_direction") is None:
        payload["totals_direction"] = "neutral"

    refs = payload.get("evidence_refs")
    if isinstance(refs, list):
        strings = [ref for ref in refs if isinstance(ref, str)]
        valid = [ref for ref in strings if ref in allowed_refs]
        unknown = sorted(set(strings) - allowed_refs)
        payload["evidence_refs"] = valid
        if unknown:
            uncertainties = payload.get("uncertainties")
            if not isinstance(uncertainties, list):
                uncertainties = []
            payload["uncertainties"] = [
                *uncertainties,
                f"unknown evidence refs ignored: {', '.join(unknown)}",
            ]
        if not payload.get("abstain") and not valid:
            payload["abstain"] = True
            payload["direction"] = "abstain"
            payload["abstain_reason"] = "no valid evidence refs after filtering"

    finding = ResearchFinding.model_validate(payload)
    if finding.agent_id != agent_id:
        raise ValueError(f"agent_id mismatch: expected {agent_id}, got {finding.agent_id}")
    return finding


def run_llm_research_assistant(
    session: Session,
    match_id: uuid.UUID,
    *,
    provider: LlmProvider,
    prompt_dir: Path | None = None,
    as_of: Any | None = None,
    stage: str = "T-30m",
    max_workers: int = 7,
) -> dict[str, Any]:
    match = session.get(Match, match_id)
    if match is None:
        raise ResearchAssistantError(f"unknown match {match_id}")
    cutoff = ensure_utc(as_of or utc_now())
    packet, evidence_hash = build_evidence_packet(
        session, match_id, as_of=cutoff, stage=stage
    )
    packet_row = session.scalar(
        select(LlmEvidencePacket).where(
            LlmEvidencePacket.match_id == match.id,
            LlmEvidencePacket.stage == stage,
            LlmEvidencePacket.packet_hash == evidence_hash,
        )
    )
    if packet_row is None:
        packet_row = LlmEvidencePacket(
            match_id=match.id,
            stage=stage,
            as_of=cutoff,
            packet_hash=evidence_hash,
            packet=packet,
        )
        session.add(packet_row)
        session.flush()
    allowed_refs = set(packet.get("source_refs", []))
    registry = PromptRegistry.from_directory(prompt_dir or _DEFAULT_PROMPT_DIR)
    system = registry.get("system").text
    experiment = llm_research_experiment(session)
    available_bankroll = LedgerService(
        session, experiment_id=experiment.id
    ).available_bankroll()
    existing_hil = active_experiment(session, LLM_HIL_LANE)
    available_hil_bankroll = (
        LedgerService(session, experiment_id=existing_hil.id).available_bankroll()
        if existing_hil is not None
        else get_settings().initial_bankroll
    )

    run = LlmResearchRun(
        match_id=match.id,
        stage=stage,
        as_of=cutoff,
        evidence_hash=evidence_hash,
        model_version=LLM_ASSISTANT_MODEL_VERSION,
        prompt_version=PROMPT_VERSION,
        provider=provider.provider,
        status="running",
        abstain=False,
    )
    session.add(run)
    session.flush()
    # Commit the running row before the agent calls: the enqueue scheduler and
    # abandoned-job recovery use the database to decide whether this run exists.
    session.commit()

    calls: dict[str, tuple[str, str, set[str]]] = {}
    for agent_id, _name, _scope in ROLE_AGENTS:
        role_prompt = registry.get(f"{agent_id}").text
        role_packet, role_refs = _role_slice(agent_id, packet, allowed_refs)
        calls[agent_id] = (
            system,
            _role_user_prompt(role_prompt, role_packet, role_refs),
            role_refs,
        )

    results: list[tuple[str, Any, str | None, int]] = []
    if max_workers <= 1:
        for agent_id, (role_system, role_user, _role_refs) in calls.items():
            results.append(
                _role_call(
                    provider,
                    agent_id=agent_id,
                    system=role_system,
                    user=role_user,
                )
            )
    else:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(calls))) as executor:
            futures = {
                executor.submit(
                    _role_call,
                    provider,
                    agent_id=agent_id,
                    system=role_system,
                    user=role_user,
                ): agent_id
                for agent_id, (role_system, role_user, _role_refs) in calls.items()
            }
            for future in as_completed(futures):
                results.append(future.result())

    findings: list[ResearchFinding] = []
    finding_payloads: list[dict[str, Any]] = []
    for agent_id, response, error, latency_ms in sorted(results, key=lambda item: item[0]):
        finding: ResearchFinding | None = None
        if error is None and response is not None:
            try:
                role_allowed = calls[agent_id][2]
                finding = _parse_finding(agent_id, response, role_allowed)
            except Exception as exc:  # noqa: BLE001 - malformed role output is a finding
                error = str(exc)
        if finding is None:
            finding = ResearchFinding(
                agent_id=agent_id,
                summary="",
                key_findings=[],
                confidence=Decimal(0),
                direction="abstain",
                totals_direction="abstain",
                evidence_refs=[],
                uncertainties=[],
                abstain=True,
                abstain_reason=error or "role call failed",
            )
        findings.append(finding)
        finding_payloads.append(
            {
                "agent_id": finding.agent_id,
                "summary": finding.summary,
                "key_findings": finding.key_findings,
                "confidence": str(finding.confidence),
                "direction": finding.direction,
                "totals_direction": finding.totals_direction,
                "evidence_refs": finding.evidence_refs,
                "uncertainties": finding.uncertainties,
                "abstain": finding.abstain,
            }
        )
        session.add(
            LlmResearchFinding(
                run_id=run.id,
                agent_id=agent_id,
                summary=finding.summary,
                findings=finding.key_findings,
                confidence=finding.confidence,
                direction=finding.direction,
                totals_direction=finding.totals_direction,
                evidence_refs=finding.evidence_refs,
                uncertainties=finding.uncertainties,
                abstain=finding.abstain,
                raw_response=response.content if response is not None else None,
                error=error,
                latency_ms=latency_ms,
            )
        )
    session.flush()

    active = [finding for finding in findings if not finding.abstain]
    if len(active) < MIN_ACTIVE_FINDINGS:
        run.status = "abstained"
        run.abstain = True
        run.error = (
            f"only {len(active)} active role findings; "
            f"at least {MIN_ACTIVE_FINDINGS} required"
        )
        session.flush()
        return _result(run, findings, None, None)

    main_user = _main_user_prompt(
        registry.get("main_agent").text,
        packet,
        finding_payloads,
        available_bankroll,
        available_hil_bankroll,
    )
    decision: MainAgentDecision | None = None
    response = None
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            if attempt == 0:
                prompt = main_user
            else:
                prompt = (
                    "You previously returned this JSON:\n"
                    + (response.content if response is not None else "")
                    + "\n\nIt failed validation:\n"
                    + str(last_error)
                    + "\n\nReturn ONE complete JSON object with ALL of: report, "
                    "probabilities (H, D, A numeric values summing to 1), "
                    "recommended_side (H|D|A|auto|abstain), recommended_stake_pct "
                    "(0 when abstaining or using auto), confidence, evidence_refs, abstain, "
                    "abstain_reason, and optional hil object (line, "
                    "probabilities H/L summing to 1, recommended_side H|L|auto|abstain, "
                    "recommended_stake_pct, confidence, reasoning, abstain, "
                    "abstain_reason). Even when abstaining you MUST include "
                    "probabilities, recommended_side='abstain', "
                    "recommended_stake_pct=0 and confidence."
                )
            response = provider.complete_json(system, prompt)
            decision = MainAgentDecision.model_validate_json(
                normalize_json_content(response.content)
            )
            unknown = sorted(set(decision.evidence_refs) - allowed_refs)
            if unknown:
                raise ValueError(f"unknown evidence refs: {unknown}")
            break
        except ValueError as exc:  # schema or evidence-ref violation: repair once
            last_error = exc
            decision = None
        except Exception as exc:  # noqa: BLE001 - persist failed run
            run.status = "failed"
            run.error = str(exc)
            session.flush()
            return _result(run, findings, None, None)
    if decision is None or response is None:
        run.status = "failed"
        run.error = str(last_error)
        session.flush()
        return _result(run, findings, None, None)

    requested_stake_pct = decision.recommended_stake_pct
    normalized_stake_pct = _normalize_stake_pct(requested_stake_pct)
    if normalized_stake_pct != requested_stake_pct:
        decision = decision.model_copy(
            update={"recommended_stake_pct": normalized_stake_pct}
        )

    run.raw_response = response.content
    run.provider = response.provider
    run.report = decision.report
    run.probabilities = {side: str(value) for side, value in decision.probabilities.items()}
    run.recommended_side = decision.recommended_side
    run.recommended_stake_pct = decision.recommended_stake_pct
    run.confidence = decision.confidence
    run.abstain = decision.abstain
    if not decision.abstain:
        risk = apply_research_risk(
            session,
            match=match,
            packet=packet,
            decision=decision,
            stage=stage,
        )
        run.risk = {
            "accepted": risk.accepted,
            "reason": risk.reason,
            "selection": risk.selection,
            "stake": str(risk.stake) if risk.stake is not None else None,
            "requested_stake_pct": str(requested_stake_pct),
            "odds": str(risk.odds) if risk.odds is not None else None,
            "paper_bet_id": str(risk.paper_bet_id) if risk.paper_bet_id else None,
            "bankroll": str(risk.bankroll) if risk.bankroll is not None else None,
            "expected_value": (
                str(risk.expected_value) if risk.expected_value is not None else None
            ),
            "kelly_fraction": (
                str(risk.kelly_fraction) if risk.kelly_fraction is not None else None
            ),
        }
        run.status = "bet" if risk.accepted else "no_bet"
        if decision.recommended_side == "auto":
            run.recommended_side = risk.selection if risk.accepted and risk.selection else "abstain"
        record_assistant_calibration(
            session,
            experiment=experiment,
            match=match,
            packet=packet,
            decision=decision,
            stage=stage,
            status=run.status,
            reason=risk.reason,
            paper_bet_id=risk.paper_bet_id,
        )
    else:
        run.status = "abstained"
        record_assistant_calibration(
            session,
            experiment=experiment,
            match=match,
            packet=packet,
            decision=decision,
            stage=stage,
            status="no_bet",
            reason=decision.abstain_reason or "main agent abstained",
            paper_bet_id=None,
        )

    hil_decision = decision.hil
    if hil_decision is not None:
        hil_requested_stake_pct = hil_decision.recommended_stake_pct
        hil_normalized_stake_pct = _normalize_stake_pct(hil_requested_stake_pct)
        if hil_normalized_stake_pct != hil_requested_stake_pct:
            hil_decision = hil_decision.model_copy(
                update={"recommended_stake_pct": hil_normalized_stake_pct}
            )
            decision = decision.model_copy(update={"hil": hil_decision})
        run.hil_decision = hil_decision.model_dump(mode="json")
        hil_experiment = llm_hil_experiment(session)
        if not hil_decision.abstain:
            hil_risk = apply_hil_research_risk(
                session,
                match=match,
                packet=packet,
                hil=hil_decision,
                stage=stage,
            )
            run.hil_risk = {
                "accepted": hil_risk.accepted,
                "reason": hil_risk.reason,
                "line": hil_risk.line,
                "selection": hil_risk.selection,
                "stake": str(hil_risk.stake) if hil_risk.stake is not None else None,
                "requested_stake_pct": str(hil_requested_stake_pct),
                "odds": str(hil_risk.odds) if hil_risk.odds is not None else None,
                "paper_bet_id": (
                    str(hil_risk.paper_bet_id) if hil_risk.paper_bet_id else None
                ),
                "bankroll": (
                    str(hil_risk.bankroll) if hil_risk.bankroll is not None else None
                ),
                "expected_value": (
                    str(hil_risk.expected_value)
                    if hil_risk.expected_value is not None
                    else None
                ),
                "kelly_fraction": (
                    str(hil_risk.kelly_fraction)
                    if hil_risk.kelly_fraction is not None
                    else None
                ),
            }
            if hil_decision.recommended_side == "auto" and isinstance(run.hil_decision, dict):
                run.hil_decision = {
                    **run.hil_decision,
                    "recommended_side": (
                        hil_risk.selection if hil_risk.accepted and hil_risk.selection else "abstain"
                    ),
                }
            record_hil_calibration(
                session,
                experiment=hil_experiment,
                match=match,
                packet=packet,
                hil=hil_decision,
                stage=stage,
                status="bet" if hil_risk.accepted else "no_bet",
                reason=hil_risk.reason,
                paper_bet_id=hil_risk.paper_bet_id,
            )
        else:
            run.hil_risk = None
            if hil_decision.recommended_side == "auto" and isinstance(run.hil_decision, dict):
                run.hil_decision = {
                    **run.hil_decision,
                    "recommended_side": (
                        hil_risk.selection if hil_risk.accepted and hil_risk.selection else "abstain"
                    ),
                }
            record_hil_calibration(
                session,
                experiment=hil_experiment,
                match=match,
                packet=packet,
                hil=hil_decision,
                stage=stage,
                status="no_bet",
                reason=hil_decision.abstain_reason or "main agent abstained on HIL",
                paper_bet_id=None,
            )
    session.flush()
    return _result(run, findings, decision, run.risk)


def _result(
    run: LlmResearchRun,
    findings: list[ResearchFinding],
    decision: MainAgentDecision | None,
    risk: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "run_id": str(run.id),
        "match_id": str(run.match_id),
        "status": run.status,
        "probabilities": run.probabilities,
        "recommended_side": run.recommended_side,
        "recommended_stake_pct": str(run.recommended_stake_pct)
        if run.recommended_stake_pct is not None
        else None,
        "confidence": str(run.confidence) if run.confidence is not None else None,
        "report": run.report,
        "findings": [
            {
                "agent_id": finding.agent_id,
                "direction": finding.direction,
                "totals_direction": finding.totals_direction,
                "abstain": finding.abstain,
                "confidence": str(finding.confidence),
            }
            for finding in findings
        ],
        "risk": risk,
        "hil_decision": run.hil_decision,
        "hil_risk": run.hil_risk,
        "paper_bet_id": str(risk["paper_bet_id"]) if risk and risk.get("paper_bet_id") else None,
        "decision": decision.model_dump(mode="json") if decision is not None else None,
    }
