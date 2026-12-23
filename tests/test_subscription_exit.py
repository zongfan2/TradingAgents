"""TRADINGAGENTS_LLM_ROUTING=subscription-exit (specs/llm-subscription-exit.md).

Fully offline: the codex binary, ``codex login status`` and every CLI call
are fakes; no claude, codex or network process is ever started.
"""

import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import claude_cli, llm_routing
from pipeline.llm_routing import (
    DEEPSEEK,
    SUBSCRIPTION_EXIT,
    SubscriptionExitError,
    choose_profile,
    cli_rung,
)

BINARY = "/opt/codex/bin/codex"
NOW = datetime(2026, 12, 23, 13, 0, tzinfo=timezone.utc)


class LoginStatus:
    """Fake ``subprocess.run`` for ``codex login status`` only."""

    def __init__(self, stdout="", stderr="Logged in using ChatGPT\n", returncode=0):
        self.result = SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)
        self.calls = []

    def __call__(self, argv, **kwargs):
        assert argv[1:] == ["login", "status"], f"unexpected launch {argv!r}"
        self.calls.append((argv, kwargs))
        return self.result


@pytest.fixture
def exit_mode(tmp_path, monkeypatch):
    state = tmp_path / "state"
    log = tmp_path / "usage.jsonl"
    monkeypatch.setenv("TRADINGAGENTS_STATE_DIR", str(state))
    monkeypatch.setenv(claude_cli.USAGE_LOG_ENV, str(log))
    monkeypatch.setenv("TRADINGAGENTS_LLM_ROUTING", SUBSCRIPTION_EXIT)
    # Secrets that must never reach a subscription call.
    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-secret")
    monkeypatch.setenv("CODEX_API_KEY", "sk-codex-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-secret")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(claude_cli, "codex_executable", lambda: (BINARY, None))
    login = LoginStatus()
    monkeypatch.setattr(claude_cli.subprocess, "run", login)
    claude_cli._reset_route_for_tests()
    yield SimpleNamespace(state=state, log=log, login=login)
    claude_cli._reset_route_for_tests()


def codex_stream(text="brief", fail=None, thread_id="thread-0001"):
    events = [{"type": "thread.started", "thread_id": thread_id}, {"type": "turn.started"},
              {"type": "item.completed", "item": {"type": "web_search",
                                                  "action": {"type": "search", "query": "q1"}}}]
    if fail:
        events.append({"type": "turn.failed", "error": {"message": fail}})
    else:
        events.append({"type": "item.completed", "item": {"type": "agent_message", "text": text}})
        events.append({"type": "turn.completed", "usage": {
            "input_tokens": 2_000, "cached_input_tokens": 500, "output_tokens": 300}})
    return "\n".join(json.dumps(e) for e in events) + "\n"


# ---------------------------------------------------------------------------
# E3/E4 — the hermetic subscription codex call
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_subscription_call_is_hermetic_codex_on_the_chatgpt_login(exit_mode):
    command = claude_cli.claude_command("claude-sonnet-5-5", "high")
    assert command[:2] == [BINARY, "exec"] and command[-1] == "-"
    assert "claude" not in command[0]
    for flag in ("--ignore-user-config", "--ephemeral", "--json", "--skip-git-repo-check"):
        assert flag in command
    assert command[command.index("--sandbox") + 1] == "read-only"
    assert command[command.index("-m") + 1] == "gpt-6.1-terra"
    assert "model_reasoning_effort=medium" in command  # pinned, whatever the caller asked
    assert 'web_search="live"' in command and "tools.web_search=true" not in command
    disabled = {command[i + 1] for i, part in enumerate(command) if part == "--disable"}
    assert {"shell_tool", "unified_exec", "browser_use", "computer_use", "plugins", "hooks"} <= disabled
    work = Path(command[command.index("--cd") + 1])
    assert work.is_dir() and not any(work.iterdir())  # an isolated, empty cwd
    assert work.parent.parent == exit_mode.state / "codex_home" / "calls"
    env = claude_cli.call_env(command)
    # The user's own login: HOME untouched, no CODEX_HOME override, no key.
    assert env["HOME"] == str(Path(exit_mode.state).parent / "home")
    assert "CODEX_HOME" not in env
    assert not {"OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY"} & set(env)
    assert not any("secret" in value for value in env.values())
    assert not any("secret" in part for part in command)
    # The login was checked with the same sanitized env.
    (argv, kwargs), = exit_mode.login.calls
    assert argv == [BINARY, "login", "status"] and kwargs["env"] == {
        k: v for k, v in env.items() if not k.startswith("CODEX_MANAGED")}
    # Structured output reuses the strict schema machinery.
    evaluate = claude_cli.claude_command("claude-opus-5-5", "xhigh", "--json-schema",
                                         json.dumps({"type": "object", "properties": {"a": {"type": "string"}}}),
                                         role="eval")
    schema = json.loads(Path(evaluate[evaluate.index("--output-schema") + 1]).read_text())
    assert schema["required"] == ["a"] and schema["additionalProperties"] is False
    assert len(exit_mode.login.calls) == 2  # revalidated on every command, never cached


@pytest.mark.unit
def test_login_is_revalidated_when_the_same_binary_switches_to_an_api_key(exit_mode, monkeypatch):
    claude_cli.claude_command("claude-sonnet-5-5", "medium")
    switched = LoginStatus(stderr="Logged in using API key - sk-proj-***\n")
    monkeypatch.setattr(claude_cli.subprocess, "run", switched)
    with pytest.raises(SubscriptionExitError, match="not logged in using ChatGPT") as info:
        claude_cli.claude_command("claude-sonnet-5-5", "medium")
    assert "sk-proj" not in str(info.value) and len(switched.calls) == 1
    # A changed HOME/CODEX_HOME is what the next check sees.
    monkeypatch.setenv("CODEX_HOME", "/elsewhere/codex")
    ok = LoginStatus()
    monkeypatch.setattr(claude_cli.subprocess, "run", ok)
    claude_cli.claude_command("claude-sonnet-5-5", "medium")
    assert ok.calls[0][1]["env"]["CODEX_HOME"] == "/elsewhere/codex"


@pytest.mark.unit
def test_harmless_warning_lines_do_not_break_a_chatgpt_login(exit_mode, monkeypatch):
    monkeypatch.setattr(claude_cli.subprocess, "run", LoginStatus(
        stdout="WARNING: proceeding, even though we could not update PATH\n",
        stderr="Logged in using ChatGPT\n"))
    assert claude_cli.claude_command("claude-sonnet-5-5", "medium")[1] == "exec"


@pytest.mark.unit
@pytest.mark.parametrize("status", [
    LoginStatus(stderr="Logged in using an API key - sk-proj-***\n"),
    LoginStatus(stderr="Not logged in\n", returncode=1),
    LoginStatus(stderr="Logged in using ChatGPT\n", returncode=1),
    LoginStatus(stderr="Logged in using ChatGPT (expired)\n"),
    LoginStatus(stdout="Logged in using API key - sk-proj-***\n", stderr="Logged in using ChatGPT\n"),
])
def test_anything_but_a_chatgpt_login_fails_closed(exit_mode, monkeypatch, status):
    monkeypatch.setattr(claude_cli.subprocess, "run", status)
    with pytest.raises(SubscriptionExitError, match="not logged in using ChatGPT") as info:
        claude_cli.claude_command("claude-sonnet-5-5", "medium")
    assert "sk-proj" not in str(info.value)  # the status line is never echoed


@pytest.mark.unit
@pytest.mark.parametrize("name", claude_cli.GLOBAL_CODEX_INSTRUCTION_FILES)
@pytest.mark.parametrize("where", ["default", "custom"])
@pytest.mark.parametrize("kind", ["file", "symlink", "dangling-symlink"])
def test_global_codex_instructions_are_refused_before_any_process(exit_mode, tmp_path, monkeypatch,
                                                                  name, where, kind):
    if where == "default":
        codex_home = tmp_path / "home" / ".codex"  # $HOME/.codex, CODEX_HOME unset
    else:
        codex_home = tmp_path / "custom-codex"
        monkeypatch.setenv("CODEX_HOME", str(codex_home))
    codex_home.mkdir(parents=True)
    target = codex_home / name
    if kind == "file":
        target.write_text("personal instructions\n")
    else:
        real = tmp_path / "elsewhere.md"
        if kind == "symlink":
            real.write_text("personal instructions\n")
        target.symlink_to(real)

    def no_process(argv, **kwargs):
        raise AssertionError(f"launched {argv!r}")

    monkeypatch.setattr(claude_cli.subprocess, "run", no_process)
    label = "~/.codex" if where == "default" else "$CODEX_HOME"
    with pytest.raises(SubscriptionExitError, match=re.escape(f"{label}/{name} exists")) as info:
        claude_cli.claude_command("claude-sonnet-5-5", "medium")
    assert str(tmp_path) not in str(info.value) and "personal" not in str(info.value)
    assert target.is_symlink() or target.read_text() == "personal instructions\n"  # untouched
    assert not (exit_mode.state / "codex_home" / "calls").exists() or not any(
        (exit_mode.state / "codex_home" / "calls").iterdir())  # no call home either


@pytest.mark.unit
@pytest.mark.parametrize("where", ["default", "custom"])
def test_a_codex_home_without_global_instructions_proceeds(exit_mode, tmp_path, monkeypatch, where):
    codex_home = tmp_path / "home" / ".codex" if where == "default" else tmp_path / "custom-codex"
    if where == "custom":
        monkeypatch.setenv("CODEX_HOME", str(codex_home))
        # The other location's files do not matter: only the effective home is checked.
        (tmp_path / "home" / ".codex").mkdir(parents=True)
        (tmp_path / "home" / ".codex" / "AGENTS.md").write_text("x")
    codex_home.mkdir(parents=True)
    (codex_home / "auth.json").write_text("{}")  # never inspected
    (codex_home / "agents.md.bak").write_text("x")  # only the exact names count
    assert claude_cli.claude_command("claude-sonnet-5-5", "medium")[1] == "exec"
    assert len(exit_mode.login.calls) == 1  # the per-call login check still runs


@pytest.mark.unit
@pytest.mark.parametrize("name, value", [
    ("CODEX_HOME", "rel-home"),
    ("CODEX_HOME", "~/alt-home"),
    ("CODEX_HOME", "~"),
    ("CODEX_HOME", "   "),
    ("CODEX_HOME", " /padded/codex "),
    ("HOME", "rel-home"),
    ("HOME", "~/alt-home"),
    ("HOME", ""),
    ("HOME", "/padded/home "),
])
def test_an_ambiguous_codex_home_is_refused_before_any_process(exit_mode, monkeypatch, name, value):
    monkeypatch.setenv(name, value)

    def no_process(argv, **kwargs):
        raise AssertionError(f"launched {argv!r}")

    monkeypatch.setattr(claude_cli.subprocess, "run", no_process)
    with pytest.raises(SubscriptionExitError, match="absolute path") as info:
        claude_cli.claude_command("claude-sonnet-5-5", "medium")
    assert "alt-home" not in str(info.value) and "rel-home" not in str(info.value)
    assert "padded" not in str(info.value)
    assert not (exit_mode.state / "codex_home" / "calls").exists() or not any(
        (exit_mode.state / "codex_home" / "calls").iterdir())


@pytest.mark.unit
def test_empty_codex_home_uses_the_default_and_absolute_values_pass_verbatim(exit_mode, tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", "")  # dropped: codex's default $HOME/.codex applies
    command = claude_cli.claude_command("claude-sonnet-5-5", "medium")
    assert "CODEX_HOME" not in claude_cli.call_env(command)
    assert "CODEX_HOME" not in exit_mode.login.calls[-1][1]["env"]
    absolute = str(tmp_path / "abs-codex")
    monkeypatch.setenv("CODEX_HOME", absolute)
    monkeypatch.setenv("HOME", "relative-home-ignored")  # HOME is not the codex home here
    command = claude_cli.claude_command("claude-sonnet-5-5", "medium")
    assert claude_cli.call_env(command)["CODEX_HOME"] == absolute
    assert exit_mode.login.calls[-1][1]["env"]["CODEX_HOME"] == absolute


@pytest.mark.unit
def test_an_uninspectable_codex_home_fails_closed(exit_mode, monkeypatch):
    real_lstat = claude_cli.os.lstat

    def denied(path, *a, **k):
        if Path(path).name in claude_cli.GLOBAL_CODEX_INSTRUCTION_FILES:
            raise PermissionError("denied")
        return real_lstat(path, *a, **k)

    monkeypatch.setattr(claude_cli.os, "lstat", denied)
    with pytest.raises(SubscriptionExitError, match="fails closed"):
        claude_cli.claude_command("claude-sonnet-5-5", "medium")
    assert exit_mode.login.calls == []


@pytest.mark.unit
def test_legacy_codex_path_is_not_subject_to_the_check(tmp_path, monkeypatch):
    # The ladder's own codex call uses a throw-away CODEX_HOME; its behavior is unchanged.
    monkeypatch.delenv("TRADINGAGENTS_LLM_ROUTING", raising=False)
    monkeypatch.setenv("TRADINGAGENTS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "AGENTS.md").write_text("x")
    monkeypatch.setattr(claude_cli, "codex_executable", lambda: (BINARY, None))
    argv, _model, env, call_home = claude_cli._codex_command("collect", "medium", ())
    assert argv[:2] == [BINARY, "exec"] and env["CODEX_HOME"] == str(call_home)
    claude_cli._remove_call_home(call_home)


@pytest.mark.unit
def test_login_status_timeout_and_missing_binary_fail_closed(exit_mode, monkeypatch):
    def hang(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 30)

    monkeypatch.setattr(claude_cli.subprocess, "run", hang)
    with pytest.raises(SubscriptionExitError, match="could not run"):
        claude_cli.claude_command("claude-sonnet-5-5", "medium")
    monkeypatch.setattr(claude_cli, "codex_executable", lambda: None)
    with pytest.raises(SubscriptionExitError, match="no native codex binary"):
        claude_cli.claude_command("claude-sonnet-5-5", "medium")


# ---------------------------------------------------------------------------
# E5 — no cached Claude decision, no fallback, no legacy bypass
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_cached_anthropic_route_is_ignored_and_never_falls_back(exit_mode, monkeypatch):
    monkeypatch.delenv("TRADINGAGENTS_LLM_ROUTING")
    assert claude_cli.cli_route() == "anthropic"  # process route cached off-mode
    monkeypatch.setenv("TRADINGAGENTS_LLM_ROUTING", SUBSCRIPTION_EXIT)
    assert claude_cli.cli_route() == SUBSCRIPTION_EXIT
    assert claude_cli.claude_command("claude-sonnet-5-5", "medium")[0] == BINARY
    # A quota error is recorded but never moves the process anywhere.
    claude_cli.record_failed_call("ticker_collector", "claude-sonnet-5-5", "medium",
                                  codex_stream(fail="Quota exceeded. Check your plan and billing details."))
    assert claude_cli.cli_route() == SUBSCRIPTION_EXIT
    assert "ANTHROPIC_BASE_URL" not in claude_cli.subscription_env()
    assert claude_cli.claude_command("claude-sonnet-5-5", "medium")[0] == BINARY


@pytest.mark.unit
def test_legacy_codex_backend_is_refused(exit_mode):
    assert claude_cli.subscription_exit_backend_error("claude") is None
    assert "bypasses" in claude_cli.subscription_exit_backend_error("codex")
    with pytest.raises(SubscriptionExitError):
        claude_cli.collect_command("codex", {"codex": ("codex", "exec", "-")})


@pytest.mark.unit
def test_collectors_and_evaluator_refuse_the_codex_backend(exit_mode, tmp_path, monkeypatch):
    from pipeline import evaluator, macro_collector, pool_builder, ticker_collector

    never = lambda *a, **k: pytest.fail("no backend call may run")  # noqa: E731
    with pytest.raises(macro_collector.CollectorError, match="bypasses"):
        macro_collector.collect("us", as_of="2026-12-22", backend="codex", runner=never,
                                brief_dir=tmp_path / "m")
    with pytest.raises(ticker_collector.CollectorError, match="bypasses"):
        ticker_collector.collect_all("us", as_of="2026-12-22", backend="codex", runner=never,
                                     brief_dir=tmp_path / "t", pool_dir=tmp_path / "p")
    with pytest.raises(pool_builder.BuilderError, match="bypasses"):
        pool_builder.build_pool("us", as_of="2026-12-22", backend="codex", runner=never,
                                pool_dir=tmp_path / "p")
    with pytest.raises(evaluator.BackendError, match="bypasses"):
        evaluator.codex_runner("prompt")


@pytest.mark.unit
def test_mode_off_keeps_the_legacy_paths(tmp_path, monkeypatch):
    monkeypatch.delenv("TRADINGAGENTS_LLM_ROUTING", raising=False)
    monkeypatch.setenv("TRADINGAGENTS_STATE_DIR", str(tmp_path / "state"))
    claude_cli._reset_route_for_tests()
    try:
        assert claude_cli.subscription_exit_backend_error("codex") is None
        assert claude_cli.collect_command("codex", {"codex": ("codex", "exec", "-")}) == ["codex", "exec", "-"]
        assert claude_cli.collect_generator("claude", {"claude": "claude-deep-search"}) == "claude-deep-search"
        assert claude_cli.claude_command("claude-sonnet-5-5", "medium")[0] == "claude"
    finally:
        claude_cli._reset_route_for_tests()


# ---------------------------------------------------------------------------
# E6/E7 — billing and provenance
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_usage_is_billed_to_the_subscription_with_the_served_model(exit_mode):
    claude_cli.claude_command("claude-sonnet-5-5", "high")
    assert claude_cli.collect_output("claude", codex_stream(), component="macro_collector") == "brief"
    line = json.loads(exit_mode.log.read_text().splitlines()[-1])
    assert (line["billing"], line["billed_usd"]) == ("chatgpt-subscription", 0.0)
    assert (line["model"], line["effort"], line["outcome"]) == ("gpt-6.1-terra", "medium", "ok")
    assert (line["web_search_requests"], line["output_tokens"]) == (1, 300)
    from pipeline.llm_usage import cli_month_spend

    for provider in ("openai", "anthropic"):  # never API spend on any ledger
        assert cli_month_spend(exit_mode.state, line["ts"][:7], provider) == 0.0
    # A failed call is recorded as an error, still $0.
    claude_cli.claude_command("claude-sonnet-5-5", "high")
    claude_cli.collect_failed("claude", codex_stream(fail="boom"), component="macro_collector")
    line = json.loads(exit_mode.log.read_text().splitlines()[-1])
    assert (line["outcome"], line["billing"], line["billed_usd"]) == ("error", "chatgpt-subscription", 0.0)


@pytest.mark.unit
def test_generators_and_evaluator_identity_name_the_real_backend(exit_mode):
    from pipeline import macro_collector

    assert claude_cli.collect_generator("claude", macro_collector.GENERATORS) == "codex-chatgpt-deep-search"
    assert claude_cli.SUBSCRIPTION_EXIT_EVALUATOR == "codex-chatgpt:gpt-6.1-terra"


@pytest.mark.unit
def test_evaluator_stamps_the_subscription_identity(exit_mode, tmp_path, monkeypatch, capsys):
    from pipeline import evaluator
    from tests.test_ticker_collector import make_ticker_brief

    monkeypatch.setenv("TRADINGAGENTS_TICKER_BRIEF_DIR", str(tmp_path / "tb"))
    monkeypatch.delenv("MACRO_BRIEF_S3_URI", raising=False)
    monkeypatch.setenv("TRADINGAGENTS_MACRO_BRIEF_DIR", str(tmp_path / "mb"))  # evaluator.log
    for name in ("TRADINGAGENTS_EVAL_BACKEND", "TRADINGAGENTS_COLLECT_BACKEND"):
        monkeypatch.delenv(name, raising=False)
    brief = tmp_path / "tb" / "NVDA" / "2026-08-08.md"
    brief.parent.mkdir(parents=True)
    brief.write_text(make_ticker_brief(generator="codex-chatgpt-deep-search"), encoding="utf-8")
    monkeypatch.setattr(evaluator.price_tape_module, "render_tape",
                        lambda *a, **k: evaluator.price_tape_module.UNAVAILABLE)
    scores = dict.fromkeys(("factual_accuracy", "citation_support", "coverage", "timeliness", "consistency"), 8.0)
    judgment = json.dumps({"scores": scores, "flagged_claims": [], "notes": "ok"})
    assert evaluator.evaluate_brief(brief, runner=lambda prompt: judgment) == evaluator.EXIT_OK
    data = json.loads(evaluator.eval_path_for(brief).read_text())
    assert data["evaluator"] == "codex-chatgpt:gpt-6.1-terra"
    warning = capsys.readouterr().err
    assert "same codex model (gpt-6.1-terra)" in warning and "'claude'" not in warning


# ---------------------------------------------------------------------------
# E1/E2 — routing: pure DeepSeek graph, fail closed
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_analysis_routing_is_deepseek_only_and_fails_closed(tmp_path):
    env = {"DEEPSEEK_API_KEY": "sk-ds", "TRADINGAGENTS_LLM_ROUTING": SUBSCRIPTION_EXIT}
    decision = choose_profile(tmp_path, SUBSCRIPTION_EXIT, 190.0, NOW, env)
    assert decision.profile is DEEPSEEK
    with pytest.raises(SubscriptionExitError, match="DEEPSEEK_API_KEY"):
        choose_profile(tmp_path, SUBSCRIPTION_EXIT, 190.0, NOW, {"DEEPSEEK_API_KEY": " "})
    assert cli_rung(tmp_path, SUBSCRIPTION_EXIT, 190.0, NOW, env)[0] == SUBSCRIPTION_EXIT
    assert llm_routing.subscription_exit_active({"TRADINGAGENTS_LLM_ROUTING": " Subscription-Exit "})
    assert not llm_routing.subscription_exit_active({})


@pytest.mark.unit
def test_run_slot_fails_closed_without_a_deepseek_key(monkeypatch):
    from pipeline import analysis_runner

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = analysis_runner.RunnerSettings(llm_routing=SUBSCRIPTION_EXIT)
    never = lambda *a, **k: pytest.fail("nothing may run")  # noqa: E731
    with pytest.raises(SubscriptionExitError):
        analysis_runner.run_slot("us", datetime(2026, 12, 22).date(), config=None, settings=settings,
                                 resolvers=None, child_runner=never)


@pytest.mark.unit
@pytest.mark.parametrize("parent_route, expected", [(None, ""), ("ladder", "ladder"),
                                                    (SUBSCRIPTION_EXIT, SUBSCRIPTION_EXIT)])
def test_main_binds_the_child_route_before_resolvers_load_dotenv(tmp_path, monkeypatch,
                                                                  parent_route, expected):
    """E1: main's real argument order — default_resolvers imports tradingagents,
    whose dotenv hook may set the route in os.environ AFTER load_settings; the
    child must still run on the parent's resolved route ('' when unset)."""
    from pipeline import analysis_runner

    route_key = analysis_runner.LLM_ROUTING_ENV
    if parent_route is None:
        monkeypatch.delenv(route_key, raising=False)
    else:
        monkeypatch.setenv(route_key, parent_route)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds")
    config = SimpleNamespace(python_executable="python-stub",
                             **dict.fromkeys(analysis_runner._CHILD_ENV_KEYS.values(), tmp_path))
    monkeypatch.setattr(analysis_runner, "dotenv_only_refusal", lambda *a, **k: None)
    monkeypatch.setattr(analysis_runner, "load_config", lambda: config)
    seen: dict = {}

    def resolvers_loading_dotenv(cfg):
        assert cfg is config
        analysis_runner.os.environ[route_key] = SUBSCRIPTION_EXIT  # the import-time dotenv mutation
        return "resolvers-sentinel"

    def fake_popen(argv, **kwargs):
        seen["env"] = kwargs["env"]
        raise OSError("no real child")

    def fake_run_slot(session, slot_date, *, settings, resolvers, child_runner, **_):
        seen["settings_route"] = settings.llm_routing
        assert resolvers == "resolvers-sentinel"
        spec = analysis_runner.ChildSpec(ticker="AAPL", date=str(slot_date), session=session,
                                         arm="brief")
        seen["child"] = child_runner(spec, 5.0)
        return SimpleNamespace(summary={})

    monkeypatch.setattr(analysis_runner, "default_resolvers", resolvers_loading_dotenv)
    monkeypatch.setattr(analysis_runner, "run_slot", fake_run_slot)
    monkeypatch.setattr(analysis_runner.subprocess, "Popen", fake_popen)

    assert analysis_runner.main(["--session", "us", "--date", "2026-12-22"]) == 0
    assert seen["settings_route"] == parent_route
    assert seen["child"].returncode == -1  # the stubbed spawn, nothing real ran
    assert seen["env"][route_key] == expected
    # A bare call (no routing=) keeps reading the live environment.
    analysis_runner.make_child_runner(config)(
        analysis_runner.ChildSpec(ticker="AAPL", date="2026-12-22", session="us", arm="brief"), 5.0)
    assert seen["env"][route_key] == SUBSCRIPTION_EXIT


@pytest.mark.unit
@pytest.mark.parametrize("exported_key", [None, "   "])
def test_main_preflights_the_deepseek_key_before_resolvers_load_dotenv(
        tmp_path, monkeypatch, capsys, exported_key):
    """E2: a direct run needs the key the operator EXPORTED — a key the
    tradingagents dotenv hook would supply during default_resolvers must not
    satisfy the check; nothing is built, spawned or written."""
    from pipeline import analysis_runner

    secret = "TEST_DEEPSEEK_FROM_DOTENV_MUST_NEVER_PRINT"
    monkeypatch.setenv(analysis_runner.LLM_ROUTING_ENV, SUBSCRIPTION_EXIT)
    if exported_key is None:
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    else:
        monkeypatch.setenv("DEEPSEEK_API_KEY", exported_key)
    data = tmp_path / "data"
    config = SimpleNamespace(python_executable="python-stub",
                             **dict.fromkeys(analysis_runner._CHILD_ENV_KEYS.values(), data))
    monkeypatch.setattr(analysis_runner, "dotenv_only_refusal", lambda *a, **k: None)
    monkeypatch.setattr(analysis_runner, "load_config", lambda: config)
    calls: list[str] = []

    def resolvers_loading_dotenv(cfg):  # pragma: no cover - must never run
        calls.append("resolvers")
        analysis_runner.os.environ["DEEPSEEK_API_KEY"] = secret
        return "resolvers-sentinel"

    def never(*a, **k):  # pragma: no cover - must never run
        calls.append("never")
        raise AssertionError("must not run")

    monkeypatch.setattr(analysis_runner, "default_resolvers", resolvers_loading_dotenv)
    monkeypatch.setattr(analysis_runner, "make_child_runner", never)
    monkeypatch.setattr(analysis_runner, "run_slot", never)
    monkeypatch.setattr(analysis_runner.subprocess, "Popen", never)

    assert analysis_runner.main(["--session", "us", "--date", "2026-12-22"]) == 1
    out, err = capsys.readouterr()
    assert calls == [] and out == ""
    assert "requires DEEPSEEK_API_KEY" in err and secret not in err
    assert len(err.strip().splitlines()) == 1 and "Traceback" not in err
    assert analysis_runner.os.environ.get("DEEPSEEK_API_KEY") == exported_key
    assert not data.exists()  # no ledger rows, no config digest
