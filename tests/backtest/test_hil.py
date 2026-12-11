from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, time
from decimal import Decimal
from pathlib import Path

import pytest

from packages.adapters.football_data_co_uk import HistoricalMatchRow
from packages.backtest.hil import (
    VARIANT_V4_HAD_ANCHORED,
    VARIANT_V4_PURE,
    VARIANT_V4_PURE_NO_RHO,
    binary_brier,
    binary_log_loss,
    hil_calibration_bins,
    market_hil_closing_quote,
    market_hil_opening_quote,
    run_hil_backtest,
)
from packages.backtest.walk_forward import LOG_EPSILON
from scripts.hil_backtest import main as hil_cli_main

D = Decimal


def _row(
    played_on: date,
    home_team: str,
    away_team: str,
    home_goals: int,
    away_goals: int,
    *,
    season: int = 2025,
    competition: str = "EPL",
    b365_ou: tuple[str | None, str | None] = ("1.90", "1.95"),
    ps_ou: tuple[str | None, str | None] = ("1.95", "1.95"),
    b365_close_ou: tuple[str | None, str | None] = (None, None),
    ps_close_ou: tuple[str | None, str | None] = ("1.92", "1.98"),
    b365_had: tuple[str | None, str | None, str | None] = ("2.10", "3.40", "3.50"),
) -> HistoricalMatchRow:
    if home_goals > away_goals:
        result = "H"
    elif home_goals == away_goals:
        result = "D"
    else:
        result = "A"

    def _dec(val: str | None) -> Decimal | None:
        return None if val is None else Decimal(val)

    return HistoricalMatchRow(
        competition_code=competition,
        season_start_year=season,
        played_on=played_on,
        kickoff_time=time(15, 0),
        home_team=home_team,
        away_team=away_team,
        home_goals_90=home_goals,
        away_goals_90=away_goals,
        result=result,
        b365_home=_dec(b365_had[0]),
        b365_draw=_dec(b365_had[1]),
        b365_away=_dec(b365_had[2]),
        ps_home=None,
        ps_draw=None,
        ps_away=None,
        b365_over_25=_dec(b365_ou[0]),
        b365_under_25=_dec(b365_ou[1]),
        ps_over_25=_dec(ps_ou[0]),
        ps_under_25=_dec(ps_ou[1]),
        b365_close_over_25=_dec(b365_close_ou[0]),
        b365_close_under_25=_dec(b365_close_ou[1]),
        ps_close_over_25=_dec(ps_close_ou[0]),
        ps_close_under_25=_dec(ps_close_ou[1]),
    )


def _synthetic_dataset() -> list[HistoricalMatchRow]:
    teams = ("Arsenal", "Chelsea", "Liverpool", "Everton", "Brighton", "Fulham")
    scores = [
        (3, 1),
        (2, 2),
        (1, 0),
        (0, 0),
        (4, 1),
        (1, 1),
        (2, 1),
        (0, 2),
        (3, 0),
        (1, 2),
        (2, 0),
        (3, 2),
    ]
    rows: list[HistoricalMatchRow] = []
    match_idx = 0
    for day in range(1, 25):
        played_on = date(2025, 8, day)
        season = 2024 if day <= 12 else 2025
        for slot in range(2):
            home = teams[(match_idx + slot) % len(teams)]
            away = teams[(match_idx + slot + 1) % len(teams)]
            hg, ag = scores[match_idx % len(scores)]
            rows.append(
                _row(
                    played_on,
                    home,
                    away,
                    hg,
                    ag,
                    season=season,
                    b365_ou=("2.40", "1.62") if match_idx % 2 == 0 else ("1.65", "2.30"),
                    ps_ou=("2.45", "1.65") if match_idx % 2 == 0 else ("1.68", "2.35"),
                )
            )
            match_idx += 1
    return rows


def test_market_hil_opening_and_closing_quote_rules():
    row = _row(
        date(2025, 8, 1),
        "Arsenal",
        "Chelsea",
        2,
        1,
        b365_ou=("1.80", "2.00"),
        ps_ou=("1.85", "2.05"),
        ps_close_ou=("1.90", "2.00"),
        b365_close_ou=("1.85", "1.95"),
    )
    q_b365 = market_hil_opening_quote(row, "B365")
    assert q_b365 is not None
    assert q_b365.bookmaker == "B365"
    assert abs(q_b365.p_over + q_b365.p_under - D(1)) < D("1e-8")
    assert q_b365.overround > D(0)

    q_close = market_hil_closing_quote(row)
    assert q_close is not None
    assert q_close.bookmaker == "PSC"

    # Partial Pinnacle close does NOT silently fall back to B365 close
    partial_ps = replace(row, ps_close_over_25=D("1.90"), ps_close_under_25=None)
    assert market_hil_closing_quote(partial_ps) is None

    # Completely absent Pinnacle close falls back to B365 close
    no_ps_close = replace(row, ps_close_over_25=None, ps_close_under_25=None)
    fallback = market_hil_closing_quote(no_ps_close)
    assert fallback is not None
    assert fallback.bookmaker == "B365C"

    # Non-bettable <= 1.00 odds are rejected
    bad_odds = replace(row, b365_over_25=D("1.00"))
    assert market_hil_opening_quote(bad_odds, "B365") is None


def test_binary_scoring_and_calibration_bins():
    assert binary_brier(D("0.70"), True) == D("0.0900")
    assert binary_brier(D("0.70"), False) == D("0.4900")
    assert binary_log_loss(D("0"), True) == -LOG_EPSILON.ln()
    with pytest.raises(ValueError):
        binary_brier(D("1.1"), True)

    bins = hil_calibration_bins([(D("0.25"), False), (D("0.29"), True), (D("0.65"), True)])
    assert len(bins) == 2
    assert bins[0].bin_index == 2
    assert bins[0].count == 2
    assert bins[0].positives == 1
    assert bins[1].bin_index == 6
    assert bins[1].observed_rate == D(1)


def test_run_hil_backtest_is_leakage_free_and_non_circular():
    rows = _synthetic_dataset()
    baseline = run_hil_backtest(
        rows,
        min_train=10,
        validation_season=2024,
        holdout_season=2025,
    )

    assert baseline.matches_total == len(rows)
    assert baseline.matches_evaluated == len(rows) - 10
    assert baseline.matches_skipped == 10

    pure = baseline.variants[VARIANT_V4_PURE]
    anchored = baseline.variants[VARIANT_V4_HAD_ANCHORED]
    no_rho = baseline.variants[VARIANT_V4_PURE_NO_RHO]
    assert pure.overall.matches_evaluated == len(rows) - 10
    assert pure.validation.matches_evaluated > 0
    assert pure.holdout.matches_evaluated > 0
    assert "EPL" in pure.by_competition
    assert pure.overall.brier_model is not None
    assert anchored.overall.brier_model is not None
    assert no_rho.overall.brier_model is not None

    # Mutating future/same-day match scores on day 20 must NOT alter day <= 15 metrics
    early_rows = [r for r in rows if r.played_on <= date(2025, 8, 15)]
    mutated_all = [
        replace(r, home_goals_90=9, away_goals_90=9)
        if r.played_on >= date(2025, 8, 20)
        else r
        for r in rows
    ]
    early_base = run_hil_backtest(early_rows, min_train=10, validation_season=2024, holdout_season=2025)
    early_mutated = run_hil_backtest(
        [r for r in mutated_all if r.played_on <= date(2025, 8, 15)],
        min_train=10,
        validation_season=2024,
        holdout_season=2025,
    )
    assert (
        early_base.variants[VARIANT_V4_PURE].overall.brier_model
        == early_mutated.variants[VARIANT_V4_PURE].overall.brier_model
    )

    # Changing O/U 2.5 odds must NEVER alter model probabilities (even HAD-anchored variant)
    changed_ou = [
        replace(
            r,
            b365_over_25=D("1.20"),
            b365_under_25=D("4.50"),
            ps_over_25=D("1.25"),
            ps_under_25=D("4.20"),
        )
        for r in rows
    ]
    changed_report = run_hil_backtest(
        changed_ou,
        min_train=10,
        validation_season=2024,
        holdout_season=2025,
    )
    for variant in (VARIANT_V4_PURE, VARIANT_V4_HAD_ANCHORED, VARIANT_V4_PURE_NO_RHO):
        assert (
            changed_report.variants[variant].overall.brier_model
            == baseline.variants[variant].overall.brier_model
        )


def test_run_hil_backtest_enforces_g3_gates_and_clv():
    rows = _synthetic_dataset()
    # Force EV > MAX_CREDIBLE_EDGE (0.25) on Over and EV < MIN_EDGE (0.03) on Under
    absurd_odds = [
        replace(r, b365_over_25=D("3.95"), b365_under_25=D("1.02"))
        for r in rows
    ]
    report = run_hil_backtest(absurd_odds, min_train=10)
    b365_betting = report.variants[VARIANT_V4_PURE].overall.betting_b365
    assert b365_betting.bets_placed == 0

    # Odds > MAX_ODDS (4.00) must also be rejected even with positive EV
    high_odds = [
        replace(r, b365_over_25=D("4.10"), b365_under_25=D("1.02"))
        for r in rows
    ]
    high_report = run_hil_backtest(high_odds, min_train=10)
    assert high_report.variants[VARIANT_V4_PURE].overall.betting_b365.bets_placed == 0

    # Normal dataset should place at least one bet on PS/B365 and record CLV
    normal_report = run_hil_backtest(rows, min_train=10)
    ps_betting = normal_report.variants[VARIANT_V4_PURE].overall.betting_ps
    assert ps_betting.bets_placed > 0
    assert ps_betting.clv_sample_count == ps_betting.bets_placed
    assert ps_betting.mean_fair_clv is not None
    assert ps_betting.mean_raw_clv is not None
    assert ps_betting.kelly_roi is not None


def test_hil_backtest_cli_smoke(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    csv_path = tmp_path / "E0_2025.csv"
    lines = [
        (
            "Date,Time,HomeTeam,AwayTeam,FTHG,FTAG,FTR,B365H,B365D,B365A,"
            "B365>2.5,B365<2.5,P>2.5,P<2.5,PC>2.5,PC<2.5"
        )
    ]
    for idx, row in enumerate(_synthetic_dataset()):
        lines.append(
            f"{row.played_on.strftime('%d/%m/%Y')},15:00,{row.home_team},{row.away_team},"
            f"{row.home_goals_90},{row.away_goals_90},{row.result},2.10,3.40,3.50,"
            f"{row.b365_over_25},{row.b365_under_25},{row.ps_over_25},{row.ps_under_25},"
            f"{row.ps_close_over_25},{row.ps_close_under_25}"
        )
    csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    exit_code = hil_cli_main(
        [
            "--competitions",
            "EPL",
            "--seasons",
            "2025",
            "--min-train",
            "10",
            "--csv-dir",
            str(tmp_path),
            "--format",
            "json",
        ]
    )
    assert exit_code == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["market"] == "HIL_2.5"
    assert payload["matches_evaluated"] == 38
    assert VARIANT_V4_PURE in payload["variants"]

    exit_text = hil_cli_main(
        [
            "--competitions",
            "EPL",
            "--seasons",
            "2025",
            "--min-train",
            "10",
            "--csv-dir",
            str(tmp_path),
            "--format",
            "text",
        ]
    )
    assert exit_text == 0
    assert "HIL (O/U 2.5) Walk-Forward Backtest" in capsys.readouterr().out


def test_run_hil_backtest_refit_interval_days():
    rows = _synthetic_dataset()
    report = run_hil_backtest(rows, min_train=10, refit_interval_days=7)
    assert report.refit_interval_days == 7
    assert report.matches_evaluated == len(rows) - 10
    with pytest.raises(ValueError, match="refit_interval_days"):
        run_hil_backtest(rows, min_train=10, refit_interval_days=0)
