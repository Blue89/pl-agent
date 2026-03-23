"""
data_tools.py

Structured data retrieval and milestone detection for Premier League fixtures.
All data comes from football-data.org (free tier).

Rate limit: 10 requests/minute. One full fixture batch (~5 matches) costs:
  1 (fixtures) + 5 (h2h) + 10 (team results x2 per match) + 1 (standings) + 1 (scorers) = ~18 requests.

────────────────────────────────────────────────────────────
WHAT THIS FILE COVERS  (deterministic, no hallucination risk)
────────────────────────────────────────────────────────────
  - Upcoming PL fixtures
  - Head-to-head records (PL era, from API)
  - League standings + form
  - Current-season PL top scorers
  - Team recent results across any competition (streaks, form)

────────────────────────────────────────────────────────────
WHAT REQUIRES TAVILY WEB SEARCH  (agent's job, not this file)
────────────────────────────────────────────────────────────
The detectors below are deliberately narrow — they catch things
that can be computed from the API with certainty.  A much wider
class of interesting stats CANNOT be computed here:

  • Career goals/appearances at a specific club
      e.g. "Salah's 199th goal for Liverpool"
  • "Passed legend X" comparisons
      e.g. "If he scores, he overtakes Shearer as top PL scorer"
  • All-time records across all competitions
      e.g. "Arsenal's 100th European win"
  • Tactical / xG / pressing stats (not in free tier)
  • Injury news, squad availability, managerial context
  • Controversy or narrative from previous meetings
  • Betting odds and win probabilities

These are the most interesting stats for fans and the ones the
LLM agent should actively research via web search.  The
FixturePack produced here gives the agent grounded context
(confirmed facts) to reason from — it does not replace the
agent's research.

────────────────────────────────────────────────────────────
COMPETITION CODES (football-data.org)
────────────────────────────────────────────────────────────
  PL   - Premier League
  CL   - UEFA Champions League
  EL   - UEFA Europa League
  ECL  - UEFA Conference League
  FAC  - FA Cup
  (Carabao Cup / Community Shield not available on free tier)

Pass multiple as a comma-separated string, e.g. "PL,CL,FAC".
Note: availability of historical data varies by tier.
"""

import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

# DB is optional — gracefully no-ops if pl_stats.db doesn't exist yet
_DB_PATH = Path(__file__).parent / "pl_stats.db"
_DB_AVAILABLE = _DB_PATH.exists()

if _DB_AVAILABLE:
    from database import (
        get_approaching_club_records,
        get_all_team_corner_stats,
        get_team_corner_stats,
        get_goals_from_corners,
    )

# Sportmonks is optional — gracefully no-ops if key not configured
try:
    from sportmonks import (
        get_injury_report,
        get_current_season_corner_stats,
        get_squad_career_stats,
        SidelinedPlayer,
        TeamCornerStats,
        FD_TO_SM,
    )
    _SM_AVAILABLE = bool(os.getenv("SPORTMONKS_API_KEY"))
except ImportError:
    _SM_AVAILABLE = False

# Module-level cache so corner stats are fetched once per process run
_sm_corner_cache: list | None = None

load_dotenv()

_API_KEY = os.getenv("FOOTBALL_DATA_API_KEY")
_BASE = "https://api.football-data.org/v4"
_HEADERS = {"X-Auth-Token": _API_KEY}
_CURRENT_SEASON = 2025  # 2025-26 season


def _get(endpoint: str, params: dict = None, retries: int = 3) -> dict:
    """Raw GET with retry/backoff for 429 rate-limit errors."""
    for attempt in range(retries):
        resp = requests.get(f"{_BASE}{endpoint}", headers=_HEADERS, params=params or {})
        if resp.status_code == 429:
            wait = 12 * (attempt + 1)  # 12s, 24s, 36s
            print(f"  [rate limit] waiting {wait}s before retry...")
            time.sleep(wait)
            continue
        resp.raise_for_status()
        return resp.json()
    resp.raise_for_status()  # raise on final attempt


# ─────────────────────────────────────────────
# DATACLASSES
# ─────────────────────────────────────────────

@dataclass
class Fixture:
    id: int
    home_team: str
    home_team_id: int
    away_team: str
    away_team_id: int
    date: str          # ISO 8601 UTC, e.g. "2026-03-22T15:00:00Z"
    matchday: int
    status: str        # TIMED, SCHEDULED, FINISHED, etc.


@dataclass
class MatchResult:
    """A single completed match, tagged with the result from one team's POV."""
    date: str
    home_team: str
    home_team_id: int
    away_team: str
    away_team_id: int
    home_score: int
    away_score: int
    competition: str = "PL"   # competition code, e.g. "PL", "CL", "FAC"
    # Populated by get_team_recent_results — result from the queried team's POV
    result: str = ""           # "W", "D", or "L"


@dataclass
class H2HRecord:
    home_team: str
    home_team_id: int
    away_team: str
    away_team_id: int
    total_meetings: int
    home_team_wins: int   # wins by the home team in the UPCOMING fixture
    draws: int
    away_team_wins: int   # wins by the away team in the upcoming fixture
    recent_matches: list[MatchResult] = field(default_factory=list)


@dataclass
class TeamStanding:
    position: int
    team: str
    team_id: int
    played: int
    won: int
    draw: int
    lost: int
    goals_for: int
    goals_against: int
    goal_difference: int
    points: int
    form: str            # e.g. "W,W,D,L,W"


@dataclass
class TopScorer:
    player_name: str
    player_id: int
    team: str
    team_id: int
    goals: int
    assists: int
    penalties: int
    played: int


@dataclass
class Milestone:
    """A detected statistical milestone or near-milestone."""
    category: str       # "scorer", "h2h", "streak", "standings"
    subject: str        # player name, team name, or match name
    description: str    # Human-readable fact
    gap: int            # How many more occurrences until milestone (0 = already at it)


# ─────────────────────────────────────────────
# API FUNCTIONS
# ─────────────────────────────────────────────

def get_upcoming_fixtures(days_ahead: int = 7) -> list[Fixture]:
    """
    Return Premier League fixtures in the next `days_ahead` days.
    """
    today = datetime.now(timezone.utc)
    date_from = today.strftime("%Y-%m-%d")
    date_to = (today + timedelta(days=days_ahead)).strftime("%Y-%m-%d")

    data = _get("/competitions/PL/matches", {"dateFrom": date_from, "dateTo": date_to})

    fixtures = []
    for m in data.get("matches", []):
        fixtures.append(Fixture(
            id=m["id"],
            home_team=m["homeTeam"]["shortName"],
            home_team_id=m["homeTeam"]["id"],
            away_team=m["awayTeam"]["shortName"],
            away_team_id=m["awayTeam"]["id"],
            date=m["utcDate"],
            matchday=m["matchday"],
            status=m["status"],
        ))
    return fixtures


def get_h2h(fixture_id: int, limit: int = 20) -> H2HRecord:
    """
    Return the head-to-head record for an upcoming fixture.
    Aggregates are calculated from the returned matches array
    (more reliable than the API's own aggregate object).
    `limit` controls how many past meetings to fetch.
    """
    data = _get(f"/matches/{fixture_id}/head2head", {"limit": limit})

    # The aggregates block identifies the two teams as home/away for the *upcoming* fixture
    agg = data.get("aggregates", {})
    home_id = agg.get("homeTeam", {}).get("id")
    home_name = agg.get("homeTeam", {}).get("name", "")
    away_id = agg.get("awayTeam", {}).get("id")
    away_name = agg.get("awayTeam", {}).get("name", "")

    results = []
    home_wins = draws = away_wins = 0

    for m in data.get("matches", []):
        if m["score"]["winner"] is None:
            continue  # skip matches without a result

        h_id = m["homeTeam"]["id"]
        a_id = m["awayTeam"]["id"]
        h_score = m["score"]["fullTime"]["home"] or 0
        a_score = m["score"]["fullTime"]["away"] or 0
        winner = m["score"]["winner"]  # "HOME_TEAM", "AWAY_TEAM", "DRAW"

        mr = MatchResult(
            date=m["utcDate"][:10],
            home_team=m["homeTeam"]["shortName"],
            home_team_id=h_id,
            away_team=m["awayTeam"]["shortName"],
            away_team_id=a_id,
            home_score=h_score,
            away_score=a_score,
        )
        results.append(mr)

        # Count wins from the perspective of the upcoming fixture's home/away teams
        if winner == "DRAW":
            draws += 1
        elif winner == "HOME_TEAM":
            if h_id == home_id:
                home_wins += 1
            else:
                away_wins += 1
        elif winner == "AWAY_TEAM":
            if a_id == home_id:
                home_wins += 1
            else:
                away_wins += 1

    # Supplement with DB matches missing from fd.org free-tier H2H
    if _DB_AVAILABLE and home_id and away_id:
        existing_dates = {r.date for r in results}
        import sqlite3 as _sqlite3
        conn = _sqlite3.connect(str(_DB_PATH))
        conn.row_factory = _sqlite3.Row
        db_rows = conn.execute(
            """SELECT m.date, m.home_team_fd_id, m.away_team_fd_id,
                      m.home_score, m.away_score,
                      th.name AS hname, th.short_name AS hshort,
                      ta.name AS aname, ta.short_name AS ashort
               FROM matches m
               JOIN teams th ON th.fd_id = m.home_team_fd_id
               JOIN teams ta ON ta.fd_id = m.away_team_fd_id
               WHERE ((m.home_team_fd_id = ? AND m.away_team_fd_id = ?)
                   OR (m.home_team_fd_id = ? AND m.away_team_fd_id = ?))
                 AND m.competition = 'PL'
                 AND m.status = 'FINISHED'
               ORDER BY m.date DESC""",
            (home_id, away_id, away_id, home_id),
        ).fetchall()
        conn.close()
        for row in db_rows:
            if row["date"][:10] in existing_dates:
                continue
            h_id = row["home_team_fd_id"]
            a_id = row["away_team_fd_id"]
            h_score = row["home_score"] or 0
            a_score = row["away_score"] or 0
            if h_score > a_score:
                winner = "HOME_TEAM"
            elif a_score > h_score:
                winner = "AWAY_TEAM"
            else:
                winner = "DRAW"
            mr = MatchResult(
                date=row["date"][:10],
                home_team=row["hshort"] or row["hname"],
                home_team_id=h_id,
                away_team=row["ashort"] or row["aname"],
                away_team_id=a_id,
                home_score=h_score,
                away_score=a_score,
            )
            results.append(mr)
            existing_dates.add(row["date"][:10])
            if winner == "DRAW":
                draws += 1
            elif winner == "HOME_TEAM":
                if h_id == home_id:
                    home_wins += 1
                else:
                    away_wins += 1
            else:
                if a_id == home_id:
                    home_wins += 1
                else:
                    away_wins += 1
        results.sort(key=lambda r: r.date, reverse=True)

    return H2HRecord(
        home_team=home_name,
        home_team_id=home_id,
        away_team=away_name,
        away_team_id=away_id,
        total_meetings=len(results),
        home_team_wins=home_wins,
        draws=draws,
        away_team_wins=away_wins,
        recent_matches=results,
    )


def get_standings() -> list[TeamStanding]:
    """Return the current Premier League table, top to bottom."""
    data = _get("/competitions/PL/standings", {"season": _CURRENT_SEASON})

    table = data["standings"][0]["table"]
    standings = []
    for row in table:
        standings.append(TeamStanding(
            position=row["position"],
            team=row["team"]["shortName"],
            team_id=row["team"]["id"],
            played=row["playedGames"],
            won=row["won"],
            draw=row["draw"],
            lost=row["lost"],
            goals_for=row["goalsFor"],
            goals_against=row["goalsAgainst"],
            goal_difference=row["goalDifference"],
            points=row["points"],
            form=row["form"] or "",
        ))
    return standings


def get_top_scorers(limit: int = 30) -> list[TopScorer]:
    """Return the top scorers for the current Premier League season."""
    data = _get("/competitions/PL/scorers", {"season": _CURRENT_SEASON, "limit": limit})

    scorers = []
    for s in data.get("scorers", []):
        scorers.append(TopScorer(
            player_name=s["player"]["name"],
            player_id=s["player"]["id"],
            team=s["team"]["shortName"],
            team_id=s["team"]["id"],
            goals=s.get("goals") or 0,
            assists=s.get("assists") or 0,
            penalties=s.get("penalties") or 0,
            played=s.get("playedMatches") or 0,
        ))
    return scorers


def get_team_recent_results(
    team_id: int,
    limit: int = 10,
    competition_codes: str = "PL",
) -> list[MatchResult]:
    """
    Return the last `limit` finished matches for a team, oldest-first.
    Each result is tagged W/D/L from that team's perspective.

    competition_codes: comma-separated codes, e.g. "PL" or "PL,CL,FAC".
      Use "PL" for league form/streaks.
      Use "PL,CL,EL,FAC" to capture all-competition goals and appearance runs.
      See module docstring for available codes.
    """
    data = _get(
        f"/teams/{team_id}/matches",
        {
            "competitions": competition_codes,
            "season": _CURRENT_SEASON,
            "status": "FINISHED",
            "limit": limit,
        },
    )

    results = []
    for m in data.get("matches", []):
        h_id = m["homeTeam"]["id"]
        h_score = m["score"]["fullTime"]["home"] or 0
        a_score = m["score"]["fullTime"]["away"] or 0
        winner = m["score"]["winner"]
        comp_code = m.get("competition", {}).get("code", competition_codes)

        if winner == "DRAW":
            result = "D"
        elif (winner == "HOME_TEAM" and h_id == team_id) or (winner == "AWAY_TEAM" and h_id != team_id):
            result = "W"
        else:
            result = "L"

        results.append(MatchResult(
            date=m["utcDate"][:10],
            home_team=m["homeTeam"]["shortName"],
            home_team_id=h_id,
            away_team=m["awayTeam"]["shortName"],
            away_team_id=m["awayTeam"]["id"],
            home_score=h_score,
            away_score=a_score,
            competition=comp_code,
            result=result,
        ))
    return results


# ─────────────────────────────────────────────
# MILESTONE DETECTION HELPERS
# ─────────────────────────────────────────────

_GOAL_THRESHOLDS = [10, 15, 20, 25, 30, 35, 40]  # season goal milestones worth flagging


def detect_scoring_milestones(
    scorers: list[TopScorer],
    team_ids: set[int] | None = None,
    proximity: int = 3,
) -> list[Milestone]:
    """
    Flag scorers who are within `proximity` goals of a round-number threshold.
    If `team_ids` is provided, only check players from those teams.
    """
    milestones = []
    for s in scorers:
        if team_ids and s.team_id not in team_ids:
            continue
        for threshold in _GOAL_THRESHOLDS:
            gap = threshold - s.goals
            if 0 < gap <= proximity:
                milestones.append(Milestone(
                    category="scorer",
                    subject=s.player_name,
                    description=(
                        f"{s.player_name} ({s.team}) has {s.goals} PL goals this season — "
                        f"needs {gap} more to reach {threshold}."
                    ),
                    gap=gap,
                ))
                break  # only flag the nearest threshold per player
    return milestones


def get_current_streak(results: list[MatchResult]) -> tuple[str, int]:
    """
    Return the current streak type and length from the most recent results.
    Results must be ordered oldest-first (as returned by get_team_recent_results).

    Returns:
        ("winning", N)   — N consecutive wins
        ("unbeaten", N)  — N consecutive wins+draws (reported when no pure win streak ≥ 2)
        ("losing", N)    — N consecutive losses
        ("winless", N)   — N consecutive losses+draws
        ("none", 0)      — mixed recent form
    """
    if not results:
        return ("none", 0)

    # Walk backwards from the most recent match
    ordered = list(reversed(results))
    last = ordered[0].result

    count = 0
    for r in ordered:
        if r.result == last:
            count += 1
        else:
            break

    if last == "W":
        return ("winning", count)
    if last == "L":
        return ("losing", count)

    # last == "D" — check for unbeaten / winless
    unbeaten_count = 0
    for r in ordered:
        if r.result in ("W", "D"):
            unbeaten_count += 1
        else:
            break

    winless_count = 0
    for r in ordered:
        if r.result in ("L", "D"):
            winless_count += 1
        else:
            break

    if unbeaten_count >= winless_count:
        return ("unbeaten", unbeaten_count)
    return ("winless", winless_count)


def detect_streak_milestones(
    team_name: str,
    results: list[MatchResult],
    min_streak: int = 5,
) -> list[Milestone]:
    """
    Flag any current streak of length >= min_streak (default 5).
    Also notes the next round-number threshold if within reach.

    Unlike the scorer/h2h detectors, this does NOT require the streak to be
    near a threshold — a 7-game unbeaten run is inherently notable.
    """
    streak_type, count = get_current_streak(results)
    if streak_type == "none" or count < min_streak:
        return []

    # Find the next round-number milestone above the current count
    _STREAK_THRESHOLDS = [5, 10, 15, 20, 25, 30]
    next_threshold = next((t for t in _STREAK_THRESHOLDS if t > count), None)
    gap = next_threshold - count if next_threshold else 0

    win_or_draw = " or draw" if streak_type == "unbeaten" else ""
    suffix = (
        f" A win{win_or_draw} here would extend it to {count + 1}"
        + (f" — one short of {next_threshold}." if gap == 1 else ".")
        if next_threshold and gap <= 3
        else ""
    )

    description = (
        f"{team_name} are on a {count}-game {streak_type} run in the PL.{suffix}"
    )

    return [Milestone(
        category="streak",
        subject=team_name,
        description=description,
        gap=gap,
    )]


def detect_h2h_milestones(h2h: H2HRecord) -> list[Milestone]:
    """
    Flag interesting head-to-head facts: dominant records, even series, milestone meetings.
    """
    milestones = []
    total = h2h.total_meetings
    hw = h2h.home_team_wins
    aw = h2h.away_team_wins
    d = h2h.draws

    # Milestone meeting numbers
    _MEETING_THRESHOLDS = [25, 50, 75, 100]
    for threshold in _MEETING_THRESHOLDS:
        gap = threshold - total
        if 0 < gap <= 2:
            milestones.append(Milestone(
                category="h2h",
                subject=f"{h2h.home_team} vs {h2h.away_team}",
                description=(
                    f"This will be the {total + gap}th PL meeting between "
                    f"{h2h.home_team} and {h2h.away_team}."
                ),
                gap=gap,
            ))

    # Perfectly even series
    if hw == aw and total >= 6:
        milestones.append(Milestone(
            category="h2h",
            subject=f"{h2h.home_team} vs {h2h.away_team}",
            description=(
                f"The PL series is perfectly level: {hw} wins each, {d} draws from {total} meetings."
            ),
            gap=0,
        ))

    # Heavy dominance (one team won 70%+ of decided matches)
    decided = hw + aw
    if decided >= 5:
        for team, wins, opponent in [
            (h2h.home_team, hw, h2h.away_team),
            (h2h.away_team, aw, h2h.home_team),
        ]:
            if wins / decided >= 0.70:
                milestones.append(Milestone(
                    category="h2h",
                    subject=f"{h2h.home_team} vs {h2h.away_team}",
                    description=(
                        f"{team} have dominated this fixture: {wins}W / {d}D / {decided - wins}L "
                        f"in {total} PL meetings vs {opponent}."
                    ),
                    gap=0,
                ))

    return milestones


def detect_standings_milestones(
    standings: list[TeamStanding],
    team_ids: set[int],
) -> list[Milestone]:
    """
    Flag standings-based facts for the two teams in a fixture:
    top-of-table clashes, relegation battles, goal-scoring records, etc.
    """
    milestones = []
    relevant = [s for s in standings if s.team_id in team_ids]

    positions = {s.team_id: s.position for s in relevant}
    pos_list = sorted(positions.values())

    # Top-of-table clash
    if pos_list and pos_list[0] <= 2:
        teams_in_top2 = [s for s in relevant if s.position <= 2]
        if len(teams_in_top2) == 2:
            milestones.append(Milestone(
                category="standings",
                subject=" vs ".join(s.team for s in teams_in_top2),
                description=(
                    f"Top-of-the-table clash: "
                    + " vs ".join(f"{s.team} ({s.position}st/nd, {s.points}pts)" for s in teams_in_top2)
                ),
                gap=0,
            ))

    # Relegation zone (positions 18-20)
    relegation_teams = [s for s in relevant if s.position >= 18]
    if len(relegation_teams) == 2:
        milestones.append(Milestone(
            category="standings",
            subject=" vs ".join(s.team for s in relegation_teams),
            description=(
                "Six-pointer in the relegation zone: "
                + " vs ".join(f"{s.team} ({s.position}th, {s.points}pts)" for s in relegation_teams)
            ),
            gap=0,
        ))

    # Points gap at top (title race tension)
    if len(relevant) == 2:
        s1, s2 = sorted(relevant, key=lambda s: s.position)
        pts_gap = abs(s1.points - s2.points)
        if pts_gap <= 3 and s1.position <= 6:
            milestones.append(Milestone(
                category="standings",
                subject=f"{s1.team} vs {s2.team}",
                description=(
                    f"{s1.team} ({s1.position}th, {s1.points}pts) host {s2.team} "
                    f"({s2.position}th, {s2.points}pts) — just {pts_gap} point(s) between them."
                ),
                gap=0,
            ))

    return milestones


# ─────────────────────────────────────────────
# FIXTURE PRIORITY SCORING
# ─────────────────────────────────────────────

@dataclass
class FixturePriority:
    score: int           # higher = more interesting, pick first
    label: str           # "title_race", "relegation", "top_vs_bottom", "standard"
    context: str         # one-line human-readable reason for the score


def score_fixture_priority(
    fixture: "Fixture",
    standings: list[TeamStanding],
) -> FixturePriority:
    """
    Score an upcoming fixture by narrative weight so the agent can prioritise
    the most interesting games when there are more fixtures than budget allows.

    Scoring:
      25  — title race: both teams in top 3 AND within 6 pts of each other
      20  — both teams in top 3
      18  — relegation six-pointer: both in bottom 4
      15  — leader vs. relegation side (top vs. bottom narrative)
      12  — one team in top 3, other in top 6 (title shape)
      10  — either team in bottom 3 (relegation pressure)
       7  — either team in bottom 6 (threatened)
       5  — either team in top 6
       0  — standard mid-table
    """
    s = {row.team_id: row for row in standings}
    hs = s.get(fixture.home_team_id)
    aws = s.get(fixture.away_team_id)

    if not hs or not aws:
        return FixturePriority(score=0, label="standard", context="Standings not available.")

    hp, ap = hs.position, aws.position
    hpts, apts = hs.points, aws.points

    # Title race
    if hp <= 3 and ap <= 3:
        pts_gap = abs(hpts - apts)
        if pts_gap <= 6:
            ctx = (f"{hs.team} ({hp}th, {hpts}pts) vs {aws.team} ({ap}th, {apts}pts) "
                   f"— {pts_gap}-point gap at the top.")
            return FixturePriority(score=25, label="title_race", context=ctx)
        ctx = f"Top-3 clash: {hs.team} ({hp}th) vs {aws.team} ({ap}th)."
        return FixturePriority(score=20, label="title_race", context=ctx)

    # Relegation six-pointer
    if hp >= 17 and ap >= 17:
        drop_pts = max(hpts, apts)
        ctx = (f"Relegation six-pointer: {hs.team} ({hp}th, {hpts}pts) "
               f"vs {aws.team} ({ap}th, {apts}pts). "
               f"Loser drops deeper into the bottom three.")
        return FixturePriority(score=18, label="relegation", context=ctx)

    # Top vs. bottom
    if (hp <= 3 and ap >= 17) or (ap <= 3 and hp >= 17):
        leader = hs if hp <= 3 else aws
        bottom = aws if hp <= 3 else hs
        ctx = (f"Contrast: {leader.team} ({leader.position}th, title contenders) "
               f"vs {bottom.team} ({bottom.position}th, fighting relegation).")
        return FixturePriority(score=15, label="top_vs_bottom", context=ctx)

    # One top-3 team against top-6 rival
    positions = sorted([hp, ap])
    if positions[0] <= 3 and positions[1] <= 6:
        ctx = f"Top-6 clash with title implications: {hs.team} ({hp}th) vs {aws.team} ({ap}th)."
        return FixturePriority(score=12, label="top6_clash", context=ctx)

    # Relegation pressure (one team in bottom 3)
    if hp >= 18 or ap >= 18:
        threatened = hs if hp >= 18 else aws
        ctx = f"{threatened.team} ({threatened.position}th, {threatened.points}pts) need points to survive."
        return FixturePriority(score=10, label="relegation", context=ctx)

    # Threatened (bottom 6)
    if hp >= 15 or ap >= 15:
        threatened = hs if hp >= 15 else aws
        ctx = f"{threatened.team} ({threatened.position}th) in the danger zone."
        return FixturePriority(score=7, label="relegation", context=ctx)

    # Top-6 interest
    if hp <= 6 or ap <= 6:
        ctx = f"{hs.team} ({hp}th) vs {aws.team} ({ap}th) — top-half battle."
        return FixturePriority(score=5, label="top6", context=ctx)

    return FixturePriority(score=0, label="standard",
                           context=f"{hs.team} ({hp}th) vs {aws.team} ({ap}th).")


# ─────────────────────────────────────────────
# CONVENIENCE: FULL FIXTURE PACK
# ─────────────────────────────────────────────

@dataclass
class CornerContext:
    """Historical set-piece context from the local database (2023–2024 seasons)."""
    home_corners_for: int          # total corners taken by home team
    home_corners_against: int      # total corners conceded by home team
    away_corners_for: int
    away_corners_against: int
    home_corner_goals: int         # goals scored FROM corners (requires match events)
    away_corner_goals: int
    home_matches: int              # matches with stats available
    away_matches: int
    home_rank: int | None          # rank in PL by corners taken (1 = most)
    away_rank: int | None
    home_concede_rank: int | None  # rank by corners conceded (1 = concedes most)
    away_concede_rank: int | None
    season: int                    # which season the stats are from


@dataclass
class FixturePack:
    """
    All structured data for a single upcoming fixture, ready for the analyst agent.

    home_results / away_results: PL-only, used for league streak detection.
    home_results_all / away_results_all: across all competitions (PL + CL + EL + FAC).
      These give the agent context for all-competition form, goal streaks, etc.
      Will be empty if the team isn't in European competition this season.

    approaching_records: players close to all-time club records (from local DB).
    corner_context: historical set-piece stats (from local DB, 2023–2024 seasons).
    """
    fixture: Fixture
    h2h: H2HRecord
    home_results: list[MatchResult]           # PL only
    away_results: list[MatchResult]           # PL only
    home_results_all: list[MatchResult]       # all competitions
    away_results_all: list[MatchResult]       # all competitions
    home_standing: TeamStanding | None
    away_standing: TeamStanding | None
    milestones: list[Milestone]
    approaching_records: list[dict] = field(default_factory=list)
    corner_context: CornerContext | None = None          # from local DB (historical)
    injury_report: list["SidelinedPlayer"] = field(default_factory=list)  # from Sportmonks (live)
    sm_corners: list["TeamCornerStats"] | None = None    # current-season corners (Sportmonks)
    home_squad_careers: list = field(default_factory=list)  # PlayerCareerAtClub, top 5 by PL goals
    away_squad_careers: list = field(default_factory=list)  # PlayerCareerAtClub, top 5 by PL goals
    priority: "FixturePriority | None" = None            # narrative weight score


_ALL_COMP_CODES = "PL,CL,EL,ECL,FAC"


def build_fixture_pack(
    fixture: Fixture,
    standings: list[TeamStanding],
    scorers: list[TopScorer],
) -> FixturePack:
    """
    Pull all data for one fixture and run milestone detection.
    Makes 5 API calls: h2h + PL results x2 + all-comp results x2.
    Also queries the local DB for approaching records and historical corner stats.
    """
    h2h = get_h2h(fixture.id)
    home_results = get_team_recent_results(fixture.home_team_id, competition_codes="PL")
    away_results = get_team_recent_results(fixture.away_team_id, competition_codes="PL")
    home_results_all = get_team_recent_results(
        fixture.home_team_id, limit=15, competition_codes=_ALL_COMP_CODES
    )
    away_results_all = get_team_recent_results(
        fixture.away_team_id, limit=15, competition_codes=_ALL_COMP_CODES
    )

    standings_map = {s.team_id: s for s in standings}
    home_standing = standings_map.get(fixture.home_team_id)
    away_standing = standings_map.get(fixture.away_team_id)

    team_ids = {fixture.home_team_id, fixture.away_team_id}

    milestones: list[Milestone] = []
    milestones += detect_scoring_milestones(scorers, team_ids=team_ids)
    milestones += detect_streak_milestones(fixture.home_team, home_results)
    milestones += detect_streak_milestones(fixture.away_team, away_results)
    milestones += detect_h2h_milestones(h2h)
    milestones += detect_standings_milestones(standings, team_ids)

    # ── DB-enriched data (graceful no-op if DB unavailable or empty) ──
    approaching_records: list[dict] = []
    corner_context: CornerContext | None = None

    # ── Sportmonks live data (graceful no-op if key not configured) ──
    injury_report: list[SidelinedPlayer] = []
    sm_corners: list[TeamCornerStats] | None = None
    home_squad_careers: list = []
    away_squad_careers: list = []

    if _SM_AVAILABLE:
        global _sm_corner_cache
        try:
            injury_report = get_injury_report(fixture.home_team_id, fixture.away_team_id)
        except Exception as e:
            print(f"  [sportmonks] injury report failed: {e}")
            injury_report = []

        try:
            if _sm_corner_cache is None:
                print("  Fetching current-season corner stats from Sportmonks...")
                _sm_corner_cache = get_current_season_corner_stats()
            sm_corners = _sm_corner_cache
        except Exception as e:
            print(f"  [sportmonks] corner stats failed: {e}")
            sm_corners = None

        home_sm_id = FD_TO_SM.get(fixture.home_team_id)
        away_sm_id = FD_TO_SM.get(fixture.away_team_id)
        try:
            if home_sm_id:
                print(f"  Fetching squad career stats for {fixture.home_team}...")
                home_squad_careers = get_squad_career_stats(home_sm_id)[:5]
        except Exception as e:
            print(f"  [sportmonks] home squad careers failed: {e}")
        try:
            if away_sm_id:
                print(f"  Fetching squad career stats for {fixture.away_team}...")
                away_squad_careers = get_squad_career_stats(away_sm_id)[:5]
        except Exception as e:
            print(f"  [sportmonks] away squad careers failed: {e}")

    if _DB_AVAILABLE:
        # Approaching club records (85% proximity by default)
        approaching_records = get_approaching_club_records(list(team_ids))

        # Historical corner stats — use most recent available season (2024)
        # api-sports.io free plan covers 2022–2024; current season not available
        _DB_SEASON = _CURRENT_SEASON - 1
        all_corner_stats = get_all_team_corner_stats(_DB_SEASON)

        if all_corner_stats:
            # Build ranking maps
            corners_for_rank  = {r["fd_id"]: i + 1 for i, r in enumerate(all_corner_stats)}
            corners_vs_rank   = {
                r["fd_id"]: i + 1
                for i, r in enumerate(
                    sorted(all_corner_stats, key=lambda x: x["corners_for"], reverse=True)
                )
            }

            home_cs = get_team_corner_stats(fixture.home_team_id, _DB_SEASON)
            away_cs = get_team_corner_stats(fixture.away_team_id, _DB_SEASON)

            if home_cs["matches_with_stats"] > 0 or away_cs["matches_with_stats"] > 0:
                # Rank by corners conceded (proxy: opponents' corners_for against this team)
                concede_sorted = sorted(all_corner_stats,
                                        key=lambda x: x["corners_for"], reverse=True)
                concede_rank = {r["fd_id"]: i + 1 for i, r in enumerate(concede_sorted)}

                corner_context = CornerContext(
                    home_corners_for=home_cs["corners_for"],
                    home_corners_against=home_cs["corners_against"],
                    away_corners_for=away_cs["corners_for"],
                    away_corners_against=away_cs["corners_against"],
                    home_corner_goals=get_goals_from_corners(fixture.home_team_id, _DB_SEASON),
                    away_corner_goals=get_goals_from_corners(fixture.away_team_id, _DB_SEASON),
                    home_matches=home_cs["matches_with_stats"],
                    away_matches=away_cs["matches_with_stats"],
                    home_rank=corners_for_rank.get(fixture.home_team_id),
                    away_rank=corners_for_rank.get(fixture.away_team_id),
                    home_concede_rank=concede_rank.get(fixture.home_team_id),
                    away_concede_rank=concede_rank.get(fixture.away_team_id),
                    season=_DB_SEASON,
                )

    return FixturePack(
        fixture=fixture,
        h2h=h2h,
        home_results=home_results,
        away_results=away_results,
        home_results_all=home_results_all,
        away_results_all=away_results_all,
        home_standing=home_standing,
        away_standing=away_standing,
        milestones=milestones,
        approaching_records=approaching_records,
        corner_context=corner_context,
        injury_report=injury_report,
        sm_corners=sm_corners,
        home_squad_careers=home_squad_careers,
        away_squad_careers=away_squad_careers,
        priority=score_fixture_priority(fixture, standings),
    )
