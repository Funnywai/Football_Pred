"use client";

import { useMemo } from "react";
import { useRouter } from "next/navigation";

import {
  asNumber,
  formatKickoff,
  formatNumber,
  formatOdds,
  formatSignedRatioPercent,
  probabilitiesToPercents,
} from "@/lib/format";
import { buildPredictionsTsv } from "@/lib/predictions-export";
import { DayNavigator } from "./day-navigator";
import type { EndpointResult } from "@/lib/api";
import type { Prediction, PredictionDay } from "@/lib/types";

import { CopyTableButton } from "./copy-table-button";
import { DataWarning, EmptyState, MatchCell, Panel, SectionHeader, StatusTag } from "./ui";
import { TableFrame } from "./table-frame";

function fairOddsFromPercent(percent: number | null): string {
  if (percent === null || percent <= 0) return "—";
  return formatOdds(100 / percent);
}

function shortModelLabel(
  rows: Prediction[],
  fallback: string,
): string {
  const version = rows.find((row) => row.model_version?.trim())?.model_version?.trim();
  if (!version) return fallback;
  return version.replace(/^dc-elo-/i, "");
}

function ProbabilityCell({
  probabilities,
}: {
  probabilities: Prediction["probabilities"];
}) {
  const percents = probabilitiesToPercents(probabilities);
  const values = [percents.H, percents.D, percents.A];
  if (values.every((value) => value === null)) {
    return <span className="text-muted">—</span>;
  }
  const total = values.reduce<number>((sum, value) => sum + (value ?? 0), 0);
  const width = (value: number | null) => (total > 0 ? ((value ?? 0) / total) * 100 : 0);

  return (
    <div className="prob">
      <div className="prob__bar" aria-hidden="true">
        <span className="prob__seg prob__seg--h" style={{ width: `${width(percents.H)}%` }} />
        <span className="prob__seg prob__seg--d" style={{ width: `${width(percents.D)}%` }} />
        <span className="prob__seg prob__seg--a" style={{ width: `${width(percents.A)}%` }} />
      </div>
      <div className="prob__values">
        <span>
          <b>H</b> {percents.H === null ? "—" : `${formatNumber(percents.H, 1)}%`}
        </span>
        <span>
          <b>D</b> {percents.D === null ? "—" : `${formatNumber(percents.D, 1)}%`}
        </span>
        <span>
          <b>A</b> {percents.A === null ? "—" : `${formatNumber(percents.A, 1)}%`}
        </span>
      </div>
      <div className="prob__odds" title="Implied fair decimal odds (1 / p)">
        <span>{fairOddsFromPercent(percents.H)}</span>
        <span>{fairOddsFromPercent(percents.D)}</span>
        <span>{fairOddsFromPercent(percents.A)}</span>
      </div>
    </div>
  );
}

function ResultCell({ prediction }: { prediction: Prediction }) {
  const status = (prediction.status ?? "").toLowerCase();
  const finished = status === "finished";
  const live = status === "live";
  const home90 = asNumber(prediction.home_goals_90);
  const away90 = asNumber(prediction.away_goals_90);
  const home = home90 ?? asNumber(prediction.home_goals_final);
  const away = away90 ?? asNumber(prediction.away_goals_final);

  if ((!finished && !live) || home === null || away === null) {
    return <span className="text-muted">—</span>;
  }

  return (
    <span className="result">
      <span className="result__score">
        {home}–{away}
      </span>
      <abbr
        className="result__label"
        title={
          live
            ? "Live score"
            : home90 === null
              ? "After extra time"
              : "Full time"
        }
      >
        {live ? "LIVE" : home90 === null ? "AET" : "FT"}
      </abbr>
    </span>
  );
}

function Triplet({
  values,
  format,
  toneBySign = false,
}: {
  values: Array<string | number | null | undefined>;
  format: (value: string | number | null | undefined) => string;
  toneBySign?: boolean;
}) {
  const labels = ["H", "D", "A"];
  return (
    <div className="triplet">
      {values.map((value, index) => {
        const numeric = asNumber(value);
        const tone =
          toneBySign && numeric !== null
            ? numeric > 0
              ? "text-positive"
              : numeric < 0
                ? "text-negative"
                : "text-muted"
            : "";
        return (
          <span className="triplet__row" key={labels[index]}>
            <span className="triplet__label">{labels[index]}</span>
            <span className={`triplet__value ${tone}`}>{format(value)}</span>
          </span>
        );
      })}
    </div>
  );
}

export function PredictionsSection({
  result,
  v2Result,
  days,
  selectedDay,
}: {
  result: EndpointResult<Prediction[]>;
  v2Result: EndpointResult<Prediction[]>;
  days: PredictionDay[];
  selectedDay: string | null;
}) {
  const router = useRouter();
  const predictions = useMemo(
    () => (Array.isArray(result.data) ? result.data : []),
    [result.data],
  );
  const v2Rows = useMemo(
    () => (Array.isArray(v2Result.data) ? v2Result.data : []),
    [v2Result.data],
  );
  const v2ByMatch = new Map(
    v2Rows
      .filter((row) => Boolean(row.match_id))
      .map((row) => [row.match_id as string, row]),
  );
  const sorted = useMemo(
    () =>
      [...predictions].sort(
        (left, right) =>
          Date.parse(right.kickoff_at ?? "") - Date.parse(left.kickoff_at ?? ""),
      ),
    [predictions],
  );
  const dayIndex = days.findIndex((item) => item.date === selectedDay);
  const currentIndex = dayIndex < 0 ? 0 : dayIndex;
  const visiblePredictions = sorted;
  const primaryLabel = shortModelLabel(predictions, "v4");
  const challengerLabel = shortModelLabel(v2Rows, "v4-pure");
  const copyText =
    visiblePredictions.length > 0 ? buildPredictionsTsv(visiblePredictions) : "";
  const goToDay = (index: number) => {
    const target = days[index];
    if (!target) return;
    router.push(`/?day=${encodeURIComponent(target.date)}#predictions`);
  };
  return (
    <section id="predictions" className="section" aria-labelledby="predictions-title">
      <SectionHeader
        index="02"
        kicker="Model output"
        title="Predictions"
        meta={result.error ? "feed unavailable" : `${visiblePredictions.length} rows · ${days.length} days`}
      />

      {result.error ? (
        <DataWarning
          label="Predictions"
          endpoint="/dashboard/predictions?limit=50"
          error={result.error}
        />
      ) : null}

      {predictions.length === 0 && !result.error ? (
        <EmptyState>No predictions returned. Run the model pipeline to populate this feed.</EmptyState>
      ) : null}

      {predictions.length > 0 ? (
        <Panel
          title="Prediction feed"
          kicker="Newest day first"
          meta={
            <div className="panel__meta-group">
              <span>{visiblePredictions.length} rows · HKT day</span>
              {copyText ? <CopyTableButton text={copyText} label="Copy" /> : null}
            </div>
          }
          bodyClassName="panel__body--flush"
        >
          <div className="prediction-day-nav">
            <DayNavigator
              dayKey={selectedDay}
              dayIndex={currentIndex}
              dayCount={days.length}
              onFirst={() => goToDay(0)}
              onPrevious={() => goToDay(currentIndex + 1)}
              onNext={() => goToDay(currentIndex - 1)}
            />
          </div>
          <TableFrame label="Latest model predictions" wide>
            <table className="table--predictions">
              <caption className="sr-only">
                Latest model predictions with result, probabilities, odds, expected
                value and bet decision
              </caption>
              <thead>
                <tr>
                  <th scope="col">Match</th>
                  <th scope="col">Kickoff (HKT)</th>
                  <th scope="col">Result</th>
                  <th scope="col">{primaryLabel} Prob / 1/p</th>
                  <th scope="col">{challengerLabel} Prob / 1/p</th>
                  <th scope="col">Odds</th>
                  <th scope="col">EV {primaryLabel}</th>
                  <th scope="col">{primaryLabel} Decision</th>
                  <th scope="col">EV {challengerLabel}</th>
                  <th scope="col">{challengerLabel} Decision</th>
                </tr>
              </thead>
              <tbody>
                {visiblePredictions.map((prediction, index) => {
                  const v2 = prediction.match_id
                    ? v2ByMatch.get(prediction.match_id)
                    : undefined;
                  return (
                  <tr key={`${prediction.match_id ?? "match"}-${index}`}>
                    <td>
                      <MatchCell
                        home={prediction.home_team}
                        away={prediction.away_team}
                        competition={prediction.competition}
                        matchId={prediction.match_id}
                      />
                    </td>
                    <td className="cell-time">
                      <time dateTime={prediction.kickoff_at ?? undefined}>
                        {formatKickoff(prediction.kickoff_at)}
                      </time>
                    </td>
                    <td>
                      <ResultCell prediction={prediction} />
                    </td>
                    <td>
                      <ProbabilityCell probabilities={prediction.probabilities} />
                    </td>
                    <td>
                      <ProbabilityCell probabilities={v2?.probabilities} />
                    </td>
                    <td>
                      <Triplet
                        values={[prediction.odds?.H, prediction.odds?.D, prediction.odds?.A]}
                        format={formatOdds}
                      />
                    </td>
                    <td>
                      <Triplet
                        values={[prediction.ev?.H, prediction.ev?.D, prediction.ev?.A]}
                        format={formatSignedRatioPercent}
                        toneBySign
                      />
                    </td>
                    <td>
                      <StatusTag status={prediction.decision_status} />
                    </td>
                    <td>
                      <Triplet
                        values={[v2?.ev?.H, v2?.ev?.D, v2?.ev?.A]}
                        format={formatSignedRatioPercent}
                        toneBySign
                      />
                    </td>
                    <td>
                      {v2 ? <StatusTag status={v2.decision_status} /> : <span className="text-muted">—</span>}
                    </td>
                  </tr>
                  );
                })}
              </tbody>
            </table>
          </TableFrame>
        </Panel>
      ) : null}
    </section>
  );
}
