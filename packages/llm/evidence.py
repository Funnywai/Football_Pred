from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from packages.db.models import (
    Availability,
    Competition,
    EvidenceRecord,
    Lineup,
    MarketLine,
    Match,
    OddsSnapshot,
    Player,
    Team,
)
from packages.domain.enums import MarketType, MatchStatus, Side, SnapshotKind
from packages.models.dixon_coles import (
    V5_MODEL_VERSION,
    adaptive_devig,
    extract_team_xg_rates,
    fit_dc_glm_v5_ratings,
    power_devig,
    power_devig_two_way,
    predict_dc_elo_v5_had,
    predict_hil_from_score_distribution,
    secondary_market_had_probs,
)
from packages.shared.time import ensure_utc


def _iso(value: datetime | None) -> str | None:
    return None if value is None else ensure_utc(value).isoformat()


def _decimal(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _recent_matches(
    session: Session,
    match: Match,
    team_id: uuid.UUID,
    as_of: datetime,
    limit: int = 5,
    *,
    all_competitions: bool = False,
) -> list[dict[str, Any]]:
    conditions = [
        Match.status == MatchStatus.FINISHED,
        Match.home_goals_90.is_not(None),
        Match.away_goals_90.is_not(None),
        Match.kickoff_at < as_of,
        or_(Match.home_team_id == team_id, Match.away_team_id == team_id),
    ]
    if not all_competitions:
        conditions.append(Match.competition_id == match.competition_id)
    rows = session.scalars(
        select(Match)
        .where(*conditions)
        .order_by(Match.kickoff_at.desc())
        .limit(limit)
    ).all()
    output: list[dict[str, Any]] = []
    for row in rows:
        is_home = row.home_team_id == team_id
        goals_for = row.home_goals_90 if is_home else row.away_goals_90
        goals_against = row.away_goals_90 if is_home else row.home_goals_90
        opponent_id = row.away_team_id if is_home else row.home_team_id
        opponent = session.get(Team, opponent_id)
        comp = session.get(Competition, row.competition_id) if all_competitions else None
        if goals_for > goals_against:
            result = "W"
        elif goals_for < goals_against:
            result = "L"
        else:
            result = "D"
        entry: dict[str, Any] = {
            "match_id": str(row.id),
            "kickoff_at": _iso(row.kickoff_at),
            "opponent": opponent.name if opponent is not None else None,
            "venue": "home" if is_home else "away",
            "goals_for": goals_for,
            "goals_against": goals_against,
            "result": result,
        }
        if comp is not None:
            entry["competition"] = comp.code
        output.append(entry)
    return output


def _had_odds_for_snapshot(
    session: Session, snapshot_id: uuid.UUID
) -> tuple[dict[Side, Decimal], list[MarketLine]]:
    line_rows = list(
        session.scalars(
            select(MarketLine).where(
                MarketLine.snapshot_id == snapshot_id,
                MarketLine.odds_type == MarketType.HAD,
                MarketLine.condition_raw == "0.0",
            )
        ).all()
    )
    odds_map: dict[Side, Decimal] = {}
    for line in line_rows:
        if isinstance(line.side, Side):
            odds_map[line.side] = line.odds_decimal
    return odds_map, line_rows


def is_single_half_goal_line(line: str | None) -> bool:
    """Return True if line is a single half-goal line like '2.5' or '3.5' (no split '/')."""
    if line is None:
        return False
    stripped = line.strip()
    if not stripped or "/" in stripped:
        return False
    try:
        parsed = Decimal(stripped)
    except (InvalidOperation, ValueError):
        return False
    if not parsed.is_finite() or parsed <= Decimal(0):
        return False
    return (parsed * Decimal(2)) % Decimal(2) == Decimal(1)


def _secondary_market_summary(
    session: Session,
    *,
    match_id: uuid.UUID,
    market: MarketType,
    expected_sides: tuple[Side, Side],
    cutoff: datetime,
) -> tuple[str | None, tuple[Decimal, Decimal] | None, dict[str, Any] | None]:
    snapshot = session.scalar(
        select(OddsSnapshot)
        .where(
            OddsSnapshot.match_id == match_id,
            OddsSnapshot.market == market,
            OddsSnapshot.snapshot_at <= cutoff,
        )
        .order_by(OddsSnapshot.snapshot_at.desc(), OddsSnapshot.id.desc())
        .limit(1)
    )
    if snapshot is None:
        return None, None, None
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
        if row.condition_raw not in grouped:
            grouped[row.condition_raw] = {}
            order.append(row.condition_raw)
        grouped[row.condition_raw][row.side] = row
    for condition_raw in order:
        pair = grouped[condition_raw]
        if expected_sides[0] in pair and expected_sides[1] in pair:
            left = pair[expected_sides[0]]
            right = pair[expected_sides[1]]
            o1 = left.odds_decimal
            o2 = right.odds_decimal
            devig = power_devig_two_way(o1, o2)
            odds_age_seconds = int(
                (cutoff - ensure_utc(snapshot.snapshot_at)).total_seconds()
            )
            summary: dict[str, Any] = {
                "line": condition_raw,
                "snapshot_id": str(snapshot.id),
                "snapshot_at": _iso(snapshot.snapshot_at),
                "odds_age_seconds": odds_age_seconds,
                "is_main": bool(left.is_main and right.is_main),
                "line_status": {
                    expected_sides[0].value: left.line_status,
                    expected_sides[1].value: right.line_status,
                },
                "pool_status": {
                    expected_sides[0].value: left.pool_status,
                    expected_sides[1].value: right.pool_status,
                },
                "odds": {
                    expected_sides[0].value: _decimal(o1),
                    expected_sides[1].value: _decimal(o2),
                },
            }
            if market is MarketType.HIL:
                summary["is_single_half_line"] = is_single_half_goal_line(condition_raw)
            if devig is not None:
                summary["power_devig_implied"] = {
                    expected_sides[0].value: str(devig[0].quantize(Decimal("0.0001"))),
                    expected_sides[1].value: str(devig[1].quantize(Decimal("0.0001"))),
                }
            return condition_raw, (o1, o2), summary
    return None, None, None


def _player_roster_summary(items: object) -> list[dict[str, str | None]]:
    if not isinstance(items, list):
        return []
    out: list[dict[str, str | None]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        pos = item.get("position")
        if name or pos:
            out.append(
                {
                    "name": str(name) if name is not None else None,
                    "position": str(pos) if pos is not None else None,
                }
            )
    return out


def build_evidence_packet(
    session: Session,
    match_id: uuid.UUID,
    *,
    as_of: datetime,
    stage: str,
) -> tuple[dict[str, Any], str]:
    cutoff = ensure_utc(as_of)
    match = session.get(Match, match_id)
    if match is None:
        raise ValueError(f"unknown match {match_id}")
    competition = session.get(Competition, match.competition_id)
    home = session.get(Team, match.home_team_id)
    away = session.get(Team, match.away_team_id)
    if competition is None or home is None or away is None:
        raise ValueError(f"incomplete match {match_id}")

    had_snapshots = list(
        session.scalars(
            select(OddsSnapshot)
            .where(
                OddsSnapshot.match_id == match.id,
                OddsSnapshot.market == MarketType.HAD,
                OddsSnapshot.snapshot_at <= cutoff,
            )
            .order_by(OddsSnapshot.snapshot_at.asc(), OddsSnapshot.id.asc())
        ).all()
    )
    snapshot = had_snapshots[-1] if had_snapshots else None
    odds: dict[str, str] = {}
    implied: dict[str, str] = {}
    power_devig_implied: dict[str, str] = {}
    fair_devig_implied: dict[str, str] = {}
    overround: str | None = None
    odds_decimal_map: dict[Side, Decimal] = {}
    line_rows: list[MarketLine] = []
    if snapshot is not None:
        odds_decimal_map, line_rows = _had_odds_for_snapshot(session, snapshot.id)
        raw_sum = Decimal(0)
        for line in line_rows:
            key = line.side.value if isinstance(line.side, Side) else str(line.side)
            odds[key] = _decimal(line.odds_decimal) or ""
            inv = Decimal(1) / line.odds_decimal
            implied[key] = _decimal(inv) or ""
            raw_sum += inv
        if len(odds_decimal_map) == 3:
            overround = str((raw_sum - Decimal(1)).quantize(Decimal("0.0001")))
            devig = power_devig(odds_decimal_map)
            if devig is not None:
                power_devig_implied = {
                    side.value: str(prob.quantize(Decimal("0.0001")))
                    for side, prob in devig.items()
                }
            fair_devig = adaptive_devig(odds_decimal_map)
            if fair_devig is not None:
                fair_devig_implied = {
                    side.value: str(prob.quantize(Decimal("0.0001")))
                    for side, prob in fair_devig.items()
                }

    market_movement: dict[str, Any] = {}
    if len(had_snapshots) >= 2:
        earliest = had_snapshots[0]
        earliest_odds, _ = _had_odds_for_snapshot(session, earliest.id)
        if len(earliest_odds) == 3:
            earliest_devig = power_devig(earliest_odds)
            market_movement = {
                "opening_snapshot_at": _iso(earliest.snapshot_at),
                "opening_kind": earliest.snapshot_kind.value,
                "opening_odds": {
                    side.value: _decimal(val) for side, val in earliest_odds.items()
                },
            }
            if earliest_devig is not None:
                market_movement["opening_power_devig"] = {
                    side.value: str(prob.quantize(Decimal("0.0001")))
                    for side, prob in earliest_devig.items()
                }
                if power_devig_implied:
                    market_movement["prob_shift"] = {
                        side.value: str(
                            (
                                Decimal(power_devig_implied[side.value])
                                - earliest_devig[side]
                            ).quantize(Decimal("0.0001"))
                        )
                        for side in (Side.H, Side.D, Side.A)
                    }
        t3h_snap = next(
            (s for s in reversed(had_snapshots) if s.snapshot_kind == SnapshotKind.T3H),
            None,
        )
        if t3h_snap is not None and t3h_snap.id != earliest.id:
            t3h_odds, _ = _had_odds_for_snapshot(session, t3h_snap.id)
            if t3h_odds:
                market_movement["t3h_odds"] = {
                    side.value: _decimal(val) for side, val in t3h_odds.items()
                }

    hdc_line, hdc_odds, hdc_summary = _secondary_market_summary(
        session,
        match_id=match.id,
        market=MarketType.HDC,
        expected_sides=(Side.H, Side.A),
        cutoff=cutoff,
    )
    hil_line, hil_odds, hil_summary = _secondary_market_summary(
        session,
        match_id=match.id,
        market=MarketType.HIL,
        expected_sides=(Side.H, Side.L),
        cutoff=cutoff,
    )
    secondary_markets: dict[str, Any] = {}
    if hdc_summary is not None:
        secondary_markets["hdc"] = hdc_summary
    if hil_summary is not None:
        secondary_markets["hil"] = hil_summary

    recent_home = _recent_matches(session, match, match.home_team_id, cutoff)
    recent_away = _recent_matches(session, match, match.away_team_id, cutoff)
    recent_home_all = _recent_matches(
        session, match, match.home_team_id, cutoff, limit=6, all_competitions=True
    )
    recent_away_all = _recent_matches(
        session, match, match.away_team_id, cutoff, limit=6, all_competitions=True
    )

    dc_ratings = fit_dc_glm_v5_ratings(session, as_of=cutoff)
    xg_rates = extract_team_xg_rates(session, match, as_of=cutoff)
    valid_had = (
        len(odds_decimal_map) == 3
        and all(v > Decimal(1) for v in odds_decimal_map.values())
    )
    dc_pure = predict_dc_elo_v5_had(
        dc_ratings,
        match.home_team_id,
        match.away_team_id,
        competition_id=match.competition_id,
        kickoff_at=match.kickoff_at,
        xg_stats=xg_rates,
        pure=True,
    )
    sec_had = secondary_market_had_probs(
        dc_pure.prediction.score_distribution,
        hdc_line=hdc_line,
        hdc_odds=hdc_odds,
        hil_line=hil_line,
        hil_odds=hil_odds,
    )
    dc_pred = predict_dc_elo_v5_had(
        dc_ratings,
        match.home_team_id,
        match.away_team_id,
        odds=odds_decimal_map if valid_had else None,
        competition_id=match.competition_id,
        kickoff_at=match.kickoff_at,
        xg_stats=xg_rates,
        secondary_probs=sec_had,
        hdc_line=hdc_line,
        hdc_odds=hdc_odds,
        hil_line=hil_line,
        hil_odds=hil_odds,
        pure=False,
    )
    hil_quant: dict[str, Any] | None = None
    if hil_line is not None and hil_summary is not None:
        pure_hil_pair = predict_hil_from_score_distribution(
            dc_pure.prediction.score_distribution, hil_line
        )
        if pure_hil_pair is not None:
            exp_goals = sum(
                (Decimal(hg + ag) * prob for (hg, ag), prob in dc_pure.prediction.score_distribution.items()),
                Decimal(0),
            )
            hil_quant = {
                "line": hil_line,
                "expected_total_goals": str(exp_goals.quantize(Decimal("0.01"))),
                "pure_hil": {
                    "H": str(pure_hil_pair[0].quantize(Decimal("0.0001"))),
                    "L": str(pure_hil_pair[1].quantize(Decimal("0.0001"))),
                },
            }
            mkt_hil = hil_summary.get("power_devig_implied")
            if isinstance(mkt_hil, dict) and "H" in mkt_hil and "L" in mkt_hil:
                p_over_blend = Decimal("0.30") * pure_hil_pair[0] + Decimal("0.70") * Decimal(str(mkt_hil["H"]))
                p_under_blend = Decimal(1) - p_over_blend
                hil_quant["blended_hil"] = {
                    "H": str(p_over_blend.quantize(Decimal("0.0001"))),
                    "L": str(p_under_blend.quantize(Decimal("0.0001"))),
                }

    rest_home = dc_ratings.team_rest_days(match.home_team_id, match.kickoff_at)
    rest_away = dc_ratings.team_rest_days(match.away_team_id, match.kickoff_at)
    quantitative_model: dict[str, Any] = {
        "model_version": V5_MODEL_VERSION,
        "pure_probabilities": {
            side.value: str(prob.quantize(Decimal("0.0001")))
            for side, prob in dc_pred.pure_probabilities.items()
        },
        "blended_probabilities": {
            "H": str(dc_pred.prediction.p_home.quantize(Decimal("0.0001"))),
            "D": str(dc_pred.prediction.p_draw.quantize(Decimal("0.0001"))),
            "A": str(dc_pred.prediction.p_away.quantize(Decimal("0.0001"))),
        },
        "secondary_implied_had": (
            {
                side.value: str(prob.quantize(Decimal("0.0001")))
                for side, prob in sec_had.items()
            }
            if sec_had is not None
            else None
        ),
        "hil_probabilities": hil_quant,
        "stat_weight": str(dc_pred.stat_weight),
        "min_effective_matches": str(dc_pred.min_effective_matches),
        "elo": {
            "home": round(dc_ratings.team_elo(match.home_team_id), 1),
            "away": round(dc_ratings.team_elo(match.away_team_id), 1),
        },
    }

    lineups = list(
        session.scalars(
            select(Lineup).where(
                Lineup.match_id == match.id,
                or_(Lineup.available_at.is_(None), Lineup.available_at <= cutoff),
                Lineup.fetched_at <= cutoff,
            )
        ).all()
    )
    availability = list(
        session.scalars(
            select(Availability).where(
                Availability.match_id == match.id,
                or_(
                    Availability.available_at.is_(None),
                    Availability.available_at <= cutoff,
                ),
                Availability.fetched_at <= cutoff,
            )
        ).all()
    )
    player_ids = [item.player_id for item in availability if item.player_id is not None]
    players_by_id: dict[uuid.UUID, Player] = {}
    if player_ids:
        for player in session.scalars(select(Player).where(Player.id.in_(player_ids))).all():
            players_by_id[player.id] = player

    evidence_records = list(
        session.scalars(
            select(EvidenceRecord)
            .where(
                EvidenceRecord.match_id == match.id,
                EvidenceRecord.available_at <= cutoff,
            )
            .order_by(EvidenceRecord.kind, EvidenceRecord.available_at.desc())
        ).all()
    )
    evidence: dict[str, list[dict[str, Any]]] = {}
    for record in evidence_records:
        evidence.setdefault(record.kind, []).append(
            {
                "evidence_ref": f"evidence:{record.id}",
                "source_name": record.source_name,
                "source_url": record.source_url,
                "available_at": _iso(record.available_at),
                "fetched_at": _iso(record.fetched_at),
                "payload": record.payload,
            }
        )

    packet: dict[str, Any] = {
        "match": {
            "match_id": str(match.id),
            "competition": competition.code,
            "season": match.season,
            "kickoff_at": _iso(match.kickoff_at),
            "status": match.status.value,
            "home_team": home.name,
            "away_team": away.name,
            "home_team_id": str(home.id),
            "away_team_id": str(away.id),
            "is_cup": competition.is_cup,
        },
        "as_of": cutoff.isoformat(),
        "stage": stage,
        "market": {
            "market": MarketType.HAD.value,
            "snapshot_id": str(snapshot.id) if snapshot is not None else None,
            "snapshot_at": _iso(snapshot.snapshot_at) if snapshot is not None else None,
            "odds": odds,
            "implied": implied,
            "power_devig_implied": power_devig_implied,
            "fair_devig_implied": fair_devig_implied,
            "overround": overround,
            "market_movement": market_movement,
            "secondary_markets": secondary_markets,
            "line_count": len(line_rows),
            "line_status": {
                (line.side.value if isinstance(line.side, Side) else str(line.side)): line.line_status
                for line in line_rows
            },
            "pool_status": {
                (line.side.value if isinstance(line.side, Side) else str(line.side)): line.pool_status
                for line in line_rows
            },
        },
        "quantitative_model": quantitative_model,
        "schedule_context": {
            "home_rest_days": round(rest_home, 1) if rest_home is not None else None,
            "away_rest_days": round(rest_away, 1) if rest_away is not None else None,
        },
        "recent_matches": {
            "home": recent_home,
            "away": recent_away,
        },
        "recent_matches_all": {
            "home": recent_home_all,
            "away": recent_away_all,
        },
        "lineups": [
            {
                "team_id": str(lineup.team_id),
                "team": (
                    home.name
                    if lineup.team_id == match.home_team_id
                    else away.name
                ),
                "lineup_type": lineup.lineup_type.value,
                "formation": lineup.formation,
                "starter_count": len(lineup.starters or []),
                "starters": _player_roster_summary(lineup.starters),
                "subs": _player_roster_summary(lineup.subs),
                "inferred": lineup.inferred,
                "source": lineup.source,
                "available_at": _iso(lineup.available_at),
            }
            for lineup in lineups
        ],
        "availability": [
            {
                "team_id": str(item.team_id),
                "team": (
                    home.name
                    if item.team_id == match.home_team_id
                    else away.name
                ),
                "player": (
                    players_by_id[item.player_id].name
                    if item.player_id and item.player_id in players_by_id
                    else None
                ),
                "position": (
                    players_by_id[item.player_id].position
                    if item.player_id and item.player_id in players_by_id
                    else None
                ),
                "status": item.status.value,
                "reason": item.reason,
                "expected_return": (
                    item.expected_return.isoformat() if item.expected_return else None
                ),
                "source": item.source,
                "available_at": _iso(item.available_at),
            }
            for item in availability
        ],
        "quality": {
            "odds_available": snapshot is not None and len(odds) == 3,
            "odds_age_seconds": (
                int((cutoff - ensure_utc(snapshot.snapshot_at)).total_seconds())
                if snapshot is not None
                else None
            ),
            "hil_odds_available": bool(
                hil_summary
                and hil_summary.get("is_main")
                and hil_summary.get("is_single_half_line")
            ),
            "hil_odds_age_seconds": (
                hil_summary.get("odds_age_seconds") if hil_summary else None
            ),
            "lineup_confirmed": any(
                lineup.lineup_type.value == "standard" for lineup in lineups
            ),
            "lineup_count": len(lineups),
            "availability_count": len(availability),
            "missing_sources": [
                name
                for name, present in (
                    ("odds", snapshot is not None),
                    ("home_form", bool(recent_home_all)),
                    ("away_form", bool(recent_away_all)),
                    ("lineups", bool(lineups)),
                )
                if not present
            ],
        },
        "evidence": evidence,
        "source_audit": {
            "odds": {
                "status": "present" if snapshot is not None and len(odds) == 3 else "missing",
                "source": "hkjc",
                "ref": f"odds:{snapshot.id}" if snapshot is not None else None,
                "as_of": _iso(snapshot.snapshot_at) if snapshot is not None else None,
            },
            "hil_odds": {
                "status": "present" if hil_summary else "missing",
                "source": "hkjc",
                "ref": f"odds:{hil_summary['snapshot_id']}" if hil_summary else None,
                "as_of": hil_summary.get("snapshot_at") if hil_summary else None,
                "line": hil_summary.get("line") if hil_summary else None,
            },
            "recent_matches": {
                "status": "present" if recent_home and recent_away else "partial",
                "source": "football-data.org",
                "home_count": len(recent_home),
                "away_count": len(recent_away),
                "cross_comp_home_count": len(recent_home_all),
                "cross_comp_away_count": len(recent_away_all),
            },
            "lineups": {
                "status": "present" if lineups else "missing",
                "source": (
                    ",".join(sorted({row.source for row in lineups}))
                    if lineups
                    else "pulselive/uefa/fotmob"
                ),
                "count": len(lineups),
            },
            "availability": {
                "status": "present" if availability else "missing",
                "source": (
                    ",".join(sorted({item.source for item in availability}))
                    if availability
                    else "fpl/fotmob"
                ),
                "count": len(availability),
            },
            "weather": {
                "status": "present" if evidence.get("weather") else "missing",
                "source": "open-meteo",
                "count": len(evidence.get("weather", [])),
                "reason": None if evidence.get("weather") else "venue coordinates are not curated",
            },
            "news": {
                "status": "present" if evidence.get("news") else "missing",
                "source": "rss",
                "count": len(evidence.get("news", [])),
            },
            "standings": {
                "status": "present" if evidence.get("standings") else "missing",
                "source": "football-data.org",
                "count": len(evidence.get("standings", [])),
            },
            "xg": {
                "status": "present" if evidence.get("xg") else "missing",
                "source": "understat",
                "count": len(evidence.get("xg", [])),
            },
        },
        "source_refs": list(
            dict.fromkeys(
                [
                    f"match:{match.id}",
                    *([f"odds:{snapshot.id}"] if snapshot is not None else []),
                    *(
                        [f"odds:{hdc_summary['snapshot_id']}"]
                        if hdc_summary and hdc_summary.get("snapshot_id")
                        else []
                    ),
                    *(
                        [f"odds:{hil_summary['snapshot_id']}"]
                        if hil_summary and hil_summary.get("snapshot_id")
                        else []
                    ),
                    *{f"match:{item['match_id']}" for item in recent_home},
                    *{f"match:{item['match_id']}" for item in recent_away},
                    *{f"match:{item['match_id']}" for item in recent_home_all},
                    *{f"match:{item['match_id']}" for item in recent_away_all},
                    *[f"lineup:{lineup.id}" for lineup in lineups],
                    *[f"availability:{item.id}" for item in availability],
                    *[f"evidence:{record.id}" for record in evidence_records],
                ]
            )
        ),
    }
    encoded = json.dumps(packet, sort_keys=True, separators=(",", ":"), default=str)
    return packet, hashlib.sha256(encoded.encode("utf-8")).hexdigest()
