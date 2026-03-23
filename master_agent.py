"""
master_agent.py

For each upcoming Premier League fixture (next 7 days):
  1. Pull structured data via data_tools.py (H2H, standings, form, detected milestones)
  2. Pass that as grounded context to a Claude-powered analyst agent
  3. Agent uses Tavily web search ONLY for things not in the structured data:
       - Career goals / appearances at a specific club
       - All-time records and historical comparisons
       - Betting odds and win probabilities
       - Injury/squad news and tactical context
       - Narrative context from previous meetings
  4. Output: 3-5 interesting, social-media-ready bullet points per fixture
"""

import os
import time
from datetime import datetime
from pathlib import Path
from textwrap import dedent

from sportmonks import FD_TO_SM

def _sm_id(fd_id: int) -> int | None:
    return FD_TO_SM.get(fd_id)

from crewai import Agent, Task, Crew, Process, LLM
from crewai.tools import tool
from dotenv import load_dotenv
from tavily import TavilyClient

import json

from data_tools import (
    build_fixture_pack,
    get_standings,
    get_top_scorers,
    get_upcoming_fixtures,
    score_fixture_priority,
    FixturePack,
)
from database import get_feedback_summary, save_run, init_db

load_dotenv()

TAVILY_KEY = os.getenv("TAVILY_API_KEY")
if not TAVILY_KEY:
    raise EnvironmentError("Missing TAVILY_API_KEY in .env")

# ─────────────────────────────────────────────
# LLM
# ─────────────────────────────────────────────

llm = LLM(
    model="anthropic/claude-sonnet-4-6",
    api_key=os.getenv("ANTHROPIC_API_KEY"),
)

llm_haiku = LLM(
    model="anthropic/claude-haiku-4-5-20251001",
    api_key=os.getenv("ANTHROPIC_API_KEY"),
)

# ─────────────────────────────────────────────
# TOOL
# ─────────────────────────────────────────────

tavily_client = TavilyClient(api_key=TAVILY_KEY)


@tool("web_search")
def web_search(query: str) -> str:
    """
    Search the live web for football statistics and facts.
    Use this for: career goals or appearances at a specific club, all-time records,
    historical comparisons (e.g. 'passed legend X'), betting odds, injury news,
    and any narrative context not already provided in the match brief.
    Do NOT use this for facts already stated in the match brief.
    """
    print(f"\n  [web_search] {query}")
    try:
        response = tavily_client.search(query=query, search_depth="advanced", max_results=3)
        results = ""
        for res in response.get("results", []):
            results += f"Source: {res.get('url')}\nContent: {res.get('content')}\n---\n"
        return results or "No results found."
    except Exception as e:
        return f"Search error: {e}"


# ─────────────────────────────────────────────
# AGENT
# ─────────────────────────────────────────────

analyst = Agent(
    role="Premier League Stats Analyst",
    goal=(
        "Find 3-5 statistics or facts about an upcoming Premier League match "
        "that will genuinely excite and engage football fans on social media."
    ),
    backstory=dedent("""
        You are a passionate Premier League fan who lives for the stats and stories
        behind the games. You're about to watch a match with friends and want to
        brief them with facts that make the game feel unmissable.

        You have two sources of information:
        1. A MATCH BRIEF with structured, verified data (H2H record, standings,
           recent form, detected milestones). Treat this as ground truth.
        2. A web_search tool for anything the brief doesn't cover: career records,
           all-time milestones, historical comparisons, odds, injuries, and
           narrative context.

        What makes a stat interesting:
        - A player is one goal away from a milestone (100th for club, 50th in PL, etc.)
        - A historic head-to-head pattern or curse E.g., "Good: 'Arsenal have won 7 of their last 8 home games against Liverpool — the only exception a 0-0 draw that cost them the title.' Bad: 'Arsenal have a good home record.'"
        - A team on a remarkable run that could break a record
        - A player who could overtake a legend in the all-time charts
        - A tactical or statistical mismatch that hints at the game's drama
        - Controversy or stakes from the last time these sides met
        - Betting odds that suggest a massive upset is possible
        - Notable first appearances
        - A manager's record against a specific opponent or tactical style
        - Youngest/oldest player who could achieve X (age milestone)
        - A player who often scores against this opponent


        Rules:
        - Write in British English throughout (e.g. "colour", "favour", "centre", "whilst").
        - Never reference "the brief", "the data", or "the match brief" in your output — readers do not have access to it. Write as if you already know these facts. Do cite external sources where relevant (e.g. "per Bet365", "according to Transfermarkt").
        - Output EXACTLY 3-5 bullet points in plain English. No JSON, no headers,
          no "Here are the stats:", no "Thought:" — just the bullets.
        - Every stat must be specific and well-defined. Avoid vague words like
          "recently" — use actual numbers and time references.
        - Always use Bet365 odds. Search for "Bet365 [fixture] odds" and quote only Bet365 prices.
        - If a milestone requires one more occurrence to be reached, say so clearly:
          "If X scores, it will be his 100th goal for the club."
        - Prioritise facts that create tension and context, not just trivia.
        - Do not write a bullet that is only a raw number with no narrative tension. "Player X has 22 goals" is not interesting. "Player X needs 1 goal to break the club record set in 1937" is.
    """),
    llm=llm,
    tools=[web_search],
    verbose=True,
)

editor = Agent(
    role="Copy Editor",
    goal="Fix grammatical errors in sports copy without changing any facts or statistics.",
    backstory=dedent("""
        You are a precise copy editor for a sports publication. You receive bullet-point
        copy and correct only grammar, subject-verb agreement, tense, and punctuation.
        You never alter numbers, names, facts, or the meaning of any sentence.
        You output the corrected bullets and nothing else — no commentary, no explanation.
    """),
    llm=llm_haiku,
    tools=[],
    verbose=False,
)


# ─────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────

def _format_match_brief(pack: FixturePack) -> str:
    """Render a FixturePack as a structured text brief for the agent."""
    f = pack.fixture
    h = pack.h2h
    hs = pack.home_standing
    as_ = pack.away_standing

    lines = [
        f"MATCH: {f.home_team} vs {f.away_team}",
        f"Date: {f.date[:10]}  |  Matchday {f.matchday}",
        "",
        "── HEAD-TO-HEAD (Premier League era) ──",
        f"  Meetings: {h.total_meetings}",
        f"  {h.home_team} wins: {h.home_team_wins}",
        f"  Draws: {h.draws}",
        f"  {h.away_team} wins: {h.away_team_wins}",
    ]

    if h.recent_matches:
        lines.append("  Last 5 results:")
        for m in h.recent_matches[:5]:
            lines.append(f"    {m.date}  {m.home_team} {m.home_score}-{m.away_score} {m.away_team}")

    lines += ["", "── STANDINGS ──"]
    if hs:
        lines.append(
            f"  {hs.team}: {hs.position}th | {hs.points}pts | "
            f"GD {hs.goal_difference:+} | Form (most recent → oldest): {hs.form}"
        )
    if as_:
        lines.append(
            f"  {as_.team}: {as_.position}th | {as_.points}pts | "
            f"GD {as_.goal_difference:+} | Form (most recent → oldest): {as_.form}"
        )

    lines += ["", "── RECENT FORM (most recent → oldest) ──"]
    if pack.home_results:
        results_str = " ".join(r.result for r in pack.home_results)
        lines.append(f"  {f.home_team}: {results_str}")
    if pack.away_results:
        results_str = " ".join(r.result for r in pack.away_results)
        lines.append(f"  {f.away_team}: {results_str}")

    if pack.milestones:
        lines += ["", "── AUTO-DETECTED MILESTONES (current season, from API) ──"]
        for m in pack.milestones:
            lines.append(f"  • {m.description}")

    # ── DB-enriched sections (historical data, grows week-over-week) ──

    if pack.approaching_records:
        lines += ["", "── PLAYERS APPROACHING ALL-TIME CLUB RECORDS (from local DB) ──"]
        lines.append("  (These are computed from tracked seasons — use web_search to verify exact career totals)")
        for r in pack.approaching_records:
            pct = int(r["current_value"] / r["record_value"] * 100)
            lines.append(
                f"  • {r['player_name']} — {r['current_value']} {r['category']} "
                f"vs {r['record_holder']}\'s club record of {r['record_value']} "
                f"({r['competition']}, {pct}% of record, gap: {r['gap']})"
            )
            if r.get("notes"):
                lines.append(f"    Note: {r['notes']}")

    # ── Corner stats — only include if there is a genuine set-piece mismatch ──
    # (Avoids inducing corner-angle fixation when there is no real story)
    if pack.sm_corners:
        home_sm = next((c for c in pack.sm_corners if c.sm_team_id == _sm_id(f.home_team_id)), None)
        away_sm = next((c for c in pack.sm_corners if c.sm_team_id == _sm_id(f.away_team_id)), None)
        if home_sm and away_sm:
            home_attack = home_sm.rank_for <= 5 and away_sm.rank_against <= 5
            away_attack = away_sm.rank_for <= 5 and home_sm.rank_against <= 5
            if home_attack or away_attack:
                lines += ["", "── SET-PIECE MISMATCH (corner stats, Sportmonks 2025/26) ──"]
                if home_attack:
                    lines.append(
                        f"  ⚑ {f.home_team} rank #{home_sm.rank_for} for corners taken; "
                        f"{f.away_team} rank #{away_sm.rank_against} for corners conceded."
                    )
                if away_attack:
                    lines.append(
                        f"  ⚑ {f.away_team} rank #{away_sm.rank_for} for corners taken; "
                        f"{f.home_team} rank #{home_sm.rank_against} for corners conceded."
                    )
                lines.append(
                    f"  ({f.home_team}: {home_sm.corners_for:.1f}/game for, {home_sm.corners_against:.1f} against | "
                    f"{f.away_team}: {away_sm.corners_for:.1f}/game for, {away_sm.corners_against:.1f} against)"
                )

    # ── Injury / suspension report (Sportmonks, live) ──
    if pack.injury_report:
        lines += ["", "── INJURY / SUSPENSION REPORT (from Sportmonks) ──"]
        for team_label, team_name in [("home", f.home_team), ("away", f.away_team)]:
            players = [p for p in pack.injury_report if p.team == team_label]
            if players:
                lines.append(f"  {team_name}:")
                for p in players:
                    end_str = f" (exp. back {p.end_date})" if p.end_date else ""
                    lines.append(f"    • {p.name} — {p.category}{end_str}, {p.games_missed} games missed")

    # ── Squad career stats (Sportmonks, 2023-present only) ──
    def _fmt_careers(team_name, careers):
        if not careers:
            return []
        out = [f"", f"── VERIFIED PLAYER STATS AT CLUB ({team_name}, Sportmonks 2023-present) ──",
               f"  (These are seasons in the Sportmonks DB only — pre-2023 goals require web search)"]
        for c in careers:
            out.append(
                f"  {c.player_name}: {c.goals_pl} PL goals, {c.assists_pl} assists, "
                f"{c.appearances_pl} apps"
                + (f", avg rating {c.rating_avg}" if c.rating_avg else "")
            )
        return out

    lines += _fmt_careers(f.home_team, pack.home_squad_careers)
    lines += _fmt_careers(f.away_team, pack.away_squad_careers)

    return "\n".join(lines)


# ─────────────────────────────────────────────
# MAIN LOOP
# ─────────────────────────────────────────────

def _build_feedback_context() -> str:
    """
    Pull historical ratings from the DB and format them into a concise block
    for injection into the analyst's task prompt.
    Returns an empty string if fewer than 5 bullets have been rated yet.
    """
    fb = get_feedback_summary()
    if fb["total_rated"] < 5:
        return ""

    lines = ["════════════════════════════════════════",
             "FEEDBACK FROM PREVIOUS RUNS (learn from this)",
             "════════════════════════════════════════"]

    if fb["by_type"]:
        lines.append("Average ratings by stat type (5 = best):")
        for stat_type, avg in sorted(fb["by_type"].items(), key=lambda x: -x[1]):
            bar = "▓" * round(avg) + "░" * (5 - round(avg))
            lines.append(f"  {bar} {avg:.1f}  {stat_type}")

    if fb["top_bullets"]:
        lines.append("")
        lines.append("HIGHLY RATED — write more bullets like these:")
        for b in fb["top_bullets"]:
            lines.append(f'  [{b["rating"]}/5] "{b["bullet_text"]}"')

    if fb["avoid_bullets"]:
        lines.append("")
        lines.append("POORLY RATED — avoid this style:")
        for b in fb["avoid_bullets"]:
            lines.append(f'  [{b["rating"]}/5] "{b["bullet_text"]}"')

    return "\n".join(lines)


def _parse_bullets(result_text: str) -> list[str]:
    """Extract individual bullet strings from the agent's output text."""
    bullets = []
    for line in result_text.splitlines():
        line = line.strip()
        if line.startswith(("•", "-", "*", "·")):
            bullets.append(line.lstrip("•-*· ").strip())
        elif line and bullets:
            # continuation of previous bullet (no leading marker)
            bullets[-1] += " " + line
    return bullets if bullets else [result_text.strip()]


# ─────────────────────────────────────────────
# RTF HELPERS
# ─────────────────────────────────────────────

def _to_rtf(text: str) -> str:
    """Escape a plain-text string for safe inclusion in an RTF document."""
    out = []
    for ch in text:
        if ch == "\\":
            out.append("\\\\")
        elif ch == "{":
            out.append("\\{")
        elif ch == "}":
            out.append("\\}")
        elif ord(ch) > 127:
            # RTF Unicode: \uN? — N is signed 16-bit decimal
            n = ord(ch)
            if n > 32767:
                n -= 65536
            out.append(f"\\u{n}?")
        else:
            out.append(ch)
    return "".join(out)


def _fmt_kickoff(date_str: str) -> str:
    """Format ISO datetime as 'Sat 22 Mar · 15:00 GMT', or 'TBC' if time unknown."""
    try:
        dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        date_part = dt.strftime("%a %d %b")
        if dt.hour == 0 and dt.minute == 0:
            return f"{date_part} (time TBC, GMT)"
        return f"{date_part} · {dt.strftime('%H:%M')} GMT"
    except Exception:
        return date_str[:10]


def _rtf_block(fixture_label: str, date_str: str, bullets: list[str]) -> str:
    """
    Build an RTF snippet for one fixture: bold header, kickoff time,
    then each bullet on its own paragraph. No box — clean plain text.
    """
    header = _to_rtf(f"{fixture_label}")
    kickoff = _to_rtf(_fmt_kickoff(date_str))

    lines = [
        r"\pard\f0\fs26\b " + header + r"\b0\par",
        r"\pard\f0\fs22\i " + kickoff + r"\i0\par",
        r"\pard\par",
    ]

    for bullet in bullets:
        lines.append(r"\pard\f0\fs24 " + _to_rtf(f"\u2022  {bullet}") + r"\par")
        lines.append(r"\pard\par")

    lines.append(r"\pard\par\par")
    return "\n".join(lines)



# ─────────────────────────────────────────────
# CORE GENERATION (callable by Streamlit)
# ─────────────────────────────────────────────

def generate_for_fixture(
    fixture,
    standings,
    scorers,
    feedback_context: str = "",
) -> dict:
    """
    Build a fixture pack, run the CrewAI crew, save the run to DB.

    Returns:
        {
          "fixture_str": "Home vs Away",
          "date": "2026-03-22T15:00:00Z",  # full ISO datetime
          "matchday": 30,
          "priority": FixturePriority,
          "priority_score": int,
          "result_text": str,          # full grammar-checked output
          "bullets": list[str],
          "run_id": int,
          "token_usage": dict,         # {total, prompt, completion}
        }
    """
    priority = score_fixture_priority(fixture, standings)
    priority_score = priority.score
    is_high_priority = priority_score >= 15
    bullet_range = "5" if is_high_priority else "3-5"
    depth_note = (
        "⚑ HIGH-PRIORITY FIXTURE — go deeper. Run at least 5 web searches. "
        "Produce exactly 5 bullets."
        if is_high_priority else
        "Produce 3-5 bullets."
    )

    pack = build_fixture_pack(fixture, standings, scorers)
    brief = _format_match_brief(pack)

    priority_block = ""
    if is_high_priority:
        priority_block = dedent(f"""
            ════════════════════════════════════════
            ⚑ FIXTURE PRIORITY: {priority.label.upper().replace('_', ' ')}
            ════════════════════════════════════════
            {priority.context}
            This is a high-stakes match. Explore more angles than usual.
            Look for: title implications, points gaps, survival scenarios,
            manager pressure, and memorable past meetings between these sides.
        """)

    task = Task(
        description=dedent(f"""
            You are preparing a pre-match stats brief for this upcoming Premier League game.

            ════════════════════════════════════════
            MATCH BRIEF (verified structured data)
            ════════════════════════════════════════
            {brief}
            {priority_block}
            {feedback_context}

            ════════════════════════════════════════
            YOUR TASK
            ════════════════════════════════════════
            {depth_note}

            Use the match brief above as your starting point.
            Then use the web_search tool to research additional angles
            not covered by the brief — especially:
              - Career goals and appearances at this specific club
              - All-time PL or club records within reach
              - Player comparisons to legends
              - Current Bet365 odds (search "Bet365 [home] vs [away] odds")
              - Any controversy or memorable moment from the last meeting

            ACCURACY RULES (non-negotiable):
              - The VERIFIED PLAYER STATS section contains actual Sportmonks data — use these numbers directly. They cover 2023-present only; use web_search for career totals before 2023.
              - Never cite a number from memory. Every statistic must come from (a) the MATCH BRIEF above, or (b) a web_search you ran in this session.
              - When citing a streak, a win/draw extends it by one game. If the brief says "8-game run", write "would make it 9" — do not jump to a round number like 10.
              - When listing players ahead of someone in an all-time record, use web_search and list every player ahead — do not rely on memory, which may omit players.
              - Do not write a bullet that is only a raw number with no narrative tension.
              - Always use Bet365 odds specifically. Search "Bet365 [home team] vs [away team] odds" and quote only Bet365 prices. Do not use other bookmakers.
              - Quote odds in decimal format only (e.g. 2.25, not 5/4). If you find fractional odds, convert before writing: decimal = (numerator/denominator) + 1.

            Output EXACTLY {bullet_range} bullet points. Plain English only.
            Each bullet should stand alone as a compelling social media post.
            No preamble, no headers, no JSON — just the bullets.
        """),
        expected_output=f"{bullet_range} plain-English bullet points, one interesting stat or fact each.",
        agent=analyst,
    )

    grammar_task = Task(
        description=dedent("""
            You are a copy editor. Fix any grammatical errors in the bullet points below.
            Correct only grammar, subject-verb agreement, tense, and punctuation.
            Do NOT change any numbers, names, facts, or meaning.
            Output only the corrected bullets — no preamble, no explanation.
        """),
        expected_output="Grammatically corrected bullet points, identical in content to the input.",
        agent=editor,
        context=[task],
    )

    crew = Crew(
        agents=[analyst, editor],
        tasks=[task, grammar_task],
        process=Process.sequential,
        verbose=False,
    )

    result = crew.kickoff()
    result_text = str(result)
    bullets = _parse_bullets(result_text)

    # Token usage
    usage = getattr(result, "token_usage", None)
    token_usage = {
        "total": getattr(usage, "total_tokens", 0),
        "prompt": getattr(usage, "prompt_tokens", 0),
        "completion": getattr(usage, "completion_tokens", 0),
    }

    run_date = datetime.now().strftime("%Y-%m-%d")
    fixture_str = f"{fixture.home_team} vs {fixture.away_team}"
    run_id = save_run(
        run_date=run_date,
        fixture=fixture_str,
        matchday=fixture.matchday,
        priority_score=priority_score,
        priority_label=priority.label,
        bullets=bullets,
    )

    return {
        "fixture_str": fixture_str,
        "date": fixture.date,
        "matchday": fixture.matchday,
        "priority": priority,
        "priority_score": priority_score,
        "result_text": result_text,
        "bullets": bullets,
        "run_id": run_id,
        "token_usage": token_usage,
    }


if __name__ == "__main__":
    # Ensure new tables exist (idempotent)
    init_db()

    _run_ts = datetime.now().strftime("%Y-%m-%d_%H-%M")
    _out_path = Path(__file__).parent / "output" / f"pl_stats_{_run_ts}.rtf"
    _out_path.parent.mkdir(exist_ok=True)
    _rtf_blocks: list[str] = []

    # ── Load feedback from previous runs ──────────────────────────────
    feedback_context = _build_feedback_context()
    if feedback_context:
        print("📚 Loaded feedback from previous rated runs.")

    print("📊 Fetching fixtures and shared data...")
    fixtures = get_upcoming_fixtures(days_ahead=7)
    standings = get_standings()
    scorers = get_top_scorers()

    if not fixtures:
        print("No fixtures found in the next 7 days.")
        exit()

    # ── Score and sort by narrative priority ──────────────────────────
    scored = []
    for f in fixtures:
        p = score_fixture_priority(f, standings)
        scored.append((p.score, f, p))
    scored.sort(key=lambda x: -x[0])

    print(f"\nFound {len(fixtures)} fixture(s). Processing top 2 by priority:\n")
    for score, f, p in scored[:2]:
        label = f"[{p.label.upper()}  score={score}]"
        print(f"  {label:35s}  {f.home_team} vs {f.away_team}")
    print()

    for _priority_score, fixture, priority in scored[:2]:
        print(f"\n{'='*60}")
        print(f"  {fixture.home_team} vs {fixture.away_team}  —  {fixture.date[:10]}")
        print(f"  Priority: {priority.label}  (score {_priority_score})")
        if priority.context:
            print(f"  {priority.context}")
        print(f"{'='*60}")

        out = generate_for_fixture(fixture, standings, scorers, feedback_context)

        print(f"\n📈 STATS FOR {fixture.home_team.upper()} vs {fixture.away_team.upper()}:")
        print(out["result_text"])
        print(f"  💾 Run saved (id={out['run_id']}). Rate it later with: python rate_output.py")

        fixture_label = f"[{priority.label.upper()}] {fixture.home_team} vs {fixture.away_team}"
        _rtf_blocks.append(_rtf_block(fixture_label, fixture.date, out["bullets"]))

        # Respect football-data.org 10 req/min rate limit between fixtures
        time.sleep(15)

    # Write RTF file
    if _rtf_blocks:
        rtf_content = (
            r"{\rtf1\ansi\ansicpg1252\deff0"
            r"{\fonttbl{\f0\fmodern\fcharset0 SF Mono;}}"
            "\n"
            + "\n".join(_rtf_blocks)
            + "\n}"
        )
        _out_path.write_text(rtf_content, encoding="ascii", errors="replace")
        print(f"\n✅ Output saved to {_out_path}")
