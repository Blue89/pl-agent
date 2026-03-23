"""
backfill_fdco.py

Downloads all PL seasons (2000/01 – 2022/23) from football-data.co.uk
and loads them into pl_stats.db (matches + match_team_stats tables).

Synthetic fd_ids (>= 1_000_000) are used for historical matches and
teams that were never in the current-era DB.

Usage:
    source venv/bin/activate
    python backfill_fdco.py
"""

import csv
import io
import sys
import time
from datetime import datetime

import requests

from database import get_db, upsert_match, upsert_match_team_stats, init_db

# ── Map football-data.co.uk team names → football-data.org fd_id ─────
# Teams already in the DB keep their real fd_ids.
# Historical-only clubs get synthetic ids >= 1_000_000.

TEAM_MAP: dict[str, int] = {
    # Current/recent era — real fd_ids
    "Arsenal":         57,
    "Aston Villa":     58,
    "Brentford":       402,
    "Brighton":        397,
    "Burnley":         328,
    "Chelsea":         61,
    "Crystal Palace":  354,
    "Everton":         62,
    "Fulham":          63,
    "Ipswich":         349,
    "Leeds":           341,
    "Leicester":       338,
    "Liverpool":       64,
    "Luton":           389,
    "Man City":        65,
    "Man United":      66,
    "Newcastle":       67,
    "Nott'm Forest":   351,
    "Nottm Forest":    351,
    "Forest":          351,
    "Sheffield Utd":   356,
    "Sheffield United":356,
    "Southampton":     340,
    "Sunderland":      71,
    "Tottenham":       73,
    "West Ham":        563,
    "Wolves":          76,
    "Bournemouth":     1044,
    "Watford":         346,
    "Norwich":         71,   # will be overridden below — Norwich has its own id
    # Fix Norwich — Sunderland is 71, Norwich needs synthetic
    # (handled after dict literal via override)

    # Historical-only clubs — synthetic ids
    "Blackburn":       1_000_001,
    "Blackpool":       1_000_002,
    "Birmingham":      1_000_003,
    "Bolton":          1_000_004,
    "Bradford":        1_000_005,
    "Charlton":        1_000_006,
    "Coventry":        1_000_007,
    "Derby":           1_000_008,
    "Huddersfield":    1_000_009,
    "Hull":            1_000_010,
    "Middlesbrough":   1_000_011,
    "Portsmouth":      1_000_012,
    "QPR":             1_000_013,
    "Reading":         1_000_014,
    "Stoke":           1_000_015,
    "Swansea":         1_000_016,
    "West Brom":       1_000_017,
    "Wigan":           1_000_018,
    "Wolves":          76,
    "Cardiff":         1_000_019,
    "Norwich":         1_000_020,
    "Barnsley":        1_000_021,
    "Oldham":          1_000_022,
    "Sheffield Weds":  1_000_023,
    "Swindon":         1_000_024,
    "Wimbledon":       1_000_025,
}

# Full names for teams we're adding synthetically
SYNTHETIC_NAMES: dict[int, str] = {
    1_000_001: "Blackburn Rovers FC",
    1_000_002: "Blackpool FC",
    1_000_003: "Birmingham City FC",
    1_000_004: "Bolton Wanderers FC",
    1_000_005: "Bradford City AFC",
    1_000_006: "Charlton Athletic FC",
    1_000_007: "Coventry City FC",
    1_000_008: "Derby County FC",
    1_000_009: "Huddersfield Town AFC",
    1_000_010: "Hull City AFC",
    1_000_011: "Middlesbrough FC",
    1_000_012: "Portsmouth FC",
    1_000_013: "Queens Park Rangers FC",
    1_000_014: "Reading FC",
    1_000_015: "Stoke City FC",
    1_000_016: "Swansea City AFC",
    1_000_017: "West Bromwich Albion FC",
    1_000_018: "Wigan Athletic FC",
    1_000_019: "Cardiff City FC",
    1_000_020: "Norwich City FC",
    1_000_021: "Barnsley FC",
    1_000_022: "Oldham Athletic AFC",
    1_000_023: "Sheffield Wednesday FC",
    1_000_024: "Swindon Town FC",
    1_000_025: "Wimbledon FC",
}

# ── Season URL codes: 2000/01 = "0001", …, 2022/23 = "2223" ──────────

def _season_code(start_year: int) -> str:
    return f"{start_year % 100:02d}{(start_year + 1) % 100:02d}"


def _csv_url(start_year: int) -> str:
    return f"https://www.football-data.co.uk/mmz4281/{_season_code(start_year)}/E0.csv"


def _parse_date(date_str: str) -> str | None:
    """Convert DD/MM/YY or DD/MM/YYYY to YYYY-MM-DD."""
    for fmt in ("%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(date_str.strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _ensure_synthetic_teams():
    """Insert any synthetic historical teams not yet in the teams table."""
    with get_db() as conn:
        for fd_id, name in SYNTHETIC_NAMES.items():
            existing = conn.execute(
                "SELECT 1 FROM teams WHERE fd_id = ?", (fd_id,)
            ).fetchone()
            if not existing:
                conn.execute(
                    "INSERT INTO teams (fd_id, name) VALUES (?, ?)",
                    (fd_id, name),
                )


def _init_id_counter() -> list[int]:
    """Return a mutable one-element list holding the next synthetic match id."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT MAX(fd_id) FROM matches WHERE fd_id >= 1000000000"
        ).fetchone()
        start = (row[0] + 1) if row[0] else 1_000_000_000
    return [start]


def _match_exists(date: str, home_fd: int, away_fd: int) -> bool:
    with get_db() as conn:
        return bool(conn.execute(
            "SELECT 1 FROM matches WHERE date = ? AND home_team_fd_id = ? AND away_team_fd_id = ?",
            (date, home_fd, away_fd),
        ).fetchone())


def backfill_season(start_year: int, id_counter: list[int]) -> tuple[int, int]:
    """Download and load one season. Returns (inserted, skipped)."""
    url = _csv_url(start_year)
    try:
        r = requests.get(url, timeout=20)
        r.raise_for_status()
    except Exception as e:
        print(f"    ERROR downloading {url}: {e}")
        return 0, 0

    text = r.text.lstrip("\ufeff")  # strip BOM
    reader = csv.DictReader(io.StringIO(text))
    inserted = skipped = errors = 0

    for row in reader:
        home_name = row.get("HomeTeam", "").strip()
        away_name = row.get("AwayTeam", "").strip()
        date_raw  = row.get("Date", "").strip()
        fthg      = row.get("FTHG", "").strip()
        ftag      = row.get("FTAG", "").strip()

        if not home_name or not away_name or not date_raw:
            continue

        date = _parse_date(date_raw)
        if not date:
            errors += 1
            continue

        home_fd = TEAM_MAP.get(home_name)
        away_fd = TEAM_MAP.get(away_name)
        if home_fd is None or away_fd is None:
            unknown = [n for n, f in [(home_name, home_fd), (away_name, away_fd)] if f is None]
            print(f"    UNMAPPED: {unknown} in {start_year}/{start_year+1}")
            errors += 1
            continue

        if _match_exists(date, home_fd, away_fd):
            skipped += 1
            continue

        try:
            home_score = int(fthg) if fthg else None
            away_score = int(ftag) if ftag else None
        except ValueError:
            home_score = away_score = None

        # Claim the next synthetic id
        fd_id = id_counter[0]
        id_counter[0] += 1

        upsert_match(
            fd_id=fd_id,
            apisports_id=None,
            competition="PL",
            season=start_year,
            matchday=None,
            date=date,
            home_team_fd_id=home_fd,
            away_team_fd_id=away_fd,
            home_score=home_score,
            away_score=away_score,
            status="FINISHED",
        )

        # Team stats
        def _int(key: str) -> int | None:
            val = row.get(key, "").strip()
            try:
                return int(val)
            except (ValueError, TypeError):
                return None

        upsert_match_team_stats(fd_id, home_fd,
            corners=_int("HC"), shots=_int("HS"),
            shots_on_target=_int("HST"), possession=None,
            yellow_cards=_int("HY"), red_cards=_int("HR"))

        upsert_match_team_stats(fd_id, away_fd,
            corners=_int("AC"), shots=_int("AS"),
            shots_on_target=_int("AST"), possession=None,
            yellow_cards=_int("AY"), red_cards=_int("AR"))

        inserted += 1

    return inserted, skipped


def main():
    init_db()
    _ensure_synthetic_teams()

    seasons = list(range(1993, 2023))  # 1993/94 through 2022/23 (1992/93 not available on fdco)
    total_inserted = total_skipped = 0
    id_counter = _init_id_counter()

    print(f"Backfilling {len(seasons)} seasons from football-data.co.uk...\n")

    for start_year in seasons:
        label = f"{start_year}/{str(start_year + 1)[-2:]}"
        ins, skp = backfill_season(start_year, id_counter)
        total_inserted += ins
        total_skipped  += skp
        status = f"{ins:3d} inserted, {skp:3d} already present"
        print(f"  {label}  {status}")
        time.sleep(0.5)  # be polite to the server

    print(f"\nDone. {total_inserted} matches inserted, {total_skipped} skipped (already in DB).")

    # Show new DB totals
    with get_db() as conn:
        row = conn.execute("SELECT COUNT(*), MIN(date), MAX(date) FROM matches").fetchone()
        print(f"matches table: {row[0]} total rows  ({row[1]} → {row[2]})")
        row2 = conn.execute("SELECT COUNT(*) FROM match_team_stats").fetchone()
        print(f"match_team_stats table: {row2[0]} total rows")


if __name__ == "__main__":
    main()
