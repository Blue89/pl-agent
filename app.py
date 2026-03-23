"""
app.py — Streamlit UI for the PL Stats Agent

Screen flow:
  1. fetch   → "Fetch Upcoming Fixtures" button
  2. select  → priority-sorted fixture list with checkboxes, "Generate" button
  3. results → bullets per fixture, inline rating, download RTF, restart
"""

import os
import time
from datetime import datetime, timezone
from pathlib import Path

import streamlit as st

# ── Lazy imports of heavy modules (only after page loads) ─────────────
def _load_agent_modules():
    from data_tools import get_upcoming_fixtures, get_standings, get_top_scorers, score_fixture_priority
    from master_agent import generate_for_fixture, _build_feedback_context, _rtf_block
    from database import init_db, save_feedback
    return {
        "get_upcoming_fixtures": get_upcoming_fixtures,
        "get_standings": get_standings,
        "get_top_scorers": get_top_scorers,
        "score_fixture_priority": score_fixture_priority,
        "generate_for_fixture": generate_for_fixture,
        "_build_feedback_context": _build_feedback_context,
        "_rtf_block": _rtf_block,
        "init_db": init_db,
        "save_feedback": save_feedback,
    }


# ── Session state defaults ────────────────────────────────────────────

def _init_state():
    defaults = {
        "page": "fetch",          # fetch | select | results
        "fixtures": [],           # list of raw fixture objects
        "standings": None,
        "scorers": None,
        "scored": [],             # list of (score, fixture, priority)
        "selected": [],           # indices into scored[]
        "results": [],            # list of dicts from generate_for_fixture()
        "usage": [],              # list of token_usage dicts
        "modules": None,
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v


def _restart():
    for key in list(st.session_state.keys()):
        del st.session_state[key]
    st.rerun()


# ── Sidebar: Claude usage ─────────────────────────────────────────────

COST_PER_1K_INPUT  = 0.003   # claude-sonnet-4-6 approximate
COST_PER_1K_OUTPUT = 0.015


def _sidebar():
    st.sidebar.title("Claude Usage")
    if st.sidebar.button("⏹ Stop Server", use_container_width=True, type="secondary"):
        os._exit(0)
    usage_list = st.session_state.get("usage", [])

    if not usage_list:
        st.sidebar.caption("No runs yet.")
        return

    total_prompt     = sum(u["prompt"]     for u in usage_list)
    total_completion = sum(u["completion"] for u in usage_list)
    total_tokens     = sum(u["total"]      for u in usage_list)
    est_cost = (total_prompt / 1000 * COST_PER_1K_INPUT
                + total_completion / 1000 * COST_PER_1K_OUTPUT)

    st.sidebar.metric("Total tokens", f"{total_tokens:,}")
    st.sidebar.metric("Estimated cost", f"${est_cost:.4f}")

    # Per-fixture bars
    max_total = max((u["total"] for u in usage_list), default=1) or 1
    for i, u in enumerate(usage_list):
        label = st.session_state["results"][i]["fixture_str"] if i < len(st.session_state["results"]) else f"Run {i+1}"
        st.sidebar.caption(label)
        col1, col2 = st.sidebar.columns(2)
        col1.caption(f"In: {u['prompt']:,}")
        col2.caption(f"Out: {u['completion']:,}")
        st.sidebar.progress(u["total"] / max_total)


# ── Priority badge ────────────────────────────────────────────────────

BADGE_COLOURS = {
    "title_race":    "🔴",
    "relegation":    "🔴",
    "top_vs_bottom": "🟠",
    "top6_clash":    "🟡",
    "top6":          "🟡",
    "standard":      "⚪",
}


def _badge(label: str) -> str:
    icon = BADGE_COLOURS.get(label, "⚪")
    return f"{icon} {label.replace('_', ' ').title()}"


def _fmt_kickoff(date_str: str) -> str:
    """Return 'Sat 22 Mar · 15:00 GMT' or 'Sat 22 Mar · TBC' if time unknown."""
    try:
        dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        date_part = dt.strftime("%a %d %b")
        if dt.hour == 0 and dt.minute == 0:
            return f"{date_part} · TBC (GMT)"
        return f"{date_part} · {dt.strftime('%H:%M')} GMT"
    except Exception:
        return date_str[:10]


def _team_tag(team_id: int, standings) -> str:
    """Return a short positional tag for a team: '1st 🔴', '18th 🔴', etc."""
    if not standings:
        return ""
    for s in standings:
        if s.team_id == team_id:
            pos = s.position
            if pos <= 6:
                icon = "🔴" if pos <= 3 else "🟡"
                suffix = {1: "st", 2: "nd", 3: "rd"}.get(pos, "th")
                return f"{pos}{suffix} {icon}"
            if pos >= 18:
                return f"{pos}th 🔴"
            suffix = {1: "st", 2: "nd", 3: "rd"}.get(pos, "th")
            return f"{pos}{suffix}"
    return ""


# ── Screen 1: Fetch ───────────────────────────────────────────────────

def _screen_fetch(m):
    st.title("⚽ PL Stats Agent")
    st.markdown("Generate social-media-ready stats briefs for upcoming Premier League fixtures.")
    st.divider()

    if st.button("📡 Fetch Upcoming Fixtures", type="primary", use_container_width=True):
        m["init_db"]()
        with st.spinner("Fetching fixtures, standings, and top scorers..."):
            fixtures  = m["get_upcoming_fixtures"](days_ahead=14)
            standings = m["get_standings"]()
            scorers   = m["get_top_scorers"]()

        if not fixtures:
            st.warning("No fixtures found in the next 14 days.")
            return

        scored = []
        for f in fixtures:
            p = m["score_fixture_priority"](f, standings)
            scored.append((p.score, f, p))
        scored.sort(key=lambda x: -x[0])

        st.session_state["fixtures"]  = fixtures
        st.session_state["standings"] = standings
        st.session_state["scorers"]   = scorers
        st.session_state["scored"]    = scored
        st.session_state["page"]      = "select"
        st.rerun()


# ── Screen 2: Select ─────────────────────────────────────────────────

def _screen_select(m):
    st.title("Select Fixtures to Analyse")
    st.caption(f"{len(st.session_state['scored'])} fixture(s) found in the next 14 days. "
               "Select at least one and click Generate.")
    st.divider()

    standings = st.session_state["standings"]
    selected_indices = []
    for i, (score, fixture, priority) in enumerate(st.session_state["scored"]):
        col1, col2, col3 = st.columns([0.05, 0.65, 0.30])
        checked = col1.checkbox("Select", key=f"fix_{i}", value=(i < 2),
                                label_visibility="hidden")

        home_tag = _team_tag(fixture.home_team_id, standings)
        away_tag = _team_tag(fixture.away_team_id, standings)
        kickoff  = _fmt_kickoff(fixture.date)
        col2.markdown(
            f"**{fixture.home_team}** `{home_tag}` vs "
            f"**{fixture.away_team}** `{away_tag}`  \n"
            f"*{kickoff}  ·  MD{fixture.matchday}*"
        )
        col3.markdown(_badge(priority.label))
        if checked:
            selected_indices.append(i)

    st.divider()
    col_gen, col_back = st.columns(2)
    if col_gen.button("🚀 Generate Stats", type="primary",
                      disabled=(len(selected_indices) == 0),
                      use_container_width=True):
        st.session_state["selected"] = selected_indices
        st.session_state["page"] = "results"
        st.rerun()

    if col_back.button("← Back", use_container_width=True):
        st.session_state["page"] = "fetch"
        st.rerun()


# ── Screen 3: Results ────────────────────────────────────────────────

STAT_TYPES = [
    "milestone", "streak", "h2h", "odds", "career",
    "tactical", "squad", "narrative", "other",
]


def _screen_results(m):
    st.title("Stats Brief")

    scored   = st.session_state["scored"]
    selected = st.session_state["selected"]
    results  = st.session_state["results"]

    feedback_context = m["_build_feedback_context"]()

    # Generate any runs not yet produced
    for idx in selected:
        already = len(results)
        position = selected.index(idx)
        if position >= already:
            _score, fixture, priority = scored[idx]
            standings = st.session_state["standings"]
            scorers   = st.session_state["scorers"]

            status = st.status(
                f"Analysing **{fixture.home_team} vs {fixture.away_team}**...",
                expanded=True,
            )
            with status:
                st.write("Building fixture pack and running agent...")
                out = m["generate_for_fixture"](fixture, standings, scorers, feedback_context)
                results.append(out)
                st.session_state["results"] = results
                st.session_state["usage"].append(out["token_usage"])
                status.update(label=f"✅ {fixture.home_team} vs {fixture.away_team}", state="complete")

            # Pause between fixtures to avoid rate limits
            if position < len(selected) - 1:
                time.sleep(15)

    st.divider()

    # Render each result
    for i, out in enumerate(results):
        st.subheader(f"{out['fixture_str']}")
        st.caption(f"{out['date']}  ·  MD{out['matchday']}  ·  {_badge(out['priority'].label)}")

        for j, bullet in enumerate(out["bullets"]):
            with st.container(border=True):
                st.markdown(f"**{j+1}.** {bullet}")
                rating_col, type_col, note_col = st.columns([0.2, 0.3, 0.5])
                rating = rating_col.selectbox(
                    "Rating", [0, 1, 2, 3, 4, 5],
                    format_func=lambda x: "— skip —" if x == 0 else "⭐" * x,
                    key=f"rating_{out['run_id']}_{j}",
                )
                stat_type = type_col.selectbox(
                    "Type", STAT_TYPES,
                    key=f"type_{out['run_id']}_{j}",
                )
                note = note_col.text_input(
                    "Note (optional)",
                    key=f"note_{out['run_id']}_{j}",
                )
                if st.button("Save rating", key=f"save_{out['run_id']}_{j}",
                             disabled=(rating == 0)):
                    updated = m["save_feedback"](
                        run_id=out["run_id"],
                        fixture=out["fixture_str"],
                        bullet_text=bullet,
                        stat_type=stat_type,
                        rating=rating,
                        notes=note,
                    )
                    st.success("Updated!" if updated else "Saved!")

        st.divider()

    # Build RTF, auto-save to output/, and offer download button
    if results:
        rtf_blocks = []
        for out in results:
            label = f"[{out['priority'].label.upper()}] {out['fixture_str']}"
            rtf_blocks.append(m["_rtf_block"](label, out["date"], out["bullets"]))

        rtf_text = (
            r"{\rtf1\ansi\ansicpg1252\deff0"
            r"{\fonttbl{\f0\fmodern\fcharset0 SF Mono;}}"
            "\n"
            + "\n".join(rtf_blocks)
            + "\n}"
        )
        rtf_content = rtf_text.encode("ascii", errors="replace")

        ts = datetime.now().strftime("%Y-%m-%d_%H-%M")
        # Auto-save to output/ folder (mirrors CLI behaviour)
        out_dir = Path(__file__).parent / "output"
        out_dir.mkdir(exist_ok=True)
        out_file = out_dir / f"pl_stats_{ts}.rtf"
        if not out_file.exists():
            out_file.write_bytes(rtf_content)
            st.caption(f"Saved to `output/pl_stats_{ts}.rtf`")
        col_dl, col_restart = st.columns(2)
        col_dl.download_button(
            label="📄 Download RTF",
            data=rtf_content,
            file_name=f"pl_stats_{ts}.rtf",
            mime="application/rtf",
            use_container_width=True,
        )
        col_restart.button(
            "🔄 Restart",
            on_click=_restart,
            use_container_width=True,
            type="secondary",
        )


# ── Entry point ───────────────────────────────────────────────────────

def main():
    st.set_page_config(
        page_title="PL Stats Agent",
        page_icon="⚽",
        layout="wide",
    )
    _init_state()

    # Load heavy modules once and cache in session state
    if st.session_state["modules"] is None:
        st.session_state["modules"] = _load_agent_modules()
    m = st.session_state["modules"]

    _sidebar()

    page = st.session_state["page"]
    if page == "fetch":
        _screen_fetch(m)
    elif page == "select":
        _screen_select(m)
    elif page == "results":
        _screen_results(m)


if __name__ == "__main__":
    main()
