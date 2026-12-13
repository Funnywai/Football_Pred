import httpx
import pytest
import respx

from packages.adapters.base import AdapterSchemaError, MinIntervalRateLimiter
from packages.adapters.uefa import UefaAdapter
from packages.domain.enums import LineupType

NO_LIMIT = MinIntervalRateLimiter(0.0)


def test_uefa_parse_matches_filters_placeholders():
    payload = [
        {
            "id": "2049660",
            "kickOffTime": {"dateTime": "2026-12-09T20:00:00Z"},
            "homeTeam": {"internationalName": "Arsenal", "isPlaceHolder": False},
            "awayTeam": {"internationalName": "Real Madrid", "isPlaceHolder": False},
        },
        {
            "id": "2049999",
            "kickOffTime": {"dateTime": "2027-03-10T20:00:00Z"},
            "homeTeam": {"internationalName": "TBD", "isPlaceHolder": True},
            "awayTeam": {"internationalName": "Inter", "isPlaceHolder": False},
        },
    ]
    rows = UefaAdapter.parse_matches(payload)
    assert len(rows) == 1
    assert rows[0].fixture_id == "2049660"
    assert rows[0].home_name == "Arsenal"
    assert rows[0].away_name == "Real Madrid"


def test_uefa_parse_lineups_handles_available_and_not_available():
    assert UefaAdapter.parse_lineups({"lineupStatus": "NOT_AVAILABLE", "matchId": "1"}) == []

    payload = {
        "matchId": "2049660",
        "lineupStatus": "TACTICAL_AVAILABLE",
        "homeTeam": {
            "field": [
                {
                    "type": "GOALKEEPER",
                    "player": {
                        "id": "250181514",
                        "internationalName": "David Raya",
                        "fieldPosition": "GOALKEEPER",
                    },
                }
            ],
            "bench": [
                {
                    "type": "DEFENDER",
                    "player": {
                        "id": "250181515",
                        "internationalName": "Jakub Kiwior",
                        "fieldPosition": "DEFENDER",
                    },
                }
            ],
        },
        "awayTeam": {
            "field": [
                {
                    "type": "FORWARD",
                    "player": {
                        "id": "250181516",
                        "internationalName": "Kylian Mbappé",
                        "fieldPosition": "FORWARD",
                    },
                }
            ],
            "bench": [],
        },
    }
    lineups = UefaAdapter.parse_lineups(payload)
    assert len(lineups) == 2
    assert lineups[0].team_side == "home"
    assert lineups[0].lineup_type is LineupType.STANDARD
    assert lineups[0].starters[0].name == "David Raya"
    assert lineups[0].subs[0].name == "Jakub Kiwior"
    assert lineups[1].team_side == "away"
    assert lineups[1].starters[0].name == "Kylian Mbappé"


@respx.mock
def test_uefa_fetch_lineups_rejects_non_numeric_match_id():
    with (
        UefaAdapter(limiter=NO_LIMIT) as adapter,
        pytest.raises(AdapterSchemaError, match="match_id"),
    ):
        adapter.fetch_lineups("bad-id")
    assert not respx.calls


@respx.mock
def test_uefa_fetch_matches_uses_expected_endpoint():
    route = respx.get("https://match.uefa.com/v5/matches").mock(
        return_value=httpx.Response(200, json=[])
    )
    with UefaAdapter(limiter=NO_LIMIT) as adapter:
        result = adapter.fetch_matches(2026)
    assert route.called
    assert route.calls[0].request.url.params["seasonYear"] == "2027"
    assert result.source_name == "uefa"
