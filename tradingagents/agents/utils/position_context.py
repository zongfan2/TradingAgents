"""The current position, as the pipeline's Trader and Portfolio Manager see it.

specs/analysis-runner.md "Position state". The analysis runner reads the
broker snapshot and passes one text (config key ``position_context``) whose
first line names the state: LONG, FLAT or UNKNOWN. Both agents get that text
verbatim plus instructions for the state. On 2026-11-24 the Portfolio Manager
ruled on 16 MSFT shares that had been sold a week earlier: it knew them only
from its memory of earlier decisions, and nothing told it they were gone.

The key is not in ``DEFAULT_CONFIG``: without the runner there is no block and
the prompts stay upstream's.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

LONG = "LONG"
FLAT = "FLAT"
UNKNOWN = "UNKNOWN"

_STATE_PREFIX = "Position state: "

#: Told to both agents, after the facts.
POSITION_AUTHORITY = (
    "This snapshot is the only authority on what is held now. Prior decisions, "
    "lessons from past trades, the research plan and the analysts' debate may "
    "describe trades or share counts that were never filled or have since been "
    "closed: they are suggestions, not fills. Never infer a position from them; "
    "where they disagree with the snapshot, the snapshot is right."
)

#: Contract maintain semantics (specs/trade-plan-ledger-contract.md): a daily
#: re-analysis loop must not compound "still bullish" into an uncapped position.
POSITION_MAINTAIN_INSTRUCTIONS = (
    'Maintain semantics: a BUY on a held ticker without "add_intent": true is a '
    "maintain and produces NO order. Emit \"add_intent\": true with a non-empty "
    '"add_rationale" naming the genuinely NEW information ONLY when new '
    "information justifies an add-on tranche — persistence of an existing "
    "bullish view is not new information."
)

TRADER_STATE_INSTRUCTIONS: Mapping[str, str] = {
    LONG: (
        POSITION_MAINTAIN_INSTRUCTIONS
        + " SELL closes the whole position; a partial trim cannot be ordered."
    ),
    FLAT: (
        "Nothing is held, so there is nothing to keep, trim, add to, protect or "
        'sell. A BUY is a brand-new entry with "add_intent": false. When a new '
        "entry is not justified the action is HOLD, meaning stay out; never SELL."
    ),
    UNKNOWN: (
        "The current position could not be established, so no trade can be "
        "authorized: the action is HOLD with no execution fields. Assume neither "
        "that shares are held nor that none are, and say that the position is "
        "unknown."
    ),
}

PORTFOLIO_MANAGER_INSTRUCTIONS = (
    "Your rating approves or declines the Trader's proposed action; it is not a "
    "new order. Approve with a rating in the same direction: Buy or Overweight "
    "for BUY, Sell for SELL, Hold for HOLD. Decline with Hold and say why. Do not "
    "replace the proposal with another side, size, trim or add that the Trader "
    "did not propose. For this decision these rules override the general rating "
    "scale above."
)

PORTFOLIO_MANAGER_STATE_INSTRUCTIONS: Mapping[str, str] = {
    LONG: (
        'A position is held. A BUY without "add_intent": true keeps it unchanged '
        "and places no order; with it, the BUY adds a tranche. SELL closes the "
        "whole position. A partial trim cannot be ordered, so Underweight places "
        "no order."
    ),
    FLAT: (
        "Nothing is held, so there is no position to maintain, trim, add to or "
        "exit: do not use Underweight or Sell, and do not write about shares to "
        "keep or sell. Buy or Overweight approves a new entry; Hold means stay "
        "out. Decline any proposal that presumes a holding."
    ),
    UNKNOWN: (
        "The current position could not be established, so no trade can be "
        "authorized whatever the Trader proposed: rate Hold and say that the "
        "position is unknown."
    ),
}

#: Every instruction text above, for the runner's config digest.
ALL_INSTRUCTIONS = "\n\n".join(
    [
        POSITION_AUTHORITY,
        *TRADER_STATE_INSTRUCTIONS.values(),
        PORTFOLIO_MANAGER_INSTRUCTIONS,
        *PORTFOLIO_MANAGER_STATE_INSTRUCTIONS.values(),
    ]
)


def render_position_facts(state: str, facts: Sequence[str]) -> str:
    """The ``position_context`` text: the state line, then the facts."""
    return "\n".join([_STATE_PREFIX + state, *facts])


def position_state(position_context: str | None) -> str | None:
    """The state a ``position_context`` text names; None when there is none.
    A text that names no known state is UNKNOWN, never a position."""
    text = (position_context or "").strip()
    if not text:
        return None
    first = text.splitlines()[0].strip()
    return next((state for state in (LONG, FLAT) if first == _STATE_PREFIX + state), UNKNOWN)


def _block(position_context: str, *instructions: str) -> str:
    return "\n\n".join(
        [
            "\n\n## Current position (execution ledger snapshot)\n" + position_context.strip(),
            POSITION_AUTHORITY,
            *instructions,
        ]
    )


def trader_position_block(position_context: str | None) -> str:
    """The Trader's prompt block; empty without a position context."""
    state = position_state(position_context)
    if state is None:
        return ""
    return _block(position_context, TRADER_STATE_INSTRUCTIONS[state])


def portfolio_manager_position_block(position_context: str | None) -> str:
    """The Portfolio Manager's prompt block; empty without a position context."""
    state = position_state(position_context)
    if state is None:
        return ""
    return _block(
        position_context,
        PORTFOLIO_MANAGER_INSTRUCTIONS,
        PORTFOLIO_MANAGER_STATE_INSTRUCTIONS[state],
    )
