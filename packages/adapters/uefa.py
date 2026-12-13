from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, cast

import httpx

from packages.adapters.base import (
    AdapterSchemaError,
    BaseAdapter,
    FetchResult,
    MinIntervalRateLimiter,
)
from packages.adapters.fotmob import LineupDTO, LineupPlayer
from packages.domain.enums import LineupType
from packages.shared.time import parse_iso_utc

COMPETITION_CODES = frozenset({"UCL"})
_UCL_COMPETITION_ID = 1

_DEFAULT_LIMITER = MinIntervalRateLimiter(5.0)


@dataclass(frozen=True)
class UefaFixture:
    fixture_id: str
    kickoff_at: datetime
    home_name: str
    away_name: str


def _as_object(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise AdapterSchemaError(f"{label} must be an object")
    return cast("dict[str, object]", value)


def _as_list(value: object, label: str) -> list[object]:
    if not isinstance(value, list):
        raise AdapterSchemaError(f"{label} must be a list")
    return cast("list[object]", value)


def _team_name(raw_team: object, label: str) -> str:
    team = _as_object(raw_team, label)
    name = team.get("internationalName")
    if isinstance(name, str) and name.strip():
        return name.strip()
    translations = team.get("translations")
    if isinstance(translations, dict):
        display = translations.get("displayOfficialName") or translations.get("displayName")
        if isinstance(display, dict):
            en = display.get("EN")
            if isinstance(en, str) and en.strip():
                return en.strip()
    raise AdapterSchemaError(f"{label} has empty team name")


def _positive_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise AdapterSchemaError(f"{label} must be a positive integer")
    try:
        parsed = int(value)
    except ValueError as exc:
        raise AdapterSchemaError(f"{label} must be a positive integer") from exc
    if parsed <= 0:
        raise AdapterSchemaError(f"{label} must be a positive integer")
    return parsed


def _player_name(player: dict[str, object], label: str) -> str:
    intl = player.get("internationalName")
    if isinstance(intl, str) and intl.strip():
        return intl.strip()
    translations = player.get("translations")
    if isinstance(translations, dict):
        name_map = translations.get("name")
        if isinstance(name_map, dict):
            en = name_map.get("EN")
            if isinstance(en, str) and en.strip():
                return en.strip()
    shirt = player.get("clubShirtName")
    if isinstance(shirt, str) and shirt.strip():
        return shirt.strip()
    raise AdapterSchemaError(f"{label} player name missing")


def _parse_entry(raw: object, label: str) -> LineupPlayer:
    row = _as_object(raw, label)
    player = _as_object(row.get("player"), f"{label}.player")
    pos_raw = player.get("fieldPosition") or row.get("type")
    position = pos_raw.strip() if isinstance(pos_raw, str) and pos_raw.strip() else None
    return LineupPlayer(
        source_player_id=_positive_int(player.get("id"), f"{label}.player.id"),
        name=_player_name(player, label),
        position=position,
    )


class UefaAdapter(BaseAdapter):
    """Official UEFA Match v5 public JSON adapter for UCL fixtures and lineups."""

    name: ClassVar[str] = "uefa"
    tos_risk: ClassVar[str] = "low"
    schema_version: ClassVar[str] = "v5"
    competition_codes: ClassVar[frozenset[str]] = COMPETITION_CODES

    def __init__(
        self,
        base_url: str = "https://match.uefa.com/v5",
        client: httpx.Client | None = None,
        limiter: MinIntervalRateLimiter | None = None,
    ) -> None:
        super().__init__(
            client=client,
            limiter=limiter if limiter is not None else _DEFAULT_LIMITER,
        )
        self._base_url: str = base_url.rstrip("/")

    @classmethod
    def supports_competition(cls, competition_code: str) -> bool:
        return competition_code.upper() in cls.competition_codes

    def fetch_matches(
        self,
        season_start_year: int,
        *,
        status: str | None = "UPCOMING",
        offset: int = 0,
        limit: int = 100,
    ) -> FetchResult:
        params: dict[str, str] = {
            "competitionId": str(_UCL_COMPETITION_ID),
            "seasonYear": str(season_start_year + 1),
            "offset": str(offset),
            "limit": str(limit),
        }
        if status:
            params["status"] = status
        return self._get_json(f"{self._base_url}/matches", params=params)

    @staticmethod
    def parse_matches(payload: object) -> list[UefaFixture]:
        raw_rows = _as_list(payload, "payload")
        rows: list[UefaFixture] = []
        for index, raw in enumerate(raw_rows):
            label = f"matches[{index}]"
            row = _as_object(raw, label)
            fixture_id = str(row.get("id") or "").strip()
            if not fixture_id:
                raise AdapterSchemaError(f"{label}.id must be non-empty")
            kickoff_obj = _as_object(row.get("kickOffTime"), f"{label}.kickOffTime")
            raw_dt = kickoff_obj.get("dateTime")
            if not isinstance(raw_dt, str):
                raise AdapterSchemaError(f"{label}.kickOffTime.dateTime must be a string")
            kickoff_at = parse_iso_utc(raw_dt)
            if kickoff_at is None:
                raise AdapterSchemaError(f"{label}.kickOffTime.dateTime is invalid")
            home_obj = row.get("homeTeam")
            away_obj = row.get("awayTeam")
            if isinstance(home_obj, dict) and home_obj.get("isPlaceHolder") is True:
                continue
            if isinstance(away_obj, dict) and away_obj.get("isPlaceHolder") is True:
                continue
            rows.append(
                UefaFixture(
                    fixture_id=fixture_id,
                    kickoff_at=kickoff_at,
                    home_name=_team_name(home_obj, f"{label}.homeTeam"),
                    away_name=_team_name(away_obj, f"{label}.awayTeam"),
                )
            )
        return rows

    def fetch_lineups(self, match_id: str) -> FetchResult:
        validated = str(match_id).strip()
        if not validated or not validated.isdigit():
            raise AdapterSchemaError("match_id must be numeric")
        return self._get_json(f"{self._base_url}/matches/{validated}/lineups")

    @staticmethod
    def parse_lineups(payload: object) -> list[LineupDTO]:
        root = _as_object(payload, "payload")
        if root.get("lineupStatus") == "NOT_AVAILABLE":
            return []
        rows: list[LineupDTO] = []
        for side, key in (("home", "homeTeam"), ("away", "awayTeam")):
            team_raw = root.get(key)
            if team_raw is None:
                continue
            team = _as_object(team_raw, key)
            field_raw = team.get("field") or []
            bench_raw = team.get("bench") or []
            if not isinstance(field_raw, list) or not field_raw:
                continue
            starters = tuple(
                _parse_entry(item, f"{key}.field[{idx}]")
                for idx, item in enumerate(field_raw)
            )
            subs = tuple(
                _parse_entry(item, f"{key}.bench[{idx}]")
                for idx, item in enumerate(_as_list(bench_raw, f"{key}.bench"))
            )
            rows.append(
                LineupDTO(
                    team_side=side,
                    lineup_type=LineupType.STANDARD,
                    formation=None,
                    starters=starters,
                    subs=subs,
                    inferred=False,
                )
            )
        return rows
