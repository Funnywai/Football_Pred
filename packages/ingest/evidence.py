from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from packages.adapters.base import (
    AdapterError,
    AdapterSchemaError,
    MinIntervalRateLimiter,
)
from packages.adapters.fotmob import FotMobAdapter
from packages.db.models import Competition, EvidenceRecord, Match, Team
from packages.domain.enums import MatchStatus
from packages.ingest.pipeline import AdapterBundle
from packages.ingest.venues import venue_for_team
from packages.shared.config import Settings
from packages.shared.time import ensure_utc, utc_now

NEWS_FILTER_TERMS = 4
_XG_ATTEMPTS = 2
_XG_RETRY_SECONDS = 1.0
_FOTMOB_XG_LIMITER_SECONDS = 5.0
_NEWS_MAX_AGE = timedelta(days=7)
_NEWS_MAX_ITEMS_PER_FEED = 10
_NEWS_MAX_SUMMARY_CHARS = 400
_UNDERSTAT_LEAGUES = frozenset({"EPL", "LALIGA", "BUNDESLIGA", "SERIEA", "LIGUE1"})
_STOPWORD_TOKENS = frozenset(
    {
        "fc",
        "cf",
        "sc",
        "ac",
        "as",
        "ss",
        "sv",
        "afc",
        "vfl",
        "vfb",
        "fsv",
        "city",
        "united",
        "real",
        "villa",
        "club",
        "town",
        "sporting",
        "athletic",
        "atletico",
        "athletico",
        "inter",
        "racing",
        "palace",
        "west",
        "east",
        "north",
        "south",
        "saint",
        "olympique",
        "dynamo",
        "union",
        "hotspur",
        "wanderers",
        "rovers",
        "albion",
        "county",
        "forest",
    }
)
_TEAM_SUFFIXES = frozenset({"fc", "cf", "sc", "ac", "as", "ss", "sv", "afc", "rb"})

logger = logging.getLogger(__name__)

PendingRecord = tuple[str, str, str | None, dict[str, Any]]


def _hash(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _store(
    session: Session,
    *,
    match_id: uuid.UUID,
    kind: str,
    source_name: str,
    source_url: str | None,
    payload: dict[str, Any],
    now: datetime,
    notes: str | None = None,
) -> None:
    digest = _hash(payload)
    exists = session.query(EvidenceRecord).filter_by(
        match_id=match_id,
        kind=kind,
        source_name=source_name,
        payload_hash=digest,
    ).first()
    if exists is not None:
        return
    session.add(
        EvidenceRecord(
            match_id=match_id,
            kind=kind,
            source_name=source_name,
            source_url=source_url,
            available_at=now,
            fetched_at=now,
            payload=payload,
            payload_hash=digest,
            notes=notes,
        )
    )


def _team_terms(*teams: Team) -> set[str]:
    terms: set[str] = set()
    for team in teams:
        for value in (team.name, team.short_name):
            if not value:
                continue
            parts = [part.lower() for part in re.findall(r"[0-9A-Za-zÀ-ÿ]+", value)]
            stripped = [part for part in parts if part not in _TEAM_SUFFIXES]
            if len(stripped) >= 2:
                terms.add(" ".join(stripped))
            elif len(parts) >= 2:
                terms.add(" ".join(parts))
            for part in parts:
                if len(part) >= NEWS_FILTER_TERMS and part not in _STOPWORD_TOKENS:
                    terms.add(part)
            if len(parts) == 1 and len(parts[0]) >= 3 and parts[0] not in _STOPWORD_TOKENS:
                terms.add(parts[0])
    return terms


def _matches_team(text: str, terms: set[str]) -> bool:
    if not terms:
        return False
    lowered = text.lower()
    for term in terms:
        if re.search(rf"(?<!\w){re.escape(term)}(?!\w)", lowered):
            return True
    return False


def _domestic_leagues_for_teams(
    session: Session,
    *,
    home_team_id: uuid.UUID,
    away_team_id: uuid.UUID,
    as_of: datetime,
) -> list[str]:
    rows = session.execute(
        select(Competition.code, Match.home_team_id, Match.away_team_id)
        .join(Competition, Competition.id == Match.competition_id)
        .where(
            Competition.code.in_(_UNDERSTAT_LEAGUES),
            Match.status == MatchStatus.FINISHED,
            Match.kickoff_at < as_of,
            or_(
                Match.home_team_id.in_((home_team_id, away_team_id)),
                Match.away_team_id.in_((home_team_id, away_team_id)),
            ),
        )
        .order_by(Match.kickoff_at.desc())
        .limit(20)
    ).all()
    leagues: list[str] = []
    for code, _hid, _aid in rows:
        if code not in leagues:
            leagues.append(code)
    return leagues


def _is_understat_maintenance(raw_text: str) -> bool:
    lowered = raw_text.lower()
    return "we will come back soon" in lowered


def _is_fotmob_turnstile(exc: Exception) -> bool:
    message = str(exc)
    return "returned 403" in message or "TURNSTILE_REQUIRED" in message


def _fotmob_xg_fallback(
    *,
    match_id: uuid.UUID,
    competition_code: str,
    season_year: int,
    terms: set[str],
    now: datetime,
    pending: list[PendingRecord],
) -> str:
    adapter = FotMobAdapter(
        limiter=MinIntervalRateLimiter(_FOTMOB_XG_LIMITER_SECONDS)
    )
    try:
        fetched = adapter.fetch_league_fixtures(competition_code, season_year)
        rows = FotMobAdapter.parse_team_xg(fetched.payload)
        relevant = [
            {
                "team": row.team_name,
                "matches": row.matches,
                "xg": str(row.xg),
                "xga": str(row.xga),
                "npxg": None,
                "ppda": None,
                "deep": None,
                "source": "fotmob",
            }
            for row in rows
            if _matches_team(row.team_name, terms)
        ]
        if not relevant:
            return "missing:fotmob_no_team_rows"
        pending.append(
            ("xg", "fotmob", fetched.source_url, {"teams": relevant})
        )
        return "present:fotmob"
    except (AdapterError, ValueError) as exc:
        if _is_fotmob_turnstile(exc):
            logger.info("fotmob xG fallback blocked by 403/Turnstile for %s", match_id)
            return "missing:fotmob_turnstile_blocked"
        logger.warning("fotmob xG fallback failed for %s: %s", match_id, exc)
        return f"error:fotmob:{exc}"
    finally:
        adapter.close()


def collect_match_evidence(
    session: Session,
    match: Match,
    adapters: AdapterBundle,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> dict[str, str]:
    """Best-effort enrichment; missing sources remain absent, never invented.

    External calls are made before any evidence rows are written. The session
    transaction is closed up front so a slow RSS/Understat request cannot hold
    row locks and block lineup or decision jobs.
    """
    current = ensure_utc(now or utc_now())
    competition = session.get(Competition, match.competition_id)
    home = session.get(Team, match.home_team_id)
    away = session.get(Team, match.away_team_id)
    if competition is None or home is None or away is None:
        return {}

    match_id = match.id
    competition_code = competition.code
    season_year = int(match.season[:4])
    kickoff_at = ensure_utc(match.kickoff_at)
    home_slug = home.slug
    terms = _team_terms(home, away)
    status: dict[str, str] = {}
    pending: list[PendingRecord] = []
    domestic_leagues: list[str] = []
    if competition_code not in _UNDERSTAT_LEAGUES:
        domestic_leagues = _domestic_leagues_for_teams(
            session,
            home_team_id=match.home_team_id,
            away_team_id=match.away_team_id,
            as_of=current,
        )
    session.commit()

    if adapters.news is not None and settings.news_feed_urls.strip():
        total_news_selected = 0
        news_errors: list[str] = []
        for feed_url in (part.strip() for part in settings.news_feed_urls.split(",")):
            if not feed_url:
                continue
            try:
                fetched = adapters.news.fetch_feed(feed_url, "rss")
                items = adapters.news.parse_feed(fetched.raw_text, "rss")
                candidates = []
                for item in items:
                    if item.published_at is not None:
                        pub_utc = ensure_utc(item.published_at)
                        if pub_utc > current or current - pub_utc > _NEWS_MAX_AGE:
                            continue
                    if not _matches_team(f"{item.title} {item.summary}", terms):
                        continue
                    summary_text = (item.summary or "").strip()
                    if len(summary_text) > _NEWS_MAX_SUMMARY_CHARS:
                        summary_text = summary_text[: _NEWS_MAX_SUMMARY_CHARS - 3].rstrip() + "..."
                    candidates.append(
                        (
                            ensure_utc(item.published_at) if item.published_at else current,
                            {
                                "title": item.title,
                                "summary": summary_text,
                                "link": item.link,
                                "published_at": item.published_at.isoformat()
                                if item.published_at
                                else None,
                            },
                        )
                    )
                candidates.sort(key=lambda pair: pair[0], reverse=True)
                selected = [entry for _ts, entry in candidates[:_NEWS_MAX_ITEMS_PER_FEED]]
                if selected:
                    total_news_selected += len(selected)
                    pending.append(
                        ("news", "rss", feed_url, {"items": selected})
                    )
            except AdapterError as exc:
                news_errors.append(str(exc))
        if total_news_selected > 0:
            status["news"] = "present"
        elif news_errors:
            status["news"] = f"error:{news_errors[0]}"
        else:
            status["news"] = "missing"
    else:
        status["news"] = "missing"

    football_data = getattr(adapters, "football_data", None)
    if football_data is not None and hasattr(football_data, "fetch_standings"):
        try:
            fetched = football_data.fetch_standings(
                competition_code, season_year
            )
            rows = football_data.parse_standings(fetched.payload)
            relevant = [
                {
                    "position": row.position,
                    "team": row.team_name,
                    "played": row.played,
                    "won": row.won,
                    "drawn": row.drawn,
                    "lost": row.lost,
                    "goals_for": row.goals_for,
                    "goals_against": row.goals_against,
                    "points": row.points,
                }
                for row in rows
                if _matches_team(row.team_name, terms)
            ]
            if relevant:
                pending.append(
                    (
                        "standings",
                        "football-data.org",
                        fetched.source_url,
                        {"rows": relevant},
                    )
                )
            status["standings"] = "present" if relevant else "missing"
        except (AdapterError, ValueError) as exc:
            status["standings"] = f"error:{exc}"
    else:
        status["standings"] = "missing"

    target_xg_leagues = (
        [competition_code]
        if competition_code in _UNDERSTAT_LEAGUES
        else domestic_leagues
    )
    if adapters.understat is not None and target_xg_leagues:
        last_error: Exception | None = None
        understat_maintenance = False
        relevant_all: list[dict[str, Any]] = []
        seen_teams: set[str] = set()
        xg_source_url: str | None = None
        for league_code in target_xg_leagues:
            league_error: Exception | None = None
            for attempt in range(1, _XG_ATTEMPTS + 1):
                try:
                    fetched = adapters.understat.fetch_league(
                        league_code, season_year
                    )
                    if _is_understat_maintenance(fetched.raw_text):
                        understat_maintenance = True
                        league_error = None
                        break
                    rows = adapters.understat.parse_team_seasons(fetched.raw_text)
                    xg_source_url = xg_source_url or fetched.source_url
                    for row in rows:
                        if _matches_team(row.team_name, terms) and row.team_name not in seen_teams:
                            seen_teams.add(row.team_name)
                            relevant_all.append(
                                {
                                    "team": row.team_name,
                                    "competition": league_code,
                                    "matches": row.matches,
                                    "goals": row.goals,
                                    "xg": str(row.xg),
                                    "xga": str(row.xga),
                                    "npxg": str(row.npxg),
                                    "ppda": str(row.ppda),
                                    "deep": row.deep,
                                }
                            )
                    league_error = None
                    break
                except (AdapterError, ValueError) as exc:
                    league_error = exc
                    logger.warning(
                        "understat xG attempt %s/%s failed for %s: %s",
                        attempt,
                        _XG_ATTEMPTS,
                        league_code,
                        exc,
                    )
                    if isinstance(exc, AdapterSchemaError):
                        break
                    if attempt < _XG_ATTEMPTS:
                        time.sleep(_XG_RETRY_SECONDS)
            if league_error is not None:
                last_error = league_error
        if relevant_all:
            pending.append(
                ("xg", "understat", xg_source_url, {"teams": relevant_all})
            )
            status["xg"] = "present"
            last_error = None
        else:
            status["xg"] = (
                "missing:understat_maintenance" if understat_maintenance else "missing"
            )
        if last_error is not None or status.get("xg") != "present":
            fallback = _fotmob_xg_fallback(
                match_id=match_id,
                competition_code=competition_code,
                season_year=season_year,
                terms=terms,
                now=current,
                pending=pending,
            )
            if fallback.startswith("present"):
                status["xg"] = fallback
            elif fallback == "missing:fotmob_turnstile_blocked":
                prefix = (
                    "understat_maintenance"
                    if understat_maintenance
                    else f"understat:{last_error or 'missing'}"
                )
                status["xg"] = f"missing:{prefix},fotmob_turnstile"
            elif last_error is not None:
                status["xg"] = f"error:{last_error} (fotmob:{fallback})"
    else:
        status["xg"] = "missing"

    weather = getattr(adapters, "weather", None)
    venue = venue_for_team(home_slug)
    if weather is None:
        status["weather"] = "missing:adapter_not_configured"
    elif venue is None:
        status["weather"] = "missing:venue_not_curated"
    else:
        latitude, longitude, city = venue
        try:
            fetched = weather.fetch_hourly(
                latitude,
                longitude,
                kickoff_at.date(),
                kickoff_at.date(),
            )
            points = weather.parse_hourly(fetched.payload)
            summary = weather.nearest_to_kickoff(points, kickoff_at)
            if summary is None:
                status["weather"] = "missing:no_forecast_point"
            else:
                pending.append(
                    (
                        "weather",
                        "open-meteo",
                        fetched.source_url,
                        {
                            "venue": {
                                "city": city,
                                "latitude": latitude,
                                "longitude": longitude,
                            },
                            "time_utc": ensure_utc(
                                summary.point.time_utc
                            ).isoformat(),
                            "delta_hours": summary.delta_hours,
                            "temperature_c": str(summary.point.temperature_c),
                            "precipitation_mm": str(
                                summary.point.precipitation_mm
                            ),
                            "wind_speed_kmh": str(summary.point.wind_speed_kmh),
                        },
                    )
                )
                status["weather"] = "present"
        except AdapterError as exc:
            status["weather"] = f"error:{exc}"
            logger.warning("weather fetch failed for %s: %s", match_id, exc)

    for kind, source_name, source_url, payload in pending:
        _store(
            session,
            match_id=match_id,
            kind=kind,
            source_name=source_name,
            source_url=source_url,
            payload=payload,
            now=current,
        )
    session.flush()
    return status
