from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import cast

from packages.adapters.base import AdapterError, MinIntervalRateLimiter
from packages.adapters.football_data_co_uk import (
    LEAGUE_FILE_CODES,
    FootballDataCoUkAdapter,
    HistoricalMatchRow,
)
from packages.backtest.hil import (
    HIL_VARIANTS,
    VARIANT_V4_PURE,
    HilBacktestReport,
    HilBettingMetrics,
    HilSliceMetrics,
    HilVariantReport,
    run_hil_backtest,
)

DEFAULT_COMPETITIONS: tuple[str, ...] = (
    "EPL",
    "LALIGA",
    "BUNDESLIGA",
    "SERIEA",
    "LIGUE1",
)
DEFAULT_SEASONS: tuple[int, ...] = (2021, 2022, 2023, 2024, 2025)


def _dec(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _fmt_num(value: Decimal | None, digits: int = 4) -> str:
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}"


def _fmt_pct(value: Decimal | None, digits: int = 2, signed: bool = False) -> str:
    if value is None:
        return "n/a"
    pct = value * Decimal(100)
    fmt = f"{{:{'+' if signed else ''}.{digits}f}}%"
    return fmt.format(pct)


def _betting_payload(metrics: HilBettingMetrics) -> dict[str, object]:
    return {
        "bookmaker": metrics.bookmaker,
        "matches_with_odds": metrics.matches_with_odds,
        "bets_placed": metrics.bets_placed,
        "over_bets": metrics.over_bets,
        "under_bets": metrics.under_bets,
        "wins": metrics.wins,
        "hit_rate": _dec(metrics.hit_rate),
        "flat_roi": _dec(metrics.flat_roi),
        "flat_roi_ci_95": (
            [_dec(metrics.flat_roi_ci_95[0]), _dec(metrics.flat_roi_ci_95[1])]
            if metrics.flat_roi_ci_95 is not None
            else None
        ),
        "kelly_roi": _dec(metrics.kelly_roi),
        "max_drawdown": _dec(metrics.max_drawdown),
        "mean_fair_clv": _dec(metrics.mean_fair_clv),
        "mean_raw_clv": _dec(metrics.mean_raw_clv),
        "clv_sample_count": metrics.clv_sample_count,
        "mean_opening_overround": _dec(metrics.mean_opening_overround),
    }


def _slice_payload(metrics: HilSliceMetrics) -> dict[str, object]:
    return {
        "slice_name": metrics.slice_name,
        "matches_evaluated": metrics.matches_evaluated,
        "actual_over_rate": _dec(metrics.actual_over_rate),
        "pred_over_mean": _dec(metrics.pred_over_mean),
        "brier_model": _dec(metrics.brier_model),
        "log_loss_model": _dec(metrics.log_loss_model),
        "matches_with_b365_open": metrics.matches_with_b365_open,
        "brier_b365_open": _dec(metrics.brier_b365_open),
        "log_loss_b365_open": _dec(metrics.log_loss_b365_open),
        "matches_with_ps_open": metrics.matches_with_ps_open,
        "brier_ps_open": _dec(metrics.brier_ps_open),
        "log_loss_ps_open": _dec(metrics.log_loss_ps_open),
        "matches_with_close": metrics.matches_with_close,
        "brier_close": _dec(metrics.brier_close),
        "log_loss_close": _dec(metrics.log_loss_close),
        "calibration": [
            {
                "bin": bin_row.bin_index,
                "count": bin_row.count,
                "positives": bin_row.positives,
                "predicted_mean": str(bin_row.predicted_mean),
                "observed_rate": str(bin_row.observed_rate),
            }
            for bin_row in metrics.calibration
        ],
        "betting": {
            "B365": _betting_payload(metrics.betting_b365),
            "PS": _betting_payload(metrics.betting_ps),
        },
    }


def _variant_payload(report: HilVariantReport) -> dict[str, object]:
    return {
        "variant": report.variant,
        "overall": _slice_payload(report.overall),
        "validation": _slice_payload(report.validation),
        "holdout": _slice_payload(report.holdout),
        "by_competition": {
            code: _slice_payload(metrics)
            for code, metrics in report.by_competition.items()
        },
    }


def _report_payload(
    report: HilBacktestReport,
    *,
    competitions: Sequence[str],
    seasons: Sequence[int],
    source: str,
) -> dict[str, object]:
    return {
        "market": "HIL_2.5",
        "source": source,
        "competitions": list(competitions),
        "seasons": list(seasons),
        "min_train": report.min_train,
        "refit_interval_days": report.refit_interval_days,
        "validation_season": report.validation_season,
        "holdout_season": report.holdout_season,
        "matches_total": report.matches_total,
        "matches_evaluated": report.matches_evaluated,
        "matches_skipped": report.matches_skipped,
        "variants": {
            name: _variant_payload(report.variants[name])
            for name in HIL_VARIANTS
            if name in report.variants
        },
    }


def _find_csv(csv_dir: Path, file_code: str, season: int, single_season: bool) -> Path | None:
    candidates = [
        csv_dir / f"{file_code}_{season}.csv",
        csv_dir / f"{file_code}-{season}.csv",
    ]
    if single_season:
        candidates.append(csv_dir / f"{file_code}.csv")
    return next((candidate for candidate in candidates if candidate.exists()), None)


def _load_rows(
    competitions: Sequence[str],
    seasons: Sequence[int],
    *,
    csv_dir: Path | None,
    cache_dir: Path | None,
    request_interval: float,
) -> tuple[list[HistoricalMatchRow], str]:
    rows: list[HistoricalMatchRow] = []
    for competition in competitions:
        if competition not in LEAGUE_FILE_CODES:
            raise AdapterError(f"unsupported competition {competition!r}")

    if csv_dir is not None:
        for competition in competitions:
            file_code = LEAGUE_FILE_CODES[competition]
            for season in seasons:
                path = _find_csv(csv_dir, file_code, season, len(seasons) == 1)
                if path is None:
                    raise FileNotFoundError(f"missing {file_code}_{season}.csv in {csv_dir}")
                rows.extend(
                    FootballDataCoUkAdapter.parse_csv(
                        path.read_text(encoding="utf-8-sig"),
                        competition,
                        season,
                    )
                )
        return rows, f"local csv dir {csv_dir}"

    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)

    with FootballDataCoUkAdapter(limiter=MinIntervalRateLimiter(request_interval)) as adapter:
        for competition in competitions:
            file_code = LEAGUE_FILE_CODES[competition]
            for season in seasons:
                cached = (
                    cache_dir / f"{file_code}_{season}.csv"
                    if cache_dir is not None
                    else None
                )
                if cached is not None and cached.exists():
                    raw_text = cached.read_text(encoding="utf-8-sig")
                else:
                    fetched = adapter.fetch_league_csv(competition, season)
                    raw_text = fetched.raw_text
                    if cached is not None:
                        cached.write_text(raw_text, encoding="utf-8")
                rows.extend(
                    FootballDataCoUkAdapter.parse_csv(raw_text, competition, season)
                )
    return rows, "football-data.co.uk"


def _format_ci(ci: tuple[Decimal, Decimal] | None) -> str:
    if ci is None:
        return "n/a"
    return f"[{_fmt_pct(ci[0], signed=True)}, {_fmt_pct(ci[1], signed=True)}]"


def _print_prob_row(label: str, s: HilSliceMetrics) -> None:
    print(
        f"{label:<24} | {s.matches_evaluated:>5} | "
        f"{_fmt_pct(s.actual_over_rate):>7} / {_fmt_pct(s.pred_over_mean):>7} | "
        f"{_fmt_num(s.brier_model)} / {_fmt_num(s.brier_ps_open)} / {_fmt_num(s.brier_close)} | "
        f"{_fmt_num(s.log_loss_model)} / {_fmt_num(s.log_loss_ps_open)} / {_fmt_num(s.log_loss_close)}"
    )


def _print_bet_row(label: str, b: HilBettingMetrics) -> None:
    print(
        f"{label:<28} | {b.bets_placed:>4} ({b.over_bets:>3}O/{b.under_bets:>3}U) | "
        f"{_fmt_pct(b.hit_rate):>6} | "
        f"{_fmt_pct(b.flat_roi, signed=True):>7} {_format_ci(b.flat_roi_ci_95):<19} | "
        f"{_fmt_pct(b.kelly_roi, signed=True):>7} | "
        f"{_fmt_pct(b.max_drawdown):>6} | "
        f"{_fmt_pct(b.mean_fair_clv, signed=True):>7} | "
        f"{_fmt_pct(b.mean_raw_clv, signed=True):>7} | "
        f"{_fmt_pct(b.mean_opening_overround):>6}"
    )


def _print_text_report(
    report: HilBacktestReport,
    *,
    competitions: Sequence[str],
    seasons: Sequence[int],
    source: str,
) -> None:
    print("=== HIL (O/U 2.5) Walk-Forward Backtest ===")
    print(f"Source: {source}")
    print(f"Competitions: {', '.join(competitions)}")
    print(f"Seasons: {', '.join(str(s) for s in seasons)} (val={report.validation_season}, holdout={report.holdout_season})")
    print(
        f"Matches: total={report.matches_total}, evaluated={report.matches_evaluated}, "
        f"skipped={report.matches_skipped} (min_train={report.min_train}, refit_days={report.refit_interval_days})"
    )

    print("\n--- Probabilistic Accuracy (Model / PS Open / Close) ---")
    print(
        f"{'Variant / Slice':<24} | {'N':>5} | {'Act% / Pred%':>17} | "
        f"{'Brier (M / PS / Cls)':<24} | {'LogLoss (M / PS / Cls)'}"
    )
    print("-" * 108)
    for variant_name in HIL_VARIANTS:
        vr = report.variants[variant_name]
        _print_prob_row(f"{variant_name} [all]", vr.overall)
        _print_prob_row(f"{variant_name} [val]", vr.validation)
        _print_prob_row(f"{variant_name} [hold]", vr.holdout)

    print("\n--- Betting Simulation (g3 gates, O/U 2.5) ---")
    print(
        f"{'Variant / Book / Slice':<28} | {'Bets (O/U)':>15} | {'Hit%':>6} | "
        f"{'Flat ROI & 95% CI':<27} | {'Kelly':>7} | {'MDD':>6} | "
        f"{'FairCLV':>7} | {'RawCLV':>7} | {'Vig':>6}"
    )
    print("-" * 136)
    for variant_name in HIL_VARIANTS:
        vr = report.variants[variant_name]
        for slice_label, sl in (
            ("all", vr.overall),
            ("val", vr.validation),
            ("hold", vr.holdout),
        ):
            _print_bet_row(f"{variant_name} B365 [{slice_label}]", sl.betting_b365)
            _print_bet_row(f"{variant_name} PS [{slice_label}]", sl.betting_ps)

    primary = report.variants.get(VARIANT_V4_PURE)
    if primary is not None and primary.by_competition:
        print(f"\n--- Per-Competition Breakdown ({VARIANT_V4_PURE}) ---")
        print(
            f"{'Competition':<12} | {'N':>5} | {'Act% / Pred%':>17} | "
            f"{'Brier (M / PS / Cls)':<24} | {'PS Bets':>7} | {'PS Flat ROI':>11} | {'FairCLV':>7}"
        )
        print("-" * 100)
        for code, sl in primary.by_competition.items():
            ps = sl.betting_ps
            print(
                f"{code:<12} | {sl.matches_evaluated:>5} | "
                f"{_fmt_pct(sl.actual_over_rate):>7} / {_fmt_pct(sl.pred_over_mean):>7} | "
                f"{_fmt_num(sl.brier_model)} / {_fmt_num(sl.brier_ps_open)} / {_fmt_num(sl.brier_close)} | "
                f"{ps.bets_placed:>7} | {_fmt_pct(ps.flat_roi, signed=True):>11} | "
                f"{_fmt_pct(ps.mean_fair_clv, signed=True):>7}"
            )

        if primary.overall.calibration:
            print(f"\n--- Calibration Bins ({VARIANT_V4_PURE}, Over 2.5) ---")
            print(f"{'Bin':>3} | {'Count':>5} | {'Hits':>5} | {'Pred Mean':>9} | {'Observed':>9}")
            print("-" * 44)
            for b in primary.overall.calibration:
                print(
                    f"{b.bin_index:>3} | {b.count:>5} | {b.positives:>5} | "
                    f"{_fmt_pct(b.predicted_mean):>9} | {_fmt_pct(b.observed_rate):>9}"
                )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Leakage-safe walk-forward HIL (O/U 2.5) evaluation for dc-elo-v4."
    )
    _ = parser.add_argument(
        "--competitions",
        nargs="+",
        default=list(DEFAULT_COMPETITIONS),
    )
    _ = parser.add_argument(
        "--seasons",
        type=int,
        nargs="+",
        default=list(DEFAULT_SEASONS),
    )
    _ = parser.add_argument("--min-train", type=int, default=50)
    _ = parser.add_argument(
        "--refit-days",
        type=int,
        default=7,
        help="Minimum days between GLM refits during walk-forward (1 = every matchday).",
    )
    _ = parser.add_argument("--validation-season", type=int, default=2024)
    _ = parser.add_argument("--holdout-season", type=int, default=2025)
    _ = parser.add_argument(
        "--csv-dir",
        type=Path,
        default=None,
        help="Local directory containing <FILE_CODE>_<season>.csv files.",
    )
    _ = parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Optional directory to cache downloaded football-data.co.uk CSVs.",
    )
    _ = parser.add_argument(
        "--request-interval",
        type=float,
        default=1.0,
        help="Minimum seconds between HTTP fetches when downloading uncached CSVs.",
    )
    _ = parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
    )
    args = parser.parse_args(argv)

    competitions = [code.upper() for code in cast(list[str], args.competitions)]
    seasons = cast(list[int], args.seasons)
    min_train = cast(int, args.min_train)
    refit_days = cast(int, args.refit_days)
    validation_season = cast(int, args.validation_season)
    holdout_season = cast(int, args.holdout_season)
    csv_dir = cast(Path | None, args.csv_dir)
    cache_dir = cast(Path | None, args.cache_dir)
    request_interval = cast(float, args.request_interval)
    output_format = cast(str, args.format)

    if min_train < 0:
        parser.error("--min-train must be non-negative")
    if refit_days < 1:
        parser.error("--refit-days must be at least 1")
    if request_interval < 0:
        parser.error("--request-interval must be non-negative")

    try:
        rows, source = _load_rows(
            competitions,
            seasons,
            csv_dir=csv_dir,
            cache_dir=cache_dir,
            request_interval=request_interval,
        )
    except (AdapterError, OSError) as exc:
        print(f"hil_backtest: unable to load CSVs: {exc}", file=sys.stderr)
        return 1

    report = run_hil_backtest(
        rows,
        min_train=min_train,
        refit_interval_days=refit_days,
        validation_season=validation_season,
        holdout_season=holdout_season,
    )
    if output_format == "json":
        payload = _report_payload(
            report,
            competitions=competitions,
            seasons=seasons,
            source=source,
        )
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        _print_text_report(
            report,
            competitions=competitions,
            seasons=seasons,
            source=source,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
