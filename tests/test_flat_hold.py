"""A run ends at the Trader's HOLD when nothing is held — specs/llm-cost.md
R16. No order could follow such a run, whatever the risk debate and the
Portfolio Manager said, and they were two thirds of an analysis's cost."""

import json

import pytest
from langchain_core.messages import AIMessage
from langgraph.prebuilt import ToolNode

from pipeline import analysis_runner as ar, run_one
from tradingagents.agents.utils import position_context as pc
from tradingagents.agents.utils.flat_hold import FLAT_HOLD, ended_at_trader, ends_at_trader
from tradingagents.agents.utils.memory import TradingMemoryLog
from tradingagents.dataflows.config import set_config
from tradingagents.default_config import DEFAULT_CONFIG, _apply_env_overrides
from tradingagents.graph import setup
from tradingagents.graph.conditional_logic import ConditionalLogic
from tradingagents.graph.propagation import Propagator
from tradingagents.reporting import write_report_tree

FLAT = pc.render_position_facts(pc.FLAT, ["- qty: 0 (no NVDA shares are held)"])
LONG = pc.render_position_facts(pc.LONG, ["- qty: 16"])
UNKNOWN = pc.render_position_facts(pc.UNKNOWN, ["- reason: stale"])
RUNNER = {"skip_flat_hold": True, "trade_plan_emit": True, "position_context": FLAT}


def proposal(action="HOLD", said=None, blocks=None):
    """A Trader reply as the runner's prompt asks for it."""
    blocks = [{"action": action, "conviction": 0.7}] if blocks is None else blocks
    line = f"FINAL TRANSACTION PROPOSAL: **{said or action}**\n\n" if said != "" else ""
    return "No entry before the print.\n\n" + line + "\n".join(
        f"```json\n{block if isinstance(block, str) else json.dumps(block)}\n```" for block in blocks)


@pytest.mark.unit
@pytest.mark.parametrize(("config", "text", "ends"), [
    ({}, proposal(), True),
    ({"skip_flat_hold": False}, proposal(), False),
    ({"trade_plan_emit": False}, proposal(), False),  # upstream's own runs and the CLI
    ({"position_context": LONG}, proposal(), False),
    ({"position_context": UNKNOWN}, proposal(), False),
    ({"position_context": None}, proposal(), False),  # CN/HK: the snapshot does not cover them
    ({"position_context": "- qty: 0"}, proposal(), False),  # names no state
    ({}, proposal("BUY"), False),
    ({}, proposal("SELL"), False),
    ({}, proposal("HOLD", said="BUY"), False),  # its two statements disagree
    ({}, proposal("BUY", said="HOLD"), False),
    ({}, proposal("HOLD", said="BUY/HOLD/SELL"), False),
    ({}, proposal("HOLD", said="HOLD/SELL"), False),
    ({}, proposal("HOLD", said="HOLD -> BUY on a pullback"), False),
    ({}, proposal("HOLD", said="HOLD (no entry before the print)"), True),
    ({}, proposal("HOLD", said="\nHOLD"), True),  # the action on the next line
    ({}, proposal("HOLD", said=""), False),
    ({}, proposal(blocks=[]), False),
    ({}, proposal(blocks=["{not json"]), False),
    ({}, proposal(blocks=[["HOLD"]]), False),
    ({}, proposal(blocks=[{"action": "BUY"}, {"action": "HOLD"}]), False),
    ({}, "", False),
    ({}, None, False),
])
def test_only_a_clear_hold_on_a_known_flat_position_ends_the_run(config, text, ends):
    assert ends_at_trader({**RUNNER, **config}, text) is ends


@pytest.mark.unit
def test_the_switch_is_off_by_default_and_read_as_a_boolean():
    assert DEFAULT_CONFIG["skip_flat_hold"] is False
    assert _apply_env_overrides({"skip_flat_hold": False}, {"TRADINGAGENTS_SKIP_FLAT_HOLD": "1"}) == {
        "skip_flat_hold": True}
    with pytest.raises(ValueError, match="TRADINGAGENTS_SKIP_FLAT_HOLD"):
        _apply_env_overrides({"skip_flat_hold": False}, {"TRADINGAGENTS_SKIP_FLAT_HOLD": "maybe"})


@pytest.fixture
def run_graph(monkeypatch):
    """The real graph with every model node stubbed: (nodes run, final state)."""
    ran = []

    def node(name, update):
        def run(state):
            ran.append(name)
            return update(state)

        return lambda llm: run

    def debate(speaker):
        return lambda s: {"investment_debate_state": {
            **s["investment_debate_state"], "current_response": f"{speaker}: x",
            "count": s["investment_debate_state"]["count"] + 1}}

    def risk(speaker):
        return lambda s: {"risk_debate_state": {
            **s["risk_debate_state"], "latest_speaker": speaker, "history": "debated",
            "count": s["risk_debate_state"]["count"] + 1}}

    def invoke(trader_text, **config):
        ran.clear()
        plan = "**Recommendation**: Buy\n\n**Rationale**: the thesis"
        stubs = {
            "create_market_analyst": lambda s: {"messages": [AIMessage("report")], "market_report": "report"},
            "create_bull_researcher": debate("Bull"), "create_bear_researcher": debate("Bear"),
            "create_research_manager": lambda s: {"investment_plan": plan},
            "create_trader": lambda s: {"trader_investment_plan": trader_text},
            "create_aggressive_debator": risk("Aggressive"), "create_conservative_debator": risk("Conservative"),
            "create_neutral_debator": risk("Neutral"),
            "create_portfolio_manager": lambda s: {
                "final_trade_decision": "**Rating**: Overweight",
                "risk_debate_state": {**s["risk_debate_state"], "latest_speaker": "Judge"}},
        }
        for name, update in stubs.items():
            monkeypatch.setattr(setup, name, node(name.removeprefix("create_"), update))
        set_config({**RUNNER, **config})
        graph = setup.GraphSetup(object(), object(), {"market": ToolNode([])}, ConditionalLogic())
        propagator = Propagator()
        state = graph.setup_graph(["market"]).compile().invoke(
            propagator.create_initial_state("NVDA", "2026-12-28"), **propagator.get_graph_args())
        return list(ran), state

    return invoke


TO_TRADER = ["market_analyst", "bull_researcher", "bear_researcher", "research_manager", "trader"]
AFTER_TRADER = ["aggressive_debator", "conservative_debator", "neutral_debator", "portfolio_manager"]


@pytest.mark.unit
def test_the_graph_ends_after_the_trader_with_a_hold_that_keeps_the_thesis(run_graph, tmp_path):
    ran, state = run_graph("Reason A. " + proposal(said="HOLD (reason B)"))
    assert ran == TO_TRADER and ended_at_trader(state)
    decision = state["final_trade_decision"]
    assert decision.splitlines()[0] == "**Rating**: Hold" and "Portfolio Manager were not run" in decision
    assert all(part in decision for part in ("the thesis", "Reason A.", "No entry before the print.", "reason B"))
    assert "```" not in decision  # the plan is recorded on its own
    # Everything the state log and the report read is there, the debate empty.
    assert state["risk_debate_state"] == {
        **Propagator().create_initial_state("NVDA", "2026-12-28")["risk_debate_state"],
        "judge_decision": decision, "latest_speaker": FLAT_HOLD}
    report = write_report_tree(state, "NVDA", tmp_path / "report").read_text(encoding="utf-8")
    assert "## V. Final Decision\n\n### Ended at the Trader's HOLD\n**Rating**: Hold" in report
    assert "Portfolio Manager Decision" not in report and "### Portfolio Manager" not in report
    log = TradingMemoryLog({"memory_log_path": str(tmp_path / "memory.md")})
    log.store_decision("NVDA", "2026-12-28", decision)
    (entry,) = log.load_entries()
    assert entry["rating"] == "Hold"  # the run's, not the Research Manager's Buy


@pytest.mark.unit
@pytest.mark.parametrize(("text", "config"), [
    (proposal("BUY"), {}), (proposal(), {"skip_flat_hold": False}), (proposal(), {"position_context": LONG}),
])
def test_every_other_run_keeps_the_full_chain(run_graph, text, config):
    ran, state = run_graph(text, **config)
    assert ran == TO_TRADER + AFTER_TRADER and not ended_at_trader(state)
    assert state["final_trade_decision"] == "**Rating**: Overweight"


# ---------------------------------------------------------------------------
# What the pipeline records of it
# ---------------------------------------------------------------------------


class Graph:
    quick_thinking_llm = None

    def __init__(self, state):
        self.state = state

    def propagate(self, ticker, day, asset_type="stock"):
        return self.state, "Hold"

    def save_reports(self, state, ticker):
        return "/reports"


@pytest.mark.unit
@pytest.mark.parametrize(("speaker", "pm_rating"), [(FLAT_HOLD, None), ("Judge", "Hold")])
@pytest.mark.parametrize(("plan", "rm_rating"), [
    ("**Recommendation**: Underweight\n\n**Rationale**: the operating rating: Buy", "Underweight"),
    ("**recommendation**:  **OVERWEIGHT**", "Overweight"),
    ("The debate was balanced; analysts rate it Buy.", None), ("", None),
    ("The debate precedes any recommendation. Buy-side flows are weak.", None),
    ("Recommendation: Buy-side flows are weak.", None), ("### Recommendation\n\nStay out: Hold", None),
    # Another label (a free-text reply) is not guessed at.
    ("**Rating**: Overweight", None), ("### Investment Recommendation: Buy", None),
])
def test_the_child_reports_no_rating_no_manager_gave(speaker, pm_rating, plan, rm_rating):
    hold = {"action": "HOLD", "conviction": 0.7, "add_intent": False, "add_rationale": None, "entry_zone": None,
            "stop": None, "targets": None, "horizon_days": None, "invalidation": "x", "sizing": None,
            "source_levels": "y"}
    state = {"trader_investment_plan": proposal(blocks=[hold]), "investment_plan": plan,
             "risk_debate_state": {"latest_speaker": speaker}}
    args = run_one.build_parser().parse_args(
        ["--ticker", "NVDA", "--date", "2026-12-28", "--session", "us", "--arm", "brief", "--position-context", FLAT])
    result = run_one.run_once(args, lambda context, debug: Graph(state))
    assert (result["decision"], result["plan"]["action"]) == ("HOLD", "HOLD")
    assert (result["pm_rating"], result["pm_skipped"], result["rm_rating"]) == (
        pm_rating, speaker == FLAT_HOLD, rm_rating)


@pytest.mark.unit
def test_the_switch_changes_the_config_digest_only_when_on():
    assert "skip_flat_hold" not in ar.effective_analysis_config()["graph"]
    assert "skip_flat_hold" not in ar.effective_analysis_config({"TRADINGAGENTS_SKIP_FLAT_HOLD": "false"})["graph"]
    assert ar.effective_analysis_config({"TRADINGAGENTS_SKIP_FLAT_HOLD": "true"})["graph"]["skip_flat_hold"] is True
