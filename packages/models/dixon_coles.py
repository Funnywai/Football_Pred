from __future__ import annotations

import math
import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from types import MappingProxyType

from sqlalchemy import select
from sqlalchemy.orm import Session

from packages.db.models import EvidenceRecord, Match, Team
from packages.domain.enums import MarketType, MatchStatus, Side
from packages.ingest.aliases import canonical_team_slug
from packages.models.poisson import TAIL_MASS_TOLERANCE, HadPrediction
from packages.payoff.returns import ReturnOutcome, settle_return
from packages.shared.time import ensure_utc

V3_MODEL_VERSION = "dc-elo-v3"
V3_PURE_MODEL_VERSION = "dc-elo-v3-pure"
V4_MODEL_VERSION = "dc-elo-v4"
V4_PURE_MODEL_VERSION = "dc-elo-v4-pure"
V5_MODEL_VERSION = "dc-elo-v5"
V5_PURE_MODEL_VERSION = "dc-elo-v5-pure"
DEFAULT_HALF_LIFE_DAYS = 180.0
DEFAULT_L2_PENALTY = 0.25
V5_L2_PENALTY = 2.5
DEFAULT_COMP_L2_PENALTY = 15.0
DEFAULT_RHO = -0.06
DEFAULT_ELO_INITIAL = 1500.0
DEFAULT_ELO_K = 20.0
DEFAULT_ELO_HOME_ADVANTAGE = 60.0
DEFAULT_SEASONAL_ELO_REVERSION = 0.25
DEFAULT_K_ELO = 0.15
V5_K_ELO = 0.05
DEFAULT_K_REST = 0.015
DEFAULT_XG_WEIGHT = 0.30
DEFAULT_MAX_STAT_WEIGHT = 0.50
V5_MAX_STAT_WEIGHT = 0.55
DEFAULT_STAT_PRIOR_MATCHES = 8.0
V5_STAT_PRIOR_MATCHES = 6.0
V5_SECONDARY_MARKET_WEIGHT = 0.65
DEFAULT_MAX_GOALS = 10

_HAD_SIDES: tuple[Side, Side, Side] = (Side.H, Side.D, Side.A)
_PROBABILITY_TOLERANCE = Decimal("1e-9")
_MIN_PROB = 1e-6
_ZERO = Decimal(0)


@dataclass(frozen=True)
class DcGlmRatings:
    """Cross-competition time-decayed Poisson GLM + margin-adjusted Elo ratings."""

    mu: float
    home_advantage: float
    attack: Mapping[uuid.UUID, float]
    defense: Mapping[uuid.UUID, float]
    effective_matches: Mapping[uuid.UUID, float]
    elo: Mapping[uuid.UUID, float]
    match_count: int
    model_version: str = V3_MODEL_VERSION
    comp_mu_offset: Mapping[uuid.UUID, float] = MappingProxyType({})
    comp_home_adv_offset: Mapping[uuid.UUID, float] = MappingProxyType({})
    last_match_at: Mapping[uuid.UUID, datetime] = MappingProxyType({})

    def team_attack(self, team_id: uuid.UUID) -> float:
        return self.attack.get(team_id, 0.0)

    def team_defense(self, team_id: uuid.UUID) -> float:
        return self.defense.get(team_id, 0.0)

    def team_effective_matches(self, team_id: uuid.UUID) -> float:
        return self.effective_matches.get(team_id, 0.0)

    def team_elo(self, team_id: uuid.UUID, initial: float = DEFAULT_ELO_INITIAL) -> float:
        return self.elo.get(team_id, initial)

    def competition_mu(self, competition_id: uuid.UUID | None) -> float:
        if competition_id is None:
            return self.mu
        return self.mu + self.comp_mu_offset.get(competition_id, 0.0)

    def competition_home_advantage(self, competition_id: uuid.UUID | None) -> float:
        if competition_id is None:
            return self.home_advantage
        return self.home_advantage + self.comp_home_adv_offset.get(competition_id, 0.0)

    def team_rest_days(
        self, team_id: uuid.UUID, kickoff_at: datetime
    ) -> float | None:
        previous = self.last_match_at.get(team_id)
        if previous is None:
            return None
        delta_days = (ensure_utc(kickoff_at) - ensure_utc(previous)).total_seconds() / 86400.0
        if delta_days <= 0.0:
            return None
        return min(14.0, max(2.0, delta_days))


@dataclass(frozen=True, slots=True)
class DcMatchObservation:
    """In-memory match record for DB-free DC-GLM + Elo fitting."""

    competition_id: uuid.UUID
    season: str
    home_team_id: uuid.UUID
    away_team_id: uuid.UUID
    home_goals_90: int
    away_goals_90: int
    kickoff_at: datetime


@dataclass(frozen=True)
class DcEloPrediction:
    """Detailed output of dc-elo-v3 prediction including anchoring metadata."""

    prediction: HadPrediction
    min_effective_matches: Decimal
    stat_weight: Decimal
    pure_probabilities: Mapping[Side, Decimal]
    market_probabilities: Mapping[Side, Decimal] | None


def _power_devig_probs(invs: Sequence[float]) -> list[Decimal] | None:
    if sum(invs) <= 1.0:
        raw_probs = list(invs)
    else:
        lo = 1.0
        hi = 5.0
        while hi < 50.0 and sum(x**hi for x in invs) > 1.0:
            hi = min(50.0, hi * 2.0)
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            if sum(x**mid for x in invs) > 1.0:
                lo = mid
            else:
                hi = mid
        k = 0.5 * (lo + hi)
        raw_probs = [max(1e-12, x**k) for x in invs]

    decimal_probs = [Decimal(str(p)) for p in raw_probs]
    total = sum(decimal_probs, _ZERO)
    if not total.is_finite() or total <= _ZERO:
        return None
    normalized = [prob / total for prob in decimal_probs]
    if abs(sum(normalized, _ZERO) - Decimal(1)) > _PROBABILITY_TOLERANCE:
        return None
    return normalized


def power_devig(odds: Mapping[Side, Decimal]) -> dict[Side, Decimal] | None:
    """Compute power-method de-vigged probabilities to correct favorite-longshot bias."""
    if set(odds) != set(_HAD_SIDES):
        return None
    invs: list[float] = []
    for side in _HAD_SIDES:
        value = odds[side]
        if not value.is_finite() or value <= Decimal(1):
            return None
        invs.append(1.0 / float(value))
    normalized = _power_devig_probs(invs)
    if normalized is None:
        return None
    return {side: prob for side, prob in zip(_HAD_SIDES, normalized, strict=True)}


def _extract_valid_had_invs(odds: Mapping[Side, Decimal]) -> list[float] | None:
    if set(odds) != set(_HAD_SIDES):
        return None
    invs: list[float] = []
    for side in _HAD_SIDES:
        value = odds[side]
        if not value.is_finite() or value <= Decimal(1):
            return None
        invs.append(1.0 / float(value))
    return invs


def _normalize_float_had(values: Sequence[float]) -> dict[Side, Decimal] | None:
    decimal_probs = [Decimal(str(max(1e-12, p))) for p in values]
    total = sum(decimal_probs, _ZERO)
    if not total.is_finite() or total <= _ZERO:
        return None
    normalized = [prob / total for prob in decimal_probs]
    if abs(sum(normalized, _ZERO) - Decimal(1)) > _PROBABILITY_TOLERANCE:
        return None
    return {side: prob for side, prob in zip(_HAD_SIDES, normalized, strict=True)}


def _shin_devig_floats(invs: Sequence[float]) -> list[float]:
    total = sum(invs)
    if total <= 1.0:
        return [x / total for x in invs]

    def probs_for(z: float) -> list[float]:
        denom = 2.0 * (1.0 - z)
        return [
            (math.sqrt(max(0.0, z * z + 4.0 * (1.0 - z) * (inv * inv) / total)) - z) / denom
            for inv in invs
        ]

    lo, hi = 0.0, 0.5
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if sum(probs_for(mid)) > 1.0:
            lo = mid
        else:
            hi = mid
    solved = probs_for(0.5 * (lo + hi))
    norm = sum(solved)
    return [p / norm for p in solved]


def shin_devig(odds: Mapping[Side, Decimal]) -> dict[Side, Decimal] | None:
    """Compute Shin (1993) margin-removed HAD probabilities."""
    invs = _extract_valid_had_invs(odds)
    if invs is None:
        return None
    return _normalize_float_had(_shin_devig_floats(invs))


def adaptive_devig(odds: Mapping[Side, Decimal]) -> dict[Side, Decimal] | None:
    """Compute overround-aware de-vigged HAD probabilities.

    At low bookmaker margins (<= 6%), matches Shin's method closely; at high
    monopoly overrounds (e.g., HKJC ~13%), blends smoothly toward proportional
    removal to avoid over-sharpening favorites and suppressing underdogs.
    """
    invs = _extract_valid_had_invs(odds)
    if invs is None:
        return None
    total = sum(invs)
    overround = total - 1.0
    p_shin = _shin_devig_floats(invs)
    p_prop = [x / total for x in invs]
    alpha = min(1.0, max(0.0, (overround - 0.06) / 0.06)) * 0.65
    blended = [(1.0 - alpha) * s + alpha * p for s, p in zip(p_shin, p_prop, strict=True)]
    return _normalize_float_had(blended)


def power_devig_two_way(
    first_odds: Decimal, second_odds: Decimal
) -> tuple[Decimal, Decimal] | None:
    """Compute power-method de-vigged probabilities for a 2-way market (HDC/HIL)."""
    if (
        not first_odds.is_finite()
        or first_odds <= Decimal(1)
        or not second_odds.is_finite()
        or second_odds <= Decimal(1)
    ):
        return None
    normalized = _power_devig_probs([1.0 / float(first_odds), 1.0 / float(second_odds)])
    if normalized is None or len(normalized) != 2:
        return None
    return normalized[0], normalized[1]


def _fit_dc_glm_core(
    observations: Sequence[DcMatchObservation],
    *,
    as_of_utc: datetime,
    half_life_days: float,
    l2_penalty: float,
    comp_l2_penalty: float,
    elo_k: float,
    elo_home_advantage: float,
    elo_initial: float,
    seasonal_reversion: float,
    fit_competition_offsets: bool,
    model_version: str,
    iterations: int,
) -> DcGlmRatings:
    if not observations:
        return DcGlmRatings(
            mu=math.log(1.15),
            home_advantage=math.log(1.35 / 1.15),
            attack=MappingProxyType({}),
            defense=MappingProxyType({}),
            effective_matches=MappingProxyType({}),
            elo=MappingProxyType({}),
            match_count=0,
            model_version=model_version,
        )

    decay = math.log(2.0) / half_life_days
    team_list: list[uuid.UUID] = []
    team_idx: dict[uuid.UUID, int] = {}
    comp_list: list[uuid.UUID] = []
    comp_idx: dict[uuid.UUID, int] = {}
    team_n: dict[uuid.UUID, float] = defaultdict(float)
    elo: dict[uuid.UUID, float] = {}
    last_season: dict[uuid.UUID, str] = {}
    last_match_at: dict[uuid.UUID, datetime] = {}
    data: list[tuple[int, int, int, int, int, float]] = []

    for obs in observations:
        hg = obs.home_goals_90
        ag = obs.away_goals_90
        home_id = obs.home_team_id
        away_id = obs.away_team_id
        comp_id = obs.competition_id
        kickoff = ensure_utc(obs.kickoff_at)

        if seasonal_reversion > 0.0:
            for tid in (home_id, away_id):
                prev_season = last_season.get(tid)
                if prev_season is not None and prev_season != obs.season:
                    current_elo = elo.get(tid, elo_initial)
                    elo[tid] = (
                        (1.0 - seasonal_reversion) * current_elo
                        + seasonal_reversion * elo_initial
                    )
                last_season[tid] = obs.season

        eh = elo.get(home_id, elo_initial)
        ea = elo.get(away_id, elo_initial)
        exp_h = 1.0 / (1.0 + 10.0 ** (-(eh + elo_home_advantage - ea) / 400.0))
        res = 1.0 if hg > ag else (0.5 if hg == ag else 0.0)
        mult = math.log(abs(hg - ag) + 1.0) + 1.0
        delta = elo_k * mult * (res - exp_h)
        elo[home_id] = eh + delta
        elo[away_id] = ea - delta

        age_days = max(0.0, (as_of_utc - kickoff).total_seconds() / 86400.0)
        weight = math.exp(-decay * age_days)

        hi = team_idx.get(home_id)
        if hi is None:
            hi = len(team_list)
            team_idx[home_id] = hi
            team_list.append(home_id)
        ai = team_idx.get(away_id)
        if ai is None:
            ai = len(team_list)
            team_idx[away_id] = ai
            team_list.append(away_id)
        ci = comp_idx.get(comp_id)
        if ci is None:
            ci = len(comp_list)
            comp_idx[comp_id] = ci
            comp_list.append(comp_id)

        team_n[home_id] += weight
        team_n[away_id] += weight
        last_match_at[home_id] = kickoff
        last_match_at[away_id] = kickoff
        data.append((ci, hi, ai, hg, ag, weight))

    nt = len(team_list)
    nc = len(comp_list)
    atk = [0.0] * nt
    dfn = [0.0] * nt
    comp_mu = [0.0] * nc
    comp_ha = [0.0] * nc
    mu = math.log(1.25)
    home_adv = 0.22
    _exp = math.exp

    for _ in range(iterations):
        if not fit_competition_offsets:
            gh = hh = ga = ha = 0.0
            for _ci, hi, ai, hg, ag, weight in data:
                lh = _exp(max(-4.0, min(3.0, mu + home_adv + atk[hi] + dfn[ai])))
                la = _exp(max(-4.0, min(3.0, mu + atk[ai] + dfn[hi])))
                gh += weight * (hg - lh)
                hh += weight * lh
                ga += weight * (ag - la)
                ha += weight * la
            if hh + ha > 1e-9:
                mu = max(-3.0, min(3.0, mu + (gh + ga) / (hh + ha)))
            if hh > 1e-9:
                home_adv = max(
                    -1.0, min(1.5, home_adv + (gh - 0.05 * home_adv) / (hh + 0.05))
                )

            g_atk = [0.0] * nt
            h_atk = [0.0] * nt
            g_dfn = [0.0] * nt
            h_dfn = [0.0] * nt
            for _ci, hi, ai, hg, ag, weight in data:
                lh = _exp(max(-4.0, min(3.0, mu + home_adv + atk[hi] + dfn[ai])))
                la = _exp(max(-4.0, min(3.0, mu + atk[ai] + dfn[hi])))
                dh = weight * (hg - lh)
                da = weight * (ag - la)
                wlh = weight * lh
                wla = weight * la
                g_atk[hi] += dh
                h_atk[hi] += wlh
                g_dfn[ai] += dh
                h_dfn[ai] += wlh
                g_atk[ai] += da
                h_atk[ai] += wla
                g_dfn[hi] += da
                h_dfn[hi] += wla

            for i in range(nt):
                step_a = (g_atk[i] - l2_penalty * atk[i]) / (h_atk[i] + l2_penalty)
                atk[i] = max(-1.5, min(1.5, atk[i] + 0.8 * step_a))
                step_d = (g_dfn[i] - l2_penalty * dfn[i]) / (h_dfn[i] + l2_penalty)
                dfn[i] = max(-1.5, min(1.5, dfn[i] + 0.8 * step_d))

            mean_a = sum(atk) / nt
            mean_d = sum(dfn) / nt
            for i in range(nt):
                atk[i] -= mean_a
                dfn[i] -= mean_d
            mu = max(-3.0, min(3.0, mu + mean_a + mean_d))
            continue

        # Block 1: exact 2x2 Newton step for (mu, home_adv)
        gh = hh = ga = ha = 0.0
        for ci, hi, ai, hg, ag, weight in data:
            c_mu = comp_mu[ci]
            c_ha = comp_ha[ci]
            lh = _exp(max(-4.0, min(3.0, mu + c_mu + home_adv + c_ha + atk[hi] + dfn[ai])))
            la = _exp(max(-4.0, min(3.0, mu + c_mu + atk[ai] + dfn[hi])))
            gh += weight * (hg - lh)
            hh += weight * lh
            ga += weight * (ag - la)
            ha += weight * la
        g_mu = gh + ga
        g_ha = gh - 0.05 * home_adv
        h11 = hh + ha
        h12 = hh
        h22 = hh + 0.05
        det = h11 * h22 - h12 * h12
        if det > 1e-12:
            d_mu = max(-0.5, min(0.5, (h22 * g_mu - h12 * g_ha) / det))
            d_ha = max(-0.5, min(0.5, (-h12 * g_mu + h11 * g_ha) / det))
            mu = max(-3.0, min(3.0, mu + d_mu))
            home_adv = max(-1.0, min(1.5, home_adv + d_ha))

        # Block 2: damped team attack/defense updates on updated (mu, home_adv)
        g_atk = [0.0] * nt
        h_atk = [0.0] * nt
        g_dfn = [0.0] * nt
        h_dfn = [0.0] * nt
        for ci, hi, ai, hg, ag, weight in data:
            c_mu = comp_mu[ci]
            c_ha = comp_ha[ci]
            lh = _exp(max(-4.0, min(3.0, mu + c_mu + home_adv + c_ha + atk[hi] + dfn[ai])))
            la = _exp(max(-4.0, min(3.0, mu + c_mu + atk[ai] + dfn[hi])))
            dh = weight * (hg - lh)
            da = weight * (ag - la)
            wlh = weight * lh
            wla = weight * la
            g_atk[hi] += dh
            h_atk[hi] += wlh
            g_dfn[ai] += dh
            h_dfn[ai] += wlh
            g_atk[ai] += da
            h_atk[ai] += wla
            g_dfn[hi] += da
            h_dfn[hi] += wla

        for i in range(nt):
            step_a = (g_atk[i] - l2_penalty * atk[i]) / (h_atk[i] + l2_penalty)
            atk[i] = max(-1.5, min(1.5, atk[i] + 0.5 * step_a))
            step_d = (g_dfn[i] - l2_penalty * dfn[i]) / (h_dfn[i] + l2_penalty)
            dfn[i] = max(-1.5, min(1.5, dfn[i] + 0.5 * step_d))

        mean_a = sum(atk) / nt
        mean_d = sum(dfn) / nt
        for i in range(nt):
            atk[i] -= mean_a
            dfn[i] -= mean_d
        mu = max(-3.0, min(3.0, mu + mean_a + mean_d))

        # Block 3: exact 2x2 Newton per competition (comp_mu, comp_ha) + zero-sum centering
        if nc > 1:
            gch = [0.0] * nc
            hch = [0.0] * nc
            gca = [0.0] * nc
            hca = [0.0] * nc
            for ci, hi, ai, hg, ag, weight in data:
                lh = _exp(
                    max(-4.0, min(3.0, mu + comp_mu[ci] + home_adv + comp_ha[ci] + atk[hi] + dfn[ai]))
                )
                la = _exp(max(-4.0, min(3.0, mu + comp_mu[ci] + atk[ai] + dfn[hi])))
                gch[ci] += weight * (hg - lh)
                hch[ci] += weight * lh
                gca[ci] += weight * (ag - la)
                hca[ci] += weight * la

            for i in range(nc):
                g1 = gch[i] + gca[i] - comp_l2_penalty * comp_mu[i]
                g2 = gch[i] - comp_l2_penalty * comp_ha[i]
                a11 = hch[i] + hca[i] + comp_l2_penalty
                a12 = hch[i]
                a22 = hch[i] + comp_l2_penalty
                cdet = a11 * a22 - a12 * a12
                if cdet > 1e-12:
                    d1 = max(-0.25, min(0.25, (a22 * g1 - a12 * g2) / cdet))
                    d2 = max(-0.25, min(0.25, (-a12 * g1 + a11 * g2) / cdet))
                    comp_mu[i] = max(-0.5, min(0.5, comp_mu[i] + 0.5 * d1))
                    comp_ha[i] = max(-0.5, min(0.5, comp_ha[i] + 0.5 * d2))

            mean_cmu = sum(comp_mu) / nc
            mean_cha = sum(comp_ha) / nc
            for i in range(nc):
                comp_mu[i] -= mean_cmu
                comp_ha[i] -= mean_cha
            mu = max(-3.0, min(3.0, mu + mean_cmu))
            home_adv = max(-1.0, min(1.5, home_adv + mean_cha))

    atk_map = {tid: atk[i] for i, tid in enumerate(team_list)}
    dfn_map = {tid: dfn[i] for i, tid in enumerate(team_list)}
    comp_mu_map = (
        {cid: comp_mu[i] for i, cid in enumerate(comp_list)}
        if fit_competition_offsets
        else {}
    )
    comp_ha_map = (
        {cid: comp_ha[i] for i, cid in enumerate(comp_list)}
        if fit_competition_offsets
        else {}
    )
    return DcGlmRatings(
        mu=mu,
        home_advantage=home_adv,
        attack=MappingProxyType(atk_map),
        defense=MappingProxyType(dfn_map),
        effective_matches=MappingProxyType(dict(team_n)),
        elo=MappingProxyType(elo),
        match_count=len(observations),
        model_version=model_version,
        comp_mu_offset=MappingProxyType(comp_mu_map),
        comp_home_adv_offset=MappingProxyType(comp_ha_map),
        last_match_at=MappingProxyType(last_match_at),
    )


def _validate_fit_params(
    half_life_days: float,
    l2_penalty: float,
    comp_l2_penalty: float,
) -> None:
    if half_life_days <= 0 or not math.isfinite(half_life_days):
        raise ValueError("half_life_days must be a positive finite number")
    if l2_penalty <= 0 or not math.isfinite(l2_penalty):
        raise ValueError("l2_penalty must be a positive finite number")
    if comp_l2_penalty <= 0 or not math.isfinite(comp_l2_penalty):
        raise ValueError("comp_l2_penalty must be a positive finite number")


def fit_dc_glm_observations(
    observations: Sequence[DcMatchObservation],
    *,
    as_of: datetime,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    l2_penalty: float = DEFAULT_L2_PENALTY,
    comp_l2_penalty: float = DEFAULT_COMP_L2_PENALTY,
    elo_k: float = DEFAULT_ELO_K,
    elo_home_advantage: float = DEFAULT_ELO_HOME_ADVANTAGE,
    elo_initial: float = DEFAULT_ELO_INITIAL,
    seasonal_reversion: float = 0.0,
    fit_competition_offsets: bool = False,
    model_version: str = V3_MODEL_VERSION,
    iterations: int = 25,
) -> DcGlmRatings:
    """Fit regularized Poisson GLM and Elo from in-memory observations strictly before ``as_of``."""
    _validate_fit_params(half_life_days, l2_penalty, comp_l2_penalty)
    as_of_utc = ensure_utc(as_of)
    filtered = sorted(
        (obs for obs in observations if ensure_utc(obs.kickoff_at) < as_of_utc),
        key=lambda obs: (
            ensure_utc(obs.kickoff_at),
            obs.competition_id,
            obs.home_team_id,
            obs.away_team_id,
        ),
    )
    return _fit_dc_glm_core(
        filtered,
        as_of_utc=as_of_utc,
        half_life_days=half_life_days,
        l2_penalty=l2_penalty,
        comp_l2_penalty=comp_l2_penalty,
        elo_k=elo_k,
        elo_home_advantage=elo_home_advantage,
        elo_initial=elo_initial,
        seasonal_reversion=seasonal_reversion,
        fit_competition_offsets=fit_competition_offsets,
        model_version=model_version,
        iterations=iterations,
    )


def fit_dc_glm_v4_observations(
    observations: Sequence[DcMatchObservation],
    *,
    as_of: datetime,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    l2_penalty: float = DEFAULT_L2_PENALTY,
    comp_l2_penalty: float = DEFAULT_COMP_L2_PENALTY,
    elo_k: float = DEFAULT_ELO_K,
    elo_home_advantage: float = DEFAULT_ELO_HOME_ADVANTAGE,
    elo_initial: float = DEFAULT_ELO_INITIAL,
    seasonal_reversion: float = DEFAULT_SEASONAL_ELO_REVERSION,
    iterations: int = 25,
) -> DcGlmRatings:
    """Fit competition-aware DcGlmRatings from in-memory observations."""
    return fit_dc_glm_observations(
        observations,
        as_of=as_of,
        half_life_days=half_life_days,
        l2_penalty=l2_penalty,
        comp_l2_penalty=comp_l2_penalty,
        elo_k=elo_k,
        elo_home_advantage=elo_home_advantage,
        elo_initial=elo_initial,
        seasonal_reversion=seasonal_reversion,
        fit_competition_offsets=True,
        model_version=V4_MODEL_VERSION,
        iterations=iterations,
    )


def fit_dc_glm_ratings(
    session: Session,
    *,
    as_of: datetime,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    l2_penalty: float = DEFAULT_L2_PENALTY,
    comp_l2_penalty: float = DEFAULT_COMP_L2_PENALTY,
    elo_k: float = DEFAULT_ELO_K,
    elo_home_advantage: float = DEFAULT_ELO_HOME_ADVANTAGE,
    elo_initial: float = DEFAULT_ELO_INITIAL,
    seasonal_reversion: float = 0.0,
    fit_competition_offsets: bool = False,
    model_version: str = V3_MODEL_VERSION,
    iterations: int = 25,
) -> DcGlmRatings:
    """Fit cross-competition regularized Poisson GLM and Elo strictly before ``as_of``."""
    _validate_fit_params(half_life_days, l2_penalty, comp_l2_penalty)

    as_of_utc = ensure_utc(as_of)
    statement = (
        select(Match)
        .where(
            Match.status == MatchStatus.FINISHED,
            Match.home_goals_90.is_not(None),
            Match.away_goals_90.is_not(None),
            Match.kickoff_at < as_of_utc,
        )
        .order_by(Match.kickoff_at.asc(), Match.id.asc())
    )
    matches = list(session.scalars(statement).all())
    observations = [
        DcMatchObservation(
            competition_id=match.competition_id,
            season=match.season,
            home_team_id=match.home_team_id,
            away_team_id=match.away_team_id,
            home_goals_90=match.home_goals_90,
            away_goals_90=match.away_goals_90,
            kickoff_at=match.kickoff_at,
        )
        for match in matches
        if match.home_goals_90 is not None and match.away_goals_90 is not None
    ]
    return _fit_dc_glm_core(
        observations,
        as_of_utc=as_of_utc,
        half_life_days=half_life_days,
        l2_penalty=l2_penalty,
        comp_l2_penalty=comp_l2_penalty,
        elo_k=elo_k,
        elo_home_advantage=elo_home_advantage,
        elo_initial=elo_initial,
        seasonal_reversion=seasonal_reversion,
        fit_competition_offsets=fit_competition_offsets,
        model_version=model_version,
        iterations=iterations,
    )


def fit_dc_glm_v4_ratings(
    session: Session,
    *,
    as_of: datetime,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    l2_penalty: float = DEFAULT_L2_PENALTY,
    comp_l2_penalty: float = DEFAULT_COMP_L2_PENALTY,
    elo_k: float = DEFAULT_ELO_K,
    elo_home_advantage: float = DEFAULT_ELO_HOME_ADVANTAGE,
    elo_initial: float = DEFAULT_ELO_INITIAL,
    seasonal_reversion: float = DEFAULT_SEASONAL_ELO_REVERSION,
    iterations: int = 25,
) -> DcGlmRatings:
    """Fit competition-aware DcGlmRatings with seasonal Elo mean-reversion."""
    return fit_dc_glm_ratings(
        session,
        as_of=as_of,
        half_life_days=half_life_days,
        l2_penalty=l2_penalty,
        comp_l2_penalty=comp_l2_penalty,
        elo_k=elo_k,
        elo_home_advantage=elo_home_advantage,
        elo_initial=elo_initial,
        seasonal_reversion=seasonal_reversion,
        fit_competition_offsets=True,
        model_version=V4_MODEL_VERSION,
        iterations=iterations,
    )


def fit_dc_glm_v5_observations(
    observations: Sequence[DcMatchObservation],
    *,
    as_of: datetime,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    l2_penalty: float = V5_L2_PENALTY,
    comp_l2_penalty: float = DEFAULT_COMP_L2_PENALTY,
    elo_k: float = DEFAULT_ELO_K,
    elo_home_advantage: float = DEFAULT_ELO_HOME_ADVANTAGE,
    elo_initial: float = DEFAULT_ELO_INITIAL,
    seasonal_reversion: float = DEFAULT_SEASONAL_ELO_REVERSION,
    iterations: int = 25,
) -> DcGlmRatings:
    """Fit regularized competition-aware DcGlmRatings (v5) from in-memory observations."""
    return fit_dc_glm_observations(
        observations,
        as_of=as_of,
        half_life_days=half_life_days,
        l2_penalty=l2_penalty,
        comp_l2_penalty=comp_l2_penalty,
        elo_k=elo_k,
        elo_home_advantage=elo_home_advantage,
        elo_initial=elo_initial,
        seasonal_reversion=seasonal_reversion,
        fit_competition_offsets=True,
        model_version=V5_MODEL_VERSION,
        iterations=iterations,
    )


def fit_dc_glm_v5_ratings(
    session: Session,
    *,
    as_of: datetime,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    l2_penalty: float = V5_L2_PENALTY,
    comp_l2_penalty: float = DEFAULT_COMP_L2_PENALTY,
    elo_k: float = DEFAULT_ELO_K,
    elo_home_advantage: float = DEFAULT_ELO_HOME_ADVANTAGE,
    elo_initial: float = DEFAULT_ELO_INITIAL,
    seasonal_reversion: float = DEFAULT_SEASONAL_ELO_REVERSION,
    iterations: int = 25,
) -> DcGlmRatings:
    """Fit regularized competition-aware DcGlmRatings (v5) with stronger small-sample L2."""
    return fit_dc_glm_ratings(
        session,
        as_of=as_of,
        half_life_days=half_life_days,
        l2_penalty=l2_penalty,
        comp_l2_penalty=comp_l2_penalty,
        elo_k=elo_k,
        elo_home_advantage=elo_home_advantage,
        elo_initial=elo_initial,
        seasonal_reversion=seasonal_reversion,
        fit_competition_offsets=True,
        model_version=V5_MODEL_VERSION,
        iterations=iterations,
    )


def _poisson_pmf(goal_rate: float, max_goals: int) -> list[float]:
    pmf = [0.0] * (max_goals + 1)
    probability = math.exp(-goal_rate)
    pmf[0] = probability
    for goals in range(1, max_goals + 1):
        probability = probability * goal_rate / goals
        pmf[goals] = probability
    return pmf


def _dixon_coles_tau(
    home_goals: int,
    away_goals: int,
    lambda_home: float,
    lambda_away: float,
    rho: float,
) -> float:
    if home_goals == 0 and away_goals == 0:
        return max(0.0, 1.0 - lambda_home * lambda_away * rho)
    if home_goals == 0 and away_goals == 1:
        return max(0.0, 1.0 + lambda_home * rho)
    if home_goals == 1 and away_goals == 0:
        return max(0.0, 1.0 + lambda_away * rho)
    if home_goals == 1 and away_goals == 1:
        return max(0.0, 1.0 - rho)
    return 1.0


def _outcome(score: tuple[int, int]) -> Side:
    home, away = score
    if home > away:
        return Side.H
    if home < away:
        return Side.A
    return Side.D


def _team_matches_name(candidate: str, team: Team | None) -> bool:
    if team is None or not candidate:
        return False
    try:
        cand_slug = canonical_team_slug(candidate)
    except ValueError:
        cand_slug = None
    if cand_slug is not None:
        if team.slug and cand_slug == team.slug:
            return True
        for label in (team.name, team.short_name):
            if not label:
                continue
            try:
                if canonical_team_slug(label) == cand_slug:
                    return True
            except ValueError:
                continue
    lowered = candidate.strip().lower()
    for label in (team.name, team.short_name):
        if not label:
            continue
        label_lower = label.strip().lower()
        if lowered == label_lower or lowered in label_lower or label_lower in lowered:
            return True
    return False


def extract_team_xg_rates(
    session: Session,
    match: Match,
    *,
    as_of: datetime,
) -> dict[uuid.UUID, tuple[float, float, float]]:
    """Extract temporal-safe (matches, atk_xg_per_match, xga_per_match) per team."""
    cutoff = ensure_utc(as_of)
    record = session.scalar(
        select(EvidenceRecord)
        .where(
            EvidenceRecord.match_id == match.id,
            EvidenceRecord.kind == "xg",
            EvidenceRecord.available_at <= cutoff,
        )
        .order_by(EvidenceRecord.available_at.desc(), EvidenceRecord.id.desc())
        .limit(1)
    )
    if record is None or not isinstance(record.payload, dict):
        return {}
    raw_teams = record.payload.get("teams")
    if not isinstance(raw_teams, list):
        return {}

    home = session.get(Team, match.home_team_id)
    away = session.get(Team, match.away_team_id)
    rates: dict[uuid.UUID, tuple[float, float, float]] = {}
    for entry in raw_teams:
        if not isinstance(entry, dict):
            continue
        team_name = str(entry.get("team") or "")
        try:
            played = float(entry.get("matches") or 0)
            atk_val = float(entry.get("npxg") or entry.get("xg") or 0)
            dfn_val = float(entry.get("xga") or 0)
        except (TypeError, ValueError):
            continue
        if played <= 0.0 or atk_val <= 0.0 or dfn_val <= 0.0:
            continue
        rate_tuple = (played, atk_val / played, dfn_val / played)
        if _team_matches_name(team_name, home) and match.home_team_id not in rates:
            rates[match.home_team_id] = rate_tuple
        elif _team_matches_name(team_name, away) and match.away_team_id not in rates:
            rates[match.away_team_id] = rate_tuple
    return rates


def _market_win_loss_shares(
    market: MarketType,
    line: str,
    score: tuple[int, int],
) -> tuple[float, float]:
    """Return (win_share, loss_share) for Side.H on a 2-way HDC/HIL market.

    Push mass is ``1 - win_share - loss_share`` and must remain neutral in
    fair-pricing equations rather than being folded into losses.
    """
    outcome = settle_return(market, Side.H, line, score, Decimal("2.00"))
    if outcome is ReturnOutcome.WIN:
        return 1.0, 0.0
    if outcome is ReturnOutcome.HALF_WIN_HALF_PUSH:
        return 0.5, 0.0
    if outcome is ReturnOutcome.HALF_LOSE_HALF_PUSH:
        return 0.0, 0.5
    if outcome is ReturnOutcome.LOSS:
        return 0.0, 1.0
    return 0.0, 0.0


def _ipf_tilt_market(
    grid: dict[tuple[int, int], float],
    market: MarketType,
    line: str,
    target_prob: float,
) -> None:
    """Minimum-KL exponential-tilt projection matching 2-way fair pricing.

    Finds scalar ``theta`` so ``E_tilted[(1 - p) * win_share - p * loss_share] = 0``,
    which preserves PUSH scorelines without distortion and satisfies exact zero-EV
    pricing for whole-goal, half-goal, and split quarter-goal Asian/O-U lines.
    """
    coeffs: dict[tuple[int, int], float] = {}
    has_pos = False
    has_neg = False
    for score in grid:
        w, loss = _market_win_loss_shares(market, line, score)
        c = (1.0 - target_prob) * w - target_prob * loss
        coeffs[score] = c
        if c > 1e-12:
            has_pos = True
        elif c < -1e-12:
            has_neg = True
    if not has_pos or not has_neg:
        return

    def moment(theta: float) -> float:
        num = 0.0
        den = 0.0
        for score, p0 in grid.items():
            val = p0 * math.exp(theta * coeffs[score])
            num += val * coeffs[score]
            den += val
        return num / den if den > 1e-15 else 0.0

    lo, hi = -4.0, 4.0
    if moment(lo) >= 0.0:
        theta = lo
    elif moment(hi) <= 0.0:
        theta = hi
    else:
        for _ in range(40):
            mid = 0.5 * (lo + hi)
            if moment(mid) < 0.0:
                lo = mid
            else:
                hi = mid
        theta = 0.5 * (lo + hi)

    total = 0.0
    for score, prob in list(grid.items()):
        updated = prob * math.exp(theta * coeffs[score])
        grid[score] = updated
        total += updated
    if total > 1e-12:
        for score in grid:
            grid[score] /= total


def secondary_market_had_probs(
    base_score_distribution: Mapping[tuple[int, int], Decimal],
    *,
    hdc_line: str | None = None,
    hdc_odds: tuple[Decimal, Decimal] | None = None,
    hil_line: str | None = None,
    hil_odds: tuple[Decimal, Decimal] | None = None,
    iterations: int = 8,
) -> dict[Side, Decimal] | None:
    """Calibrate score distribution against low-vig HDC/HIL market odds via exact I-projection."""
    p_hdc: float | None = None
    p_hil: float | None = None
    if hdc_line and hdc_odds is not None:
        devig_hdc = power_devig_two_way(hdc_odds[0], hdc_odds[1])
        if devig_hdc is not None:
            p_hdc = float(devig_hdc[0])
    if hil_line and hil_odds is not None:
        devig_hil = power_devig_two_way(hil_odds[0], hil_odds[1])
        if devig_hil is not None:
            p_hil = float(devig_hil[0])
    if p_hdc is None and p_hil is None:
        return None

    grid = {score: float(prob) for score, prob in base_score_distribution.items()}
    total = sum(grid.values())
    if total <= 0.0:
        return None
    for score in grid:
        grid[score] /= total

    for _ in range(iterations):
        if p_hdc is not None and hdc_line:
            _ipf_tilt_market(grid, MarketType.HDC, hdc_line, p_hdc)
        if p_hil is not None and hil_line:
            _ipf_tilt_market(grid, MarketType.HIL, hil_line, p_hil)

    probs = {
        side: Decimal(str(max(1e-9, sum(v for s, v in grid.items() if _outcome(s) is side))))
        for side in _HAD_SIDES
    }
    prob_sum = sum(probs.values(), _ZERO)
    return {side: val / prob_sum for side, val in probs.items()}


def predict_hil_from_score_distribution(
    score_distribution: Mapping[tuple[int, int], Decimal],
    hil_line: str,
) -> tuple[Decimal, Decimal] | None:
    """Derive fair (p_over, p_under) probabilities from a score grid for a HIL line."""
    if not hil_line or not score_distribution:
        return None
    win_mass = 0.0
    loss_mass = 0.0
    for score, prob in score_distribution.items():
        w, loss = _market_win_loss_shares(MarketType.HIL, hil_line, score)
        p_val = float(prob)
        win_mass += p_val * w
        loss_mass += p_val * loss
    settled = win_mass + loss_mass
    if settled <= 1e-12:
        return None
    p_over = Decimal(str(win_mass / settled))
    p_under = Decimal(1) - p_over
    return p_over, p_under


def predict_dc_elo_had(
    ratings: DcGlmRatings,
    home_team_id: uuid.UUID,
    away_team_id: uuid.UUID,
    *,
    odds: Mapping[Side, Decimal] | None = None,
    competition_id: uuid.UUID | None = None,
    kickoff_at: datetime | None = None,
    xg_stats: Mapping[uuid.UUID, tuple[float, float, float]] | None = None,
    secondary_probs: Mapping[Side, Decimal] | None = None,
    hdc_line: str | None = None,
    hdc_odds: tuple[Decimal, Decimal] | None = None,
    hil_line: str | None = None,
    hil_odds: tuple[Decimal, Decimal] | None = None,
    rho: float = DEFAULT_RHO,
    k_elo: float = DEFAULT_K_ELO,
    k_rest: float = 0.0,
    xg_weight: float = 0.0,
    elo_home_advantage: float = DEFAULT_ELO_HOME_ADVANTAGE,
    elo_initial: float = DEFAULT_ELO_INITIAL,
    max_stat_weight: float = DEFAULT_MAX_STAT_WEIGHT,
    stat_prior_matches: float = DEFAULT_STAT_PRIOR_MATCHES,
    devig_method: str = "power",
    secondary_market_weight: float = 0.45,
    max_goals: int = DEFAULT_MAX_GOALS,
    model_version: str = V3_MODEL_VERSION,
) -> DcEloPrediction:
    """Predict HAD distribution using DC-GLM + Elo with optional log-opinion market anchor."""
    if max_goals < 0:
        raise ValueError("max_goals must be non-negative")
    if not math.isfinite(rho):
        raise ValueError("rho must be finite")
    if not math.isfinite(max_stat_weight) or max_stat_weight < 0.0 or max_stat_weight > 1.0:
        raise ValueError("max_stat_weight must be between 0 and 1")
    if not math.isfinite(stat_prior_matches) or stat_prior_matches < 0.0:
        raise ValueError("stat_prior_matches must be non-negative")

    comp_mu = ratings.competition_mu(competition_id)
    comp_ha = ratings.competition_home_advantage(competition_id)
    raw_lh = (
        comp_mu
        + comp_ha
        + ratings.team_attack(home_team_id)
        + ratings.team_defense(away_team_id)
    )
    raw_la = (
        comp_mu
        + ratings.team_attack(away_team_id)
        + ratings.team_defense(home_team_id)
    )
    lh = math.exp(max(-4.0, min(3.0, raw_lh)))
    la = math.exp(max(-4.0, min(3.0, raw_la)))

    ediff = (
        ratings.team_elo(home_team_id, elo_initial)
        + elo_home_advantage
        - ratings.team_elo(away_team_id, elo_initial)
    ) / 400.0
    lambda_home = lh * math.exp(k_elo * ediff)
    lambda_away = la * math.exp(-k_elo * ediff)

    if k_rest > 0.0 and kickoff_at is not None:
        rest_h = ratings.team_rest_days(home_team_id, kickoff_at)
        rest_a = ratings.team_rest_days(away_team_id, kickoff_at)
        if rest_h is not None and rest_a is not None:
            rest_adj = max(-0.05, min(0.05, k_rest * (rest_h - rest_a) / 7.0))
            lambda_home *= math.exp(rest_adj)
            lambda_away *= math.exp(-rest_adj)

    if xg_weight > 0.0 and xg_stats:
        base_rate = max(0.3, math.exp(comp_mu))
        home_xg = xg_stats.get(home_team_id)
        away_xg = xg_stats.get(away_team_id)
        if home_xg is not None and away_xg is not None:
            n_h, atk_xg_h, xga_h = home_xg
            n_a, atk_xg_a, xga_a = away_xg
            w_eff = xg_weight * min(min(n_h, n_a) / 10.0, 1.0)
            xg_lh = max(0.2, math.exp(comp_ha) * (atk_xg_h * xga_a) / base_rate)
            xg_la = max(0.2, (atk_xg_a * xga_h) / base_rate)
            lambda_home = (lambda_home ** (1.0 - w_eff)) * (xg_lh ** w_eff)
            lambda_away = (lambda_away ** (1.0 - w_eff)) * (xg_la ** w_eff)

    lambda_home = max(0.05, min(8.0, lambda_home))
    lambda_away = max(0.05, min(8.0, lambda_away))

    home_pmf = _poisson_pmf(lambda_home, max_goals)
    away_pmf = _poisson_pmf(lambda_away, max_goals)

    float_cells: dict[tuple[int, int], float] = {}
    raw_total = 0.0
    for hg in range(max_goals + 1):
        for ag in range(max_goals + 1):
            base = home_pmf[hg] * away_pmf[ag]
            tau = _dixon_coles_tau(hg, ag, lambda_home, lambda_away, rho)
            val = base * tau
            float_cells[(hg, ag)] = val
            raw_total += val

    tail_mass = Decimal(str(max(0.0, 1.0 - raw_total)))
    decimal_cells = {score: Decimal(str(val)) for score, val in float_cells.items()}
    decimal_total = sum(decimal_cells.values(), _ZERO)
    if not decimal_total.is_finite() or decimal_total <= _ZERO:
        raise ValueError("Dixon-Coles score distribution has no finite mass")

    distribution = {score: val / decimal_total for score, val in decimal_cells.items()}
    pure_probs = {
        Side.H: sum((v for (hg, ag), v in distribution.items() if hg > ag), _ZERO),
        Side.D: sum((v for (hg, ag), v in distribution.items() if hg == ag), _ZERO),
        Side.A: sum((v for (hg, ag), v in distribution.items() if hg < ag), _ZERO),
    }

    min_n = min(
        ratings.team_effective_matches(home_team_id),
        ratings.team_effective_matches(away_team_id),
    )
    min_n_dec = Decimal(str(round(min_n, 6)))

    if odds is not None and max_stat_weight < 1.0:
        if devig_method == "adaptive":
            q_had = adaptive_devig(odds)
        elif devig_method == "shin":
            q_had = shin_devig(odds)
        else:
            q_had = power_devig(odds)
        if q_had is None:
            raise ValueError(f"invalid HAD odds for {devig_method} devig")
        if secondary_probs is None and (hdc_odds is not None or hil_odds is not None):
            secondary_probs = secondary_market_had_probs(
                distribution,
                hdc_line=hdc_line,
                hdc_odds=hdc_odds,
                hil_line=hil_line,
                hil_odds=hil_odds,
            )
        if secondary_probs is not None:
            w_sec = max(0.0, min(1.0, secondary_market_weight))
            w_had = 1.0 - w_sec
            raw_mkt = {
                side: Decimal(
                    str(
                        (max(_MIN_PROB, float(q_had[side])) ** w_had)
                        * (max(_MIN_PROB, float(secondary_probs[side])) ** w_sec)
                    )
                )
                for side in _HAD_SIDES
            }
            mkt_sum = sum(raw_mkt.values(), _ZERO)
            q_market = {side: raw_mkt[side] / mkt_sum for side in _HAD_SIDES}
        else:
            q_market = q_had
        if min_n > 0.0 and (min_n + stat_prior_matches) > 0.0:
            w_stat = max_stat_weight * (min_n / (min_n + stat_prior_matches))
        else:
            w_stat = 0.0

        raw_pool = {
            side: Decimal(
                str(
                    (max(_MIN_PROB, float(pure_probs[side])) ** w_stat)
                    * (max(_MIN_PROB, float(q_market[side])) ** (1.0 - w_stat))
                )
            )
            for side in _HAD_SIDES
        }
        pool_total = sum(raw_pool.values(), _ZERO)
        if not pool_total.is_finite() or pool_total <= _ZERO:
            raise ValueError("log-opinion pool produced invalid mass")
        blended = {side: raw_pool[side] / pool_total for side in _HAD_SIDES}

        old_totals = {side: _ZERO for side in _HAD_SIDES}
        for score, probability in distribution.items():
            old_totals[_outcome(score)] += probability
        scaled: dict[tuple[int, int], Decimal] = {}
        for score, probability in distribution.items():
            side = _outcome(score)
            old = old_totals[side]
            if old <= _ZERO:
                raise ValueError(f"pure score distribution missing mass for side {side.value}")
            scaled[score] = probability * blended[side] / old

        final_prediction = HadPrediction(
            p_home=blended[Side.H],
            p_draw=blended[Side.D],
            p_away=blended[Side.A],
            score_distribution=MappingProxyType(scaled),
            tail_mass=tail_mass,
            score_grid_max=max_goals,
            tail_handling="dc_elo_power_logpool",
            model_version=model_version,
        )
        return DcEloPrediction(
            prediction=final_prediction,
            min_effective_matches=min_n_dec,
            stat_weight=Decimal(str(round(w_stat, 6))),
            pure_probabilities=MappingProxyType(pure_probs),
            market_probabilities=MappingProxyType(q_market),
        )

    tail_handling = (
        "dixon_coles_elo"
        if tail_mass <= TAIL_MASS_TOLERANCE
        else "dixon_coles_elo_truncated"
    )
    final_prediction = HadPrediction(
        p_home=pure_probs[Side.H],
        p_draw=pure_probs[Side.D],
        p_away=pure_probs[Side.A],
        score_distribution=MappingProxyType(distribution),
        tail_mass=tail_mass,
        score_grid_max=max_goals,
        tail_handling=tail_handling,
        model_version=model_version,
    )
    return DcEloPrediction(
        prediction=final_prediction,
        min_effective_matches=min_n_dec,
        stat_weight=Decimal("1.0"),
        pure_probabilities=MappingProxyType(pure_probs),
        market_probabilities=None,
    )


def predict_dc_elo_v5_had(
    ratings: DcGlmRatings,
    home_team_id: uuid.UUID,
    away_team_id: uuid.UUID,
    *,
    odds: Mapping[Side, Decimal] | None = None,
    competition_id: uuid.UUID | None = None,
    kickoff_at: datetime | None = None,
    xg_stats: Mapping[uuid.UUID, tuple[float, float, float]] | None = None,
    secondary_probs: Mapping[Side, Decimal] | None = None,
    hdc_line: str | None = None,
    hdc_odds: tuple[Decimal, Decimal] | None = None,
    hil_line: str | None = None,
    hil_odds: tuple[Decimal, Decimal] | None = None,
    pure: bool = False,
) -> DcEloPrediction:
    """Predict HAD distribution with v5 calibration fixes.

    Uses stronger small-sample L2 (from ``fit_dc_glm_v5_ratings``), removes
    double-counted Elo home advantage (``elo_home_advantage=0.0``), moderates
    Elo lambda tilt (``k_elo=0.05``), applies overround-aware ``adaptive_devig``,
    and anchors market priors primarily on low-vig exact-IPF HDC/HIL lines.
    """
    return predict_dc_elo_had(
        ratings,
        home_team_id,
        away_team_id,
        odds=None if pure else odds,
        competition_id=competition_id,
        kickoff_at=kickoff_at,
        xg_stats=xg_stats,
        secondary_probs=None if pure else secondary_probs,
        hdc_line=None if pure else hdc_line,
        hdc_odds=None if pure else hdc_odds,
        hil_line=None if pure else hil_line,
        hil_odds=None if pure else hil_odds,
        rho=DEFAULT_RHO,
        k_elo=V5_K_ELO,
        k_rest=DEFAULT_K_REST,
        xg_weight=DEFAULT_XG_WEIGHT,
        elo_home_advantage=0.0,
        max_stat_weight=1.0 if pure else V5_MAX_STAT_WEIGHT,
        stat_prior_matches=V5_STAT_PRIOR_MATCHES,
        devig_method="adaptive",
        secondary_market_weight=V5_SECONDARY_MARKET_WEIGHT,
        model_version=V5_PURE_MODEL_VERSION if pure else V5_MODEL_VERSION,
    )
