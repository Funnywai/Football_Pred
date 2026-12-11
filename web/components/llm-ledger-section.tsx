"use client";

import { useMemo, useState } from "react";

import type { EndpointResult } from "@/lib/api";
import {
  asNumber,
  formatDateTime,
  formatFixed,
  formatKickoff,
  formatMoney,
  formatNumber,
  formatOdds,
  formatSignedMoney,
  formatSignedRatioPercent,
  hktDateKey,
  profitTone,
  statusTone,
} from "@/lib/format";
import type { LlmLedger } from "@/lib/llm-types";
import type { Bet, Equity } from "@/lib/types";

import { DayNavigator } from "./day-navigator";
import { EquityChart } from "./equity-chart";
import { TableFrame } from "./table-frame";
import {
  DataWarning,
  EmptyState,
  MatchCell,
  Panel,
  SectionHeader,
  StatusTag,
} from "./ui";

const PAGE_SIZE = 10;

function isOpen(status: string | null | undefined): boolean {
  return statusTone(status) === "accent";
}

function MatchResult({ bet }: { bet: Bet }) {
  const status = (bet.match_status ?? "").toLowerCase();
  const settled = Boolean(bet.settled_at);
  const finished = status === "finished" || settled;
  const live = status === "live" && !settled;
  const home90 = asNumber(bet.home_goals_90);
  const away90 = asNumber(bet.away_goals_90);
  const home = home90 ?? asNumber(bet.home_goals_final);
  const away = away90 ?? asNumber(bet.away_goals_final);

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

function isSettled(bet: Bet): boolean {
  const status = (bet.status ?? "").toLowerCase();
  return Boolean(bet.settled_at) || ["won", "win", "lost", "loss", "void", "push", "settled"].includes(status);
}

function summarize(bets: Bet[]) {
  return {
    staked: bets.reduce((total, bet) => total + (asNumber(bet.stake) ?? 0), 0),
    profit: bets.reduce((total, bet) => total + (asNumber(bet.profit) ?? 0), 0),
    open: bets.filter((bet) => isOpen(bet.status)).length,
    settled: bets.filter(isSettled).length,
  };
}

function formatBetSelection(bet: Bet): string {
  const selection = bet.selection?.trim();
  if (!selection) return "—";
  if ((bet.market ?? "").toUpperCase() === "HIL") {
    if (selection.toUpperCase() === "H") return "大 (H)";
    if (selection.toUpperCase() === "L") return "細 (L)";
  }
  return selection;
}

function LaneLedgerSummary({
  tag,
  secondary = false,
  bets,
  unavailable,
  currency,
}: {
  tag: string;
  secondary?: boolean;
  bets: Bet[];
  unavailable: boolean;
  currency: string;
}) {
  const summary = summarize(bets);
  const netTone = profitTone(summary.profit);
  return (
    <div
      className="ledger-summary ledger-summary--lane"
      role="group"
      aria-label={`${tag} ledger totals`}
    >
      <span className={secondary ? "lane-tag lane-tag--v2" : "lane-tag"}>
        {tag}
      </span>
      <div className="ledger-summary__item">
        <span>Stake in window</span>
        <b>{unavailable || bets.length === 0 ? "—" : formatMoney(summary.staked, currency)}</b>
      </div>
      <div className="ledger-summary__item">
        <span>Realised P/L</span>
        <b className={`text-${netTone}`}>
          {unavailable || bets.length === 0 ? "—" : formatSignedMoney(summary.profit, currency)}
        </b>
      </div>
      <div className="ledger-summary__item">
        <span>Open</span>
        <b>{unavailable ? "—" : formatNumber(summary.open)}</b>
      </div>
      <div className="ledger-summary__item">
        <span>Settled</span>
        <b>{unavailable ? "—" : formatNumber(summary.settled)}</b>
      </div>
    </div>
  );
}

export function LlmLedgerSection({
  ledger,
  hilLedger = null,
  betsResult,
  equityResult,
  hilBetsResult,
  hilEquityResult,
}: {
  ledger: LlmLedger | null;
  hilLedger?: LlmLedger | null;
  betsResult: EndpointResult<Bet[]>;
  equityResult: EndpointResult<Equity>;
  hilBetsResult?: EndpointResult<Bet[]>;
  hilEquityResult?: EndpointResult<Equity>;
}) {
  const hadBets = useMemo(
    () =>
      (Array.isArray(betsResult.data) ? betsResult.data : []).map((bet) => ({
        ...bet,
        lane: bet.lane ?? "llm",
      })),
    [betsResult.data],
  );
  const rawHilBets = hilBetsResult?.data;
  const hilBets = useMemo(
    () =>
      (Array.isArray(rawHilBets) ? rawHilBets : []).map((bet) => ({
        ...bet,
        lane: bet.lane ?? "llm-hil",
      })),
    [rawHilBets],
  );
  const bets = useMemo(() => [...hadBets, ...hilBets], [hadBets, hilBets]);
  const equity = equityResult.data;
  const hilEquity = hilEquityResult?.data ?? null;
  const currency =
    ledger?.currency?.trim() || hilLedger?.currency?.trim() || "HKD";
  const [query, setQuery] = useState("");
  const [laneFilter, setLaneFilter] = useState<"all" | "llm" | "llm-hil">("all");
  const [dayIndex, setDayIndex] = useState(0);

  const laneFiltered = useMemo(
    () =>
      laneFilter === "all"
        ? bets
        : bets.filter((bet) => (bet.lane ?? "llm") === laneFilter),
    [bets, laneFilter],
  );

  const sorted = useMemo(
    () =>
      [...laneFiltered].sort((left, right) =>
        (right.placed_at ?? "").localeCompare(left.placed_at ?? ""),
      ),
    [laneFiltered],
  );
  const dayKeys = useMemo(
    () =>
      Array.from(
        new Set(
          sorted
            .map((bet) => hktDateKey(bet.placed_at ?? bet.kickoff_at))
            .filter((key): key is string => Boolean(key)),
        ),
      ).sort((left, right) => right.localeCompare(left)),
    [sorted],
  );
  const selectedDay = dayKeys[dayIndex] ?? null;
  const dayBets = useMemo(
    () =>
      sorted.filter(
        (bet) => hktDateKey(bet.placed_at ?? bet.kickoff_at) === selectedDay,
      ),
    [sorted, selectedDay],
  );
  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    if (!needle) return dayBets;
    return dayBets.filter((bet) =>
      [
        bet.home_team,
        bet.away_team,
        bet.competition,
        bet.market,
        bet.selection,
        bet.line_key,
        bet.status,
        bet.model_version,
        bet.lane,
      ]
        .filter(Boolean)
        .some((value) => String(value).toLowerCase().includes(needle)),
    );
  }, [dayBets, query]);
  const visibleBets = filtered.slice(0, PAGE_SIZE);
  const observations = Array.isArray(equity?.points)
    ? equity.points.filter((point) => point.t).length
    : 0;
  const hilObservations = Array.isArray(hilEquity?.points)
    ? hilEquity.points.filter((point) => point.t).length
    : 0;
  const totalObservations = observations + hilObservations;
  const equityError = Boolean(equityResult.error && hilEquityResult?.error);

  return (
    <section id="llm-paper-ledger" className="section" aria-labelledby="llm-paper-ledger-title">
      <SectionHeader
        index="03"
        kicker="Separate paper accounts"
        title="Paper Ledger"
        meta={
          betsResult.error || equityResult.error || hilBetsResult?.error
            ? "ledger partially unavailable"
            : `${hadBets.length} HAD · ${hilBets.length} HIL`
        }
      />

      {betsResult.error ? (
        <DataWarning label="LLM HAD bets" endpoint="/llm/bets" error={betsResult.error} />
      ) : null}
      {hilBetsResult?.error ? (
        <DataWarning
          label="LLM HIL bets"
          endpoint="/llm/bets?lane=llm-hil"
          error={hilBetsResult.error}
        />
      ) : null}
      {equityResult.error ? (
        <DataWarning label="LLM HAD equity" endpoint="/llm/equity" error={equityResult.error} />
      ) : null}

      <Panel
        title="Equity curve"
        kicker="LLM HAD & HIL bankroll over time"
        meta={
          equityError
            ? "equity unavailable"
            : totalObservations > 0
              ? `${observations} HAD · ${hilObservations} HIL settled`
              : "no settled observations"
        }
      >
        <EquityChart
          equity={observations > 0 ? equity : null}
          challengerEquity={hilObservations > 0 ? hilEquity : null}
          currency={currency}
          unavailable={equityError}
          primaryLabel="LLM HAD"
          secondaryLabel="LLM HIL"
        />
      </Panel>

      <div className="ledger-summary-stack" role="group" aria-label="LLM ledger totals by lane">
        <LaneLedgerSummary
          tag="HAD"
          bets={hadBets}
          unavailable={Boolean(betsResult.error)}
          currency={currency}
        />
        <LaneLedgerSummary
          tag="HIL"
          secondary
          bets={hilBets}
          unavailable={Boolean(hilBetsResult?.error)}
          currency={currency}
        />
      </div>

      <Panel
        title="Bet ledger"
        kicker="LLM HAD & HIL paper bets"
        meta={`${visibleBets.length} / ${dayBets.length} rows · ${PAGE_SIZE} max`}
        bodyClassName="panel__body--flush"
      >
        <div className="ledger-toolbar llm-runs-toolbar">
          <label className="ledger-search">
            <span className="ledger-search__label">Search ledger</span>
            <input
              className="ledger-search__input"
              type="search"
              value={query}
              onChange={(event) => {
                setQuery(event.target.value);
                setDayIndex(0);
              }}
              placeholder="Team, market, pick, status or model"
            />
          </label>
          <div className="llm-filter">
            <span className="llm-filter__label">Lane</span>
            <div className="llm-filter__chips" role="group" aria-label="Filter bets by lane">
              {(
                [
                  { id: "all", label: "All" },
                  { id: "llm", label: "HAD" },
                  { id: "llm-hil", label: "HIL" },
                ] as const
              ).map((option) => (
                <button
                  key={option.id}
                  type="button"
                  className={
                    laneFilter === option.id
                      ? "llm-filter__chip llm-filter__chip--active"
                      : "llm-filter__chip"
                  }
                  aria-pressed={laneFilter === option.id}
                  onClick={() => {
                    setLaneFilter(option.id);
                    setDayIndex(0);
                  }}
                >
                  {option.label}
                </button>
              ))}
            </div>
          </div>
          <DayNavigator
            dayKey={selectedDay}
            dayIndex={dayIndex}
            dayCount={dayKeys.length}
            onFirst={() => setDayIndex(0)}
            onPrevious={() =>
              setDayIndex((current) => Math.min(dayKeys.length - 1, current + 1))
            }
            onNext={() => setDayIndex((current) => Math.max(0, current - 1))}
          />
        </div>

        {visibleBets.length === 0 ? (
          <EmptyState>
            {betsResult.error && hilBetsResult?.error
              ? "LLM bet rows could not be loaded."
              : query.trim() || laneFilter !== "all"
                ? "No LLM bets match this filter."
                : "No LLM paper bets have been placed yet."}
          </EmptyState>
        ) : (
          <TableFrame label="LLM paper bet ledger" wide>
            <table className="table--bets llm-bets-table">
              <caption className="sr-only">
                LLM HAD and HIL paper bet ledger including stake, settlement profit,
                closing-line value and Brier score
              </caption>
              <thead>
                <tr>
                  <th scope="col">Placed (HKT)</th>
                  <th scope="col">Match</th>
                  <th scope="col">Market / selection</th>
                  <th scope="col">Result</th>
                  <th scope="col" className="num">Odds</th>
                  <th scope="col" className="num">Stake</th>
                  <th scope="col">Status</th>
                  <th scope="col" className="num">P/L</th>
                  <th scope="col" className="num">CLV</th>
                  <th scope="col" className="num">Brier</th>
                  <th scope="col">Model</th>
                </tr>
              </thead>
              <tbody>
                {visibleBets.map((bet) => {
                  const profit = asNumber(bet.profit);
                  const tone = profitTone(profit);
                  return (
                    <tr key={bet.bet_id ?? `${bet.match_id}-${bet.market}-${bet.placed_at}`}>
                      <td className="cell-time">
                        <time dateTime={bet.placed_at ?? undefined}>
                          {formatDateTime(bet.placed_at)}
                        </time>
                        {bet.settled_at ? (
                          <span className="subline">settled {formatDateTime(bet.settled_at)}</span>
                        ) : null}
                      </td>
                      <td>
                        <MatchCell
                          home={bet.home_team}
                          away={bet.away_team}
                          competition={bet.competition}
                          matchId={bet.match_id}
                        />
                        <span className="subline">
                          <time dateTime={bet.kickoff_at ?? undefined}>
                            kickoff {formatKickoff(bet.kickoff_at)}
                          </time>
                        </span>
                      </td>
                      <td>
                        <span className="selection">
                          <span className="selection__market">{bet.market ?? "—"}</span>
                          <span className="selection__pick">{formatBetSelection(bet)}</span>
                        </span>
                        {bet.line_key ? <span className="subline mono">{bet.line_key}</span> : null}
                      </td>
                      <td>
                        <MatchResult bet={bet} />
                      </td>
                      <td className="num">{formatOdds(bet.odds)}</td>
                      <td className="num">{formatMoney(bet.stake, currency)}</td>
                      <td>
                        <StatusTag status={bet.status} />
                      </td>
                      <td className={`num text-${tone}`}>
                        {profit === null ? "—" : formatSignedMoney(profit, currency)}
                        {bet.payout !== null && bet.payout !== undefined ? (
                          <span className="subline">payout {formatMoney(bet.payout, currency)}</span>
                        ) : null}
                      </td>
                      <td className="num">{formatSignedRatioPercent(bet.clv)}</td>
                      <td className="num">{formatFixed(bet.brier, 3)}</td>
                      <td>
                        <span className="mono cell-model">{bet.model_version ?? "—"}</span>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </TableFrame>
        )}
      </Panel>
    </section>
  );
}
