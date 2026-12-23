"""Offline tests for the opt-in Astra review: real Git, stubbed Codex and gate."""

import hashlib
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from devtools.verification import astra_review as astra
from devtools.verification.claude_review import ReviewError
from pipeline.claude_cli import CODEX_DISABLED_FEATURES

pytestmark = pytest.mark.unit

GATE_OUTPUT = "==> tests: pytest\n3 passed in 0.10s\n"
CLEAN = {"coverage": "complete", "findings": [], "limitations": [], "review_notes": []}

# Synthetic: real catalog content must never be committed.
ROW = {
    "slug": "gpt-6.3-astra", "shell_type": "synthetic", "tool_mode": "code_mode_only",
    "multi_agent_version": "synthetic", "experimental_supported_tools": ["synthetic"],
    "supports_search_tool": True, "apply_patch_tool_type": "synthetic",
    "include_skills_usage_instructions": True, "base_instructions": "SYNTHETIC-PROMPT \u00e9",
    "context_window": 1000,
}
NARROWED = {
    "slug": "gpt-6.3-astra", "shell_type": "disabled", "multi_agent_version": "disabled",
    "experimental_supported_tools": [], "supports_search_tool": False,
    "apply_patch_tool_type": None, "include_skills_usage_instructions": False,
    "base_instructions": "SYNTHETIC-PROMPT \u00e9", "context_window": 1000,
    "node_repl_disabled": True,
}
NARROWED_SHA256 = hashlib.sha256(json.dumps({"models": [NARROWED]}).encode()).hexdigest()


def bundled(*rows):
    return json.dumps({"models": rows})


BUNDLED = bundled({"slug": "gpt-other"}, ROW)


def finding(severity):
    return {
        "severity": severity, "file": "app.py", "line": 1, "title": "t",
        "evidence": "e", "suggested_test": "s",
    }


def stream(message, *, extra=(), usage=None, started=None):
    events = [
        {"type": "thread.started", "thread_id": "x", **(started or {})},
        {"type": "turn.started"},
        *extra,
        {"type": "item.completed", "item": {"id": "1", "type": "agent_message", "text": message}},
        {"type": "turn.completed", "usage": usage or {"input_tokens": 7, "output_tokens": 2}},
    ]
    return "\n".join(json.dumps(event) for event in events) + "\n"


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    """Beyond conftest's HOME sandbox: no caller Git (e.g. a hook's GIT_DIR) or Codex setup."""
    for name in list(os.environ):
        if name.startswith(("GIT_", "CODEX_", "XDG_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setattr(astra, "CATALOG_SHA256", NARROWED_SHA256)


class FakeCodex:
    """Answers the version, login and catalog probes and ``exec``; anything else fails."""

    def __init__(
        self, stdout=None, *, code=0, stderr="", error=None,
        login=(0, "Logged in using ChatGPT\n"), version=(0, "codex-cli 0.178.0\n"),
        catalog=(0, BUNDLED),
    ):
        self.stdout = stream(json.dumps(CLEAN)) if stdout is None else stdout
        self.code, self.stderr, self.error, self.login = code, stderr, error, login
        self.version, self.catalog = version, catalog
        self.probes, self.execs = [], []

    def __call__(self, argv, *, cwd, env, input, timeout):
        assert set(env) <= set(astra._ENV_ALLOWLIST)
        if argv[:2] != ["codex", "exec"]:
            self.probes.append(argv[1])
        if argv == ["codex", "--version"]:
            return subprocess.CompletedProcess(argv, *self.version, "")
        if argv == ["codex", "login", "status"]:
            return subprocess.CompletedProcess(argv, self.login[0], "", self.login[1])
        if argv == ["codex", "debug", "models", "--bundled"]:
            return subprocess.CompletedProcess(argv, *self.catalog, "")
        assert argv[:2] == ["codex", "exec"]
        (setting,) = [value for value in argv if value.startswith("model_catalog_json=")]
        path = Path(json.loads(setting.partition("=")[2]))
        self.execs.append({
            "argv": argv, "cwd": cwd, "env": env, "input": input, "files": list(cwd.iterdir()),
            "catalog": path, "catalog_text": path.read_text(encoding="utf-8"),
            "catalog_mode": path.parent.stat().st_mode & 0o777,
        })
        if self.error:
            raise self.error
        return subprocess.CompletedProcess(argv, self.code, self.stdout, self.stderr)


def git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *args],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


def commit(repo, message="change"):
    git(repo, "add", "-A")
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD")


class Lab:
    def __init__(self, repo, root, request):
        self.repo, self.root, self.request = repo, root, request

    def commit(self, files):
        """Commit ``files`` (path -> bytes) and review exactly that commit."""
        base = git(self.repo, "rev-parse", "HEAD")
        for name, content in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        self.request = replace(self.request, base=base, head=commit(self.repo))

    def run(self, codex=None, **changes):
        return astra.run_review(
            repo=self.repo, root=self.root, request=replace(self.request, **changes),
            runner=codex or FakeCodex(),
        )

    def check(self, **changes):
        return astra.check_review(
            repo=self.repo, root=self.root, request=replace(self.request, **changes)
        )

    def latest(self):
        return json.loads((self.root / "latest" / f"{self.request.head}.json").read_text())


@pytest.fixture
def lab(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    (repo / "app.py").write_text("value = 1\n", encoding="utf-8")
    (repo / "notes.md").write_text("# Governing notes\n", encoding="utf-8")
    base = commit(repo, "base")
    (repo / "app.py").write_text("value = 2\n", encoding="utf-8")
    head = commit(repo)
    monkeypatch.setattr(astra, "run_layer1", lambda *args, **kwargs: GATE_OUTPUT)
    return Lab(repo, tmp_path / "state", astra.ReviewRequest(
        base=base, head=head, scope="routine", acceptance="value becomes two",
        risk="routine", original_symptom="none",
    ))


@contextmanager
def refused(code):
    with pytest.raises(ReviewError) as error:
        yield
    assert error.value.code == code


def flag_values(argv, flag):
    return {value for name, value in zip(argv, argv[1:], strict=False) if name == flag}


def test_routine_pass_is_isolated_bound_and_checkable(lab, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-leak")
    monkeypatch.setenv("CODEX_HOME", "/elsewhere")
    codex = FakeCodex()
    receipt = lab.run(codex, context_files=("notes.md",))
    assert receipt.outcome == "pass"
    assert receipt.returned_model == "unknown"
    assert receipt.independence == "same-provider-correlated"
    assert receipt.usage == {"input_tokens": 7, "output_tokens": 2}
    assert lab.check(context_files=("notes.md",)) == receipt

    (call,) = codex.execs
    assert call["files"] == [] and not call["cwd"].exists()
    assert set(call["env"]) <= set(astra._ENV_ALLOWLIST)
    assert "+value = 2" in call["input"] and "# Governing notes" in call["input"]
    assert "3 passed" in call["input"]
    argv = call["argv"]
    assert argv[argv.index("-m") + 1] == "gpt-6.3-astra" and argv[-1] == "-"
    for flag in ("--ignore-user-config", "--ignore-rules", "--ephemeral", "--json"):
        assert flag in argv
    assert 'model_reasoning_effort="high"' in argv and 'web_search="disabled"' in argv
    disabled = flag_values(argv, "--disable")
    # No exceptions: unlike the pipeline, this review has no web search to keep.
    assert set(CODEX_DISABLED_FEATURES) <= disabled
    assert {
        "shell_tool", "unified_exec", "apps", "plugins", "hooks", "browser_use",
        "computer_use", "image_generation", "in_app_browser", "shell_snapshot",
        "skill_mcp_dependency_install", "memories", "multi_agent", "multi_agent_v2",
        "request_permissions_tool", "code_mode_host", "model_catalog_lookup", "pets_creation",
    } <= disabled
    assert flag_values(argv, "--enable") == {"skip_host_skill_discovery"}
    assert {
        "suppress_unstable_features_warning=true",
        "features.multi_agent_v2.disable_native_tools=true",
        "tools.update_plan.enabled=false",
        "tools.experimental_request_user_input.enabled=false",
    } <= flag_values(argv, "-c")
    assert receipt.binding.codex_version == "codex-cli 0.178.0"
    assert receipt.binding.catalog_sha256 == NARROWED_SHA256

    stored = "".join(path.read_text() for path in lab.root.rglob("*.json"))
    assert "+value = 2" not in stored and "Governing notes" not in stored
    assert "SYNTHETIC-PROMPT" not in stored
    assert not list(lab.root.rglob("*.claude.json"))


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    """The only place temporary directories are created."""
    path = tmp_path / "scratch"
    path.mkdir()
    monkeypatch.setattr(astra.tempfile, "tempdir", str(path))
    return path


def test_catalog_removes_tools_and_nothing_else(lab):
    codex = FakeCodex()
    lab.run(codex)
    (call,) = codex.execs
    assert call["catalog_text"] == json.dumps({"models": [NARROWED]})
    # The gate separates two preflights, but the catalog is built once.
    assert codex.probes == ["--version", "login", "debug", "--version", "login"]


@pytest.mark.parametrize("error", [None, subprocess.TimeoutExpired(["codex"], 1)])
def test_catalog_is_private_and_removed_after_the_run(lab, scratch, error):
    codex = FakeCodex(error=error)
    if error:
        with refused("timeout"):
            lab.run(codex)
    else:
        lab.run(codex)
    (call,) = codex.execs
    assert scratch in call["catalog"].parents and call["cwd"] not in call["catalog"].parents
    assert call["catalog_mode"] == 0o700
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("catalog", [
    (1, BUNDLED),
    (0, ""),
    (0, "[]"),
    (0, "{}"),
    (0, '{"models": null}'),
    (0, '{"models": ["gpt-6.3-astra"]}'),
    (0, '{"models": [], ' + BUNDLED[1:]),
    (0, bundled()),
    (0, bundled({**ROW, "slug": "gpt-other"})),
    (0, bundled(ROW, ROW)),
    (0, bundled({**ROW, "context_window": 2000})),  # drift under the same version
    (0, bundled({**ROW, "a_future_tool": True})),
])
def test_an_unreviewed_catalog_is_refused_before_the_gate(lab, monkeypatch, scratch, catalog):
    monkeypatch.setattr(astra, "run_layer1", lambda *args, **kwargs: pytest.fail("gate ran"))
    codex = FakeCodex(catalog=catalog)
    with refused("unsupported-catalog"):
        lab.run(codex)
    assert codex.execs == [] and lab.latest()["reason_code"] == "unsupported-catalog"
    assert list(scratch.iterdir()) == []


def test_cli_upgrade_during_the_gate_is_refused_before_the_model(lab, monkeypatch):
    codex = FakeCodex()

    def upgrade(*args, **kwargs):
        codex.version = (0, "codex-cli 0.179.0\n")
        return GATE_OUTPUT

    monkeypatch.setattr(astra, "run_layer1", upgrade)
    with refused("unsupported-version"):
        lab.run(codex)
    assert codex.execs == [] and lab.latest()["reason_code"] == "unsupported-version"


@pytest.mark.parametrize(("changes", "outcome", "code"), [
    ({}, "pass", 0),
    ({"limitations": ["gap"]}, "warn", 3),
    ({"findings": [finding("low")]}, "warn", 3),
    ({"findings": [finding("high")]}, "fail", 4),
    ({"coverage": "insufficient", "findings": [finding("high")]}, "fail", 4),
    ({"coverage": "insufficient", "findings": [finding("medium")]}, "warn", 3),
])
@pytest.mark.parametrize("scope", ["routine", "required"])
def test_cli_outcomes_and_required_scope_is_always_blocked(
    lab, monkeypatch, capsys, changes, outcome, code, scope,
):
    monkeypatch.setattr(astra, "REPO", lab.repo)
    monkeypatch.setattr(astra, "codex_runner", FakeCodex(stream(json.dumps({**CLEAN, **changes}))))
    monkeypatch.setenv("TRADINGAGENTS_VERIFICATION_DIR", str(lab.root))
    arguments = [
        "--base", lab.request.base, "--head", lab.request.head, "--scope", scope,
        "--acceptance", "a", "--risk", "r", "--original-symptom", "none",
    ]
    if scope == "required":
        expected, label = astra.EXIT_BLOCKED, "blocked"
    else:
        expected, label = code, outcome
    for command in ("run", "check"):
        assert astra.main([command, *arguments]) == expected
        coverage = changes.get("coverage", "complete")
        assert capsys.readouterr().out.startswith(f"{label} astra={outcome} coverage={coverage} ")
    assert (lab.root / "astra" / "latest").is_dir()
    assert not list(lab.root.rglob("*.claude.json"))


def test_cli_requires_an_explicit_scope(capsys):
    with pytest.raises(SystemExit) as error:
        astra.main(["check", "--base", "a", "--head", "b", "--acceptance", "a",
                    "--risk", "r", "--original-symptom", "none"])
    assert error.value.code == 2
    assert "--scope" in capsys.readouterr().err


TOOL = {"type": "item.completed", "item": {"type": "command_execution", "command": "ls"}}
THREAD, TURN, DONE = ({"type": name} for name in astra._TURN_EVENTS)
GOOD = stream(json.dumps(CLEAN))


def item(phase, key="1", kind="agent_message", **fields):
    return {"type": f"item.{phase}", "item": {"id": key, "type": kind, "text": "{}", **fields}}


MESSAGE = item("completed", "0")


def parse(*events):
    text = "\n".join(json.dumps(event) for event in events)
    return astra.parse_stream(subprocess.CompletedProcess([], 0, text, ""))


@pytest.mark.parametrize("items", [
    [MESSAGE],
    [item("completed", "r", "reasoning"), MESSAGE],
    [item("started", "r", "reasoning"), item("completed", "r", "reasoning"),
     item("started"), item("updated"), item("completed")],
])
def test_coherent_item_sequences_are_accepted(items):
    assert parse(THREAD, TURN, *items, DONE) == ("{}", "unknown", None)


@pytest.mark.parametrize("events", [
    [THREAD, MESSAGE, TURN, DONE],
    [TURN, THREAD, MESSAGE, DONE],
    [THREAD, TURN, DONE],
    [THREAD, TURN, MESSAGE, DONE, item("completed")],
    [THREAD, TURN, MESSAGE, item("started"), DONE],
    [THREAD, TURN, item("started", "r", "reasoning"), MESSAGE, DONE],
    [THREAD, TURN, MESSAGE, item("completed", "r", "reasoning"), DONE],
    [THREAD, TURN, MESSAGE, MESSAGE, DONE],
    [THREAD, TURN, item("updated"), item("completed"), DONE],
    [THREAD, TURN, item("started", kind="reasoning"), item("completed"), DONE],
    [THREAD, TURN, item("completed", None), DONE],
])
def test_incoherent_turns_are_refused(events):
    with refused("malformed-output"):
        parse(*events)


@pytest.mark.parametrize("phase", ["started", "completed"])
@pytest.mark.parametrize("kind", [
    "command_execution", "file_change", "mcp_tool_call", "web_search", "a_future_tool",
])
def test_any_tool_item_is_refused(phase, kind):
    with refused("tool-use"):
        parse(THREAD, TURN, item(phase, "t", kind), MESSAGE, DONE)


@pytest.mark.parametrize("events", [
    [THREAD, {**TURN, "model": "gpt-other"}, MESSAGE, DONE],
    [{**THREAD, "model": astra.MODEL}, TURN, item("completed", model="gpt-other"), DONE],
    [THREAD, TURN, MESSAGE, {**DONE, "usage": {"by": [{"model": "gpt-other"}]}}],
])
def test_a_conflicting_model_anywhere_is_refused(events):
    with refused("model-mismatch"):
        parse(*events)


@pytest.mark.parametrize(("codex", "reason"), [
    (FakeCodex(error=subprocess.TimeoutExpired(["codex"], 1)), "timeout"),
    (FakeCodex(error=FileNotFoundError()), "unavailable"),
    (FakeCodex(version=(0, "codex-cli 0.177.0\n")), "unsupported-version"),
    (FakeCodex(version=(0, "codex-cli 0.178.0-alpha.1\n")), "unsupported-version"),
    (FakeCodex(version=(0, "")), "unsupported-version"),
    (FakeCodex(version=(1, "codex-cli 0.178.0\n")), "unsupported-version"),
    (FakeCodex(login=(1, "Not logged in")), "unavailable"),
    (FakeCodex(login=(0, "Logged in using an API key")), "unavailable"),
    (FakeCodex(login=(0, "Error: token expired\nLogged in using ChatGPT\n")), "unavailable"),
    (FakeCodex("", code=1, stderr="SECRET-DETAIL usage limit reached"), "quota"),
    (FakeCodex("", code=1, stderr="SECRET-DETAIL"), "provider-error"),
    (FakeCodex(GOOD, code=1), "provider-error"),
    (FakeCodex('{"type":"turn.failed","error":{"message":"429 SECRET-DETAIL"}}'), "quota"),
    (FakeCodex(stream("{}", extra=[{"type": "error", "message": "SECRET-DETAIL"}])), "provider-error"),
    (FakeCodex(""), "truncated"),
    (FakeCodex(GOOD[: GOOD.index('{"type": "turn.completed"') + 9]), "truncated"),
    (FakeCodex("not json\n" + GOOD), "malformed-output"),
    (FakeCodex(GOOD + GOOD), "malformed-output"),
    (FakeCodex(stream("{}", extra=[MESSAGE])), "malformed-output"),
    (FakeCodex(stream("{}", extra=[{"type": "surprise"}])), "malformed-output"),
    (FakeCodex(stream("{}", extra=[TOOL])), "tool-use"),
    (FakeCodex(stream(json.dumps(CLEAN), started={"model": "gpt-other"})), "model-mismatch"),
    (FakeCodex(stream("looks good")), "invalid-json"),
    (FakeCodex(stream(json.dumps(CLEAN) + " done")), "invalid-json"),
    (FakeCodex(stream('{"findings": [], ' + json.dumps(CLEAN)[1:])), "invalid-json"),
    (FakeCodex(stream("[]")), "invalid-schema"),
    (FakeCodex(stream(json.dumps({"coverage": "complete"}))), "invalid-schema"),
    (FakeCodex(stream(json.dumps({**CLEAN, "tests_run": []}))), "invalid-schema"),
    (FakeCodex(stream(json.dumps({**CLEAN, "verdict": "pass"}))), "invalid-schema"),
    (FakeCodex(stream(json.dumps({**CLEAN, "limitations": ["\ud800"]}))), "invalid-schema"),
    (FakeCodex(stream(json.dumps({**CLEAN, "coverage": "insufficient"}))), "insufficient-evidence"),
])
def test_failed_attempt_replaces_an_older_pass_without_retry_or_raw_errors(lab, codex, reason):
    lab.run()
    with refused(reason):
        lab.run(codex)
    assert len(codex.execs) <= 1
    assert lab.latest()["outcome"] == "error" and lab.latest()["reason_code"] == reason
    assert (lab.latest()["binding"] is not None) == bool(codex.execs)
    with refused("incomplete"):
        lab.check()
    attempts = list((lab.root / "attempts" / lab.request.head).iterdir())
    assert sorted(path.name.split(".")[1] for path in attempts) == [
        "error", "pass", "running", "running",
    ]
    assert all("SECRET-DETAIL" not in path.read_text() for path in attempts)


def test_attested_model_is_recorded(lab):
    receipt = lab.run(FakeCodex(stream(json.dumps(CLEAN), started={"model": astra.MODEL})))
    assert receipt.returned_model == astra.MODEL


@pytest.mark.parametrize("name", ["AGENTS.md", "AGENTS.override.md"])
def test_global_codex_instructions_are_refused_before_any_call(lab, name):
    home = Path.home() / ".codex"
    home.mkdir()
    (home / name).write_text("be nice")
    codex = FakeCodex()
    with refused("global-instructions"):
        lab.run(codex)
    assert codex.execs == []


def test_failed_gate_never_reaches_the_model(lab, monkeypatch):
    def failed(*args, **kwargs):
        raise ReviewError("gate failed", code="layer1-failed")

    monkeypatch.setattr(astra, "run_layer1", failed)
    codex = FakeCodex()
    with refused("layer1-failed"):
        lab.run(codex)
    assert codex.execs == [] and lab.latest()["reason_code"] == "layer1-failed"


def test_interrupted_run_is_not_a_pass(lab):
    lab.run()
    with pytest.raises(KeyboardInterrupt):
        lab.run(FakeCodex(error=KeyboardInterrupt()))
    assert lab.latest()["reason_code"] == "internal-error"


def answer(**changes):
    return FakeCodex(stream(json.dumps({**CLEAN, **changes})))


@pytest.mark.parametrize(("changes", "outcome"), [
    ({"findings": [finding("high")]}, "fail"),
    ({"limitations": ["gap"]}, "warn"),
    ({"coverage": "insufficient", "findings": [finding("medium")]}, "warn"),
])
def test_adverse_verdict_is_final_for_the_head(lab, changes, outcome):
    lab.run(answer(**changes))
    (lab.root / "latest" / f"{lab.request.head}.json").unlink()  # the attempt file is enough
    codex = FakeCodex()
    with refused("verdict-final"):
        lab.run(codex, acceptance="reworded")
    assert codex.execs == []
    receipt = lab.check()
    assert (receipt.outcome, receipt.coverage) == (outcome, changes.get("coverage", "complete"))


def test_insufficient_coverage_without_findings_may_be_retried(lab):
    with refused("insufficient-evidence"):
        lab.run(answer(coverage="insufficient", limitations=["need notes.md"]))
    assert lab.latest()["coverage"] == "insufficient"
    assert lab.run().outcome == "pass"


@contextmanager
def failing_writes(monkeypatch, fails):
    real = astra.atomic_write_text

    def write(path, text):
        if fails(path, json.loads(text)["outcome"]):
            raise ReviewError("disk full")
        return real(path, text)

    with monkeypatch.context() as patch:
        patch.setattr(astra, "atomic_write_text", write)
        yield


@pytest.mark.parametrize("directory", ["attempts", "latest"])
def test_a_run_that_cannot_start_hides_the_older_pass(lab, monkeypatch, directory):
    lab.run()
    codex = FakeCodex()
    with failing_writes(monkeypatch, lambda path, _: directory in path.parts), refused("state-write"):
        lab.run(codex)
    assert codex.execs == []
    with refused("missing-review"):
        lab.check()


@pytest.mark.parametrize(("fails", "visible"), [
    (lambda path, outcome: "latest" in path.parts and outcome == "fail", True),
    (lambda path, outcome: "latest" in path.parts and outcome != "running", True),
    (lambda path, outcome: "attempts" in path.parts and outcome == "fail", False),
])
def test_an_adverse_verdict_survives_failed_publication(lab, monkeypatch, fails, visible):
    with failing_writes(monkeypatch, fails), pytest.raises(ReviewError, match="'fail'") as error:
        lab.run(answer(findings=[finding("high")]))
    assert error.value.code == "state-write"
    with refused("verdict-final"):
        lab.run()
    if visible:
        assert lab.check().outcome == "fail"
    else:
        with refused("incomplete"):
            lab.check()


def test_a_pass_that_was_not_published_is_not_reported(lab, monkeypatch):
    with failing_writes(
        monkeypatch, lambda path, outcome: "latest" in path.parts and outcome != "running"
    ), refused("state-write"):
        lab.run()
    with refused("missing-review"):
        lab.check()


@pytest.mark.parametrize("name", ["attempts/{}", "latest/{}.json", "locks/{}.lock"])
def test_symlinked_head_state_is_refused(lab, name):
    link = lab.root / name.format(lab.request.head)
    link.parent.mkdir(parents=True)
    link.symlink_to(lab.repo / "captured")
    for command in (lab.run, lab.check):
        with refused("state-invalid"):
            command()
    assert not (lab.repo / "captured").exists()


def test_credential_like_model_text_is_redacted_but_the_finding_stands(lab):
    pem = "-----BEGIN " + "PRIVATE KEY-----\nKEYBODY\n"
    lab.run(answer(
        findings=[{**finding("low"), "title": f"leaks {FAKE_KEY}", "evidence": pem}],
        review_notes=[FAKE_KEY],
    ))
    assert lab.check().findings[0].title == "leaks [redacted]"
    stored = "".join(path.read_text() for path in lab.root.rglob("*.json"))
    assert FAKE_KEY not in stored and "KEYBODY" not in stored


@pytest.mark.parametrize(("stable_reads", "calls"), [(1, 0), (2, 1)])
def test_policy_drift_during_the_gate_or_the_call_is_refused(lab, monkeypatch, stable_reads, calls):
    digests = iter(["old"] * stable_reads + ["new"])
    monkeypatch.setattr(astra, "policy_digest", lambda: next(digests))
    codex = FakeCodex()
    with refused("policy-drift"):
        lab.run(codex)
    assert len(codex.execs) == calls and lab.latest()["reason_code"] == "policy-drift"


def test_policy_digest_covers_the_governing_documents():
    assert {"AGENTS.md", "specs/development-review.md"} <= set(astra._POLICY_SOURCES)


def test_the_whole_rendered_prompt_is_capped(lab, monkeypatch):
    codex = FakeCodex()
    lab.run(codex)
    size = len(codex.execs[0]["input"].encode())
    monkeypatch.setattr(astra, "MAX_INPUT_BYTES", size)
    assert lab.check().outcome == "pass"
    monkeypatch.setattr(astra, "MAX_INPUT_BYTES", size - 1)
    with refused("oversized-input"):
        lab.check()
    with refused("oversized-input"):
        lab.run(codex)
    assert len(codex.execs) == 1


def test_a_held_lock_refuses_run_and_check_and_leaves_state_alone(lab):
    lab.run()
    with astra._exclusive(lab.root, lab.request.head):
        for command in (lab.run, lab.check):
            with refused("concurrent-run"):
                command()
    assert lab.check().outcome == "pass"


@pytest.mark.parametrize("changes", [
    {"acceptance": "other"}, {"risk": "other"}, {"original_symptom": "other"},
    {"scope": "required"}, {"context_files": ("notes.md",)},
])
def test_check_rejects_any_changed_request(lab, changes):
    lab.run()
    with refused("stale"):
        lab.check(**changes)


@pytest.mark.parametrize(("name", "value"), [
    ("MODEL", "gpt-next"), ("EFFORT", "low"), ("PROVIDER", "other"),
    ("CODEX_VERSION", "codex-cli 0.179.0"), ("CATALOG_SHA256", "0" * 64),
    ("policy_digest", lambda: "changed"),
])
def test_check_rejects_changed_configuration(lab, monkeypatch, name, value):
    lab.run()
    monkeypatch.setattr(astra, name, value)
    with refused("stale"):
        lab.check()


def test_check_rejects_a_new_head_and_tampered_state(lab):
    lab.run()
    old = lab.request
    lab.commit({"app.py": b"value = 3\n"})
    with refused("missing-review"):
        lab.check()
    lab.request = old
    path = lab.root / "latest" / f"{old.head}.json"
    path.write_text(path.read_text().replace("3 passed", "9 passed"))
    with refused("state-invalid"):
        lab.check()
    with refused("state-invalid"):
        lab.run()


FAKE_KEY = "sk-" + "a1" * 15


@pytest.mark.parametrize(("files", "reason"), [
    ({"blob.bin": b"\x00\x01"}, "non-text-input"),
    ({"latin.txt": b"caf\xe9\n"}, "non-text-input"),
    ({"hidden.txt": b"\x00\n", ".gitattributes": b"*.txt -diff\n"}, "non-text-input"),
    ({".env.local": b"A=1\n"}, "unsafe-path"),
    ({"certs/server.pem": b"x\n"}, "unsafe-path"),
    ({"run.log": b"x\n"}, "unsafe-path"),
    ({"config.py": f"value = '{FAKE_KEY}'\n".encode()}, "credential-input"),
    ({"big.txt": b"x" * (astra.MAX_INPUT_BYTES + 1)}, "oversized-input"),
    ({"pipeline/contracts/pool.py": b"x = 1\n"}, "scope-required"),
    ({"specs/pool-data-contract.md": b"x\n"}, "scope-required"),
    ({"specs/development-review.md": b"x\n"}, "scope-required"),
])
def test_unsafe_changes_are_refused_before_the_model(lab, files, reason):
    lab.commit(files)
    codex = FakeCodex()
    with refused(reason):
        lab.run(codex)
    assert codex.execs == []


def test_symlinks_are_refused_in_the_diff_and_as_context(lab):
    base = lab.request.head
    (lab.repo / "link.md").symlink_to("notes.md")
    linked = commit(lab.repo)
    with refused("unsafe-path"):
        lab.run(base=base, head=linked)
    lab.commit({"app.py": b"value = 4\n"})
    with refused("invalid-context"):
        lab.run(context_files=("link.md",))


@pytest.mark.parametrize(("path", "reason"), [
    ("missing.md", "invalid-context"), ("untracked.md", "invalid-context"),
    ("../outside.md", "unsafe-path"), ("/etc/passwd", "unsafe-path"), (".env", "unsafe-path"),
])
def test_context_files_must_be_safe_and_tracked(lab, path, reason):
    (lab.repo / "untracked.md").write_text("private")
    with refused(reason):
        lab.run(context_files=(path,))


def test_input_comes_from_the_commits_and_keeps_line_endings(lab):
    lab.commit({"app.py": b"value = 2\r\n"})
    material = astra.collect_material(lab.repo, lab.request)
    assert "+value = 2\r\n" in material.diff
    (lab.repo / "app.py").write_text("uncommitted\n")
    assert astra.collect_material(lab.repo, lab.request) == material
    with pytest.raises(ReviewError, match="tracked edits"):
        lab.run()


def test_inexact_requests_are_refused(lab):
    base, head = lab.request.base, lab.request.head
    for changes in (
        {"head": "HEAD"}, {"head": head[:12]}, {"base": head, "head": base},
        {"risk": " "}, {"risk": "\udcff"},
    ):
        with refused("invalid-request"):
            lab.run(**changes)
    with refused("empty-diff"):
        lab.run(base=head)


def test_state_must_stay_outside_the_repository(lab):
    lab.root = lab.repo / "state"
    with pytest.raises(ReviewError, match="outside repository"):
        lab.run()


def test_timeout_kills_the_whole_process_group(tmp_path, monkeypatch):
    killed = []
    real = astra.os.killpg

    def killpg(group, sig):
        killed.append(sig)
        real(group, sig)

    monkeypatch.setattr(astra.os, "killpg", killpg)
    with pytest.raises(subprocess.TimeoutExpired):
        astra.codex_runner(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            cwd=tmp_path, env={}, input="", timeout=0.2,
        )
    assert killed == [astra.signal.SIGKILL]
