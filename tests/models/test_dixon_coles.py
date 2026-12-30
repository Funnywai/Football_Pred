from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

from packages.db.models import Competition, Match, Team
from packages.domain.enums import MatchStatus, Side
from packages.models.dixon_coles import (
    DEFAULT_K_REST,
    DEFAULT_XG_WEIGHT,
    V3_MODEL_VERSION,
    V3_PURE_MODEL_VERSION,
    V4_MODEL_VERSION,
    DcMatchObservation,
    fit_dc_glm_observations,
    fit_dc_glm_ratings,
    fit_dc_glm_v4_observations,
    fit_dc_glm_v4_ratings,
    power_devig,
    power_devig_two_way,
    predict_dc_elo_had,
    secondary_market_had_probs,
)
from packages.models.shrinkage import proportional_devig

D = Decimal
AS_OF = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)


def _seed_team(session: Session, name: str) -> Team:
    team = Team(
        slug=f"{name.lower()}-{uuid.uuid4().hex[:6]}",
        name=name,
        short_name=name[:3].upper(),
        country="England",
    )
    session.add(team)
    session.flush()
    return team


def _seed_comp(session: Session, code: str) -> Competition:
    comp = Competition(
        code=code,
        name=code,
        country="Europe",
        is_cup=(code == "UCL"),
        football_data_code=code,
    )
    session.add(comp)
    session.flush()
    return comp


def _add_finished_match(
    session: Session,
    comp_id: uuid.UUID,
    home_id: uuid.UUID,
    away_id: uuid.UUID,
    home_goals: int,
    away_goals: int,
    *,
    kickoff: datetime,
) -> None:
    session.add(
        Match(
            competition_id=comp_id,
            season="2026/27",
            kickoff_at=kickoff,
            home_team_id=home_id,
            away_team_id=away_id,
            status=MatchStatus.FINISHED,
            home_goals_90=home_goals,
            away_goals_90=away_goals,
            source_match_ids={},
            coverage_flags=[],
        )
    )
    session.flush()


def test_power_devig_sums_to_one_and_reduces_longshot_bias():
    odds = {Side.H: D("1.18"), Side.D: D("6.20"), Side.A: D("15.00")}
    q_pow = power_devig(odds)
    q_prop = proportional_devig(odds)

    assert q_pow is not None
    assert q_prop is not None
    assert abs(sum(q_pow.values()) - D(1)) < D("1e-8")
    # Power devig assigns strictly less probability to extreme longshots under vig.
    assert q_pow[Side.A] < q_prop[Side.A]
    assert q_pow[Side.H] > q_prop[Side.H]

    assert power_devig({Side.H: D("1.50"), Side.D: D("3.50")}) is None
    assert power_devig({Side.H: D("1.00"), Side.D: D("3.50"), Side.A: D("4.00")}) is None
    assert power_devig({Side.H: D("NaN"), Side.D: D("3.50"), Side.A: D("4.00")}) is None


def test_fit_dc_glm_ratings_cross_competition_and_temporal(session: Session):
    empty = fit_dc_glm_ratings(session, as_of=AS_OF)
    assert empty.match_count == 0
    assert empty.attack == {}

    epl = _seed_comp(session, "EPL")
    ucl = _seed_comp(session, "UCL")
    strong = _seed_team(session, "Arsenal")
    mid = _seed_team(session, "Everton")
    weak = _seed_team(session, "Luton")

    # Earlier EPL matches + recent UCL matches before AS_OF.
    for day_offset in (200, 150, 40, 20):
        _add_finished_match(
            session,
            epl.id,
            strong.id,
            weak.id,
            3,
            0,
            kickoff=AS_OF - timedelta(days=day_offset),
        )
        _add_finished_match(
            session,
            epl.id,
            mid.id,
            weak.id,
            1,
            0,
            kickoff=AS_OF - timedelta(days=day_offset - 1),
        )
    _add_finished_match(
        session,
        ucl.id,
        strong.id,
        mid.id,
        2,
        0,
        kickoff=AS_OF - timedelta(days=5),
    )

    # Exact AS_OF and future matches must be strictly excluded.
    _add_finished_match(
        session,
        ucl.id,
        weak.id,
        strong.id,
        5,
        0,
        kickoff=AS_OF,
    )
    _add_finished_match(
        session,
        ucl.id,
        weak.id,
        strong.id,
        5,
        0,
        kickoff=AS_OF + timedelta(days=1),
    )

    ratings = fit_dc_glm_ratings(session, as_of=AS_OF)
    assert ratings.match_count == 9
    assert ratings.attack[strong.id] > ratings.attack[mid.id] > ratings.attack[weak.id]
    assert ratings.elo[strong.id] > ratings.elo[mid.id] > ratings.elo[weak.id]
    assert ratings.effective_matches[strong.id] > 0.0
    # Time decay: 5 matches for strong/mid, but total effective matches < raw count (5).
    assert ratings.effective_matches[strong.id] < 5.0


def test_predict_dc_elo_had_log_opinion_anchor_and_pure_mode(session: Session):
    epl = _seed_comp(session, "EPL")
    home = _seed_team(session, "Home")
    away = _seed_team(session, "Away")

    # Seed just 2 recent matches so min_effective_matches is low (< 2).
    for days_ago in (10, 5):
        _add_finished_match(
            session,
            epl.id,
            home.id,
            away.id,
            2,
            0,
            kickoff=AS_OF - timedelta(days=days_ago),
        )

    ratings = fit_dc_glm_ratings(session, as_of=AS_OF)
    skewed_odds = {Side.H: D("1.20"), Side.D: D("6.50"), Side.A: D("15.00")}

    anchored = predict_dc_elo_had(
        ratings,
        home.id,
        away.id,
        odds=skewed_odds,
        model_version=V3_MODEL_VERSION,
    )
    pure = predict_dc_elo_had(
        ratings,
        home.id,
        away.id,
        odds=None,
        max_stat_weight=1.0,
        model_version=V3_PURE_MODEL_VERSION,
    )

    pred = anchored.prediction
    assert pred.model_version == V3_MODEL_VERSION
    assert pure.prediction.model_version == V3_PURE_MODEL_VERSION
    assert abs((pred.p_home + pred.p_draw + pred.p_away) - D(1)) < D("1e-8")
    assert abs(sum(pred.score_distribution.values()) - D(1)) < D("1e-8")

    # Score distribution aggregates must match H/D/A probabilities.
    dist_h = sum(v for (hg, ag), v in pred.score_distribution.items() if hg > ag)
    dist_d = sum(v for (hg, ag), v in pred.score_distribution.items() if hg == ag)
    dist_a = sum(v for (hg, ag), v in pred.score_distribution.items() if hg < ag)
    assert abs(dist_h - pred.p_home) < D("1e-8")
    assert abs(dist_d - pred.p_draw) < D("1e-8")
    assert abs(dist_a - pred.p_away) < D("1e-8")

    # With low effective sample size (~1.9), log-opinion anchor trusts market strongly:
    # stat_weight < 0.15, and longshot A probability stays close to power_devig (no EV explosion).
    assert D("0") < anchored.stat_weight < D("0.15")
    assert anchored.market_probabilities is not None
    assert pred.p_away * skewed_odds[Side.A] - D(1) < D("0.10")


def test_power_devig_two_way():
    probs = power_devig_two_way(D("1.80"), D("2.10"))
    assert probs is not None
    p1, p2 = probs
    assert abs((p1 + p2) - D(1)) < D("1e-9")
    assert p1 > p2


def test_fit_dc_glm_v4_ratings_per_comp_and_seasonal_reversion(session: Session):
    bundesliga = _seed_comp(session, "BUNDESLIGA")
    seriea = _seed_comp(session, "SERIEA")
    b1 = _seed_team(session, "Munich")
    b2 = _seed_team(session, "Dortmund")
    s1 = _seed_team(session, "Milan")
    s2 = _seed_team(session, "Turin")

    # Last season (2025/26): high-scoring Bundesliga vs low-scoring Serie A
    for idx in range(6):
        session.add(
            Match(
                competition_id=bundesliga.id,
                season="2025/26",
                kickoff_at=AS_OF - timedelta(days=90 + idx),
                home_team_id=b1.id,
                away_team_id=b2.id,
                status=MatchStatus.FINISHED,
                home_goals_90=3,
                away_goals_90=2,
            )
        )
        session.add(
            Match(
                competition_id=seriea.id,
                season="2025/26",
                kickoff_at=AS_OF - timedelta(days=90 + idx),
                home_team_id=s1.id,
                away_team_id=s2.id,
                status=MatchStatus.FINISHED,
                home_goals_90=1,
                away_goals_90=0,
            )
        )
    # New season (2026/27) triggers Elo reversion toward 1500
    session.add(
        Match(
            competition_id=bundesliga.id,
            season="2026/27",
            kickoff_at=AS_OF - timedelta(days=5),
            home_team_id=b2.id,
            away_team_id=b1.id,
            status=MatchStatus.FINISHED,
            home_goals_90=2,
            away_goals_90=2,
        )
    )
    session.flush()

    v3 = fit_dc_glm_ratings(session, as_of=AS_OF)
    v4 = fit_dc_glm_v4_ratings(session, as_of=AS_OF)

    assert v4.model_version == V4_MODEL_VERSION
    assert v4.comp_mu_offset[bundesliga.id] > v4.comp_mu_offset[seriea.id]
    # Reverted Elo gap shrinks vs un-reverted v3 gap across season switch.
    assert abs(v4.elo[b1.id] - 1500.0) < abs(v3.elo[b1.id] - 1500.0)
    assert v4.team_rest_days(b1.id, AS_OF) == 5.0


def test_predict_dc_elo_v4_rest_xg_and_secondary_markets(session: Session):
    epl = _seed_comp(session, "EPL")
    home = _seed_team(session, "Arsenal")
    away = _seed_team(session, "Chelsea")
    for idx in range(6):
        _add_finished_match(
            session,
            epl.id,
            home.id,
            away.id,
            1,
            1,
            kickoff=AS_OF - timedelta(days=20 + idx * 7),
        )
    # Home rested 10 days vs Away played 2 days ago
    _add_finished_match(
        session,
        epl.id,
        away.id,
        home.id,
        1,
        1,
        kickoff=AS_OF - timedelta(days=10),
    )
    _add_finished_match(
        session,
        epl.id,
        away.id,
        home.id,
        1,
        1,
        kickoff=AS_OF - timedelta(days=2),
    )
    ratings = fit_dc_glm_v4_ratings(session, as_of=AS_OF)

    base = predict_dc_elo_had(
        ratings,
        home.id,
        away.id,
        competition_id=epl.id,
        kickoff_at=AS_OF,
        odds={Side.H: D("2.50"), Side.D: D("3.20"), Side.A: D("3.00")},
        model_version=V4_MODEL_VERSION,
    )
    boosted = predict_dc_elo_had(
        ratings,
        home.id,
        away.id,
        competition_id=epl.id,
        kickoff_at=AS_OF,
        odds={Side.H: D("2.50"), Side.D: D("3.20"), Side.A: D("3.00")},
        xg_stats={home.id: (10.0, 2.4, 0.7), away.id: (10.0, 0.8, 1.9)},
        hdc_line="-0.5",
        hdc_odds=(D("1.65"), D("2.25")),
        hil_line="2.5",
        hil_odds=(D("1.80"), D("2.05")),
        k_rest=DEFAULT_K_REST,
        xg_weight=DEFAULT_XG_WEIGHT,
        model_version=V4_MODEL_VERSION,
    )

    assert boosted.prediction.p_home > base.prediction.p_home
    assert boosted.market_probabilities is not None
    sec = secondary_market_had_probs(
        base.prediction.score_distribution,
        hdc_line="-0.5",
        hdc_odds=(D("1.65"), D("2.25")),
    )
    assert sec is not None
    assert abs(sec[Side.H] - D("0.5769")) < D("0.02")


def test_fit_dc_glm_observations_matches_db_and_enforces_temporal_cutoff(session: Session):
    epl = _seed_comp(session, "EPL")
    arsenal = _seed_team(session, "Arsenal")
    chelsea = _seed_team(session, "Chelsea")
    everton = _seed_team(session, "Everton")

    specs = [
        (epl.id, "2025/26", arsenal.id, chelsea.id, 3, 1, AS_OF - timedelta(days=40)),
        (epl.id, "2025/26", chelsea.id, everton.id, 1, 0, AS_OF - timedelta(days=20)),
        (epl.id, "2026/27", everton.id, arsenal.id, 0, 2, AS_OF - timedelta(days=5)),
        # At or after AS_OF must be ignored by observation fitters too
        (epl.id, "2026/27", everton.id, chelsea.id, 5, 5, AS_OF),
        (epl.id, "2026/27", chelsea.id, arsenal.id, 4, 4, AS_OF + timedelta(days=1)),
    ]
    observations: list[DcMatchObservation] = []
    for comp_id, season, home_id, away_id, hg, ag, kickoff in specs:
        session.add(
            Match(
                competition_id=comp_id,
                season=season,
                kickoff_at=kickoff,
                home_team_id=home_id,
                away_team_id=away_id,
                status=MatchStatus.FINISHED,
                home_goals_90=hg,
                away_goals_90=ag,
                source_match_ids={},
                coverage_flags=[],
            )
        )
        observations.append(
            DcMatchObservation(
                competition_id=comp_id,
                season=season,
                home_team_id=home_id,
                away_team_id=away_id,
                home_goals_90=hg,
                away_goals_90=ag,
                kickoff_at=kickoff,
            )
        )
    session.flush()

    db_v3 = fit_dc_glm_ratings(session, as_of=AS_OF)
    obs_v3 = fit_dc_glm_observations(list(reversed(observations)), as_of=AS_OF)
    assert obs_v3.match_count == db_v3.match_count == 3
    assert obs_v3.mu == db_v3.mu
    assert obs_v3.home_advantage == db_v3.home_advantage
    assert obs_v3.elo == db_v3.elo

    db_v4 = fit_dc_glm_v4_ratings(session, as_of=AS_OF)
    obs_v4 = fit_dc_glm_v4_observations(list(reversed(observations)), as_of=AS_OF)
    assert obs_v4.match_count == db_v4.match_count == 3
    assert obs_v4.mu == db_v4.mu
    assert obs_v4.comp_mu_offset == db_v4.comp_mu_offset
    assert obs_v4.elo == db_v4.elo


def test_fit_dc_glm_v4_multi_league_converges_without_clamp_divergence():
    comps = [uuid.uuid5(uuid.NAMESPACE_URL, f"comp:{c}") for c in ("EPL", "BL1", "SA")]
    # Distinct scoring rates per league (BL1 highest, SA lowest) and realistic home edge
    league_scores = [
        (comps[0], [(2, 1), (1, 1), (1, 2), (2, 0), (0, 1), (2, 2)]),
        (comps[1], [(3, 2), (2, 2), (2, 3), (3, 1), (1, 2), (3, 2)]),
        (comps[2], [(1, 0), (0, 0), (1, 1), (0, 1), (2, 1), (1, 1)]),
    ]
    observations: list[DcMatchObservation] = []
    day_offset = 1
    for comp_id, patterns in league_scores:
        teams = [
            uuid.uuid5(uuid.NAMESPACE_URL, f"team:{comp_id}:{idx}")
            for idx in range(6)
        ]
        for rnd in range(8):
            for idx in range(6):
                hg, ag = patterns[(rnd + idx) % len(patterns)]
                observations.append(
                    DcMatchObservation(
                        competition_id=comp_id,
                        season="2025/26",
                        home_team_id=teams[idx],
                        away_team_id=teams[(idx + 1 + (rnd % 4)) % 6],
                        home_goals_90=hg,
                        away_goals_90=ag,
                        kickoff_at=AS_OF - timedelta(days=day_offset),
                    )
                )
                day_offset += 1

    r15 = fit_dc_glm_v4_observations(observations, as_of=AS_OF, iterations=15)
    r25 = fit_dc_glm_v4_observations(observations, as_of=AS_OF, iterations=25)

    assert 0.0 < r25.home_advantage < 0.6
    assert -0.5 < r25.mu < 0.6
    assert abs(sum(r25.comp_mu_offset.values())) < 1e-9
    assert abs(sum(r25.comp_home_adv_offset.values())) < 1e-9
    for val in (*r25.comp_mu_offset.values(), *r25.comp_home_adv_offset.values()):
        assert abs(val) < 0.49
    assert r25.comp_mu_offset[comps[1]] > r25.comp_mu_offset[comps[2]]

    assert abs(r25.mu - r15.mu) < 0.02
    assert abs(r25.home_advantage - r15.home_advantage) < 0.02
    for cid in comps:
        assert abs(r25.comp_mu_offset[cid] - r15.comp_mu_offset[cid]) < 0.02

    # Single-competition v4 must keep zero competition offsets and positive home advantage
    single = fit_dc_glm_v4_observations(
        [o for o in observations if o.competition_id == comps[0]],
        as_of=AS_OF,
    )
    assert single.comp_mu_offset == {comps[0]: 0.0}
    assert single.comp_home_adv_offset == {comps[0]: 0.0}
    assert 0.0 < single.home_advantage < 0.6


def test_secondary_market_ipf_handles_push_and_quarter_lines_without_home_inflation():
    """Exact exponential-tilt IPF must not treat PUSH or HALF_LOSE_HALF_PUSH as full losses."""
    # Symmetric baseline score grid (equal home/away strength, ~27% draw).
    base_grid = {
        (0, 0): D("0.10"),
        (1, 1): D("0.12"),
        (2, 2): D("0.05"),
        (1, 0): D("0.14"),
        (2, 0): D("0.10"),
        (2, 1): D("0.08"),
        (3, 1): D("0.045"),
        (0, 1): D("0.14"),
        (0, 2): D("0.10"),
        (1, 2): D("0.08"),
        (1, 3): D("0.045"),
    }
    assert sum(base_grid.values()) == D("1.000")

    # 1. Level Asian Handicap 0.0 at symmetric odds 1.90/1.90 must stay symmetric (P(H) == P(A))
    # and preserve draw mass (~0.27), NOT inflate P(H) to 0.50!
    dnb = secondary_market_had_probs(
        base_grid,
        hdc_line="0.0",
        hdc_odds=(D("1.90"), D("1.90")),
    )
    assert dnb is not None
    assert abs(dnb[Side.H] - dnb[Side.A]) < D("0.005")
    assert dnb[Side.D] > D("0.22")
    assert dnb[Side.H] < D("0.42")

    # 2. Quarter line 0.0/-0.5 at fair 50/50 (1.90/1.90): zero-EV requires P(H) == P(A) + 0.5*P(D).
    q_line = secondary_market_had_probs(
        base_grid,
        hdc_line="0.0/-0.5",
        hdc_odds=(D("1.90"), D("1.90")),
    )
    assert q_line is not None
    assert abs(q_line[Side.H] - (q_line[Side.A] + D("0.5") * q_line[Side.D])) < D("0.005")
    assert q_line[Side.H] < D("0.46")


def test_shin_and_adaptive_devig_behave_properly_under_high_hkjc_overround():
    from packages.models.dixon_coles import adaptive_devig, shin_devig

    # Typical HKJC ~13.2% overround HAD odds
    hkjc_odds = {Side.H: D("1.45"), Side.D: D("4.10"), Side.A: D("5.00")}
    q_shin = shin_devig(hkjc_odds)
    q_adapt = adaptive_devig(hkjc_odds)
    q_pow = power_devig(hkjc_odds)
    q_prop = proportional_devig(hkjc_odds)

    assert q_shin is not None and q_adapt is not None and q_pow is not None and q_prop is not None
    assert abs(sum(q_shin.values()) - D(1)) < D("1e-8")
    assert abs(sum(q_adapt.values()) - D(1)) < D("1e-8")
    # Under high HKJC overround, adaptive devig moderates power_devig's favorite over-sharpening.
    assert q_prop[Side.H] < q_adapt[Side.H] < q_pow[Side.H]
    assert q_pow[Side.A] < q_adapt[Side.A] < q_prop[Side.A]


def test_dc_elo_v5_regularization_no_double_ha_and_hil_helper(session: Session):
    from packages.models.dixon_coles import (
        V5_MODEL_VERSION,
        V5_PURE_MODEL_VERSION,
        fit_dc_glm_v5_ratings,
        predict_dc_elo_v5_had,
        predict_hil_from_score_distribution,
    )

    epl = _seed_comp(session, "EPL")
    home = _seed_team(session, "Arsenal")
    away = _seed_team(session, "Everton")
    # Small sample where weak L2 (0.25) severely overfits 4-0 scores.
    for days_ago in (30, 20, 10):
        _add_finished_match(
            session, epl.id, home.id, away.id, 4, 0, kickoff=AS_OF - timedelta(days=days_ago)
        )
    _add_finished_match(
        session, epl.id, away.id, home.id, 1, 1, kickoff=AS_OF - timedelta(days=5)
    )

    v4_r = fit_dc_glm_v4_ratings(session, as_of=AS_OF)
    v5_r = fit_dc_glm_v5_ratings(session, as_of=AS_OF)
    assert v5_r.model_version == V5_MODEL_VERSION

    v4_pure = predict_dc_elo_had(
        v4_r, home.id, away.id, competition_id=epl.id, kickoff_at=AS_OF, max_stat_weight=1.0
    )
    v5_pure = predict_dc_elo_v5_had(
        v5_r, home.id, away.id, competition_id=epl.id, kickoff_at=AS_OF, pure=True
    )
    assert v5_pure.prediction.model_version == V5_PURE_MODEL_VERSION
    # Stronger L2 + removing double-counted Elo HA reduces extreme overconfidence on small samples.
    assert v5_pure.prediction.p_home < v4_pure.prediction.p_home

    v5_anchored = predict_dc_elo_v5_had(
        v5_r,
        home.id,
        away.id,
        odds={Side.H: D("1.45"), Side.D: D("4.10"), Side.A: D("5.00")},
        competition_id=epl.id,
        kickoff_at=AS_OF,
        hdc_line="-0.5/-1.0",
        hdc_odds=(D("1.85"), D("1.98")),
        hil_line="2.5",
        hil_odds=(D("1.80"), D("2.00")),
    )
    assert v5_anchored.prediction.model_version == V5_MODEL_VERSION
    assert abs(
        v5_anchored.prediction.p_home + v5_anchored.prediction.p_draw + v5_anchored.prediction.p_away - D(1)
    ) < D("1e-8")

    hil_probs = predict_hil_from_score_distribution(v5_pure.prediction.score_distribution, "2.5")
    assert hil_probs is not None
    p_over, p_under = hil_probs
    assert abs(p_over + p_under - D(1)) < D("1e-8")
    assert D("0") < p_over < D("1")


def test_extract_team_xg_rates_matches_diacritics_and_aliases(session: Session):
    from packages.db.models import EvidenceRecord
    from packages.models.dixon_coles import extract_team_xg_rates

    bl = _seed_comp(session, "BUNDESLIGA")
    bayern = _seed_team(session, "FC Bayern München")
    leipzig = _seed_team(session, "RB Leipzig")
    match = Match(
        competition_id=bl.id,
        season="2026/27",
        kickoff_at=AS_OF + timedelta(hours=1),
        home_team_id=bayern.id,
        away_team_id=leipzig.id,
        status=MatchStatus.SCHEDULED,
        source_match_ids={},
        coverage_flags=[],
    )
    session.add(match)
    session.flush()
    session.add(
        EvidenceRecord(
            match_id=match.id,
            kind="xg",
            source_name="understat",
            available_at=AS_OF - timedelta(minutes=10),
            fetched_at=AS_OF - timedelta(minutes=10),
            payload={
                "teams": [
                    {"team": "Bayern Munich", "matches": 10, "npxg": "22.0", "xga": "9.0"},
                    {"team": "RasenBallsport Leipzig", "matches": 10, "npxg": "18.0", "xga": "11.0"},
                ]
            },
            payload_hash="test-xg-diacritics",
        )
    )
    session.flush()

    rates = extract_team_xg_rates(session, match, as_of=AS_OF)
    assert bayern.id in rates
    assert leipzig.id in rates
    assert abs(rates[bayern.id][1] - 2.2) < 1e-6
    assert abs(rates[leipzig.id][1] - 1.8) < 1e-6
