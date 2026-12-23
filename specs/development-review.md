# Subscription-Free Development Review (contract)

Opt-in developer profile for when the Claude subscription is gone: Codex
builds, and a fresh, isolated Astra 6.3 session at high effort reviews.
Implemented by `devtools.verification.astra_review`, extending the existing
verification tools. The default Claude-led workflow, `claude_review`, its
schema and its waivers are unchanged. Runtime D20 is unrelated.

## Authority

Both roles run on OpenAI, so an Astra result is **same-provider correlated**:
useful evidence, not independent cross-provider review.

| Scope | Use | Best possible outcome |
|---|---|---|
| `routine` | No mandatory trigger or complex-bug score in [AGENTS.md](../AGENTS.md) applies | `pass` |
| `required` | Any trigger or score applies, or this is the final merge/PR checkpoint | `blocked`, even when Astra passes |

- The caller states the scope; there is no default. When unsure, use `required`.
- The harness refuses `routine` when the diff touches `pipeline/contracts/`,
  `pipeline/execution_adapter.py`, `devtools/verification/`, `AGENTS.md`, this
  spec or a `specs/*contract*` file. This is a floor, not a classifier: every
  other trigger still has to be declared.
- `blocked` is cleared only outside this tool, by one of:
  - a current, **passing** independent `claude_review` report for the intended
    base-to-head range and the exact head. A `warn`, `fail` or stale report does
    not clear it. `claude_review check` compares only the head, so compare the
    report's `base_sha` with the intended base yourself;
  - an explicit user waiver for that revision through `claude_review waive`.
- This tool never writes, reads or satisfies either one.
- No other cross-provider reviewer is qualified. Bedrock Opus 4.6 is advisory
  only; DeepSeek is unqualified. Without Claude or a waiver, required work stays
  blocked.
- Nothing here calls or probes Claude. There is no retry and no fallback.

## CLI

`run` and `check` take the same arguments. `check` needs all of them again
because it rebuilds the packet.

```bash
review=(
  --base "$(git rev-parse HEAD~1)" --head "$(git rev-parse HEAD)"
  --scope routine
  --acceptance "describe the accepted behavior"
  --risk "why no mandatory trigger or score applies"
  --original-symptom "describe the bug, or none"
  --context-file specs/README.md   # optional, repeatable
)
.venv/bin/python -m devtools.verification.astra_review run "${review[@]}"
.venv/bin/python -m devtools.verification.astra_review check "${review[@]}"
```

`--base` and `--head` are full commit SHAs, and base must be an ancestor of
head. `run` also accepts `--timeout` (seconds for the model call). Do not put
earlier verdicts or decisions in the criteria.

| Exit | Meaning |
|---|---|
| 0 | routine `pass` |
| 1 | no verdict: refused input, failed gate, unavailable reviewer, stale or missing state |
| 2 | invalid command line |
| 3 / 4 | routine `warn` / `fail` |
| 5 | required scope: `blocked` |

## Review input

The review is closed-book. The packet is built from the two commits, never from
the working tree: criteria, gate evidence, the whole diff, and the full text of
each `--context-file` at head. Nothing is truncated. The run is refused when:

- the diff is empty, or the whole rendered prompt exceeds 600,000 bytes;
- any content is not UTF-8 text, or an entry is a symlink or submodule;
- a path is unsafe or sensitive (all `.env*`, key and credential files, logs, `.jsonl`);
- any text looks like a credential;
- a context file is missing or untracked at head.

The offline gate runs first, by the harness, in a detached checkout of head.
Its result is harness evidence; the model has no field in which to claim tests.

## Reviewer isolation

`codex` runs in a new empty directory outside any repository, with a small
environment allowlist (no API keys), user config and rules ignored, and a
read-only sandbox. Web search is set to `disabled`, host skill discovery is
skipped, and every feature in the harness's `_DISABLED_FEATURES` is turned off.
That list is self-contained, and a test requires it to include every feature the
runtime pipeline disables. It also disables `code_mode_host`, which the pipeline
keeps only for web search.

Feature flags alone do not remove every tool. In 0.178.0 the bundled model
catalog still gives `gpt-6.3-astra` multi-agent, JavaScript code mode,
`apply_patch`, MCP, messaging and clock tools with the whole list disabled.
`codex features list` also keeps showing `unified_exec` (reachable only through
`shell_tool`, which is off) and the removed `worktrees` and
`realtime_conversation` flags as true. So the harness also narrows the catalog:

- After the first preflight it runs `codex debug models --bundled`, offline and
  once per run, and requires exactly one row whose `slug` is the review model.
- It changes only that row's tool-access fields (`_NARROWED_FIELDS`, and
  `tool_mode` removed, because the bundled `code_mode_only` default fails once
  `code_mode_host` is off). Model identity, prompts and other metadata stay as
  bundled; login, provider and effort are not touched.
- The result must have SHA-256
  `4008c955b3891ee8f10e183c087cc9489614454d40ab606cd3a29c0595ec7572`, taken over
  the exact bytes `json.dumps` writes with default settings (86,742 bytes). Any
  difference is refused, even under the same CLI version.
- It is written to a second private temporary directory, not the reviewer's
  empty one, passed as `model_catalog_json`, and deleted with the run. Nothing is
  written to `HOME` configuration, and receipts keep only the digest.
- Further `-c` settings turn off native multi-agent tools, `update_plan` and
  `experimental_request_user_input`.

`suppress_unstable_features_warning` is set because enabling
`skip_host_skill_discovery` otherwise emits an unstable-feature notice as an
error item at startup. It silences that notice only; runtime error events still
invalidate the turn.

With this setup on 0.178.0, the request captured by a local HTTP stub held no
tool definitions, neither in `tools` nor in any `input[*].tools`. The harness
does not repeat that inspection; it pins the version and catalog it was made with.

Before the gate and again before the model call, the run is refused:

- unless `codex-cli 0.178.0` is the only line `codex --version` prints;
- unless `Logged in using ChatGPT` is the only line `codex login status` prints;
- if `~/.codex/AGENTS.md` or `~/.codex/AGENTS.override.md` exists.

A timeout kills the whole process group.

This boundary is a pinned CLI version and narrowed catalog, a reviewed list of
disabled capabilities, and refusal of any turn that reports a tool item. It is
not OS isolation: the CLI runs as the user with the real `HOME`, and the
read-only sandbox alone still permits reads. Tool items are seen only after the
turn, so that check detects use and does not prevent it. None of this claims
anything about other versions or catalogs.

The event stream must be exactly `thread.started`, `turn.started`, items,
`turn.completed`. Items are `reasoning` or `agent_message`, each with an id and
completed once; `item.started` and `item.updated` are optional but must agree
with it. The last item is the only message. Any tool item or error event
invalidates the turn, as does any `model` field naming another model;
`returned_model` is `unknown` when the CLI attests none.

The message must be one JSON object matching the schema; missing, unknown,
duplicate or trailing data is rejected. The harness derives the verdict with the
same rule as `claude_review`. Findings count even when the reviewer reports
`insufficient` coverage: the verdict is `warn` or `fail` and the receipt keeps
the coverage. `insufficient` without findings is not a verdict.

### Updating the CLI

Any other version or catalog is refused until it is reviewed. Follow all of these
steps after any change to the version, the catalog or the features:

1. With the new version installed, compare `codex features list` with
   `_DISABLED_FEATURES`. Disable every feature that could give the model a tool,
   file, network or extra context; check that listed names are still accepted and
   that `skip_host_skill_discovery` still works. That output does not prove which
   tools the model receives.
2. Check that the `codex exec` flags, config keys, catalog fields and JSON event
   types used here are unchanged.
3. Inspect the real request locally: run the exact `codex_argv` command with a
   disposable `HOME` and no account against a local HTTP stub. The submitted
   request must hold no tool definitions, in `tools` or any `input[*].tools`.
   Do not rely on flag names or on the model's own account of its tools.
4. Change `CODEX_VERSION`, `CATALOG_SHA256` (the digest of the inspected
   catalog), the feature list, the tests and this spec in one commit. Never
   accept a version range, copy in an uninspected digest or skip a check. Do not
   commit catalog content.
5. Pass the offline gate and the independent review for required scope, then do
   one live routine `run` and `check`.

Until then, keep 0.178.0 installed or leave this profile unused. The runtime
pipeline uses the installed `codex` too, so changing it affects both.

## State and binding

State lives in `astra/` under the verification directory
(`~/.tradingagents/verification/`, or `TRADINGAGENTS_VERIFICATION_DIR`):

- `attempts/<head>/<attempt>.<outcome>.json`: written once, never replaced.
- `latest/<head>.json`: a copy of the current attempt state.
- `locks/<head>.lock`: held by `run` and `check` throughout; whichever comes
  second is refused at once.

None of these may be a symlink. An attempt goes from `running` to one final
state: `error`, or the verdict (`pass`, `warn`, `fail`, or `blocked` under
`required`). Each state is published by removing `latest`, writing the attempt
file, then writing `latest`. A failure at any step fails the command and leaves
no older pass visible. If `latest` cannot even be removed, the run stops before
the attempt starts and the earlier state stands.

A `warn` or `fail` from Astra is final for that head, under either scope. Any
attempt file that records one overrides `latest`, even if `latest` is missing or
its verdict could only be saved as an `error`. The harness then refuses another
run, so a finding cannot be retried into a pass. Fix it in a new commit.
Attempts without findings or a verdict may be run again.

The binding covers base, head, scope, packet, criteria, context, gate evidence,
judgment schema, policy, provider, requested model, effort, CLI version and
narrowed catalog digest. `run` requires the installed CLI to match the last two;
`check` is offline and compares the receipt with the pinned values. Policy means
the harness source, `AGENTS.md` and this spec. The binding is fixed before the model
call, so failed calls keep it. If policy changes during the gate or the call,
the attempt ends in `policy-drift`. `check` recomputes the binding from the
commits and arguments, and any difference is stale.

Receipts hold the judgment, token counts and fixed reason codes, never the
prompt, raw CLI output or errors, or model reasoning. Credential-like text in
the judgment is replaced with `[redacted]`.

## Failure states

Every one of these exits 1 with its reason code:

| Reason | Cause |
|---|---|
| `unavailable`, `global-instructions` | CLI, login or isolation precondition not met |
| `unsupported-version` | the installed Codex CLI is not the reviewed version |
| `unsupported-catalog` | the bundled model catalog is unreadable or not the reviewed one |
| `timeout`, `quota`, `provider-error` | the call did not complete |
| `truncated`, `malformed-output`, `tool-use`, `model-mismatch` | the event stream is not acceptable |
| `invalid-json`, `invalid-schema` | the judgment is not acceptable |
| `insufficient-evidence` | no findings, but the reviewer could not judge from the packet; add `--context-file` |
| `policy-drift` | harness or policy files changed during the run |
| `verdict-final` | this head already has findings, a `warn` or a `fail` |
| `concurrent-run` | another `run` or `check` holds the lock |
| `state-write`, `io-error` | state could not be saved or read |
| `stale`, `missing-review`, `incomplete`, `state-invalid` | `check` found no current verdict |

Gate, checkout and input refusals carry their own codes.

## Threat assumptions

Committed code is trusted to run in the gate, as in `claude_review`. Diff,
context and model output are untrusted: input is delimited as data, and output
is only parsed. Credential detection is a pattern-based safety net, not proof
that a diff is clean. The local machine, user account and Codex installation are
trusted: the version check reads what the CLI reports and does not verify the
binary. State is not signed.

## Recovery and rollback

- `incomplete`, `missing-review` or an interrupted run: run again; the lock is
  released with the process.
- `concurrent-run`: wait for the other command. Do not delete the lock file.
- `unsupported-version`, `unsupported-catalog`: install the reviewed version, or
  follow [Updating the CLI](#updating-the-cli).
- `verdict-final`: fix the finding in a new commit. Never move or delete the
  attempt files to get another run.
- `state-write`, `io-error`: fix the storage, then run again. If the error names
  a `warn` or `fail`, that verdict stands even if no file records it.
- `state-invalid`: replace a symlink with the real files it stands for. If only
  `latest/<head>.json` is damaged, move it aside and run again; `attempts/` still
  enforces finality. If an attempt file is damaged, or was bound before the
  catalog digest was added, review a new commit instead.
- Rollback: stop using the profile, or revert its commit. No other tool reads
  this state, and `claude_review` keeps working throughout.

Adopting or changing this profile is itself required-scope work under the
existing gate.

## Prior art

Surveyed under [specs/README.md](README.md) rule 6. No code was copied.

| Source | License | Design taken | Limitations avoided |
|---|---|---|---|
| [OpenAI Codex `exec` CLI](https://github.com/openai/codex/blob/1009efd55b938f3e7c7e04d2ca19e4e54b2d389d/codex-rs/exec/src/cli.rs), release `rust-v0.178.0` | Apache-2.0 | The official `codex exec` with `--ephemeral`, `--ignore-user-config` and `--json`, not a custom client | A read-only sandbox alone permits reads, so features are disabled explicitly and the version is pinned. JSON output is not a verdict, so events and judgment are validated strictly |
| [pre-commit `store.py`](https://github.com/pre-commit/pre-commit/blob/e2d26b6868e6eeb7cced42d72e49efb5530876d4/pre_commit/store.py) | MIT | An exclusive lock, and temporary-file replacement when writing local state | Initializing a store does not cover review evidence, so this tool adds per-head locks, immutable attempts and refusal of stale results |

Tests in `tests/test_astra_review.py`:

- Isolation: `test_routine_pass_is_isolated_bound_and_checkable`,
  `test_catalog_removes_tools_and_nothing_else`,
  `test_an_unreviewed_catalog_is_refused_before_the_gate`,
  `test_any_tool_item_is_refused`,
  `test_cli_upgrade_during_the_gate_is_refused_before_the_model`.
- Evidence store: `test_a_held_lock_refuses_run_and_check_and_leaves_state_alone`,
  `test_a_pass_that_was_not_published_is_not_reported`,
  `test_check_rejects_any_changed_request`.

`tests/test_hybrid_workflow_docs.py` checks this section and the documented version.

## Acceptance

1. Required scope never exits 0, and no `.claude.json` file is ever written.
2. Any attempt that starts after a pass and fails makes `check` fail.
3. Changing any bound input makes `check` fail.
4. A recorded finding, `warn` or `fail` can never become a pass for that head.
5. Tests stub the provider and run offline (`tests/test_astra_review.py`).
6. No model call is made unless the CLI reports exactly the reviewed version and
   its narrowed catalog has exactly the reviewed digest, and every feature the
   runtime pipeline disables is disabled here too.
