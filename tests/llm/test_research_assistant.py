from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from packages.db.base import Base
from packages.db.models import (
    Competition,
    LlmEvidencePacket,
    LlmResearchFinding,
    LlmResearchRun,
    MarketLine,
    Match,
    OddsSnapshot,
    PaperBet,
    Team,
)
from packages.domain.enums import MarketType, MatchStatus, Side, SnapshotKind
from packages.llm.providers import MockProvider
from packages.llm.research import ROLE_AGENTS
from packages.llm.research_assistant import _parse_finding, run_llm_research_assistant

D = Decimal
NOW = datetime.now(UTC)
KICKOFF = NOW + timedelta(minutes=30)


def _session():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)()


def _seed(session):
    competition = Competition(
        code="UCL",
        name="Champions League",
        country="Europe",
        is_cup=True,
        football_data_code="CL",
    )
    home = Team(slug="research-home", name="Home", short_name="HOM", country="England")
    away = Team(slug="research-away", name="Away", short_name="AWY", country="Spain")
    session.add_all([competition, home, away])
    session.flush()
    match = Match(
        competition_id=competition.id,
        season="2026/27",
        kickoff_at=KICKOFF,
        first_seen_at=NOW - timedelta(hours=2),
        home_team_id=home.id,
        away_team_id=away.id,
        status=MatchStatus.SCHEDULED,
        source_match_ids={},
        coverage_flags=[],
    )
    session.add(match)
    session.flush()
    snapshot = OddsSnapshot(
        match_id=match.id,
        market=MarketType.HAD,
        snapshot_kind=SnapshotKind.T30M,
        snapshot_at=NOW,
        query_version="test",
        payload_hash="research-hash",
        run_id="research-run",
    )
    session.add(snapshot)
    session.flush()
    for index, (side, price) in enumerate(
        ((Side.H, "2.50"), (Side.D, "3.20"), (Side.A, "4.00"))
    ):
        session.add(
            MarketLine(
                snapshot_id=snapshot.id,
                odds_type=MarketType.HAD,
                condition_raw="0.0",
                line_index=index,
                side=side,
                odds_decimal=D(price),
                pool_status="SELLINGSTARTED",
                line_status="AVAILABLE",
                is_main=True,
                offer_early_settlement=False,
            )
        )
    session.commit()
    return match, snapshot


def _finding(agent_id: str, ref: str) -> str:
    return json.dumps(
        {
            "agent_id": agent_id,
            "summary": f"{agent_id} summary",
            "key_findings": ["finding"],
            "confidence": 0.7,
            "direction": "H",
            "evidence_refs": [ref],
            "uncertainties": [],
            "abstain": False,
            "abstain_reason": None,
        }
    )


def test_assistant_runs_roles_then_main_agent_and_places_paper_bet():
    engine, session = _session()
    try:
        match, _snapshot = _seed(session)
        refs = [f"match:{match.id}"]
        responses = [
            _finding(agent_id, refs[0]) for agent_id, _name, _scope in ROLE_AGENTS
        ]
        responses.append(
            json.dumps(
                {
                    "report": {
                        "summary": "Home has the better setup.",
                        "key_findings": ["form and market align"],
                        "market_view": "home price is fair",
                        "risks": ["small sample"],
                        "reasoning": "home edge",
                    },
                    "probabilities": {"H": 0.5, "D": 0.3, "A": 0.2},
                    "recommended_side": "H",
                    "recommended_stake_pct": 0.01,
                    "confidence": 0.7,
                    "evidence_refs": refs,
                    "abstain": False,
                    "abstain_reason": None,
                }
            )
        )
        provider = MockProvider(responses)

        result = run_llm_research_assistant(
            session,
            match.id,
            provider=provider,
            max_workers=1,
        )

        assert result["status"] == "bet"
        assert result["recommended_side"] == "H"
        assert result["probabilities"] == {"H": "0.5", "D": "0.3", "A": "0.2"}
        assert result["paper_bet_id"] is not None
        assert session.scalar(select(LlmResearchRun)) is not None
        assert session.scalar(select(LlmEvidencePacket)) is not None
        assert len(session.scalars(select(LlmResearchFinding)).all()) == len(ROLE_AGENTS)
        assert session.scalar(select(PaperBet)) is not None
        assert len(provider.calls) == len(ROLE_AGENTS) + 1
    finally:
        session.close()
        engine.dispose()


def _abstain_finding(agent_id: str, ref: str) -> str:
    return json.dumps(
        {
            "agent_id": agent_id,
            "summary": f"{agent_id} abstains",
            "key_findings": [],
            "confidence": 0.2,
            "direction": "abstain",
            "evidence_refs": [ref],
            "uncertainties": ["missing data"],
            "abstain": True,
            "abstain_reason": "source data missing",
        }
    )


def test_assistant_reaches_main_agent_with_two_active_findings():
    engine, session = _session()
    try:
        match, _snapshot = _seed(session)
        refs = [f"match:{match.id}"]
        responses = []
        for index, (agent_id, _name, _scope) in enumerate(ROLE_AGENTS):
            if index < 2:
                responses.append(_finding(agent_id, refs[0]))
            else:
                responses.append(_abstain_finding(agent_id, refs[0]))
        responses.append(
            json.dumps(
                {
                    "report": {
                        "summary": "limited but usable evidence",
                        "key_findings": ["market and form agree"],
                        "market_view": "fair price",
                        "risks": ["thin data"],
                        "reasoning": "two active agents",
                    },
                    "probabilities": {"H": 0.45, "D": 0.30, "A": 0.25},
                    "recommended_side": "H",
                    "recommended_stake_pct": 0.01,
                    "confidence": 0.55,
                    "evidence_refs": refs,
                    "abstain": False,
                    "abstain_reason": None,
                }
            )
        )
        provider = MockProvider(responses)

        result = run_llm_research_assistant(
            session,
            match.id,
            provider=provider,
            max_workers=1,
        )

        assert result["status"] in {"bet", "no_bet"}
        assert result["status"] != "abstained"
        assert len(provider.calls) == len(ROLE_AGENTS) + 1
    finally:
        session.close()
        engine.dispose()


def test_assistant_retries_main_agent_once_after_schema_violation():
    engine, session = _session()
    try:
        match, _snapshot = _seed(session)
        refs = [f"match:{match.id}"]
        responses = [
            _finding(agent_id, refs[0]) for agent_id, _name, _scope in ROLE_AGENTS
        ]
        responses.append(
            json.dumps(
                {
                    "report": {
                        "summary": "missing required decision fields",
                        "key_findings": [],
                        "market_view": "fair",
                        "risks": [],
                        "reasoning": "incomplete",
                    },
                    "probabilities": {"H": 0.5, "D": 0.3, "A": 0.2},
                }
            )
        )
        responses.append(
            json.dumps(
                {
                    "report": {
                        "summary": "retry produced a complete decision",
                        "key_findings": [],
                        "market_view": "fair",
                        "risks": [],
                        "reasoning": "complete",
                    },
                    "probabilities": {"H": 0.5, "D": 0.3, "A": 0.2},
                    "recommended_side": "H",
                    "recommended_stake_pct": 0.01,
                    "confidence": 0.7,
                    "evidence_refs": refs,
                    "abstain": False,
                    "abstain_reason": None,
                }
            )
        )
        provider = MockProvider(responses)

        result = run_llm_research_assistant(
            session,
            match.id,
            provider=provider,
            max_workers=1,
        )

        assert result["status"] in {"bet", "no_bet"}
        assert len(provider.calls) == len(ROLE_AGENTS) + 2
        assert "You previously returned this JSON" in provider.calls[-1][1]
        assert "Even when abstaining" in provider.calls[-1][1]
    finally:
        session.close()
        engine.dispose()


def test_assistant_normalizes_percent_style_stake():
    engine, session = _session()
    try:
        match, _snapshot = _seed(session)
        refs = [f"match:{match.id}"]
        responses = [
            _finding(agent_id, refs[0]) for agent_id, _name, _scope in ROLE_AGENTS
        ]
        responses.append(
            json.dumps(
                {
                    "report": {
                        "summary": "model sent 0.75 meaning 0.75 percent",
                        "key_findings": [],
                        "market_view": "fair",
                        "risks": [],
                        "reasoning": "small stake",
                    },
                    "probabilities": {"H": 0.5, "D": 0.3, "A": 0.2},
                    "recommended_side": "H",
                    "recommended_stake_pct": 0.75,
                    "confidence": 0.7,
                    "evidence_refs": refs,
                    "abstain": False,
                    "abstain_reason": None,
                }
            )
        )
        provider = MockProvider(responses)

        result = run_llm_research_assistant(
            session,
            match.id,
            provider=provider,
            max_workers=1,
        )

        assert result["status"] in {"bet", "no_bet"}
        assert result["recommended_stake_pct"] == "0.0075"
    finally:
        session.close()
        engine.dispose()


def _role_response(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(content=json.dumps(payload))


def test_parse_finding_injects_missing_agent_id_and_ignores_extra_fields():
    finding = _parse_finding(
        "form_agent",
        _role_response(
            {
                "summary": "valid finding",
                "key_findings": ["form is good"],
                "confidence": 0.7,
                "direction": "H",
                "evidence_refs": ["match:1"],
                "uncertainties": [],
                "abstain": False,
                "abstain_reason": None,
                "direction_note": "unexpected extra field",
            }
        ),
        {"match:1"},
    )

    assert finding.agent_id == "form_agent"
    assert finding.abstain is False
    assert finding.evidence_refs == ["match:1"]


def test_parse_finding_injects_missing_agent_id_for_abstain():
    finding = _parse_finding(
        "availability_agent",
        _role_response(
            {
                "summary": "no availability evidence",
                "confidence": 0,
                "direction": "abstain",
                "evidence_refs": [],
                "uncertainties": [],
                "abstain": True,
                "abstain_reason": "source missing",
            }
        ),
        set(),
    )

    assert finding.agent_id == "availability_agent"
    assert finding.abstain is True
    assert finding.abstain_reason == "source missing"


def test_parse_finding_filters_unknown_refs():
    finding = _parse_finding(
        "market_agent",
        _role_response(
            {
                "summary": "market finding",
                "key_findings": ["price is fair"],
                "confidence": 0.6,
                "direction": "H",
                "evidence_refs": ["match:1", "evidence:bad"],
                "uncertainties": [],
                "abstain": False,
                "abstain_reason": None,
            }
        ),
        {"match:1"},
    )

    assert finding.evidence_refs == ["match:1"]
    assert any("unknown evidence refs ignored" in item for item in finding.uncertainties)


def test_parse_finding_abstains_when_only_unknown_refs_remain():
    finding = _parse_finding(
        "market_agent",
        _role_response(
            {
                "summary": "market finding",
                "key_findings": [],
                "confidence": 0.4,
                "direction": "H",
                "evidence_refs": ["evidence:bad"],
                "uncertainties": [],
                "abstain": False,
                "abstain_reason": None,
            }
        ),
        set(),
    )

    assert finding.abstain is True
    assert finding.direction == "abstain"
    assert "no valid evidence refs" in (finding.abstain_reason or "")


def test_parse_finding_coerces_abstain_direction():
    finding = _parse_finding(
        "news_agent",
        _role_response(
            {
                "summary": "no news",
                "confidence": 0,
                "direction": "H",
                "evidence_refs": [],
                "uncertainties": [],
                "abstain": True,
                "abstain_reason": "source missing",
            }
        ),
        set(),
    )

    assert finding.abstain is True
    assert finding.direction == "abstain"


def test_assistant_v3_rejects_negative_ev_and_records_calibration():
    from packages.db.models import DecisionLog, ModelPrediction

    engine, session = _session()
    try:
        match, _snapshot = _seed(session)
        refs = [f"match:{match.id}"]
        responses = [
            _finding(agent_id, refs[0]) for agent_id, _name, _scope in ROLE_AGENTS
        ]
        # H probability 0.35 * odds 2.50 - 1 = -0.125 (negative EV) -> must be rejected
        responses.append(
            json.dumps(
                {
                    "report": {
                        "summary": "Negative EV pick",
                        "key_findings": ["negative edge"],
                        "market_view": "overpriced",
                        "risks": ["negative EV"],
                        "reasoning": "should be rejected by risk layer",
                    },
                    "probabilities": {"H": 0.35, "D": 0.35, "A": 0.30},
                    "recommended_side": "H",
                    "recommended_stake_pct": 0.01,
                    "confidence": 0.6,
                    "evidence_refs": refs,
                    "abstain": False,
                    "abstain_reason": None,
                }
            )
        )
        provider = MockProvider(responses)

        result = run_llm_research_assistant(
            session,
            match.id,
            provider=provider,
            max_workers=1,
        )

        assert result["status"] == "no_bet"
        assert result["paper_bet_id"] is None
        assert "below minimum edge" in result["risk"]["reason"]
        assert session.scalar(select(PaperBet)) is None
        preds = session.scalars(
            select(ModelPrediction).where(ModelPrediction.match_id == match.id)
        ).all()
        assert len(preds) == 3
        assert {p.model_version for p in preds} == {"llm-assistant-v3"}
        assert session.scalar(select(DecisionLog).where(DecisionLog.match_id == match.id)) is not None
    finally:
        session.close()
        engine.dispose()


def test_evidence_packet_v3_includes_devig_movement_players_and_role_slicing():
    from packages.db.models import Availability, Lineup, Player
    from packages.domain.enums import AvailabilityStatus, LineupType
    from packages.llm.evidence import build_evidence_packet
    from packages.llm.research_assistant import _role_slice

    engine, session = _session()
    try:
        match, _t30 = _seed(session)
        t24 = OddsSnapshot(
            match_id=match.id,
            market=MarketType.HAD,
            snapshot_kind=SnapshotKind.T24H,
            snapshot_at=NOW - timedelta(hours=23),
            query_version="test",
            payload_hash="open-hash",
            run_id="open-run",
        )
        session.add(t24)
        session.flush()
        for idx, (side, price) in enumerate(
            ((Side.H, "2.80"), (Side.D, "3.10"), (Side.A, "3.60"))
        ):
            session.add(
                MarketLine(
                    snapshot_id=t24.id,
                    odds_type=MarketType.HAD,
                    condition_raw="0.0",
                    line_index=idx,
                    side=side,
                    odds_decimal=D(price),
                    pool_status="SELLINGSTARTED",
                    line_status="AVAILABLE",
                    is_main=True,
                    offer_early_settlement=False,
                )
            )
        star = Player(name="Bukayo Saka", team_id=match.home_team_id, position="RW")
        session.add(star)
        session.flush()
        session.add(
            Availability(
                match_id=match.id,
                team_id=match.home_team_id,
                player_id=star.id,
                status=AvailabilityStatus.INJURY,
                reason="Hamstring",
                source="fotmob",
                fetched_at=NOW,
                available_at=NOW,
            )
        )
        session.add(
            Lineup(
                match_id=match.id,
                team_id=match.home_team_id,
                lineup_type=LineupType.STANDARD,
                formation="4-3-3",
                starters=[{"name": "David Raya", "position": "GK"}],
                subs=[{"name": "Ben White", "position": "RB"}],
                source="fotmob",
                fetched_at=NOW,
                available_at=NOW,
            )
        )
        session.commit()

        packet, _digest = build_evidence_packet(session, match.id, as_of=NOW, stage="T-30m")
        assert packet["market"]["power_devig_implied"]
        assert "opening_odds" in packet["market"]["market_movement"]
        assert packet["quantitative_model"]["model_version"] == "dc-elo-v4"
        assert packet["lineups"][0]["starters"][0]["name"] == "David Raya"
        assert packet["availability"][0]["player"] == "Bukayo Saka"

        refs = set(packet["source_refs"])
        form_packet, form_refs = _role_slice("form_agent", packet, refs)
        assert "market" not in form_packet
        assert "quantitative_model" not in form_packet
        assert not any(ref.startswith("odds:") for ref in form_refs)

        mkt_packet, mkt_refs = _role_slice("market_agent", packet, refs)
        assert "market" in mkt_packet
        assert "quantitative_model" in mkt_packet
        assert any(ref.startswith("odds:") for ref in mkt_refs)
    finally:
        session.close()
        engine.dispose()
