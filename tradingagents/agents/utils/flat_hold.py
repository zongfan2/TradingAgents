"""Ending a run at the Trader when it proposes to stay out of a name that is
not held (specs/llm-cost.md R16).

With no shares there is nothing to sell, and an order needs the Trader's own
BUY plan: whatever the risk debate and the Portfolio Manager added to such a
HOLD, no order could follow. Opt-in (config key ``skip_flat_hold``), and only
in the analysis runner's TradePlan mode, where the position is a fact from the
broker's snapshot. Any doubt runs the full chain.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping

from tradingagents.agents.utils.position_context import FLAT, position_state

#: The graph node that closes such a run, and the ``latest_speaker`` it leaves.
FLAT_HOLD = "Flat Hold"

_PROPOSAL_RE = re.compile(r"FINAL TRANSACTION PROPOSAL\W*([^\n]*)", re.IGNORECASE)
_ACTION_RE = re.compile(r"\b(?:BUY|SELL|HOLD)\b", re.IGNORECASE)
_BLOCK_RE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)


def ends_at_trader(config: Mapping, trader_text: str) -> bool:
    """Whether the run stops here: the switch is on, the runner's snapshot
    says nothing is held, and the Trader says HOLD, and names no other action,
    wherever it states one (its closing line and its plan block, both present)."""
    if not (config.get("skip_flat_hold") and config.get("trade_plan_emit")):
        return False
    if position_state(config.get("position_context")) != FLAT:
        return False
    text = str(trader_text or "")
    stated = [{word.upper() for word in _ACTION_RE.findall(line)} for line in _PROPOSAL_RE.findall(text)]
    try:
        plans = [json.loads(block) for block in _BLOCK_RE.findall(text)]
    except json.JSONDecodeError:
        return False
    return bool(stated and plans) and all(words == {"HOLD"} for words in stated) and all(
        isinstance(plan, dict) and plan.get("action") == "HOLD" for plan in plans)


def create_flat_hold():
    """The node that stands in for the risk debate and the Portfolio Manager:
    no model call. Its text is the run's final decision, which the memory log
    keeps and a later reflection reads, so it carries the thesis."""

    def flat_hold_node(state) -> dict:
        reasoning = _BLOCK_RE.sub("", state["trader_investment_plan"])
        reasoning = "\n".join(line for line in reasoning.splitlines() if not _PROPOSAL_RE.search(line)).strip()
        decision = "\n\n".join([
            "**Rating**: Hold",
            "**Executive Summary**: Stay out. Nothing is held and the Trader proposes no entry, so the risk "
            "debate and the Portfolio Manager were not run.",
            f"**Research Manager's plan**:\n\n{state['investment_plan']}",
            f"**Trader's reasoning**:\n\n{reasoning}",
        ])
        return {
            "risk_debate_state": {
                **state["risk_debate_state"], "judge_decision": decision, "latest_speaker": FLAT_HOLD,
            },
            "final_trade_decision": decision,
        }

    return flat_hold_node


def ended_at_trader(state: Mapping) -> bool:
    """Whether a finished run was closed by :func:`create_flat_hold`'s node:
    its Hold is not a Portfolio Manager's rating."""
    return (state.get("risk_debate_state") or {}).get("latest_speaker") == FLAT_HOLD
