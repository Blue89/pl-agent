"""
rate_output.py

Interactive CLI for rating the agent's output bullets.
Run after master_agent.py has produced output for the week.

Usage:
    python rate_output.py          # rate unrated runs
    python rate_output.py --all    # re-rate already-rated runs too
    python rate_output.py --summary  # show aggregate feedback stats

The ratings are stored in pl_stats.db and fed back into the analyst
agent's backstory on the next run of master_agent.py.
"""

import argparse
import sys
from database import get_unrated_runs, save_feedback, get_feedback_summary, get_db

# Stat types the user can assign to each bullet
STAT_TYPES = [
    "milestone",   # player approaching a round number or all-time record
    "streak",      # team/player on a winning/unbeaten/scoring run
    "h2h",         # head-to-head pattern, history, or curse
    "odds",        # betting odds or win probability
    "career",      # career total, comparison to a legend
    "tactical",    # corners, set-piece mismatch, formation, xG
    "squad",       # injury, suspension, return from injury
    "narrative",   # storyline, controversy, stakes from last meeting
    "other",       # anything else
]


def _prompt_rating(prompt: str) -> int:
    while True:
        try:
            val = int(input(prompt))
            if 1 <= val <= 5:
                return val
            print("  Enter a number between 1 and 5.")
        except (ValueError, KeyboardInterrupt):
            print("\nSkipped.")
            return 0


def _prompt_stat_type() -> str:
    print("  Stat type:")
    for i, t in enumerate(STAT_TYPES, 1):
        print(f"    {i:2d}. {t}")
    while True:
        try:
            choice = input("  Type number (or Enter to skip): ").strip()
            if not choice:
                return "other"
            idx = int(choice) - 1
            if 0 <= idx < len(STAT_TYPES):
                return STAT_TYPES[idx]
            print("  Invalid choice.")
        except (ValueError, KeyboardInterrupt):
            return "other"


def _show_summary():
    fb = get_feedback_summary()
    total = fb["total_rated"]
    if total == 0:
        print("No ratings yet.")
        return

    print(f"\n{'='*55}")
    print(f"  FEEDBACK SUMMARY  ({total} bullets rated)")
    print(f"{'='*55}")

    if fb["by_type"]:
        print("\nAverage rating by stat type:")
        for stat_type, avg in sorted(fb["by_type"].items(), key=lambda x: -x[1]):
            bar = "▓" * round(avg) + "░" * (5 - round(avg))
            print(f"  {bar}  {avg:.1f}  {stat_type}")

    if fb["top_bullets"]:
        print("\n⭐  Highest rated:")
        for b in fb["top_bullets"]:
            print(f'  [{b["rating"]}/5] ({b["fixture"]})')
            print(f'    "{b["bullet_text"]}"')

    if fb["avoid_bullets"]:
        print("\n⚠️  Lowest rated:")
        for b in fb["avoid_bullets"]:
            print(f'  [{b["rating"]}/5] ({b["fixture"]})')
            print(f'    "{b["bullet_text"]}"')

    print()


def _rate_run(run: dict):
    fixture = run["fixture"]
    bullets = run["bullets"]
    matchday = run.get("matchday") or "?"
    label = run.get("priority_label", "standard").upper()

    print(f"\n{'='*60}")
    print(f"  {fixture}  (MD{matchday} | {label})")
    print(f"{'='*60}")
    print(f"  {len(bullets)} bullet(s) to rate.\n")

    for i, bullet in enumerate(bullets, 1):
        print(f"\n  Bullet {i}/{len(bullets)}:")
        print(f"  ┌{'─'*56}┐")
        # word-wrap at 54 chars
        words = bullet.split()
        line, wrapped = "", []
        for w in words:
            if len(line) + len(w) + 1 > 54:
                wrapped.append(line)
                line = w
            else:
                line = (line + " " + w).strip()
        if line:
            wrapped.append(line)
        for wl in wrapped:
            print(f"  │ {wl:<54} │")
        print(f"  └{'─'*56}┘")

        rating = _prompt_rating("  Rate 1-5 (1=weak, 5=outstanding, 0=skip): ")
        if rating == 0:
            print("  Skipped.")
            continue

        stat_type = _prompt_stat_type()
        notes = input("  Optional note (or Enter): ").strip()

        save_feedback(
            run_id=run["id"],
            fixture=fixture,
            bullet_text=bullet,
            stat_type=stat_type,
            rating=rating,
            notes=notes,
        )
        print(f"  ✅ Saved [{rating}/5 | {stat_type}]")


def main():
    parser = argparse.ArgumentParser(description="Rate agent output bullets.")
    parser.add_argument("--all", action="store_true",
                        help="Include already-rated runs")
    parser.add_argument("--summary", action="store_true",
                        help="Show aggregate feedback stats and exit")
    args = parser.parse_args()

    if args.summary:
        _show_summary()
        return

    if args.all:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT id, run_date, fixture, matchday, priority_label, bullets "
                "FROM output_runs ORDER BY created_at DESC LIMIT 20"
            ).fetchall()
        import json as _json
        runs = [{**dict(r), "bullets": _json.loads(r["bullets"])} for r in rows]
    else:
        runs = get_unrated_runs()

    if not runs:
        print("No unrated runs found. Use --all to re-rate previous runs.")
        return

    print(f"\nFound {len(runs)} unrated run(s).\n")
    print("Instructions: Rate each bullet 1–5, then assign a stat type.")
    print("Your ratings teach the agent what works. Press Ctrl+C to quit.\n")

    try:
        for run in runs:
            _rate_run(run)
    except KeyboardInterrupt:
        print("\n\nRating session ended.")

    print("\n📊 Updated summary:")
    _show_summary()


if __name__ == "__main__":
    main()
