from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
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

COMPETITION_CODES = frozenset({"EPL"})
_EPL_COMP_ID = "1"

_DEFAULT_LIMITER = MinIntervalRateLimiter(10.0)


@dataclass(frozen=True)
class PlPulseliveFixture:
    fixture_id: int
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


def _optional_string(value: object, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise AdapterSchemaError(f"{label} must be a string")
    return value


def _positive_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str, float)):
        raise AdapterSchemaError(f"{label} must be a positive integer")
    if isinstance(value, float) and not value.is_integer():
        raise AdapterSchemaError(f"{label} must be a positive integer")
    try:
        parsed = int(value)
    except ValueError as exc:
        raise AdapterSchemaError(f"{label} must be a positive integer") from exc
    if parsed <= 0:
        raise AdapterSchemaError(f"{label} must be a positive integer")
    return parsed


def _player_name(raw_name: object, label: str) -> str:
    if isinstance(raw_name, str) and raw_name.strip():
        return raw_name.strip()
    if isinstance(raw_name, dict):
        display = raw_name.get("display")
        if isinstance(display, str) and display.strip():
            return display.strip()
        first = str(raw_name.get("first") or "").strip()
        last = str(raw_name.get("last") or "").strip()
        combined = f"{first} {last}".strip()
        if combined:
            return combined
    raise AdapterSchemaError(f"{label} name must be a non-empty string")


def _player_position(row: dict[str, object], label: str) -> str | None:
    pos = row.get("position")
    if pos is not None:
        return _optional_string(pos, f"{label} position")
    match_pos = row.get("matchPosition")
    if match_pos is not None:
        return _optional_string(match_pos, f"{label} matchPosition")
    info = row.get("info")
    if isinstance(info, dict):
        return _optional_string(info.get("position"), f"{label} info.position")
    return None


def _player(raw: object, label: str) -> LineupPlayer:
    row = _as_object(raw, f"{label} player")
    return LineupPlayer(
        source_player_id=_positive_int(row.get("id"), f"{label} id"),
        name=_player_name(row.get("name"), label),
        position=_player_position(row, label),
    )


def _players(value: object, label: str, *, allow_empty: bool) -> tuple[LineupPlayer, ...]:
    raw_players = _as_list(value, label)
    if not raw_players and not allow_empty:
        raise AdapterSchemaError(f"{label} must not be empty")
    return tuple(_player(raw, label) for raw in raw_players)


def _formation_label(value: object, label: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return _optional_string(value.get("label"), f"{label}.label")
    raise AdapterSchemaError(f"{label} must be a string or object")


def _fixture_team_name(raw_team: object, label: str) -> str:
    team = _as_object(raw_team, label)
    name = _optional_string(team.get("name"), f"{label}.name")
    if name and name.strip():
        return name.strip()
    club = team.get("club")
    if isinstance(club, dict):
        club_name = _optional_string(club.get("name"), f"{label}.club.name")
        if club_name and club_name.strip():
            return club_name.strip()
    raise AdapterSchemaError(f"{label}.name must be a non-empty string")


class PlPulseliveAdapter(BaseAdapter):
    name: ClassVar[str] = "pl-pulselive"
    tos_risk: ClassVar[str] = "low"
    schema_version: ClassVar[str] = "v1"
    competition_codes: ClassVar[frozenset[str]] = COMPETITION_CODES

    def __init__(
        self,
        base_url: str = "https://footballapi.pulselive.com/football",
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

    @staticmethod
    def _official_headers() -> dict[str, str]:
        return {
            "Origin": "https://www.premierleague.com",
            "Referer": "https://www.premierleague.com/",
        }

    def fetch_compseasons(self, *, page_size: int = 20) -> FetchResult:
        return self._get_json(
            f"{self._base_url}/competitions/{_EPL_COMP_ID}/compseasons",
            params={"pageSize": str(page_size)},
            headers=self._official_headers(),
        )

    @staticmethod
    def resolve_compseason_id(payload: object, season_start_year: int) -> int | None:
        root = _as_object(payload, "payload")
        content = _as_list(root.get("content", []), "content")
        short_next = str((season_start_year + 1) % 100).zfill(2)
        patterns = (
            f"{season_start_year}/{season_start_year + 1}",
            f"{season_start_year}/{short_next}",
        )
        for index, raw in enumerate(content):
            row = _as_object(raw, f"content[{index}]")
            label = str(row.get("label") or "")
            if any(pat in label for pat in patterns):
                return _positive_int(row.get("id"), f"content[{index}].id")
        return None

    def fetch_fixtures(
        self,
        comp_season_id: int,
        *,
        statuses: str = "U,L",
        page_size: int = 100,
        page: int = 0,
    ) -> FetchResult:
        validated_season = _positive_int(comp_season_id, "comp_season_id")
        return self._get_json(
            f"{self._base_url}/fixtures",
            params={
                "comps": _EPL_COMP_ID,
                "compSeasons": str(validated_season),
                "statuses": statuses,
                "sort": "asc",
                "pageSize": str(page_size),
                "page": str(page),
            },
            headers=self._official_headers(),
        )

    @staticmethod
    def parse_fixtures(payload: object) -> list[PlPulseliveFixture]:
        root = _as_object(payload, "payload")
        content = _as_list(root.get("content", []), "content")
        rows: list[PlPulseliveFixture] = []
        for index, raw in enumerate(content):
            label = f"content[{index}]"
            row = _as_object(raw, label)
            fixture_id = _positive_int(row.get("id"), f"{label}.id")
            kickoff = _as_object(row.get("kickoff"), f"{label}.kickoff")
            millis = kickoff.get("millis")
            if isinstance(millis, bool) or not isinstance(millis, (int, float)):
                raise AdapterSchemaError(f"{label}.kickoff.millis must be numeric")
            kickoff_at = datetime.fromtimestamp(float(millis) / 1000.0, tz=UTC)
            teams = _as_list(row.get("teams"), f"{label}.teams")
            if len(teams) < 2:
                raise AdapterSchemaError(f"{label}.teams must have 2 entries")
            home_entry = _as_object(teams[0], f"{label}.teams[0]")
            away_entry = _as_object(teams[1], f"{label}.teams[1]")
            rows.append(
                PlPulseliveFixture(
                    fixture_id=fixture_id,
                    kickoff_at=kickoff_at,
                    home_name=_fixture_team_name(home_entry.get("team"), f"{label}.teams[0].team"),
                    away_name=_fixture_team_name(away_entry.get("team"), f"{label}.teams[1].team"),
                )
            )
        return rows

    def fetch_lineups(self, fixture_id: int) -> FetchResult:
        validated_id = _positive_int(fixture_id, "fixture_id")
        return self._get_json(
            f"{self._base_url}/fixtures/{validated_id}",
            headers=self._official_headers(),
        )

    @staticmethod
    def parse_lineups(payload: object) -> list[LineupDTO]:
        root = _as_object(payload, "payload")
        if "teamLists" in root or "teams" in root:
            return PlPulseliveAdapter._parse_fixture_team_lists(root)
        rows: list[LineupDTO] = []
        for side, key in (("home", "homeTeam"), ("away", "awayTeam")):
            if key not in root:
                raise AdapterSchemaError(f"missing {key}")
            team = _as_object(root[key], key)
            rows.append(
                LineupDTO(
                    team_side=side,
                    lineup_type=LineupType.STANDARD,
                    formation=_formation_label(team.get("formation"), f"{key}.formation"),
                    starters=_players(
                        team.get("startingXI"), f"{key}.startingXI", allow_empty=False
                    ),
                    subs=_players(
                        team.get("substitutes", []), f"{key}.substitutes", allow_empty=True
                    ),
                    inferred=False,
                )
            )
        return rows

    @staticmethod
    def _parse_fixture_team_lists(root: dict[str, object]) -> list[LineupDTO]:
        teams = _as_list(root.get("teams"), "teams")
        if len(teams) < 2:
            raise AdapterSchemaError("teams must have 2 entries")
        side_by_team_id: dict[int, str] = {}
        for side, idx in (("home", 0), ("away", 1)):
            entry = _as_object(teams[idx], f"teams[{idx}]")
            team_obj = _as_object(entry.get("team"), f"teams[{idx}].team")
            side_by_team_id[_positive_int(team_obj.get("id"), f"teams[{idx}].team.id")] = side

        raw_lists = root.get("teamLists")
        if raw_lists is None:
            return []
        team_lists = _as_list(raw_lists, "teamLists")
        rows: list[LineupDTO] = []
        for index, raw in enumerate(team_lists):
            if raw is None:
                continue
            label = f"teamLists[{index}]"
            entry = _as_object(raw, label)
            team_id = _positive_int(entry.get("teamId"), f"{label}.teamId")
            side = side_by_team_id.get(team_id)
            if side is None:
                continue
            raw_lineup = entry.get("lineup") or []
            if not isinstance(raw_lineup, list) or not raw_lineup:
                continue
            rows.append(
                LineupDTO(
                    team_side=side,
                    lineup_type=LineupType.STANDARD,
                    formation=_formation_label(entry.get("formation"), f"{label}.formation"),
                    starters=_players(raw_lineup, f"{label}.lineup", allow_empty=False),
                    subs=_players(
                        entry.get("substitutes") or [],
                        f"{label}.substitutes",
                        allow_empty=True,
                    ),
                    inferred=False,
                )
            )
        return rows
