"""
sportmonks.py

Sportmonks Football API v3 integration.

Provides:
  - Injury/suspension reports per team (live, ~4h refresh)
  - Current-season corner stats per team (live, replaces stale DB data)
  - Player career goals/appearances at a specific club (live, multi-season)

Rate limit: 2000 requests per hour on Starter plan (checked dynamically).
League IDs: PL=8, Carabao Cup=27, FA Cup=24.
Season IDs: 2025/26=25583, 2024/25=23614, 2023/24=21646.
"""

import os
import time
from dataclasses import dataclass
from functools import lru_cache

import requests
from dotenv import load_dotenv

load_dotenv()

_KEY = os.getenv("SPORTMONKS_API_KEY")
_BASE = "https://api.sportmonks.com/v3/football"

# Current PL season IDs (update when season rolls over)
PL_LEAGUE_ID = 8
PL_SEASON_CURRENT = 25583   # 2025/26
PL_SEASON_PREV = 23614      # 2024/25
PL_SEASON_PREV2 = 21646     # 2023/24

# Stat type_ids (from /v3/football/types)
_T_GOALS = 52
_T_ASSISTS = 79
_T_APPEARANCES = 321
_T_MINUTES = 119
_T_RATING = 118
_T_CORNERS = 34
_T_SHOTS_TOTAL = 42
_T_SHOTS_ON_TARGET = 86

# ── Football-data.org fd_id → Sportmonks team id ──────────────────────────
FD_TO_SM: dict[int, int] = {
    1044: 52,   # AFC Bournemouth
    57:   19,   # Arsenal
    58:   15,   # Aston Villa
    402:  236,  # Brentford
    397:  78,   # Brighton & Hove Albion
    328:  27,   # Burnley
    61:   18,   # Chelsea
    354:  51,   # Crystal Palace
    62:   13,   # Everton
    63:   11,   # Fulham
    349:  116,  # Ipswich Town
    341:  71,   # Leeds United
    338:  42,   # Leicester City
    64:   8,    # Liverpool
    389:  52,   # Luton Town (not in recent PL, placeholder)
    65:   9,    # Manchester City
    66:   14,   # Manchester United
    67:   20,   # Newcastle United
    351:  63,   # Nottingham Forest
    356:  None, # Sheffield United (not in recent SM data)
    340:  65,   # Southampton
    71:   3,    # Sunderland
    73:   6,    # Tottenham Hotspur
    563:  1,    # West Ham United
    76:   29,   # Wolverhampton Wanderers
}


# ─────────────────────────────────────────────
# HTTP
# ─────────────────────────────────────────────

def _get(endpoint: str, params: dict = None, retries: int = 3) -> dict:
    """Raw GET with retry/backoff on 429."""
    p = {"api_token": _KEY, **(params or {})}
    for attempt in range(retries):
        resp = requests.get(f"{_BASE}{endpoint}", params=p)
        if resp.status_code == 429:
            wait = 12 * (attempt + 1)
            print(f"  [sportmonks rate limit] waiting {wait}s...")
            time.sleep(wait)
            continue
        resp.raise_for_status()
        return resp.json()
    resp.raise_for_status()


def _paginate(endpoint: str, params: dict = None) -> list:
    """Fetch all pages of a paginated endpoint."""
    results = []
    p = {**(params or {}), "per_page": 100, "page": 1}
    while True:
        data = _get(endpoint, p)
        results.extend(data.get("data", []))
        pagination = data.get("pagination", {})
        if not pagination.get("has_more"):
            break
        p["page"] += 1
    return results


# ─────────────────────────────────────────────
# INJURY / SUSPENSION REPORT
# ─────────────────────────────────────────────

@dataclass
class SidelinedPlayer:
    name: str
    category: str       # "injury" or "suspension"
    team: str           # "home" or "away"
    start_date: str
    end_date: str | None
    games_missed: int


def get_injury_report(home_fd_id: int, away_fd_id: int) -> list[SidelinedPlayer]:
    """
    Return current injuries and suspensions for both teams.
    Only returns players not yet recovered (completed=False).
    """
    result = []
    for fd_id, label in [(home_fd_id, "home"), (away_fd_id, "away")]:
        sm_id = FD_TO_SM.get(fd_id)
        if not sm_id:
            continue
        try:
            data = _get(f"/teams/{sm_id}", {"include": "sidelined.player"})
            team = data.get("data", {})
            for entry in team.get("sidelined", []):
                if entry.get("completed"):
                    continue
                # Skip entries with no end date and >60 games missed (stale records)
                if not entry.get("end_date") and (entry.get("games_missed") or 0) > 60:
                    continue
                p = entry.get("player", {})
                result.append(SidelinedPlayer(
                    name=p.get("common_name") or p.get("name", "Unknown"),
                    category=entry.get("category", "injury"),
                    team=label,
                    start_date=entry.get("start_date", ""),
                    end_date=entry.get("end_date"),
                    games_missed=entry.get("games_missed", 0),
                ))
        except Exception as e:
            print(f"  [sportmonks] injury fetch failed for fd_id={fd_id}: {e}")
    return result


# ─────────────────────────────────────────────
# CURRENT-SEASON CORNER STATS
# ─────────────────────────────────────────────

@dataclass
class TeamCornerStats:
    sm_team_id: int
    team_name: str
    corners_for: float      # average per match
    corners_against: float  # average per match
    matches: int
    rank_for: int | None    # ranked among all PL teams for corners taken
    rank_against: int | None  # ranked for corners conceded (1 = most conceded)


def get_current_season_corner_stats(season_id: int = PL_SEASON_CURRENT) -> list[TeamCornerStats]:
    """
    Compute average corner stats for all PL teams this season
    from completed fixtures.  Returns a list sorted by corners_for desc.

    Uses the /rounds/seasons endpoint to get all fixtures for the season
    (the plain /fixtures endpoint doesn't support season filtering on Starter).
    """
    # Fetch all rounds with nested fixtures + statistics in one call
    rounds = _paginate("/rounds/seasons/" + str(season_id), {
        "include": "fixtures.statistics.type;fixtures.participants",
    })
    fixtures = [f for rd in rounds for f in rd.get("fixtures", [])]

    # Accumulate corners per team
    corners_for: dict[int, int] = {}
    corners_against: dict[int, int] = {}
    match_count: dict[int, int] = {}
    team_names: dict[int, str] = {}

    for f in fixtures:
        # Only count finished matches (state_id 5 = finished)
        if f.get("state_id") != 5:
            continue
        participants = f.get("participants", [])
        home_id = next((p["id"] for p in participants if p.get("meta", {}).get("location") == "home"), None)
        away_id = next((p["id"] for p in participants if p.get("meta", {}).get("location") == "away"), None)
        for p in participants:
            team_names[p["id"]] = p.get("name", "")

        stats = f.get("statistics", [])
        home_corners = next((s["data"]["value"] for s in stats if s.get("type_id") == _T_CORNERS and s.get("location") == "home"), None)
        away_corners = next((s["data"]["value"] for s in stats if s.get("type_id") == _T_CORNERS and s.get("location") == "away"), None)

        if home_corners is None or away_corners is None or home_id is None or away_id is None:
            continue

        for tid, cf, ca in [(home_id, home_corners, away_corners), (away_id, away_corners, home_corners)]:
            corners_for[tid] = corners_for.get(tid, 0) + cf
            corners_against[tid] = corners_against.get(tid, 0) + ca
            match_count[tid] = match_count.get(tid, 0) + 1

    if not match_count:
        return []

    # Build result objects with averages
    results = []
    for tid, matches in match_count.items():
        if matches == 0:
            continue
        results.append(TeamCornerStats(
            sm_team_id=tid,
            team_name=team_names.get(tid, str(tid)),
            corners_for=round(corners_for[tid] / matches, 1),
            corners_against=round(corners_against[tid] / matches, 1),
            matches=matches,
            rank_for=None,
            rank_against=None,
        ))

    # Assign ranks
    results.sort(key=lambda x: x.corners_for, reverse=True)
    for i, r in enumerate(results):
        r.rank_for = i + 1

    results_by_against = sorted(results, key=lambda x: x.corners_against, reverse=True)
    for i, r in enumerate(results_by_against):
        r.rank_against = i + 1

    return results


# ─────────────────────────────────────────────
# PLAYER CAREER STATS AT A CLUB
# ─────────────────────────────────────────────

@dataclass
class PlayerCareerAtClub:
    player_id: int
    player_name: str
    sm_team_id: int
    goals_pl: int
    assists_pl: int
    appearances_pl: int
    goals_all: int          # all competitions at this club
    appearances_all: int
    rating_avg: float | None


def get_player_career_at_club(sm_player_id: int, sm_team_id: int) -> PlayerCareerAtClub | None:
    """
    Sum all PL seasons for a player at a specific club.
    Returns career totals at that club.
    """
    try:
        data = _get(f"/players/{sm_player_id}", {
            "include": "statistics.details.type;statistics.season",
        })
        p = data.get("data", {})
        stats = p.get("statistics", [])

        goals_pl = assists_pl = apps_pl = goals_all = apps_all = 0
        ratings = []

        for s in stats:
            if s.get("team_id") != sm_team_id:
                continue
            season = s.get("season", {})
            league_id = season.get("league_id")
            details = s.get("details", [])

            def _val(type_id: int):
                d = next((d for d in details if d.get("type_id") == type_id), None)
                if not d:
                    return None
                v = d.get("value", {})
                if isinstance(v, dict):
                    return v.get("total")
                return v

            goals = _val(_T_GOALS) or 0
            assists = _val(_T_ASSISTS) or 0
            apps = _val(_T_APPEARANCES) or 0

            goals_all += goals
            apps_all += apps

            if league_id == PL_LEAGUE_ID:
                goals_pl += goals
                assists_pl += assists
                apps_pl += apps
                rating_d = next((d for d in details if d.get("type_id") == _T_RATING), None)
                if rating_d:
                    rv = rating_d.get("value", {})
                    if isinstance(rv, dict) and rv.get("average"):
                        ratings.append(rv["average"])

        return PlayerCareerAtClub(
            player_id=sm_player_id,
            player_name=p.get("common_name") or p.get("name", ""),
            sm_team_id=sm_team_id,
            goals_pl=goals_pl,
            assists_pl=assists_pl,
            appearances_pl=apps_pl,
            goals_all=goals_all,
            appearances_all=apps_all,
            rating_avg=round(sum(ratings) / len(ratings), 2) if ratings else None,
        )
    except Exception as e:
        print(f"  [sportmonks] career stats failed for player {sm_player_id}: {e}")
        return None


def get_squad_career_stats(sm_team_id: int, season_id: int = PL_SEASON_CURRENT) -> list[PlayerCareerAtClub]:
    """
    Fetch career stats for all players in a team's current squad.
    Returns only players with at least 5 PL appearances.
    """
    try:
        data = _get(f"/teams/{sm_team_id}", {"include": "players"})
        players = data.get("data", {}).get("players", [])
    except Exception as e:
        print(f"  [sportmonks] squad fetch failed for team {sm_team_id}: {e}")
        return []

    results = []
    for p in players:
        pid = p.get("player_id") or p.get("id")
        if not pid:
            continue
        stats = get_player_career_at_club(pid, sm_team_id)
        if stats and stats.appearances_pl >= 5:
            results.append(stats)

    return sorted(results, key=lambda x: x.goals_pl, reverse=True)
