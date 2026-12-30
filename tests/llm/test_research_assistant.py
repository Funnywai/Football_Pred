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
        assert {p.model_version for p in preds} == {"llm-assistant-v4"}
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
        assert packet["quantitative_model"]["model_version"] == "dc-elo-v5"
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


def _seed_hil_snapshot(
    session,
    match: Match,
    *,
    line: str = "2.5",
    over_odds: str = "2.05",
    under_odds: str = "1.80",
    is_main: bool = True,
    snapshot_at: datetime | None = None,
) -> OddsSnapshot:
    snap = OddsSnapshot(
        match_id=match.id,
        market=MarketType.HIL,
        snapshot_kind=SnapshotKind.T30M,
        snapshot_at=snapshot_at or NOW,
        query_version="test",
        payload_hash=f"hil-{line}-{is_main}-{over_odds}-{snapshot_at}",
        run_id="hil-run",
    )
    session.add(snap)
    session.flush()
    for idx, (side, price) in enumerate(((Side.H, over_odds), (Side.L, under_odds))):
        session.add(
            MarketLine(
                snapshot_id=snap.id,
                odds_type=MarketType.HIL,
                condition_raw=line,
                line_index=idx,
                side=side,
                odds_decimal=D(price),
                pool_status="SELLINGSTARTED",
                line_status="AVAILABLE",
                is_main=is_main,
                offer_early_settlement=False,
            )
        )
    session.commit()
    return snap


def _finding_with_totals(agent_id: str, ref: str, totals_direction: str = "H") -> str:
    return json.dumps(
        {
            "agent_id": agent_id,
            "summary": f"{agent_id} summary",
            "key_findings": ["finding"],
            "confidence": 0.7,
            "direction": "H",
            "totals_direction": totals_direction,
            "evidence_refs": [ref],
            "uncertainties": [],
            "abstain": False,
            "abstain_reason": None,
        }
    )


def test_assistant_runs_dual_had_and_isolated_hil_lane():
    from packages.db.models import (
        BankrollAccount,
        DecisionLog,
        LedgerExperiment,
        ModelPrediction,
    )

    engine, session = _session()
    try:
        match, _had_snap = _seed(session)
        hil_snap = _seed_hil_snapshot(session, match, line="2.5", over_odds="2.05", under_odds="1.80")
        refs = [f"match:{match.id}", f"odds:{hil_snap.id}"]
        responses = [
            _finding_with_totals(agent_id, f"match:{match.id}", totals_direction="H")
            for agent_id, _name, _scope in ROLE_AGENTS
        ]
        responses.append(
            json.dumps(
                {
                    "report": {
                        "summary": "Home and Over setup.",
                        "key_findings": ["attacking lineups"],
                        "market_view": "HAD and HIL edges present",
                        "risks": ["rotation risk"],
                        "reasoning": "high tempo",
                    },
                    "probabilities": {"H": 0.5, "D": 0.3, "A": 0.2},
                    "recommended_side": "H",
                    "recommended_stake_pct": 0.01,
                    "confidence": 0.7,
                    "evidence_refs": refs,
                    "abstain": False,
                    "abstain_reason": None,
                    "hil": {
                        "line": "2.5",
                        "probabilities": {"H": 0.58, "L": 0.42},
                        "recommended_side": "H",
                        "recommended_stake_pct": 0.01,
                        "confidence": 0.68,
                        "reasoning": "兩隊主力進攻線悉數先發且近期 xG 偏高。",
                        "abstain": False,
                        "abstain_reason": None,
                    },
                }
            )
        )
        result = run_llm_research_assistant(
            session,
            match.id,
            provider=MockProvider(responses),
            as_of=NOW,
            max_workers=1,
        )

        assert result["status"] == "bet"
        assert result["paper_bet_id"] is not None
        assert result["hil_decision"]["line"] == "2.5"
        assert result["hil_decision"]["recommended_side"] == "H"
        assert result["hil_risk"]["accepted"] is True
        assert result["hil_risk"]["line"] == "2.5"
        assert result["hil_risk"]["selection"] == "H"
        assert result["hil_risk"]["paper_bet_id"] is not None

        exps = {
            exp.lane: exp
            for exp in session.scalars(select(LedgerExperiment)).all()
        }
        assert set(exps) == {"llm", "llm-hil"}
        assert exps["llm"].id != exps["llm-hil"].id
        assert len(session.scalars(select(BankrollAccount)).all()) == 2

        bets = list(session.scalars(select(PaperBet)).all())
        assert len(bets) == 2
        by_market = {bet.market: bet for bet in bets}
        assert by_market[MarketType.HAD].experiment_id == exps["llm"].id
        assert by_market[MarketType.HIL].experiment_id == exps["llm-hil"].id
        assert by_market[MarketType.HIL].line_key == "2.5"
        assert by_market[MarketType.HIL].selection == Side.H
        assert by_market[MarketType.HAD].decision_slot_key != by_market[MarketType.HIL].decision_slot_key

        preds = list(
            session.scalars(
                select(ModelPrediction).where(ModelPrediction.match_id == match.id)
            ).all()
        )
        assert len(preds) == 5
        assert {p.model_version for p in preds} == {
            "llm-assistant-v4",
            "llm-assistant-hil-v2",
        }
        hil_preds = [p for p in preds if p.market == MarketType.HIL]
        assert len(hil_preds) == 2
        assert {p.line_key for p in hil_preds} == {"2.5"}

        logs = list(
            session.scalars(select(DecisionLog).where(DecisionLog.match_id == match.id)).all()
        )
        assert len(logs) == 2

        db_findings = list(session.scalars(select(LlmResearchFinding)).all())
        assert all(f.totals_direction == "H" for f in db_findings)
    finally:
        session.close()
        engine.dispose()


def test_assistant_places_hil_bet_when_had_abstains_and_settles_isolated():
    from packages.db.models import BankrollAccount, LedgerExperiment
    from packages.domain.enums import BetStatus
    from packages.ledger.service import LedgerService

    engine, session = _session()
    try:
        match, _had_snap = _seed(session)
        _seed_hil_snapshot(session, match, line="3.5", over_odds="2.20", under_odds="1.70")
        refs = [f"match:{match.id}"]
        responses = [
            _finding_with_totals(agent_id, refs[0], totals_direction="L")
            for agent_id, _name, _scope in ROLE_AGENTS
        ]
        responses.append(
            json.dumps(
                {
                    "report": {
                        "summary": "HAD uncertain, HIL Under 3.5 has edge.",
                        "key_findings": ["defensive setup"],
                        "market_view": "HAD fair, HIL Under overpriced",
                        "risks": ["late goal variance"],
                        "reasoning": "HAD abstain, HIL Under",
                    },
                    "probabilities": {"H": 0.4, "D": 0.3, "A": 0.3},
                    "recommended_side": "abstain",
                    "recommended_stake_pct": 0.0,
                    "confidence": 0.55,
                    "evidence_refs": refs,
                    "abstain": True,
                    "abstain_reason": "HAD edge unclear",
                    "hil": {
                        "line": "3.5",
                        "probabilities": {"H": 0.32, "L": 0.68},
                        "recommended_side": "L",
                        "recommended_stake_pct": 0.01,
                        "confidence": 0.72,
                        "reasoning": "低位防守陣容壓低總進球預期。",
                        "abstain": False,
                        "abstain_reason": None,
                    },
                }
            )
        )
        result = run_llm_research_assistant(
            session,
            match.id,
            provider=MockProvider(responses),
            as_of=NOW,
            max_workers=1,
        )

        assert result["status"] == "abstained"
        assert result["paper_bet_id"] is None
        assert result["hil_risk"]["accepted"] is True
        assert result["hil_risk"]["selection"] == "L"
        assert result["hil_risk"]["line"] == "3.5"

        had_exp = session.scalar(
            select(LedgerExperiment).where(LedgerExperiment.lane == "llm")
        )
        hil_exp = session.scalar(
            select(LedgerExperiment).where(LedgerExperiment.lane == "llm-hil")
        )
        assert had_exp is not None and hil_exp is not None
        had_account = session.scalar(
            select(BankrollAccount).where(BankrollAccount.account_id == had_exp.account_id)
        )
        hil_account = session.scalar(
            select(BankrollAccount).where(BankrollAccount.account_id == hil_exp.account_id)
        )
        assert had_account is not None and hil_account is not None
        assert had_account.reserved_stake == D("0.00")
        assert hil_account.reserved_stake > D("0.00")

        hil_bet = session.scalar(
            select(PaperBet).where(PaperBet.experiment_id == hil_exp.id)
        )
        assert hil_bet is not None
        settlement = LedgerService(session, experiment_id=hil_exp.id).settle_paper_bet(
            hil_bet.id,
            home_goals_90=1,
            away_goals_90=1,
            refunded_markets=frozenset(),
            payout_confirmed=True,
            hk_result_ref="hkjc-test",
            closing_odds=D("1.65"),
            final_probability=D("0.68"),
        )
        session.flush()
        assert settlement.result_status == BetStatus.WON
        assert had_account.bankroll_balance == had_exp.initial_bankroll
        assert hil_account.bankroll_balance > hil_exp.initial_bankroll
    finally:
        session.close()
        engine.dispose()


def test_hil_risk_gates_reject_invalid_lines_stale_odds_and_bad_edges():
    from packages.llm.evidence import build_evidence_packet
    from packages.llm.research import HilDecision
    from packages.llm.risk import apply_hil_research_risk

    engine, session = _session()
    try:
        match, _had_snap = _seed(session)
        # 1. Split line rejected
        _seed_hil_snapshot(session, match, line="2.5/3.0", is_main=True)
        packet, _ = build_evidence_packet(session, match.id, as_of=NOW, stage="T-30m")
        hil = HilDecision(
            line="2.5/3.0",
            probabilities={"H": D("0.60"), "L": D("0.40")},
            recommended_side="H",
            recommended_stake_pct=D("0.01"),
            confidence=D("0.7"),
            abstain=False,
        )
        outcome = apply_hil_research_risk(
            session, match=match, packet=packet, hil=hil, stage="T-30m"
        )
        assert not outcome.accepted
        assert "single half-goal line" in outcome.reason

        # 2. Non-main single-half line rejected
        _seed_hil_snapshot(
            session,
            match,
            line="2.5",
            is_main=False,
            snapshot_at=NOW + timedelta(seconds=1),
        )
        packet, _ = build_evidence_packet(
            session, match.id, as_of=NOW + timedelta(seconds=2), stage="T-30m"
        )
        outcome = apply_hil_research_risk(
            session,
            match=match,
            packet=packet,
            hil=hil.model_copy(update={"line": "2.5"}),
            stage="T-30m",
        )
        assert not outcome.accepted
        assert "main line" in outcome.reason

        # 3. Line mismatch rejected
        _seed_hil_snapshot(
            session,
            match,
            line="2.5",
            is_main=True,
            snapshot_at=NOW + timedelta(seconds=3),
        )
        packet, _ = build_evidence_packet(
            session, match.id, as_of=NOW + timedelta(seconds=4), stage="T-30m"
        )
        outcome = apply_hil_research_risk(
            session,
            match=match,
            packet=packet,
            hil=hil.model_copy(update={"line": "3.5"}),
            stage="T-30m",
        )
        assert not outcome.accepted
        assert "mismatch" in outcome.reason

        # 4. Stale odds (> 600s) rejected
        stale_packet, _ = build_evidence_packet(
            session, match.id, as_of=NOW + timedelta(seconds=700), stage="T-30m"
        )
        outcome = apply_hil_research_risk(
            session,
            match=match,
            packet=stale_packet,
            hil=hil.model_copy(update={"line": "2.5"}),
            stage="T-30m",
        )
        assert not outcome.accepted
        assert "stale" in outcome.reason

        # 5. Negative/low EV rejected; 6. Odds > MAX_ODDS rejected; 7. Low win prob rejected
        outcome_low_ev = apply_hil_research_risk(
            session,
            match=match,
            packet=packet,
            hil=hil.model_copy(
                update={"line": "2.5", "probabilities": {"H": D("0.45"), "L": D("0.55")}}
            ),
            stage="T-30m",
        )
        assert not outcome_low_ev.accepted
        assert "below minimum edge" in outcome_low_ev.reason

        _seed_hil_snapshot(
            session,
            match,
            line="4.5",
            over_odds="4.50",
            under_odds="1.20",
            is_main=True,
            snapshot_at=NOW + timedelta(seconds=5),
        )
        high_odds_packet, _ = build_evidence_packet(
            session, match.id, as_of=NOW + timedelta(seconds=6), stage="T-30m"
        )
        outcome_max_odds = apply_hil_research_risk(
            session,
            match=match,
            packet=high_odds_packet,
            hil=hil.model_copy(
                update={
                    "line": "4.5",
                    "probabilities": {"H": D("0.25"), "L": D("0.75")},
                }
            ),
            stage="T-30m",
        )
        assert not outcome_max_odds.accepted
        assert "max odds" in outcome_max_odds.reason

        _seed_hil_snapshot(
            session,
            match,
            line="4.5",
            over_odds="3.80",
            under_odds="1.25",
            is_main=True,
            snapshot_at=NOW + timedelta(seconds=7),
        )
        low_prob_packet, _ = build_evidence_packet(
            session, match.id, as_of=NOW + timedelta(seconds=8), stage="T-30m"
        )
        outcome_min_prob = apply_hil_research_risk(
            session,
            match=match,
            packet=low_prob_packet,
            hil=hil.model_copy(
                update={
                    "line": "4.5",
                    "probabilities": {"H": D("0.275"), "L": D("0.725")},
                }
            ),
            stage="T-30m",
        )
        assert not outcome_min_prob.accepted
        assert "below minimum" in outcome_min_prob.reason
    finally:
        session.close()
        engine.dispose()


def test_hil_abstain_with_probabilities_records_calibration_without_bet():
    from packages.db.models import DecisionLog, LedgerExperiment, ModelPrediction

    engine, session = _session()
    try:
        match, _had_snap = _seed(session)
        _seed_hil_snapshot(session, match, line="2.5")
        refs = [f"match:{match.id}"]
        responses = [
            _finding_with_totals(agent_id, refs[0], totals_direction="neutral")
            for agent_id, _name, _scope in ROLE_AGENTS
        ]
        responses.append(
            json.dumps(
                {
                    "report": {
                        "summary": "Balanced match.",
                        "key_findings": ["neutral"],
                        "market_view": "market efficient",
                        "risks": ["none"],
                        "reasoning": "no clear edge",
                    },
                    "probabilities": {"H": 0.4, "D": 0.3, "A": 0.3},
                    "recommended_side": "abstain",
                    "recommended_stake_pct": 0.0,
                    "confidence": 0.5,
                    "evidence_refs": refs,
                    "abstain": True,
                    "abstain_reason": "HAD market efficient",
                    "hil": {
                        "line": "2.5",
                        "probabilities": {"H": 0.52, "L": 0.48},
                        "recommended_side": "abstain",
                        "recommended_stake_pct": 0.0,
                        "confidence": 0.5,
                        "reasoning": "盤口與期望總進球接近，放棄下注。",
                        "abstain": True,
                        "abstain_reason": "HIL market efficient",
                    },
                }
            )
        )
        result = run_llm_research_assistant(
            session,
            match.id,
            provider=MockProvider(responses),
            as_of=NOW,
            max_workers=1,
        )

        assert result["hil_risk"] is None
        assert session.scalar(select(PaperBet)) is None
        hil_exp = session.scalar(
            select(LedgerExperiment).where(LedgerExperiment.lane == "llm-hil")
        )
        assert hil_exp is not None
        hil_preds = list(
            session.scalars(
                select(ModelPrediction).where(
                    ModelPrediction.match_id == match.id,
                    ModelPrediction.market == MarketType.HIL,
                )
            ).all()
        )
        assert len(hil_preds) == 2
        assert {p.line_key for p in hil_preds} == {"2.5"}
        assert session.scalar(
            select(DecisionLog).where(DecisionLog.experiment_id == hil_exp.id)
        ) is not None
    finally:
        session.close()
        engine.dispose()


def test_evidence_packet_v5_exposes_fair_devig_secondary_had_and_hil_priors():
    from packages.db.models import EvidenceRecord
    from packages.llm.evidence import build_evidence_packet
    from packages.llm.research_assistant import _role_slice

    engine, session = _session()
    try:
        match, _had_snap = _seed(session)
        _seed_hil_snapshot(session, match, line="2.5", over_odds="1.95", under_odds="1.85")
        hdc_snap = OddsSnapshot(
            match_id=match.id,
            market=MarketType.HDC,
            snapshot_kind=SnapshotKind.T30M,
            snapshot_at=NOW,
            query_version="test",
            payload_hash="hdc-hash-v5",
            run_id="hdc-run",
        )
        session.add(hdc_snap)
        session.flush()
        for idx, (side, price) in enumerate(((Side.H, "1.90"), (Side.A, "1.92"))):
            session.add(
                MarketLine(
                    snapshot_id=hdc_snap.id,
                    odds_type=MarketType.HDC,
                    condition_raw="0.0/-0.5",
                    line_index=idx,
                    side=side,
                    odds_decimal=D(price),
                    pool_status="SELLINGSTARTED",
                    line_status="AVAILABLE",
                    is_main=True,
                    offer_early_settlement=False,
                )
            )
        session.add(
            EvidenceRecord(
                match_id=match.id,
                kind="news",
                source_name="rss",
                available_at=NOW - timedelta(minutes=5),
                fetched_at=NOW - timedelta(minutes=5),
                payload={"items": [{"title": "Striker ruled out", "summary": "ankle injury"}]},
                payload_hash="news-injury-1",
            )
        )
        session.commit()

        packet, _ = build_evidence_packet(session, match.id, as_of=NOW, stage="T-30m")
        assert packet["market"]["fair_devig_implied"]
        qm = packet["quantitative_model"]
        assert qm["model_version"] == "dc-elo-v5"
        assert "secondary_implied_had" in qm and qm["secondary_implied_had"] is not None
        assert "hil_probabilities" in qm and qm["hil_probabilities"] is not None
        assert "pure_hil" in qm["hil_probabilities"]
        assert "blended_hil" in qm["hil_probabilities"]
        assert "expected_total_goals" in qm["hil_probabilities"]

        avail_slice, _ = _role_slice("availability_agent", packet, set(packet["source_refs"]))
        assert "evidence" in avail_slice and "news" in avail_slice["evidence"]
    finally:
        session.close()
        engine.dispose()


def test_assistant_auto_side_selects_best_kelly_had_and_hil_with_v4_gates():
    engine, session = _session()
    try:
        match, had_snap = _seed(session)
        # Update HAD odds so A=4.50 has EV=+8% (p=0.24) while H/D are negative EV.
        for line in session.scalars(select(MarketLine).where(MarketLine.snapshot_id == had_snap.id)).all():
            if line.side is Side.H:
                line.odds_decimal = D("1.65")
            elif line.side is Side.D:
                line.odds_decimal = D("3.60")
            elif line.side is Side.A:
                line.odds_decimal = D("4.50")
        session.commit()
        # HIL Over 2.5 at 2.00 with p=0.51 -> EV=+2.0% (>= 1.5% v2 threshold, < 3.0% old threshold)
        _seed_hil_snapshot(session, match, line="2.5", over_odds="2.00", under_odds="1.80")

        refs = [f"match:{match.id}"]
        responses = [
            _finding_with_totals(agent_id, refs[0], totals_direction="H")
            for agent_id, _name, _scope in ROLE_AGENTS
        ]
        responses.append(
            json.dumps(
                {
                    "report": {
                        "summary": "Calibrated forecast delegated to risk engine.",
                        "key_findings": ["away underpriced", "slight over lean"],
                        "market_view": "value on away and over",
                        "risks": ["variance"],
                        "reasoning": "auto selection",
                    },
                    "probabilities": {"H": 0.52, "D": 0.24, "A": 0.24},
                    "recommended_side": "auto",
                    "recommended_stake_pct": 0.0,
                    "confidence": 0.65,
                    "evidence_refs": refs,
                    "abstain": False,
                    "abstain_reason": None,
                    "hil": {
                        "line": "2.5",
                        "probabilities": {"H": 0.51, "L": 0.49},
                        "recommended_side": "auto",
                        "recommended_stake_pct": 0.0,
                        "confidence": 0.60,
                        "reasoning": "綜合進球預期略高於 2.5 球盤口。",
                        "abstain": False,
                        "abstain_reason": None,
                    },
                }
            )
        )

        result = run_llm_research_assistant(
            session,
            match.id,
            provider=MockProvider(responses),
            as_of=NOW,
            max_workers=1,
        )

        assert result["status"] == "bet"
        assert result["recommended_side"] == "A"
        assert result["risk"]["accepted"] is True
        assert result["risk"]["selection"] == "A"
        assert result["hil_decision"]["recommended_side"] == "H"
        assert result["hil_risk"]["accepted"] is True
        assert result["hil_risk"]["selection"] == "H"
    finally:
        session.close()
        engine.dispose()


def test_assistant_caps_decimal_fraction_stake_without_dividing_by_100():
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
                        "summary": "model sent 0.03 meaning 3% decimal fraction",
                        "key_findings": [],
                        "market_view": "fair",
                        "risks": [],
                        "reasoning": "capped cleanly at 2%",
                    },
                    "probabilities": {"H": 0.5, "D": 0.3, "A": 0.2},
                    "recommended_side": "H",
                    "recommended_stake_pct": 0.03,
                    "confidence": 0.7,
                    "evidence_refs": refs,
                    "abstain": False,
                    "abstain_reason": None,
                }
            )
        )
        result = run_llm_research_assistant(
            session,
            match.id,
            provider=MockProvider(responses),
            max_workers=1,
        )

        assert result["status"] == "bet"
        assert result["recommended_stake_pct"] == "0.02"
    finally:
        session.close()
        engine.dispose()
