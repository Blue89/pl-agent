"""
db_updater.py

Two entry points:

  python3 db_updater.py init      — First-run setup: create tables, seed records,
                                    backfill historical data.

  python3 db_updater.py update    — Weekly update: fetch new match results,
                                    refresh scorer stats, pull match stats/events
                                    if FOOTBALL_API_KEY (api-sports.io) is set.

api-sports.io (FOOTBALL_API_KEY) is optional.
Without it: match results + scorer totals are stored (enough for goal milestones
            and club record comparisons).
With it:    corner stats, shot stats, and goal events (open play / penalty / corner)
            are also stored, enabling set-piece analysis.
"""

import os
import sys
import time

import requests
from dotenv import load_dotenv

from database import (
    init_db, get_db,
    upsert_team, upsert_player, upsert_match,
    upsert_player_season_stats, upsert_match_team_stats, insert_match_event,
    upsert_club_record, set_apisports_team_id, set_apisports_match_id,
)

load_dotenv()

FD_KEY = os.getenv("FOOTBALL_DATA_API_KEY")
AS_KEY = os.getenv("FOOTBALL_API_KEY")       # api-sports.io

FD_BASE = "https://api.football-data.org/v4"
AS_BASE = "https://v3.football.api-sports.io"

CURRENT_SEASON = 2025


# ─────────────────────────────────────────────
# HTTP HELPERS
# ─────────────────────────────────────────────

def _fd_get(endpoint: str, params: dict = None) -> dict:
    resp = requests.get(
        f"{FD_BASE}{endpoint}",
        headers={"X-Auth-Token": FD_KEY},
        params=params or {},
    )
    resp.raise_for_status()
    return resp.json()


def _as_get(endpoint: str, params: dict = None) -> dict | None:
    """api-sports.io GET. Returns None silently if no key is configured."""
    if not AS_KEY:
        return None
    resp = requests.get(
        f"{AS_BASE}{endpoint}",
        headers={"x-apisports-key": AS_KEY},
        params=params or {},
    )
    resp.raise_for_status()
    return resp.json()


def _normalize(name: str) -> str:
    """Normalize team name for fuzzy matching across APIs."""
    n = name.lower().strip()
    # Strip leading "afc " (e.g. "AFC Bournemouth" → "bournemouth")
    if n.startswith("afc "):
        n = n[4:]
    return (
        n.replace(" fc", "").replace(" afc", "").replace(" f.c.", "")
        .replace(" united", " utd").replace("&", "and")
        .strip()
    )


# api-sports.io uses short commercial names that don't normalize cleanly.
# These overrides handle cases where no string-based rule can bridge the gap.
_AS_NAME_OVERRIDES = {
    "wolverhampton wanderers":     "wolves",
    "wolverhampton utd":           "wolves",
    "leicester city":              "leicester",
    "nottingham forest":           "nottingham forest",  # usually matches, kept for clarity
}


def _find_as_team_id(fd_name: str, as_name_map: dict[str, int]) -> int | None:
    """
    Multi-pass fuzzy match: football-data.org full name → api-sports.io ID.
    Pass 1: exact normalized match
    Pass 2: hardcoded overrides for nickname mismatches (Wolves, Leicester)
    Pass 3: fd name starts with as name (Brighton and Hove Albion → Brighton)
    Pass 4: strip common suffixes (United, City, Hotspur, Wanderers, Town)
    """
    fd_norm = _normalize(fd_name)

    # Pass 1: exact
    if fd_norm in as_name_map:
        return as_name_map[fd_norm]

    # Pass 2: override dict
    override = _AS_NAME_OVERRIDES.get(fd_norm)
    if override and override in as_name_map:
        return as_name_map[override]

    # Pass 3: fd name starts with as name (e.g. "brighton and hove albion" → "brighton")
    for as_norm, as_id in as_name_map.items():
        if fd_norm.startswith(as_norm) and len(as_norm) >= 5:
            return as_id

    # Pass 4: strip common suffixes from both sides and retry
    _SUFFIXES = (" utd", " city", " hotspur", " wanderers", " rovers",
                 " town", " albion", " athletic", " county", " palace")
    fd_stripped = fd_norm
    for s in _SUFFIXES:
        fd_stripped = fd_stripped.replace(s, "")
    fd_stripped = fd_stripped.strip()

    for as_norm, as_id in as_name_map.items():
        as_stripped = as_norm
        for s in _SUFFIXES:
            as_stripped = as_stripped.replace(s, "")
        if fd_stripped == as_stripped.strip() and len(fd_stripped) >= 4:
            return as_id

    return None


# ─────────────────────────────────────────────
# SEEDING  (run once at init)
# ─────────────────────────────────────────────

def seed_teams():
    """Populate teams table from current PL standings."""
    print("  Seeding teams...")
    data = _fd_get("/competitions/PL/standings", {"season": CURRENT_SEASON})
    for row in data["standings"][0]["table"]:
        t = row["team"]
        upsert_team(t["id"], t["name"], t["shortName"], t.get("tla"))
    n = len(data["standings"][0]["table"])
    print(f"    {n} teams stored.")


# ── Club records ──────────────────────────────
# Format: (team_short_name, category, competition, holder_name, value, notes, verified)
#
# Categories used in get_approaching_club_records():
#   "goals_all_comps"  — all-time goals in all competitions for this club
#   "pl_goals"         — all-time PL goals for this club
#   "appearances"      — all-time appearances in all competitions
#
# verified=True  → confirmed correct
# verified=False → seeded as best estimate, should be verified
#
# PL-wide records (not club-specific) use team_short_name = "PL"

_CLUB_RECORDS_SEED = [
    # ── Arsenal ──────────────────────────────────────────────────────
    ("Arsenal",      "goals_all_comps", "all", "Thierry Henry",   228, "All competitions for Arsenal",             True),
    ("Arsenal",      "pl_goals",        "PL",  "Thierry Henry",   175, "PL goals for Arsenal",                    True),
    ("Arsenal",      "appearances",     "all", "David O'Leary",   722, "All competitions for Arsenal",             True),
    # ── Chelsea ──────────────────────────────────────────────────────
    ("Chelsea",      "goals_all_comps", "all", "Frank Lampard",   211, "All competitions for Chelsea",             True),
    ("Chelsea",      "pl_goals",        "PL",  "Frank Lampard",   147, "PL goals for Chelsea",                    True),
    ("Chelsea",      "appearances",     "all", "Ron Harris",      795, "All competitions for Chelsea",             True),
    # ── Liverpool ────────────────────────────────────────────────────
    ("Liverpool",    "goals_all_comps", "all", "Ian Rush",        346, "All competitions for Liverpool",           True),
    ("Liverpool",    "pl_goals",        "PL",  "Robbie Fowler",   128, "PL goals for Liverpool — verify",         False),
    ("Liverpool",    "appearances",     "all", "Ian Callaghan",   857, "All competitions for Liverpool",           True),
    # ── Man City ─────────────────────────────────────────────────────
    ("Man City",     "goals_all_comps", "all", "Sergio Aguero",   260, "All competitions for Manchester City",    True),
    ("Man City",     "pl_goals",        "PL",  "Sergio Aguero",   184, "PL goals for Manchester City",            True),
    ("Man City",     "appearances",     "all", "Alan Oakes",      669, "All competitions for Manchester City",    True),
    # ── Man United ───────────────────────────────────────────────────
    ("Man United",   "goals_all_comps", "all", "Wayne Rooney",    253, "All competitions for Manchester United",  True),
    ("Man United",   "pl_goals",        "PL",  "Wayne Rooney",    183, "PL goals for Manchester United",          True),
    ("Man United",   "appearances",     "all", "Ryan Giggs",      963, "All competitions for Manchester United",  True),
    # ── Tottenham ────────────────────────────────────────────────────
    ("Tottenham",    "goals_all_comps", "all", "Jimmy Greaves",   266, "All competitions for Tottenham",           True),
    ("Tottenham",    "pl_goals",        "PL",  "Harry Kane",      213, "PL goals for Tottenham (left 2023)",       True),
    ("Tottenham",    "appearances",     "all", "Steve Perryman",  854, "All competitions for Tottenham",           True),
    # ── Newcastle ────────────────────────────────────────────────────
    ("Newcastle",    "goals_all_comps", "all", "Jackie Milburn",  200, "All competitions for Newcastle Utd",      True),
    ("Newcastle",    "pl_goals",        "PL",  "Alan Shearer",    148, "PL goals for Newcastle specifically",     True),
    # ── Aston Villa ──────────────────────────────────────────────────
    ("Aston Villa",  "goals_all_comps", "all", "Billy Walker",    244, "All competitions for Aston Villa",        False),
    ("Aston Villa",  "pl_goals",        "PL",  "Dwight Yorke",    60,  "PL goals for Aston Villa — verify",      False),
    # ── Everton ──────────────────────────────────────────────────────
    ("Everton",      "goals_all_comps", "all", "Dixie Dean",      383, "All competitions for Everton",            True),
    ("Everton",      "pl_goals",        "PL",  "Tim Cahill",      68,  "PL goals for Everton — verify",          False),
    # ── West Ham ─────────────────────────────────────────────────────
    ("West Ham",     "goals_all_comps", "all", "Vic Watson",      326, "All competitions for West Ham",           False),
    ("West Ham",     "pl_goals",        "PL",  "Paolo Di Canio",  47,  "PL goals for West Ham — verify",         False),
    # ── Brighton ─────────────────────────────────────────────────────
    ("Brighton Hove","pl_goals",        "PL",  "Glenn Murray",    52,  "PL goals for Brighton — verify",         False),
    # ── Brentford ────────────────────────────────────────────────────
    ("Brentford",    "goals_all_comps", "all", "Jim Towers",      153, "All competitions for Brentford — verify", False),
    # ── Fulham ───────────────────────────────────────────────────────
    ("Fulham",       "goals_all_comps", "all", "Gordon Davies",   178, "All competitions for Fulham",             True),
    # ── Sunderland ───────────────────────────────────────────────────
    ("Sunderland",   "goals_all_comps", "all", "Charlie Buchan",  228, "All competitions for Sunderland — verify",False),
    # ── PL-wide records (team_short_name = "PL", stored under fd_id = 0) ──
    ("PL",           "goals_all_time",  "PL",  "Alan Shearer",    260, "All-time PL top scorer (Blackburn + Newcastle)", True),
    ("PL",           "appearances",     "PL",  "Gareth Barry",    653, "All-time PL appearance record",           True),
]


def seed_club_records():
    """Seed famous all-time records. Safe to re-run (upserts)."""
    print("  Seeding club records...")

    with get_db() as conn:
        teams = conn.execute("SELECT fd_id, short_name, name FROM teams").fetchall()

    name_to_id: dict[str, int] = {}
    for t in teams:
        name_to_id[t["short_name"]] = t["fd_id"]
        name_to_id[t["name"]] = t["fd_id"]

    # Ensure the PL-wide sentinel team exists (fd_id = 0)
    with get_db() as conn:
        conn.execute("""
            INSERT OR IGNORE INTO teams (fd_id, name, short_name)
            VALUES (0, 'Premier League', 'PL')
        """)
    name_to_id["PL"] = 0

    seeded = skipped = 0
    for record in _CLUB_RECORDS_SEED:
        team_name, category, competition, holder, value, notes, verified = record
        team_fd_id = name_to_id.get(team_name)
        if team_fd_id is None:
            print(f"    Warning: team '{team_name}' not in DB — skipping record")
            skipped += 1
            continue
        upsert_club_record(team_fd_id, category, competition, holder, value,
                           notes=notes, verified=verified)
        seeded += 1

    print(f"    {seeded} records seeded, {skipped} skipped (team not in DB).")


# ─────────────────────────────────────────────
# BACKFILL  (historical data, run once at init)
# ─────────────────────────────────────────────

def backfill_historical_scorers(from_season: int = 2017, to_season: int = 2024):
    """
    Fetch top-50 PL scorers for each historical season and store them.
    Builds up career totals at clubs across multiple seasons.
    Respects football-data.org rate limit (10 calls/min) with a small delay.
    """
    print(f"  Backfilling scorers {from_season}–{to_season}...")
    for season in range(from_season, to_season + 1):
        try:
            data = _fd_get("/competitions/PL/scorers",
                           {"season": season, "limit": 50})
            scorers = data.get("scorers", [])
            for s in scorers:
                p, t = s["player"], s["team"]
                upsert_team(t["id"], t["name"], t["shortName"])
                upsert_player(p["id"], p["name"])
                upsert_player_season_stats(
                    player_fd_id=p["id"],
                    team_fd_id=t["id"],
                    season=season,
                    goals=s.get("goals") or 0,
                    assists=s.get("assists") or 0,
                    appearances=s.get("playedMatches") or 0,
                    penalties=s.get("penalties") or 0,
                )
            print(f"    {season}: {len(scorers)} players stored.")
        except Exception as e:
            print(f"    {season}: error — {e}")
        time.sleep(7)  # stay under 10 calls/min


def backfill_historical_matches(from_season: int = 2020, to_season: int = 2024):
    """
    Fetch all finished PL matches for historical seasons.
    Needed to build the matches table (foundation for match_team_stats and events).
    """
    print(f"  Backfilling matches {from_season}–{to_season}...")
    for season in range(from_season, to_season + 1):
        try:
            data = _fd_get("/competitions/PL/matches",
                           {"season": season, "status": "FINISHED"})
            matches = data.get("matches", [])
            for m in matches:
                upsert_team(m["homeTeam"]["id"], m["homeTeam"]["name"], m["homeTeam"]["shortName"])
                upsert_team(m["awayTeam"]["id"], m["awayTeam"]["name"], m["awayTeam"]["shortName"])
                upsert_match(
                    fd_id=m["id"],
                    competition="PL",
                    season=season,
                    matchday=m["matchday"],
                    date=m["utcDate"][:10],
                    home_team_fd_id=m["homeTeam"]["id"],
                    away_team_fd_id=m["awayTeam"]["id"],
                    home_score=m["score"]["fullTime"]["home"],
                    away_score=m["score"]["fullTime"]["away"],
                    status=m["status"],
                )
            print(f"    {season}: {len(matches)} matches stored.")
        except Exception as e:
            print(f"    {season}: error — {e}")
        time.sleep(7)


# ─────────────────────────────────────────────
# WEEKLY UPDATE  (run after each matchday)
# ─────────────────────────────────────────────

def update_current_season_scorers():
    """Refresh top-50 PL scorer stats for the current season."""
    print("  Updating current season scorers...")
    data = _fd_get("/competitions/PL/scorers",
                   {"season": CURRENT_SEASON, "limit": 50})
    scorers = data.get("scorers", [])
    for s in scorers:
        p, t = s["player"], s["team"]
        upsert_team(t["id"], t["name"], t["shortName"])
        upsert_player(p["id"], p["name"])
        upsert_player_season_stats(
            player_fd_id=p["id"],
            team_fd_id=t["id"],
            season=CURRENT_SEASON,
            goals=s.get("goals") or 0,
            assists=s.get("assists") or 0,
            appearances=s.get("playedMatches") or 0,
            penalties=s.get("penalties") or 0,
        )
    print(f"    {len(scorers)} players updated.")


def update_finished_matches():
    """Fetch and store any newly finished PL matches for the current season."""
    print("  Updating finished matches...")
    data = _fd_get("/competitions/PL/matches",
                   {"season": CURRENT_SEASON, "status": "FINISHED"})
    matches = data.get("matches", [])

    with get_db() as conn:
        existing = {r[0] for r in conn.execute("SELECT fd_id FROM matches").fetchall()}

    new = 0
    for m in matches:
        if m["id"] in existing:
            continue
        upsert_team(m["homeTeam"]["id"], m["homeTeam"]["name"], m["homeTeam"]["shortName"])
        upsert_team(m["awayTeam"]["id"], m["awayTeam"]["name"], m["awayTeam"]["shortName"])
        upsert_match(
            fd_id=m["id"],
            competition="PL",
            season=CURRENT_SEASON,
            matchday=m["matchday"],
            date=m["utcDate"][:10],
            home_team_fd_id=m["homeTeam"]["id"],
            away_team_fd_id=m["awayTeam"]["id"],
            home_score=m["score"]["fullTime"]["home"],
            away_score=m["score"]["fullTime"]["away"],
            status=m["status"],
        )
        new += 1
    print(f"    {new} new matches stored (total finished: {len(matches)}).")


# ─────────────────────────────────────────────
# API-SPORTS.IO  (optional enrichment)
# ─────────────────────────────────────────────

def sync_apisports_team_ids():
    """Map football-data.org team IDs to api-sports.io IDs by name matching."""
    if not AS_KEY:
        return
    print("  Syncing api-sports.io team IDs...")

    with get_db() as conn:
        fd_teams = conn.execute(
            "SELECT fd_id, name, short_name FROM teams WHERE fd_id > 0"
        ).fetchall()
        mapped_already = {
            r[0] for r in conn.execute("SELECT fd_id FROM team_id_map").fetchall()
        }

    to_map = [t for t in fd_teams if t["fd_id"] not in mapped_already]
    if not to_map:
        print("    All teams already mapped.")
        return

    # Fetch teams from both last season and current — covers promoted/relegated clubs
    as_name_map: dict[str, int] = {}
    for season in (CURRENT_SEASON - 1, CURRENT_SEASON):
        data = _as_get("/teams", {"league": 39, "season": season})
        if data:
            for entry in data.get("response", []):
                t = entry["team"]
                as_name_map[_normalize(t["name"])] = t["id"]
        time.sleep(1)

    if not as_name_map:
        print("    Could not fetch team list from api-sports.io.")
        return

    mapped = 0
    for t in to_map:
        as_id = _find_as_team_id(t["name"], as_name_map)
        if as_id:
            set_apisports_team_id(t["fd_id"], as_id)
            mapped += 1
        else:
            print(f"    Could not map: {t['name']}")

    print(f"    {mapped} teams mapped.")


def sync_apisports_fixture_ids(season: int = CURRENT_SEASON):
    """
    Find api-sports.io fixture IDs for stored matches that don't have one yet.
    Fetches the full season in one call (more efficient than per-date queries).
    Note: api-sports.io free plan covers seasons 2022–2024 only.
    """
    if not AS_KEY:
        return
    if season >= CURRENT_SEASON:
        print(f"  Skipping fixture ID sync for season {season} (api-sports.io free plan: 2022–2024 only).")
        return
    print(f"  Syncing api-sports.io fixture IDs for {season}...")

    with get_db() as conn:
        unlinked = conn.execute("""
            SELECT m.fd_id, m.date,
                   t1.name AS home_full, t2.name AS away_full
            FROM matches m
            JOIN teams t1 ON t1.fd_id = m.home_team_fd_id
            JOIN teams t2 ON t2.fd_id = m.away_team_fd_id
            WHERE m.apisports_id IS NULL
              AND m.season = ? AND m.competition = 'PL'
        """, (season,)).fetchall()

    if not unlinked:
        print("    All matches already linked.")
        return

    # One call for the full season — much more efficient than per-date queries
    data = _as_get("/fixtures", {"league": 39, "season": season, "status": "FT"})
    if not data:
        return

    # Build flat name-map for multi-pass matching
    as_name_map = {}
    as_fixture_by_id: dict[tuple, int] = {}
    for f in data.get("response", []):
        h, a = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
        as_fixture_by_id[(_normalize(h), _normalize(a))] = f["fixture"]["id"]
        as_name_map[_normalize(h)] = h
        as_name_map[_normalize(a)] = a

    # Build inverted map: as_normalized_name → as_fixture lookup key
    # We need to find the api-sports.io fixture for each fd match using
    # multi-pass name matching on home + away independently.
    as_names_set = set(as_name_map.keys())

    def _match_name(fd_full_name: str) -> str | None:
        """Return the api-sports.io normalized name for a given fd full team name."""
        fd_norm = _normalize(fd_full_name)
        if fd_norm in as_names_set:
            return fd_norm
        # Override dict
        override = _AS_NAME_OVERRIDES.get(fd_norm)
        if override and override in as_names_set:
            return override
        # startswith (fd longer than as, e.g. "brighton and hove albion" → "brighton")
        for as_norm in as_names_set:
            if fd_norm.startswith(as_norm) and len(as_norm) >= 5:
                return as_norm
        # strip suffixes
        _SUFFIXES = (" utd", " city", " hotspur", " wanderers", " rovers",
                     " town", " albion", " athletic", " county", " forest")
        fd_stripped = fd_norm
        for s in _SUFFIXES:
            fd_stripped = fd_stripped.replace(s, "")
        fd_stripped = fd_stripped.strip()
        for as_norm in as_names_set:
            as_stripped = as_norm
            for s in _SUFFIXES:
                as_stripped = as_stripped.replace(s, "")
            if fd_stripped == as_stripped.strip() and len(fd_stripped) >= 4:
                return as_norm
        return None

    matched = 0
    for row in unlinked:
        h_as = _match_name(row["home_full"])
        a_as = _match_name(row["away_full"])
        if h_as and a_as:
            as_id = as_fixture_by_id.get((h_as, a_as))
            if as_id:
                set_apisports_match_id(row["fd_id"], as_id)
                matched += 1

    print(f"    {matched} / {len(unlinked)} fixtures linked.")


def update_match_stats_from_apisports(season: int = CURRENT_SEASON):
    """
    Fetch corners, shots, possession from api-sports.io for finished matches
    that don't yet have stats. Enables corner analysis per team.
    Note: api-sports.io free plan covers seasons 2022–2024 only.
    """
    if not AS_KEY:
        print("  Skipping match stats (no FOOTBALL_API_KEY).")
        return
    if season >= CURRENT_SEASON:
        print(f"  Skipping match stats for season {season} (api-sports.io free plan: 2022–2024 only).")
        return
    print("  Fetching match stats from api-sports.io...")

    with get_db() as conn:
        targets = conn.execute("""
            SELECT m.fd_id, m.apisports_id,
                   m.home_team_fd_id, m.away_team_fd_id
            FROM matches m
            LEFT JOIN match_team_stats s ON s.match_fd_id = m.fd_id
            WHERE m.apisports_id IS NOT NULL
              AND m.season = ? AND m.competition = 'PL'
              AND s.match_fd_id IS NULL
        """, (season,)).fetchall()

    if not targets:
        print("    No new match stats to fetch.")
        return

    # Build fd_id ↔ apisports_id team map once
    with get_db() as conn:
        as_to_fd = {
            r["apisports_id"]: r["fd_id"]
            for r in conn.execute("SELECT fd_id, apisports_id FROM team_id_map").fetchall()
        }

    def _int(val):
        if val is None:
            return None
        if isinstance(val, str) and val.endswith("%"):
            return int(val.rstrip("%"))
        try:
            return int(val)
        except (ValueError, TypeError):
            return None

    updated = 0
    for match in targets:
        data = _as_get("/fixtures/statistics", {"fixture": match["apisports_id"]})
        if not data or not data.get("response"):
            time.sleep(1)
            continue
        for team_stats in data["response"]:
            fd_team_id = as_to_fd.get(team_stats["team"]["id"])
            if not fd_team_id:
                continue
            stats = {s["type"]: s["value"] for s in team_stats["statistics"]}
            upsert_match_team_stats(
                match_fd_id=match["fd_id"],
                team_fd_id=fd_team_id,
                corners=_int(stats.get("Corner Kicks")),
                shots=_int(stats.get("Total Shots")),
                shots_on_target=_int(stats.get("Shots on Goal")),
                possession=_int(stats.get("Ball Possession")),
                yellow_cards=_int(stats.get("Yellow Cards")),
                red_cards=_int(stats.get("Red Cards")),
            )
        updated += 1
        time.sleep(2)  # api-sports.io free tier: 100 calls/day

    print(f"    {updated} matches updated with stats.")


def update_match_events_from_apisports(season: int = CURRENT_SEASON):
    """
    Fetch goal and card events for finished matches.
    Stores event_detail = "corner", "penalty", "open_play", etc.
    This enables: "Arsenal have scored 8 goals from corners this season."
    Note: api-sports.io free plan covers seasons 2022–2024 only.
    """
    if not AS_KEY:
        print("  Skipping match events (no FOOTBALL_API_KEY).")
        return
    if season >= CURRENT_SEASON:
        print(f"  Skipping match events for season {season} (api-sports.io free plan: 2022–2024 only).")
        return
    print("  Fetching match events from api-sports.io...")

    with get_db() as conn:
        targets = conn.execute("""
            SELECT m.fd_id, m.apisports_id,
                   m.home_team_fd_id, m.away_team_fd_id
            FROM matches m
            WHERE m.apisports_id IS NOT NULL
              AND m.season = ? AND m.competition = 'PL'
              AND NOT EXISTS (
                  SELECT 1 FROM match_events e WHERE e.match_fd_id = m.fd_id
              )
        """, (season,)).fetchall()
        as_to_fd = {
            r["apisports_id"]: r["fd_id"]
            for r in conn.execute("SELECT fd_id, apisports_id FROM team_id_map").fetchall()
        }
        player_name_to_fd = {
            r["name"]: r["fd_id"]
            for r in conn.execute("SELECT fd_id, name FROM players").fetchall()
        }

    if not targets:
        print("    No new match events to fetch.")
        return

    updated = 0
    for match in targets:
        data = _as_get("/fixtures/events", {"fixture": match["apisports_id"]})
        if not data or not data.get("response"):
            time.sleep(1)
            continue

        for event in data["response"]:
            raw_type   = event.get("type", "").lower()
            raw_detail = event.get("detail", "").lower()

            if raw_type == "goal":
                if "own goal" in raw_detail:
                    event_type, event_detail = "own_goal", "own_goal"
                elif "penalty" in raw_detail:
                    event_type, event_detail = "goal", "penalty"
                else:
                    # api-sports.io doesn't flag corner goals directly.
                    # The assist's "type" field sometimes says "Corner" — check it.
                    assist_type = (event.get("assist") or {}).get("type", "")
                    if assist_type == "Corner":
                        event_detail = "corner"
                    else:
                        event_detail = "open_play"
                    event_type = "goal"
            elif raw_type == "card":
                event_type   = "yellow_card" if "yellow" in raw_detail else "red_card"
                event_detail = raw_detail
            else:
                continue  # skip substitutions, VAR decisions

            player_name = (event.get("player") or {}).get("name")
            fd_team_id  = as_to_fd.get((event.get("team") or {}).get("id"))

            insert_match_event(
                match_fd_id=match["fd_id"],
                team_fd_id=fd_team_id,
                minute=event.get("time", {}).get("elapsed"),
                event_type=event_type,
                event_detail=event_detail,
                player_fd_id=player_name_to_fd.get(player_name),
                player_name=player_name,
            )

        updated += 1
        time.sleep(2)

    print(f"    {updated} matches updated with events.")


# ─────────────────────────────────────────────
# ENTRY POINTS
# ─────────────────────────────────────────────

def init_and_seed(backfill_from: int = 2017):
    """
    First-run setup. Run once, then use update() each week.

    Backfill depth (backfill_from):
      2017  → 8 seasons of scorer history (~56 API calls, ~7 min)
      2020  → 5 seasons (~35 calls, ~4 min)
      2024  → current season only (fast, minimal history)
    """
    print("=" * 50)
    print("Initialising database")
    print("=" * 50)

    init_db()
    seed_teams()
    seed_club_records()
    backfill_historical_scorers(from_season=backfill_from, to_season=CURRENT_SEASON - 1)
    backfill_historical_matches(from_season=backfill_from, to_season=CURRENT_SEASON - 1)

    # Current season
    update_finished_matches()
    update_current_season_scorers()

    if AS_KEY:
        sync_apisports_team_ids()
        for season in range(max(backfill_from, 2022), CURRENT_SEASON):
            sync_apisports_fixture_ids(season=season)
            update_match_stats_from_apisports(season=season)
            update_match_events_from_apisports(season=season)
    else:
        print("\nNote: add FOOTBALL_API_KEY to .env to enable corner/shot/event stats.")

    print("\n" + "=" * 50)
    print("Init complete.")
    print("=" * 50)


def update():
    """
    Weekly update. Run after each matchday.
    Safe to run multiple times (all operations are idempotent).
    """
    print("=" * 50)
    print("Running weekly update")
    print("=" * 50)

    update_finished_matches()
    update_current_season_scorers()

    if AS_KEY:
        sync_apisports_team_ids()
        sync_apisports_fixture_ids()
        update_match_stats_from_apisports()
        update_match_events_from_apisports()
    else:
        print("Note: add FOOTBALL_API_KEY to .env to enable corner/shot/event stats.")

    print("\n" + "=" * 50)
    print("Update complete.")
    print("=" * 50)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "update"
    if cmd == "init":
        backfill_from = int(sys.argv[2]) if len(sys.argv) > 2 else 2017
        init_and_seed(backfill_from=backfill_from)
    elif cmd == "update":
        update()
    else:
        print(f"Usage: python3 db_updater.py [init [from_season] | update]")
        print(f"  init 2020   — initialise and backfill from 2020 season")
        print(f"  update      — weekly update (default)")
