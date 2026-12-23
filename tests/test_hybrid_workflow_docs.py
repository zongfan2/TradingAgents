from pathlib import Path

import pytest

from devtools.verification.astra_review import CATALOG_SHA256, CODEX_VERSION

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.unit
def test_ci_uses_offline_verifier_for_tests_and_lint():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert ".venv/bin/python -m devtools.verification.offline --only tests" in workflow
    assert ".venv/bin/python -m devtools.verification.offline --only lint" in workflow
    assert "run: python -m devtools.verification.offline" not in workflow
    assert "clean-install smoke" in workflow
    assert "pip install ." in workflow
    assert "import tradingagents, cli.main" in workflow
    assert "claude" not in workflow.lower()
    assert "subscription" not in workflow.lower()


@pytest.mark.unit
def test_agent_guide_declares_claude_led_roles_and_required_gate():
    guide = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    normalized_guide = " ".join(guide.split())
    assert "Claude Code — primary builder" in guide
    assert "Independent Claude review — verifier" in guide
    assert "Codex — primary builder" not in guide
    assert "never the builder's own session" in normalized_guide
    assert "python -m devtools.verification.offline --only all" in guide
    assert "two or more" in guide
    assert "pipeline/contracts/" in guide
    assert "~/.tradingagents/verification/" in guide
    assert "or patches" not in guide
    assert (
        "isolated worktree and returns reports for the builder to assess; it does not "
        "edit the primary worktree" in normalized_guide
    )
    assert "only Read capability" in guide
    assert "does not run shell commands" in guide


@pytest.mark.unit
def test_subscription_free_profile_is_opt_in_and_never_clears_required_review():
    guide = " ".join((ROOT / "AGENTS.md").read_text(encoding="utf-8").split())
    profile = guide.partition("### Opt-in subscription-free profile")[2]
    assert "the Claude-led workflow above stays the default" in profile
    assert "astra_review run" in profile and "astra_review check" in profile
    assert "correlated, not independent" in profile
    assert "always ends `blocked` (exit 5), even when Astra passes" in profile
    assert "explicit user waiver for the exact SHA" in profile
    spec = " ".join((ROOT / "specs/development-review.md").read_text(encoding="utf-8").split())
    for text in (profile, spec):
        assert "a current, **passing** independent `claude_review` report" in text
    assert "(development-review.md)" in (ROOT / "specs/README.md").read_text(encoding="utf-8")


@pytest.mark.unit
def test_development_review_spec_records_prior_art_and_the_pinned_cli():
    spec = (ROOT / "specs/development-review.md").read_text(encoding="utf-8")
    prior_art = spec.partition("\n## Prior art\n")[2].partition("\n## ")[0]
    for link, license_name in (
        ("https://github.com/openai/codex/blob/1009efd55b938f3e7c7e04d2ca19e4e54b2d389d/"
         "codex-rs/exec/src/cli.rs", "Apache-2.0"),
        ("https://github.com/pre-commit/pre-commit/blob/e2d26b6868e6eeb7cced42d72e49efb5530876d4/"
         "pre_commit/store.py", "MIT"),
    ):
        (row,) = [line for line in prior_art.splitlines() if link in line]
        assert f"| {license_name} |" in row
    assert f"`{CODEX_VERSION}`" in spec and f"`{CATALOG_SHA256}`" in spec
    updating = spec.partition("\n### Updating the CLI\n")[2].partition("\n## ")[0]
    assert "Inspect the real request locally" in updating and "`input[*].tools`" in updating
    index = (ROOT / "specs/README.md").read_text(encoding="utf-8")
    (row,) = [line for line in index.splitlines() if "(development-review.md)" in line]
    assert "opt-in; adoption requires a passing independent review gate" in row


@pytest.mark.unit
def test_review_packet_names_claude_builder_not_codex():
    source = (ROOT / "devtools/verification/claude_review.py").read_text(encoding="utf-8")
    assert "Codex is the builder" not in source
    assert "The Claude Code builder session is the builder and integrator" in source


@pytest.mark.unit
def test_hybrid_design_and_plan_describe_read_only_claude_boundary():
    for relative_path in (
        "docs/superpowers/specs/2026-08-10-codex-claude-hybrid-workflow-design.md",
        "docs/superpowers/plans/2026-08-10-codex-claude-hybrid-workflow.md",
    ):
        text = (ROOT / relative_path).read_text(encoding="utf-8")
        assert "only Read capability" in text
        assert "does not run shell commands" in text


@pytest.mark.unit
def test_agent_guide_covers_every_mandatory_claude_trigger():
    guide = (ROOT / "AGENTS.md").read_text(encoding="utf-8")

    for policy_phrase in (
        "contracts, interfaces, schemas",
        "trading or portfolio safety",
        "data integrity, storage, replay, migration, retention",
        "concurrency, idempotency, scheduling",
        "timezone, or DST behavior",
        "nondeterministic, recurring, or flaky bug",
        "silent-bad-data risk",
        "new component or end-to-end feature",
        "final material merge/PR checkpoint",
    ):
        assert policy_phrase in guide


@pytest.mark.unit
def test_agent_guide_covers_complex_bugs_reports_waivers_and_runtime_roles():
    guide = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    normalized_guide = " ".join(guide.split())

    assert "any mandatory trigger applies" in guide
    assert "two or more" in guide
    assert "reviewed head SHA" in guide
    assert "exact bound revision" in guide
    assert "visibly `waived`, never `pass`" in guide
    # The dev-review policy stays separate from the runtime role split (D20).
    assert (
        "separate from runtime D20 (superseding D19's collection default): Claude "
        "performs collection on Sonnet 5.5 and evaluation on Opus 5.5"
    ) in normalized_guide
