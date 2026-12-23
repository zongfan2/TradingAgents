"""Prompt-template rendering for the collectors (macro collector R1).

The macro template gains a session-specific research block: the ``cn`` render
runs pre-Asia-open and the ``us`` render pre-US-open, so the two renders of
the same date MUST differ (collector acceptance criterion 5).
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from pipeline.common import render_template
from pipeline.config import DEFAULT_SLOT_TIME, parse_slot_time

#: Repo-level prompts directory (templates live in the repo, not runtime data).
PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

MACRO_PROMPT_TEMPLATE = PROMPTS_DIR / "macro_deep_search.md"

#: The US economic calendar's own release time — independent of the slot.
US_RELEASE_TIME = "08:30"


def session_block(session: str, slot_time: str = DEFAULT_SLOT_TIME) -> str:
    """The ``{{SESSION_BLOCK}}`` for ``session`` run at the configured
    ``slot_time`` (session-local ``HH:MM``, shared schedule config). The US
    releases' 08:30 ET stays a fixed fact: a slot at or before it lists them
    as scheduled; a later slot may report them only from a dated source."""
    hour, minute = parse_slot_time(slot_time)
    slot = f"{hour:02d}:{minute:02d}"
    if session == "cn":
        return (
            f"Session focus — cn (pre-Asia-open, {slot} Asia/Shanghai): lead with a recap of "
            "the overnight US close (index moves, Treasury yields, USD, notable single-name "
            "movers) and what it sets up for today's Asia session; then check today's Asia "
            "calendars — China/Japan/Korea/India data releases, PBoC operations and fixings, "
            "HK/A-share corporate events — before writing."
        )
    if session == "us":
        if (hour, minute) <= parse_slot_time(US_RELEASE_TIME):
            releases = (
                f"key economic releases land at {US_RELEASE_TIME} ET, at or after this run, so "
                "list them as scheduled with consensus expectations instead of asserting outcomes."
            )
        else:
            releases = (
                f"key economic releases land at {US_RELEASE_TIME} ET, before this {slot} ET run: "
                "report an actual figure only from a dated source published after the release, "
                "otherwise list it as scheduled with consensus expectations."
            )
        return (
            f"Session focus — us (pre-US-open, {slot} America/New_York): recap the Asia session "
            "that just closed (A-shares/HK/Japan moves and their drivers) and what it carries "
            "into the US open; then check today's US pre-market calendar — " + releases
        )
    raise ValueError(f"unknown session {session!r} — expected one of ['cn', 'us']")


#: The blocks at the default 08:30 slot (byte-for-byte the pre-config text).
CN_SESSION_BLOCK = session_block("cn")
US_SESSION_BLOCK = session_block("us")

SESSION_BLOCKS = {
    "cn": CN_SESSION_BLOCK,
    "us": US_SESSION_BLOCK,
}


#: The macro research protocol, kept byte-for-byte when no cap is set (R14).
UNCAPPED_MACRO_SEARCH_BUDGET = (
    "For each of the seven sections below, run at least two\n"
    "distinct web searches with different angles before writing."
)


def render_macro_search_budget(cap: int | None) -> str:
    """The macro ``{{SEARCH_BUDGET}}`` sentence (specs/llm-cost.md R14)."""
    if cap is None:
        return UNCAPPED_MACRO_SEARCH_BUDGET
    return (
        f"Run at most {cap} web searches in total for this brief, at least one\n"
        "per section; spend the rest where fresh news matters most."
    )


def render_macro_prompt(
    as_of_date: date | str,
    session: str,
    generator: str,
    template_path: str | Path | None = None,
    max_searches: int | None = None,
    slot_time: str | None = None,
) -> str:
    """Render the macro deep-search prompt for one session slot.

    Substitutes ``{{DATE}}``, ``{{SESSION}}``, ``{{GENERATOR}}``, the
    session-specific ``{{SESSION_BLOCK}}`` and the ``{{SEARCH_BUDGET}}``
    sentence; any placeholder left unresolved raises (never send a partial
    render to the backend). ``slot_time`` ``None`` reads the session's
    configured slot (``TRADINGAGENTS_SLOT_TIME_<SESSION>``, default 08:30).
    """
    if session not in SESSION_BLOCKS:
        raise ValueError(f"unknown session {session!r} — expected one of {sorted(SESSION_BLOCKS)}")
    if slot_time is None:
        from pipeline.config import load_config

        slot_time = load_config().sessions[session].slot_time
    path = Path(template_path) if template_path is not None else MACRO_PROMPT_TEMPLATE
    text = path.read_text(encoding="utf-8")
    return render_template(
        text,
        {
            "DATE": as_of_date.isoformat() if isinstance(as_of_date, date) else str(as_of_date),
            "SESSION": session,
            "GENERATOR": generator,
            "SESSION_BLOCK": session_block(session, slot_time),
            "SEARCH_BUDGET": render_macro_search_budget(max_searches),
        },
    )
