"""Position state in the Trader and Portfolio Manager prompts
(specs/analysis-runner.md "Position state").

MSFT was sold on 2026-11-17; on 11-24 the Portfolio Manager still ruled on the
16 shares its memory described, because a flat ticker's prompt said nothing
about the position. Both agents now get the same authoritative facts and
instructions for the state; without the runner's keys nothing changes.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tradingagents.agents.managers.portfolio_manager import create_portfolio_manager
from tradingagents.agents.schemas import PortfolioDecision, PortfolioRating
from tradingagents.agents.trader.trader import create_trader
from tradingagents.agents.utils import position_context as pc
from tradingagents.agents.utils.agent_utils import (
    get_instrument_context_from_state,
    get_language_instruction,
)
from tradingagents.agents.utils.structured import NO_EXTERNAL_TOOLS
from tradingagents.dataflows.config import set_config

AS_OF = "- positions as_of: 2026-11-24T10:00:00Z"
LONG = pc.render_position_facts(pc.LONG, [AS_OF, "- qty: 16", "- avg_entry: 530.26"])
FLAT = pc.render_position_facts(pc.FLAT, [AS_OF, "- qty: 0 (no MSFT shares are held)"])
UNKNOWN = pc.render_position_facts(
    pc.UNKNOWN, [AS_OF, "- reason: positions snapshot is older than 1 trading day"]
)
MEMORY = "[2026-11-16 | MSFT | Hold]\nKeep the 16 shares, trim 8 above 540."


def _state(past_context: str = "") -> dict:
    return {
        "company_of_interest": "MSFT",
        "past_context": past_context,
        "investment_plan": "Research plan.",
        "trader_investment_plan": "Trader plan.",
        "market_report": "Daily BOLL mid 520.",
        "risk_debate_state": {
            "history": "Debate.", "aggressive_history": "", "conservative_history": "",
            "neutral_history": "", "current_aggressive_response": "",
            "current_conservative_response": "", "current_neutral_response": "",
            "judge_decision": "", "count": 1,
        },
    }


def _pm_prompt(past_context: str = "") -> str:
    captured = {}
    structured = MagicMock()
    structured.invoke.side_effect = lambda prompt: captured.setdefault("prompt", prompt) and (
        PortfolioDecision(
            rating=PortfolioRating.HOLD, executive_summary="x", investment_thesis="y"
        )
    )
    llm = MagicMock()
    llm.with_structured_output.return_value = structured
    create_portfolio_manager(llm)(_state(past_context))
    return captured["prompt"]


def _trader_prompt() -> str:
    captured = {}
    llm = MagicMock()
    llm.invoke.side_effect = lambda prompt: (
        captured.setdefault("prompt", prompt) and SimpleNamespace(content="plan")
    )
    create_trader(llm)(_state())
    return "\n".join(message["content"] for message in captured["prompt"])


@pytest.mark.unit
@pytest.mark.parametrize(("text", "state"), [
    (LONG, pc.LONG), (FLAT, pc.FLAT), (UNKNOWN, pc.UNKNOWN),
    (None, None), ("", None), ("  \n ", None),
    ("- qty: 12\n- avg_entry: 283.6", pc.UNKNOWN),   # no state named: never a position
    ("Position state: LONGISH", pc.UNKNOWN),
    ("- qty: 1\nPosition state: FLAT", pc.UNKNOWN),  # only the first line names it
])
def test_position_state_is_read_from_the_first_line_only(text, state):
    assert pc.position_state(text) == state


@pytest.mark.unit
@pytest.mark.parametrize("facts", [LONG, FLAT, UNKNOWN])
def test_trader_and_portfolio_manager_get_the_same_facts(facts):
    set_config({"trade_plan_emit": True, "position_context": facts})
    shared = (
        "## Current position (execution ledger snapshot)\n" + facts + "\n\n" + pc.POSITION_AUTHORITY
    )
    assert shared in _trader_prompt()
    assert shared in _pm_prompt()


@pytest.mark.unit
def test_a_sold_position_in_memory_does_not_reach_the_manager_as_a_holding():
    """The MSFT 11-24 case: the memory still describes the 16 shares."""
    set_config({"trade_plan_emit": True, "position_context": FLAT})
    prompt = _pm_prompt(past_context=MEMORY)
    assert "Keep the 16 shares" in prompt  # the lesson stays; the facts outrank it
    assert prompt.index("Position state: FLAT") > prompt.index("Keep the 16 shares")
    assert "they are suggestions, not fills" in prompt
    assert "do not use Underweight or Sell" in prompt
    assert "approves or declines the Trader's proposed action" in prompt


@pytest.mark.unit
@pytest.mark.parametrize("facts", [LONG, FLAT, UNKNOWN])
def test_each_state_carries_only_its_own_instructions(facts):
    set_config({"trade_plan_emit": True, "position_context": facts})
    state = pc.position_state(facts)
    trader, manager = _trader_prompt(), _pm_prompt()
    for name in (pc.LONG, pc.FLAT, pc.UNKNOWN):
        assert (pc.TRADER_STATE_INSTRUCTIONS[name] in trader) is (name == state)
        assert (pc.PORTFOLIO_MANAGER_STATE_INSTRUCTIONS[name] in manager) is (name == state)


@pytest.mark.unit
def test_the_manager_prompt_is_upstreams_without_the_runner_keys():
    """Byte-identical by default, and the position key alone (no TradePlan
    mode) changes nothing either."""
    state = _state()
    expected = f"""As the Portfolio Manager, synthesize the risk analysts' debate and deliver the final trading decision.

{get_instrument_context_from_state(state)}

---

**Rating Scale** (use exactly one):
- **Buy**: Strong conviction to enter or add to position
- **Overweight**: Favorable outlook, gradually increase exposure
- **Hold**: Maintain current position, no action needed
- **Underweight**: Reduce exposure, take partial profits
- **Sell**: Exit position or avoid entry

**Context:**
- Research Manager's investment plan: **Research plan.**
- Trader's transaction proposal: **Trader plan.**

**Risk Analysts Debate History:**
Debate.

---

Be decisive and ground every conclusion in specific evidence from the analysts.

{NO_EXTERNAL_TOOLS}{get_language_instruction()}"""
    assert _pm_prompt() == expected
    set_config({"position_context": LONG})
    assert _pm_prompt() == expected
    set_config({"trade_plan_emit": True, "position_context": None})
    assert _pm_prompt() == expected
