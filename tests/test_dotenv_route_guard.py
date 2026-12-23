"""specs/llm-subscription-exit.md E1 — a route only in the repository ``.env``.

Direct entrypoints that do not load ``.env`` refuse before any work when the
process has no ``TRADINGAGENTS_LLM_ROUTING`` but ``.env`` selects
subscription-exit; the analysis runner passes its own route to every child.
Fully offline: no child, CLI or network process is ever started.
"""

import os

import pytest

from pipeline import (
    analysis_runner as ar,
    evaluator,
    llm_routing,
    macro_collector,
    pool_builder,
    run_one,
    ticker_collector,
)
from pipeline.llm_routing import DEEPSEEK, LLM_ROUTING_ENV, SUBSCRIPTION_EXIT
from tests.test_analysis_runner import make_config

FAKE_SECRET = "TEST_ANTHROPIC_MUST_NEVER_PRINT"


def write_dotenv(path, routing=SUBSCRIPTION_EXIT):
    path.write_text(
        "# repo .env\n"
        "TRADINGAGENTS_LLM_PROVIDER=anthropic\n"
        f"ANTHROPIC_API_KEY={FAKE_SECRET}\n"
        f"{LLM_ROUTING_ENV}={routing}\n",
        encoding="utf-8",
    )
    return path


@pytest.fixture
def dotenv_exit(tmp_path, monkeypatch):
    dotenv = write_dotenv(tmp_path / ".env")
    monkeypatch.setattr(llm_routing, "REPO_DOTENV", dotenv)
    monkeypatch.delenv(llm_routing.SKIP_DOTENV_ENV, raising=False)
    monkeypatch.delenv(LLM_ROUTING_ENV, raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    for key in ("TRADINGAGENTS_STATE_DIR", "TRADINGAGENTS_LEDGER_DIR",
                "TRADINGAGENTS_POOL_DIR", "TRADINGAGENTS_TICKER_BRIEF_DIR",
                "TRADINGAGENTS_MACRO_BRIEF_DIR"):
        monkeypatch.setenv(key, str(tmp_path / "data" / key.lower()))
    return dotenv


@pytest.mark.unit
def test_detects_dotenv_only_exit_without_importing_the_file(dotenv_exit, tmp_path, monkeypatch):
    assert llm_routing.dotenv_only_subscription_exit()
    assert "ANTHROPIC_API_KEY" not in os.environ and LLM_ROUTING_ENV not in os.environ
    # Explicit process env (even empty) wins over the file; skip-dotenv disables it.
    for value in ("", "deepseek", SUBSCRIPTION_EXIT):
        assert not llm_routing.dotenv_only_subscription_exit({LLM_ROUTING_ENV: value})
    assert not llm_routing.dotenv_only_subscription_exit({llm_routing.SKIP_DOTENV_ENV: "1"})
    assert not llm_routing.dotenv_only_subscription_exit({}, tmp_path / "missing.env")
    # Other routes in .env are unaffected; the run_one parse (first non-empty wins).
    other = tmp_path / "other.env"
    assert not llm_routing.dotenv_only_subscription_exit({}, write_dotenv(other, "claude-first"))
    other.write_text(f"#{LLM_ROUTING_ENV}=subscription-exit\n{LLM_ROUTING_ENV}=\n"
                     f"{LLM_ROUTING_ENV}= Subscription-Exit \n{LLM_ROUTING_ENV}=deepseek\n")
    assert llm_routing.dotenv_only_subscription_exit({}, other)
    monkeypatch.setenv(LLM_ROUTING_ENV, SUBSCRIPTION_EXIT)
    assert llm_routing.dotenv_only_refusal("x", analysis=True) is None  # explicit export works


@pytest.mark.unit
def test_direct_analysis_runner_refuses_before_any_child_or_write(dotenv_exit, tmp_path, capsys):
    def child(spec, timeout):  # pragma: no cover - must never run
        raise AssertionError("child spawned")

    assert ar.main(["--session", "us"], child_runner=child, resolvers=object()) == 2
    err = capsys.readouterr().err
    assert f"export {LLM_ROUTING_ENV}={SUBSCRIPTION_EXIT}" in err and "DEEPSEEK_API_KEY" in err
    assert FAKE_SECRET not in err
    assert not (tmp_path / "data").exists()  # no ledger rows, no config digest


@pytest.mark.unit
def test_explicit_export_passes_the_guard_and_keeps_e2(dotenv_exit, monkeypatch, capsys):
    monkeypatch.setenv(LLM_ROUTING_ENV, SUBSCRIPTION_EXIT)

    def child(spec, timeout):  # pragma: no cover - must never run
        raise AssertionError("child spawned")

    # Past the guard, E2 still fails closed without the DeepSeek key.
    assert ar.main(["--session", "us"], child_runner=child, resolvers=object()) == 1
    assert "requires DEEPSEEK_API_KEY" in capsys.readouterr().err


@pytest.mark.unit
@pytest.mark.parametrize("main, argv", [
    (macro_collector.main, ["--session", "us"]),
    (ticker_collector.main, ["--session", "us"]),
    (pool_builder.main, ["--session", "us"]),
    (evaluator.main, ["--batch-tickers", "--session", "us"]),
    (evaluator.main, ["brief.md"]),
])
def test_direct_cli_mains_refuse(dotenv_exit, tmp_path, capsys, main, argv):
    def runner(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("CLI invoked")

    assert main(argv, runner=runner) == 2
    err = capsys.readouterr().err
    assert f"export {LLM_ROUTING_ENV}={SUBSCRIPTION_EXIT}" in err and FAKE_SECRET not in err
    assert not (tmp_path / "data").exists()


def make_unreadable(kind, dotenv, monkeypatch):
    """Invalid UTF-8 bytes on disk, or a simulated PermissionError whose
    message carries the path (as the real one does)."""
    if kind == "invalid-utf8":
        dotenv.write_bytes(f"ANTHROPIC_API_KEY={FAKE_SECRET}\n".encode() + b"\xff\xfe\x80\n"
                           + f"{LLM_ROUTING_ENV}={SUBSCRIPTION_EXIT}\n".encode())
        return "UnicodeDecodeError"
    real = llm_routing.Path.read_text

    def denied(self, *args, **kwargs):
        if self == dotenv:
            raise PermissionError(13, "Permission denied", str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(llm_routing.Path, "read_text", denied)
    return "PermissionError"


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["invalid-utf8", "permission"])
def test_unreadable_dotenv_refuses_without_leaking(dotenv_exit, tmp_path, monkeypatch, kind):
    name = make_unreadable(kind, dotenv_exit, monkeypatch)
    with pytest.raises(llm_routing.DotenvUnreadableError) as caught:
        llm_routing.dotenv_only_subscription_exit()
    assert str(caught.value) == name and caught.value.__cause__ is None
    refusal = llm_routing.dotenv_only_refusal("x", analysis=True)
    assert refusal and "\n" not in refusal and name in refusal
    # Analysis: the only remedy is repairing .env (export/skip would pass only
    # this guard, not the later tradingagents import or run_one children).
    assert "repair it" in refusal and "before running analysis" in refusal
    assert "export" not in refusal and llm_routing.SKIP_DOTENV_ENV not in refusal
    assert str(tmp_path) not in refusal and FAKE_SECRET not in refusal
    other = llm_routing.dotenv_only_refusal("x")
    assert other and "\n" not in other and name in other
    assert f"export {LLM_ROUTING_ENV}" in other and llm_routing.SKIP_DOTENV_ENV in other
    assert str(tmp_path) not in other and FAKE_SECRET not in other
    # Explicit route (even empty) and skip-dotenv still win; a missing file is the default.
    for env in ({LLM_ROUTING_ENV: ""}, {LLM_ROUTING_ENV: "deepseek"},
                {llm_routing.SKIP_DOTENV_ENV: "1"}):
        assert not llm_routing.dotenv_only_subscription_exit(env)
    assert not llm_routing.dotenv_only_subscription_exit({}, tmp_path / "missing.env")
    monkeypatch.setenv(LLM_ROUTING_ENV, SUBSCRIPTION_EXIT)
    assert llm_routing.dotenv_only_refusal("x", analysis=True) is None


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["invalid-utf8", "permission"])
@pytest.mark.parametrize("main, argv", [
    (ar.main, ["--session", "us"]),
    (macro_collector.main, ["--session", "us"]),
    (ticker_collector.main, ["--session", "us"]),
    (pool_builder.main, ["--session", "us"]),
    (evaluator.main, ["brief.md"]),
])
def test_direct_mains_refuse_cleanly_on_unreadable_dotenv(
        dotenv_exit, tmp_path, monkeypatch, capsys, kind, main, argv):
    make_unreadable(kind, dotenv_exit, monkeypatch)

    def never(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("work started")

    kwargs = ({"child_runner": never, "resolvers": object()} if main is ar.main
              else {"runner": never})
    assert main(argv, **kwargs) == 2
    out, err = capsys.readouterr()
    assert out == "" and len(err.strip().splitlines()) == 1 and "Traceback" not in err
    if main is ar.main:
        assert "repair it" in err and "before running analysis" in err
        assert "export" not in err and llm_routing.SKIP_DOTENV_ENV not in err
    else:
        assert f"export {LLM_ROUTING_ENV}" in err and llm_routing.SKIP_DOTENV_ENV in err
    assert str(tmp_path) not in err and FAKE_SECRET not in err
    assert not (tmp_path / "data").exists()


def spawn_env(config, monkeypatch, spec_env=()):
    captured = {}

    class Proc:
        pid, returncode = 1, 0

        def communicate(self, timeout=None):
            return ar.RESULT_SENTINEL + "{}\n", ""

    def popen(argv, **kwargs):
        captured.update(kwargs["env"])
        return Proc()

    monkeypatch.setattr(ar.subprocess, "Popen", popen)
    spec = ar.ChildSpec("NVDA", "2026-12-24", "us", "brief", env=spec_env)
    ar.make_child_runner(config)(spec, 1.0)
    return captured


@pytest.mark.unit
@pytest.mark.parametrize("skip_dotenv", [False, True])
def test_child_gets_the_parent_route_even_when_absent(
        dotenv_exit, tmp_path, monkeypatch, skip_dotenv):
    if skip_dotenv:
        monkeypatch.setenv(llm_routing.SKIP_DOTENV_ENV, "1")
    env = spawn_env(make_config(tmp_path), monkeypatch)
    assert env[LLM_ROUTING_ENV] == ""
    # run_one's setdefault .env load cannot flip the explicit empty route.
    run_one.load_env_file(dotenv_exit, env)
    assert env[LLM_ROUTING_ENV] == "" and not llm_routing.subscription_exit_active(env)


@pytest.mark.unit
def test_child_route_follows_explicit_parent_and_profile_still_wins(tmp_path, monkeypatch):
    monkeypatch.setenv(LLM_ROUTING_ENV, "deepseek")
    env = spawn_env(make_config(tmp_path), monkeypatch, tuple(sorted(DEEPSEEK.env.items())))
    assert env[LLM_ROUTING_ENV] == "deepseek"
    assert env["TRADINGAGENTS_LLM_PROVIDER"] == "deepseek"
