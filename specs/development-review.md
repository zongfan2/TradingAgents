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
environment allowlist (no API keys), user config and rules ignored, a read-only
sandbox, and web search and every tool feature disabled. The run is refused
unless `Logged in using ChatGPT` is the only line `codex login status` prints,
or if `~/.codex/AGENTS.md` or `~/.codex/AGENTS.override.md` exists. A timeout
kills the whole process group.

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
judgment schema, policy, provider, requested model and effort. Policy means the
harness source, `AGENTS.md` and this spec. The binding is fixed before the model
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
that a diff is clean. The local user account is trusted; state is not signed.

## Recovery and rollback

- `incomplete`, `missing-review` or an interrupted run: run again; the lock is
  released with the process.
- `concurrent-run`: wait for the other command. Do not delete the lock file.
- `verdict-final`: fix the finding in a new commit. Never move or delete the
  attempt files to get another run.
- `state-write`, `io-error`: fix the storage, then run again. If the error names
  a `warn` or `fail`, that verdict stands even if no file records it.
- `state-invalid`: replace a symlink with the real files it stands for. If only
  `latest/<head>.json` is damaged, move it aside and run again; `attempts/` still
  enforces finality. If an attempt file is damaged, review a new commit instead.
- Rollback: stop using the profile, or revert its commit. No other tool reads
  this state, and `claude_review` keeps working throughout.

Adopting or changing this profile is itself required-scope work under the
existing gate.

## Acceptance

1. Required scope never exits 0, and no `.claude.json` file is ever written.
2. Any attempt that starts after a pass and fails makes `check` fail.
3. Changing any bound input makes `check` fail.
4. A recorded finding, `warn` or `fail` can never become a pass for that head.
5. Tests stub the provider and run offline (`tests/test_astra_review.py`).
