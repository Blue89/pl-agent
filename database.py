"""
database.py

SQLite database for accumulating Premier League stats week over week.
Grows more useful each matchday as data accumulates across seasons.

Tables:
  teams               — club registry (football-data.org IDs as primary)
  team_id_map         — maps fd IDs → api-sports.io IDs
  players             — player registry with date of birth for age records
  matches             — every finished PL match
  match_team_stats    — per-match team stats: corners, shots, possession
                        (populated from api-sports.io when key is set)
  match_events        — per-match events: goals, cards, with detail
                        (populated from api-sports.io — enables corner goals, etc.)
  player_season_stats — running season totals per player per club
                        (career totals = SUM across seasons)
  club_records        — seeded all-time records for milestone comparison
                        (e.g. Shearer 148 PL goals for Newcastle)
"""

import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).parent / "pl_stats.db"


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    """Create all tables if they don't already exist."""
    with get_db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS teams (
                fd_id       INTEGER PRIMARY KEY,
                name        TEXT NOT NULL,
                short_name  TEXT,
                tla         TEXT
            );

            -- Maps football-data.org team IDs to api-sports.io IDs.
            -- Used to join the two APIs for match stats and events.
            CREATE TABLE IF NOT EXISTS team_id_map (
                fd_id        INTEGER PRIMARY KEY,
                apisports_id INTEGER,
                FOREIGN KEY (fd_id) REFERENCES teams(fd_id)
            );

            CREATE TABLE IF NOT EXISTS players (
                fd_id           INTEGER PRIMARY KEY,
                name            TEXT NOT NULL,
                date_of_birth   TEXT,   -- "YYYY-MM-DD", used for age-based records
                nationality     TEXT,
                position        TEXT
            );

            CREATE TABLE IF NOT EXISTS matches (
                fd_id           INTEGER PRIMARY KEY,
                apisports_id    INTEGER,  -- populated by sync_apisports_fixture_ids()
                competition     TEXT NOT NULL,
                season          INTEGER NOT NULL,
                matchday        INTEGER,
                date            TEXT NOT NULL,
                home_team_fd_id INTEGER NOT NULL,
                away_team_fd_id INTEGER NOT NULL,
                home_score      INTEGER,
                away_score      INTEGER,
                status          TEXT,
                FOREIGN KEY (home_team_fd_id) REFERENCES teams(fd_id),
                FOREIGN KEY (away_team_fd_id) REFERENCES teams(fd_id)
            );

            -- Per-match team stats from api-sports.io.
            -- Once this builds up: "Arsenal average 7.2 corners/game (most in PL)"
            CREATE TABLE IF NOT EXISTS match_team_stats (
                match_fd_id     INTEGER NOT NULL,
                team_fd_id      INTEGER NOT NULL,
                corners         INTEGER,
                shots           INTEGER,
                shots_on_target INTEGER,
                possession      INTEGER,  -- percentage, 0-100
                yellow_cards    INTEGER,
                red_cards       INTEGER,
                PRIMARY KEY (match_fd_id, team_fd_id),
                FOREIGN KEY (match_fd_id) REFERENCES matches(fd_id),
                FOREIGN KEY (team_fd_id) REFERENCES teams(fd_id)
            );

            -- Per-match events from api-sports.io.
            -- event_type:   "goal", "own_goal", "yellow_card", "red_card"
            -- event_detail: "open_play", "penalty", "header", "corner", "free_kick", "own_goal"
            -- Once this builds up: "Scored from corner", "Red card vs this opponent"
            CREATE TABLE IF NOT EXISTS match_events (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                match_fd_id     INTEGER NOT NULL,
                team_fd_id      INTEGER,
                player_fd_id    INTEGER,  -- NULL if player not yet in our players table
                player_name     TEXT,     -- raw name from api-sports.io, for reference
                minute          INTEGER,
                event_type      TEXT NOT NULL,
                event_detail    TEXT,
                FOREIGN KEY (match_fd_id) REFERENCES matches(fd_id)
            );

            -- Running season totals per player per club per competition.
            -- Career total at a club = SELECT SUM(goals) WHERE player_fd_id=X AND team_fd_id=Y
            -- Accumulates across seasons automatically as db_updater runs each week.
            CREATE TABLE IF NOT EXISTS player_season_stats (
                player_fd_id    INTEGER NOT NULL,
                team_fd_id      INTEGER NOT NULL,
                season          INTEGER NOT NULL,
                competition     TEXT NOT NULL DEFAULT 'PL',
                goals           INTEGER DEFAULT 0,
                assists         INTEGER DEFAULT 0,
                appearances     INTEGER DEFAULT 0,
                penalties       INTEGER DEFAULT 0,
                PRIMARY KEY (player_fd_id, team_fd_id, season, competition),
                FOREIGN KEY (player_fd_id) REFERENCES players(fd_id),
                FOREIGN KEY (team_fd_id) REFERENCES teams(fd_id)
            );

            -- All-time club records seeded manually.
            -- Used to detect: "Player X needs 2 more goals to match Henry's Arsenal record."
            -- team_fd_id = 0 is a sentinel for PL-wide records (e.g. Shearer's 260 PL goals).
            -- verified: 1 = confirmed accurate, 0 = needs verification
            CREATE TABLE IF NOT EXISTS club_records (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                team_fd_id      INTEGER NOT NULL,
                category        TEXT NOT NULL,
                competition     TEXT NOT NULL DEFAULT 'all',
                holder_name     TEXT NOT NULL,
                holder_fd_id    INTEGER,  -- NULL if pre-API era player
                value           INTEGER NOT NULL,
                notes           TEXT,
                verified        INTEGER NOT NULL DEFAULT 0
            );

            -- Every agent run that produced output bullets.
            -- Used by rate_output.py to present bullets for rating.
            CREATE TABLE IF NOT EXISTS output_runs (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                run_date        TEXT NOT NULL,
                fixture         TEXT NOT NULL,   -- "Arsenal vs Liverpool"
                matchday        INTEGER,
                priority_score  INTEGER DEFAULT 0,
                priority_label  TEXT,            -- "title_race", "relegation", "standard"
                bullets         TEXT NOT NULL,   -- JSON array of bullet strings
                created_at      TEXT DEFAULT (datetime('now'))
            );

            -- User ratings on individual bullets.
            -- Used to inject "what works" into the analyst's backstory.
            CREATE TABLE IF NOT EXISTS output_feedback (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id          INTEGER NOT NULL,
                fixture         TEXT NOT NULL,
                bullet_text     TEXT NOT NULL,
                stat_type       TEXT,            -- "milestone","streak","h2h","odds","career","tactical","squad"
                rating          INTEGER NOT NULL CHECK(rating BETWEEN 1 AND 5),
                notes           TEXT,
                created_at      TEXT DEFAULT (datetime('now')),
                FOREIGN KEY (run_id) REFERENCES output_runs(id)
            );
        """)


# ─────────────────────────────────────────────
# UPSERT FUNCTIONS
# ─────────────────────────────────────────────

def upsert_team(fd_id: int, name: str, short_name: str, tla: str = None):
    with get_db() as conn:
        conn.execute("""
            INSERT INTO teams (fd_id, name, short_name, tla)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(fd_id) DO UPDATE SET
                name       = excluded.name,
                short_name = excluded.short_name,
                tla        = excluded.tla
        """, (fd_id, name, short_name, tla))


def upsert_player(fd_id: int, name: str, dob: str = None,
                  nationality: str = None, position: str = None):
    with get_db() as conn:
        conn.execute("""
            INSERT INTO players (fd_id, name, date_of_birth, nationality, position)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(fd_id) DO UPDATE SET
                name          = excluded.name,
                date_of_birth = COALESCE(excluded.date_of_birth, date_of_birth),
                nationality   = COALESCE(excluded.nationality, nationality),
                position      = COALESCE(excluded.position, position)
        """, (fd_id, name, dob, nationality, position))


def upsert_match(fd_id: int, competition: str, season: int, matchday: int,
                 date: str, home_team_fd_id: int, away_team_fd_id: int,
                 home_score: int = None, away_score: int = None,
                 status: str = None, apisports_id: int = None):
    with get_db() as conn:
        conn.execute("""
            INSERT INTO matches
                (fd_id, apisports_id, competition, season, matchday, date,
                 home_team_fd_id, away_team_fd_id, home_score, away_score, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(fd_id) DO UPDATE SET
                apisports_id = COALESCE(excluded.apisports_id, apisports_id),
                home_score   = COALESCE(excluded.home_score, home_score),
                away_score   = COALESCE(excluded.away_score, away_score),
                status       = excluded.status
        """, (fd_id, apisports_id, competition, season, matchday, date,
              home_team_fd_id, away_team_fd_id, home_score, away_score, status))


def upsert_player_season_stats(player_fd_id: int, team_fd_id: int, season: int,
                                goals: int, assists: int, appearances: int,
                                penalties: int = 0, competition: str = "PL"):
    with get_db() as conn:
        conn.execute("""
            INSERT INTO player_season_stats
                (player_fd_id, team_fd_id, season, competition,
                 goals, assists, appearances, penalties)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(player_fd_id, team_fd_id, season, competition) DO UPDATE SET
                goals       = excluded.goals,
                assists     = excluded.assists,
                appearances = excluded.appearances,
                penalties   = excluded.penalties
        """, (player_fd_id, team_fd_id, season, competition,
              goals, assists, appearances, penalties))


def upsert_match_team_stats(match_fd_id: int, team_fd_id: int, corners: int = None,
                             shots: int = None, shots_on_target: int = None,
                             possession: int = None, yellow_cards: int = None,
                             red_cards: int = None):
    with get_db() as conn:
        conn.execute("""
            INSERT INTO match_team_stats
                (match_fd_id, team_fd_id, corners, shots, shots_on_target,
                 possession, yellow_cards, red_cards)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(match_fd_id, team_fd_id) DO UPDATE SET
                corners         = COALESCE(excluded.corners, corners),
                shots           = COALESCE(excluded.shots, shots),
                shots_on_target = COALESCE(excluded.shots_on_target, shots_on_target),
                possession      = COALESCE(excluded.possession, possession),
                yellow_cards    = COALESCE(excluded.yellow_cards, yellow_cards),
                red_cards       = COALESCE(excluded.red_cards, red_cards)
        """, (match_fd_id, team_fd_id, corners, shots, shots_on_target,
              possession, yellow_cards, red_cards))


def insert_match_event(match_fd_id: int, team_fd_id: int, minute: int,
                        event_type: str, event_detail: str = None,
                        player_fd_id: int = None, player_name: str = None):
    """Insert a match event, skipping exact duplicates."""
    with get_db() as conn:
        existing = conn.execute("""
            SELECT id FROM match_events
            WHERE match_fd_id = ? AND team_fd_id = ? AND minute = ?
              AND event_type = ? AND player_name = ?
        """, (match_fd_id, team_fd_id, minute, event_type, player_name)).fetchone()
        if not existing:
            conn.execute("""
                INSERT INTO match_events
                    (match_fd_id, team_fd_id, player_fd_id, player_name,
                     minute, event_type, event_detail)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (match_fd_id, team_fd_id, player_fd_id, player_name,
                  minute, event_type, event_detail))


def upsert_club_record(team_fd_id: int, category: str, competition: str,
                        holder_name: str, value: int, notes: str = None,
                        holder_fd_id: int = None, verified: bool = False):
    with get_db() as conn:
        existing = conn.execute("""
            SELECT id FROM club_records
            WHERE team_fd_id = ? AND category = ? AND competition = ?
        """, (team_fd_id, category, competition)).fetchone()
        if existing:
            conn.execute("""
                UPDATE club_records
                SET holder_name = ?, holder_fd_id = ?, value = ?,
                    notes = ?, verified = ?
                WHERE team_fd_id = ? AND category = ? AND competition = ?
            """, (holder_name, holder_fd_id, value, notes, int(verified),
                  team_fd_id, category, competition))
        else:
            conn.execute("""
                INSERT INTO club_records
                    (team_fd_id, category, competition, holder_name,
                     holder_fd_id, value, notes, verified)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (team_fd_id, category, competition, holder_name,
                  holder_fd_id, value, notes, int(verified)))


def set_apisports_team_id(fd_id: int, apisports_id: int):
    with get_db() as conn:
        conn.execute("""
            INSERT INTO team_id_map (fd_id, apisports_id)
            VALUES (?, ?)
            ON CONFLICT(fd_id) DO UPDATE SET apisports_id = excluded.apisports_id
        """, (fd_id, apisports_id))


def set_apisports_match_id(fd_id: int, apisports_id: int):
    with get_db() as conn:
        conn.execute("""
            UPDATE matches SET apisports_id = ? WHERE fd_id = ?
        """, (apisports_id, fd_id))


# ─────────────────────────────────────────────
# QUERY FUNCTIONS
# ─────────────────────────────────────────────

def get_player_career_stats(player_fd_id: int) -> list[dict]:
    """Goals / assists / appearances per team per competition, all tracked seasons combined."""
    with get_db() as conn:
        rows = conn.execute("""
            SELECT t.short_name AS team, s.competition,
                   SUM(s.goals)       AS goals,
                   SUM(s.assists)     AS assists,
                   SUM(s.appearances) AS appearances,
                   MIN(s.season) AS first_season,
                   MAX(s.season) AS last_season
            FROM player_season_stats s
            JOIN teams t ON t.fd_id = s.team_fd_id
            WHERE s.player_fd_id = ?
            GROUP BY s.team_fd_id, s.competition
            ORDER BY last_season DESC
        """, (player_fd_id,)).fetchall()
        return [dict(r) for r in rows]


def get_player_goals_at_club(player_fd_id: int, team_fd_id: int,
                               competition: str = "PL") -> int:
    """Total goals for a specific club in a given competition, all tracked seasons."""
    with get_db() as conn:
        row = conn.execute("""
            SELECT COALESCE(SUM(goals), 0) AS total
            FROM player_season_stats
            WHERE player_fd_id = ? AND team_fd_id = ?
              AND (? = 'all' OR competition = ?)
        """, (player_fd_id, team_fd_id, competition, competition)).fetchone()
        return row["total"] if row else 0


def get_club_records(team_fd_id: int, category: str = None) -> list[dict]:
    """All records for a club, optionally filtered by category."""
    with get_db() as conn:
        if category:
            rows = conn.execute("""
                SELECT * FROM club_records
                WHERE team_fd_id = ? AND category = ?
            """, (team_fd_id, category)).fetchall()
        else:
            rows = conn.execute("""
                SELECT * FROM club_records WHERE team_fd_id = ?
            """, (team_fd_id,)).fetchall()
        return [dict(r) for r in rows]


def get_approaching_club_records(team_fd_ids: list[int],
                                  proximity_pct: float = 0.85) -> list[dict]:
    """
    Find current players who are within proximity_pct of an all-time club record.

    proximity_pct=0.85 means the player has at least 85% of the record value.
    Returns results sorted by gap (closest first).

    Example output:
      {"player_name": "Haaland", "record_holder": "Aguero",
       "category": "pl_goals", "record_value": 184,
       "current_value": 162, "gap": 22}
    """
    results = []
    with get_db() as conn:
        for team_fd_id in team_fd_ids:
            records = conn.execute("""
                SELECT * FROM club_records WHERE team_fd_id = ?
            """, (team_fd_id,)).fetchall()

            for rec in records:
                category = rec["category"]
                competition = rec["competition"]
                record_val = rec["value"]

                if "goals" in category:
                    stat_col = "goals"
                elif "appearances" in category:
                    stat_col = "appearances"
                else:
                    continue

                threshold = int(record_val * proximity_pct)
                players = conn.execute(f"""
                    SELECT p.name, s.player_fd_id,
                           SUM(s.{stat_col}) AS total
                    FROM player_season_stats s
                    JOIN players p ON p.fd_id = s.player_fd_id
                    WHERE s.team_fd_id = ?
                      AND (? = 'all' OR s.competition = ?)
                    GROUP BY s.player_fd_id
                    HAVING total >= ? AND total < ?
                    ORDER BY total DESC
                """, (team_fd_id, competition, competition,
                      threshold, record_val)).fetchall()

                for player in players:
                    results.append({
                        "team_fd_id": team_fd_id,
                        "player_name": player["name"],
                        "player_fd_id": player["player_fd_id"],
                        "record_holder": rec["holder_name"],
                        "category": category,
                        "competition": competition,
                        "record_value": record_val,
                        "current_value": player["total"],
                        "gap": record_val - player["total"],
                        "notes": rec["notes"],
                    })

    return sorted(results, key=lambda r: r["gap"])


def get_team_corner_stats(team_fd_id: int, season: int) -> dict:
    """
    Total corners taken and conceded by a team this season.
    Returns dict with corners_for, corners_against, matches_with_stats.
    """
    with get_db() as conn:
        # Corners for
        row_for = conn.execute("""
            SELECT COALESCE(SUM(s.corners), 0) AS corners_for,
                   COUNT(*) AS matches_with_stats
            FROM match_team_stats s
            JOIN matches m ON m.fd_id = s.match_fd_id
            WHERE s.team_fd_id = ? AND m.season = ? AND m.competition = 'PL'
        """, (team_fd_id, season)).fetchone()

        # Corners against = opponent corners in same matches
        row_against = conn.execute("""
            SELECT COALESCE(SUM(s.corners), 0) AS corners_against
            FROM match_team_stats s
            JOIN matches m ON m.fd_id = s.match_fd_id
            WHERE s.team_fd_id != ?
              AND m.season = ? AND m.competition = 'PL'
              AND m.fd_id IN (
                  SELECT match_fd_id FROM match_team_stats WHERE team_fd_id = ?
              )
        """, (team_fd_id, season, team_fd_id)).fetchone()

        return {
            "corners_for": row_for["corners_for"] if row_for else 0,
            "corners_against": row_against["corners_against"] if row_against else 0,
            "matches_with_stats": row_for["matches_with_stats"] if row_for else 0,
        }


def get_all_team_corner_stats(season: int) -> list[dict]:
    """
    Corner stats for every team this season, ranked by corners_for.
    Enables: "Arsenal take most corners; opponent defends worst against corners."
    """
    with get_db() as conn:
        rows = conn.execute("""
            SELECT t.fd_id, t.short_name AS team,
                   COALESCE(SUM(s.corners), 0) AS corners_for,
                   COUNT(*) AS matches_with_stats
            FROM match_team_stats s
            JOIN matches m ON m.fd_id = s.match_fd_id
            JOIN teams t ON t.fd_id = s.team_fd_id
            WHERE m.season = ? AND m.competition = 'PL'
            GROUP BY s.team_fd_id
            ORDER BY corners_for DESC
        """, (season,)).fetchall()
        return [dict(r) for r in rows]


def get_goals_from_corners(team_fd_id: int, season: int) -> int:
    """
    Goals scored from corners this season.
    Requires match_events to be populated (api-sports.io).
    """
    with get_db() as conn:
        row = conn.execute("""
            SELECT COUNT(*) AS total
            FROM match_events e
            JOIN matches m ON m.fd_id = e.match_fd_id
            WHERE e.team_fd_id = ?
              AND e.event_type = 'goal'
              AND e.event_detail = 'corner'
              AND m.season = ? AND m.competition = 'PL'
        """, (team_fd_id, season)).fetchone()
        return row["total"] if row else 0


def get_player_goals_vs_opponent(player_fd_id: int, opponent_fd_id: int) -> int:
    """Career goals scored by a player against a specific opponent."""
    with get_db() as conn:
        row = conn.execute("""
            SELECT COUNT(*) AS total
            FROM match_events e
            JOIN matches m ON m.fd_id = e.match_fd_id
            WHERE e.player_fd_id = ?
              AND e.event_type = 'goal'
              AND (m.home_team_fd_id = ? OR m.away_team_fd_id = ?)
              AND (m.home_team_fd_id != ? OR m.away_team_fd_id != ?)
        """, (player_fd_id, opponent_fd_id, opponent_fd_id,
              player_fd_id, player_fd_id)).fetchone()
        # Note: this query is approximate — it counts goals in matches involving
        # the opponent, assuming the player played for the other team.
        # More precise once player_fd_id ↔ team_fd_id per match is tracked.
        return row["total"] if row else 0


def get_db_summary() -> dict:
    """Quick overview of what's in the database."""
    with get_db() as conn:
        return {
            "teams": conn.execute("SELECT COUNT(*) FROM teams WHERE fd_id > 0").fetchone()[0],
            "players": conn.execute("SELECT COUNT(*) FROM players").fetchone()[0],
            "matches": conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0],
            "matches_with_stats": conn.execute(
                "SELECT COUNT(DISTINCT match_fd_id) FROM match_team_stats"
            ).fetchone()[0],
            "matches_with_events": conn.execute(
                "SELECT COUNT(DISTINCT match_fd_id) FROM match_events"
            ).fetchone()[0],
            "player_season_rows": conn.execute(
                "SELECT COUNT(*) FROM player_season_stats"
            ).fetchone()[0],
            "club_records": conn.execute("SELECT COUNT(*) FROM club_records").fetchone()[0],
            "seasons_tracked": conn.execute(
                "SELECT MIN(season)||'–'||MAX(season) FROM matches"
            ).fetchone()[0],
        }


# ─────────────────────────────────────────────
# FEEDBACK & RUN STORAGE
# ─────────────────────────────────────────────

def save_run(run_date: str, fixture: str, matchday: int,
             priority_score: int, priority_label: str, bullets: list[str]) -> int:
    """
    Persist one fixture's agent output. Returns the new run ID.
    Called by master_agent.py after each crew.kickoff().
    """
    import json
    with get_db() as conn:
        cur = conn.execute(
            """INSERT INTO output_runs
               (run_date, fixture, matchday, priority_score, priority_label, bullets)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (run_date, fixture, matchday, priority_score, priority_label,
             json.dumps(bullets)),
        )
        return cur.lastrowid


def save_feedback(run_id: int, fixture: str, bullet_text: str,
                  stat_type: str, rating: int, notes: str = "") -> bool:
    """
    Persist a user rating for a single bullet.
    Returns True if this was an update to an existing rating, False if a new insert.
    """
    with get_db() as conn:
        existing = conn.execute(
            "SELECT id FROM output_feedback WHERE run_id = ? AND bullet_text = ?",
            (run_id, bullet_text),
        ).fetchone()
        if existing:
            conn.execute(
                """UPDATE output_feedback
                   SET stat_type = ?, rating = ?, notes = ?
                   WHERE run_id = ? AND bullet_text = ?""",
                (stat_type, rating, notes, run_id, bullet_text),
            )
            return True
        else:
            conn.execute(
                """INSERT INTO output_feedback
                   (run_id, fixture, bullet_text, stat_type, rating, notes)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (run_id, fixture, bullet_text, stat_type, rating, notes),
            )
            return False


def get_unrated_runs() -> list[dict]:
    """
    Return runs that have bullets not yet rated.
    Used by rate_output.py to present the most recent unrated output.
    """
    with get_db() as conn:
        rows = conn.execute("""
            SELECT r.id, r.run_date, r.fixture, r.matchday,
                   r.priority_label, r.bullets
            FROM output_runs r
            WHERE r.id NOT IN (
                SELECT DISTINCT run_id FROM output_feedback
            )
            ORDER BY r.created_at DESC
            LIMIT 20
        """).fetchall()
        import json
        return [
            {**dict(row), "bullets": json.loads(row["bullets"])}
            for row in rows
        ]


def get_feedback_summary() -> dict:
    """
    Aggregate feedback for injection into the analyst's backstory.

    Returns:
        by_type:       avg rating per stat_type (only types with >= 2 ratings)
        top_bullets:   up to 3 highest-rated bullets (rating == 5)
        avoid_bullets: up to 3 lowest-rated bullets (rating <= 2)
        total_rated:   total number of rated bullets
    """
    with get_db() as conn:
        type_rows = conn.execute("""
            SELECT stat_type, AVG(rating) AS avg_rating, COUNT(*) AS cnt
            FROM output_feedback
            WHERE stat_type IS NOT NULL
            GROUP BY stat_type
            HAVING cnt >= 2
            ORDER BY avg_rating DESC
        """).fetchall()

        top_rows = conn.execute("""
            SELECT bullet_text, stat_type, rating, fixture
            FROM output_feedback
            WHERE rating = 5
            ORDER BY created_at DESC
            LIMIT 3
        """).fetchall()

        avoid_rows = conn.execute("""
            SELECT bullet_text, stat_type, rating, fixture
            FROM output_feedback
            WHERE rating <= 2
            ORDER BY created_at DESC
            LIMIT 3
        """).fetchall()

        total = conn.execute(
            "SELECT COUNT(*) FROM output_feedback"
        ).fetchone()[0]

    return {
        "by_type": {r["stat_type"]: round(r["avg_rating"], 1) for r in type_rows},
        "top_bullets": [dict(r) for r in top_rows],
        "avoid_bullets": [dict(r) for r in avoid_rows],
        "total_rated": total,
    }
