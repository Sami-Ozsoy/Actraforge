# Reading notes: how agent harnesses handle tool failure, retries and unknown outcomes

Status: revision 1 (2026-12-07). Design input, not a product comparison. Each repository was read
at the pinned commit below, without building or running it. File references are relative to the
repository root at that commit. Statements marked *inference* were derived from code structure and
not confirmed by a test or documentation.

## Pinned revisions

| Project | Repository | Commit | Commit date |
| --- | --- | --- | --- |
| LangChain v1 agents | `langchain-ai/langchain` | `e33e22fd9fb5c12db39b26fe85f05e7539e16fff` | 2026-12-06 |
| LangGraph | `langchain-ai/langgraph` | `84dae966cf9a0a96a3689890d6f34325dba2d7bd` | 2026-12-07 |
| Deep Agents | `langchain-ai/deepagents` | `896a21cb199e654f49aafef6bb57d382e4e25482` | 2026-12-07 |
| Codex | `openai/codex` | `474d0572d3bd0ae6f75a88d350a17180ca628e74` | 2026-12-07 |

Questions asked of each: What happens when a tool fails, times out or the process dies? Can a
side-effecting tool run twice? Is there a notion of retry safety, idempotency or an unknown
outcome? Where do approvals live and what are they bound to?

## LangChain v1 agents (`create_agent`, middleware)

Paths under `libs/langchain_v1/langchain/agents/`.

- **Hook points.** `AgentMiddleware` (`middleware/types.py`) has `before_agent`, `before_model`,
  `after_model`, `wrap_model_call`, `after_agent` and `wrap_tool_call`. `wrap_tool_call(request,
  handler)` can block (not call `handler`), modify the request, or call `handler` several times.
  The first middleware in the list is the outermost.
- **Errors.** By default tool exceptions propagate. `ToolErrorMiddleware` converts them to a
  `ToolMessage(status="error")` the model reads.
- **Retries.** `ToolRetryMiddleware` (`middleware/tool_retry.py`): `max_retries=2`, exponential
  backoff with jitter, filter by tool name. Its default predicate (`middleware/_retry.py`,
  `default_retry_on`) retries **every** `Exception`. There is no per-tool side-effect class and no
  idempotency key. A tool that raised after its side effect is invoked again. `ModelRetryMiddleware`
  has the same shape for model calls.
- **Timeouts and unknown outcome.** No generic tool timeout; the shell tool returns
  "Command timed out" as an error string. No unknown-outcome state.
- **Human in the loop.** `HumanInTheLoopMiddleware` pauses with LangGraph `interrupt()` and needs a
  checkpointer. Decisions: approve, edit, reject, respond. Its docstring warns that on resume the
  middleware before it runs again up to the pause, so that code must be side-effect free.
- **Other.** Tool and model call limits, PII redaction, and an LLM-scored auto-mode that can refuse
  a tool call. No duplicate tool call detection.

## LangGraph (execution, checkpointing, `ToolNode`)

Paths under `libs/langgraph/langgraph/` and `libs/prebuilt/langgraph/prebuilt/`.

- **RetryPolicy** (`types.py`): `max_attempts=3`, exponential backoff, jitter. No retry unless a
  policy is attached to the node or graph. Default predicate (`_internal/_retry.py`):
  - `ConnectionError` → retried; HTTP status errors from `httpx` / `requests` → retried on 5xx;
  - `ValueError`, `TypeError`, `RuntimeError`, `OSError` and similar → not retried;
  - **any other exception → retried.**

  Consequence: Python's `TimeoutError` is an `OSError` and is not retried. Exception types that are
  not `OSError`, for example `httpx.ReadTimeout`, fall through to "retried". *Inference:* a write
  whose response was lost to an HTTP read timeout is resent under the default policy.
- **Retry scope.** A retry re-runs the whole node from its first line (`pregel/_retry.py`). For a
  `ToolNode` this includes tool calls of the same message that had already succeeded
  (*inference*).
- **Resume after crash.** Task results are saved only when a task finishes. On resume, tasks
  without a saved output are re-executed from the start (`pregel/_loop.py`: "the runner
  re-executes them"). A side effect performed before the crash is repeated; nothing detects it.
- **Durability modes.** In `"exit"` mode nothing is saved until the run ends, so a crash re-runs
  whole steps. In `"async"` mode (the default) recently finished writes can be lost. Neither mode
  gives exactly-once side effects.
- **`interrupt()`.** "The graph resumes from the start of the node, re-executing all logic"
  (`types.py`). Code before `interrupt()` runs again.
- **ToolNode.** By default only argument-validation errors become messages; other exceptions are
  re-raised. Tool calls of one model message run in parallel. No timeout in `ToolNode`.
- **Identity.** Task IDs are deterministic (checkpoint, step, node, triggers) and stable across
  retries and resume. No idempotency key API, no unknown-outcome state.

## Deep Agents

Paths under `libs/deepagents/deepagents/`.

- `create_deep_agent` builds on LangChain `create_agent` with a fixed middleware stack (filesystem,
  subagents, summarization, patching of dangling tool calls, optional human in the loop). No retry
  middleware is installed by default.
- **Errors.** Some filesystem errors become error `ToolMessage`s; others propagate. Error handling
  is not uniform across tools.
- **Dangling calls.** `PatchToolCallsMiddleware` inserts a synthetic message for a tool call
  without a result: "did not complete - no result was recorded. It may have been cancelled or
  interrupted."
- **Shell.** Default timeout 120 s (`backends/local_shell.py`). On timeout the process group is
  killed and a normal result with exit code 124 and "Command timed out" is returned. Partial
  execution is not recorded.
- **Subagents.** The `task` tool runs a subagent in-process; re-issuing the same task repeats the
  work. File writes overwrite. No idempotency, dry run or write tracking.

## Codex

Paths under `codex-rs/`.

- **Loop.** Tool calls are dispatched as the model stream produces them, in parallel where the
  tool allows it, and their outputs are sent back in the next request.
- **Failures and timeouts.** Non-zero exits are ordinary output text. Default one-shot exec timeout
  10 s (`core/src/exec.rs`). On timeout the process is killed, and the result is marked
  `timed_out` internally. On the legacy exec path the exit code is forced to 124. The text the model
  sees on a timeout is less explicit than the internal state.
- **Retries.** Model request and stream retries (defaults 4 and 5). Tool calls dispatched before a
  stream error finish and are recorded before the retry; the retry re-samples from history. No
  general deduplication by call ID. One explicit rule, in `core/src/hook_mcp_executor.rs`:
  "Never retry a dispatched call: it may already have had side effects."
- **Approval.** Policies `untrusted`, `on-request`, granular, `never`. Session approvals are cached
  by environment, executable, **exact argv**, working directory and permissions. Approval is bound
  to the concrete command, not to a description of intent.
- **Interrupt and crash.** An interrupted turn gets a marker telling the model that commands "may
  have partially executed". A call without an output gets a synthetic "aborted" output when the
  prompt is built. Tools are not re-run on resume. Outcome uncertainty exists only as text.
- **MCP.** The `idempotent_hint` annotation is passed along as approval metadata, not used for
  retry decisions.

## Observations across harnesses

1. **Retry decisions are made by exception type, not by side-effect class.** LangChain retries
   every exception by default; LangGraph retries unknown exception types; none of them asks whether
   the tool writes. Codex is the exception, with one local "never retry a dispatched call" rule.
2. **Re-execution happens at several layers.** Tool retry middleware, node retry, resume after
   crash, resume after `interrupt()`, and re-issued subagent tasks can all run a side-effecting call
   again. Each layer is reasonable on its own; together they make "at most once" impossible to
   guarantee from inside the harness.
3. **There is no unknown outcome.** Timeouts, interrupts and crashes become an error string, a
   normal output with exit code 124, or a synthetic "aborted" / "did not complete" message. The
   model is told, at best in prose, that something "may have partially executed".
4. **Approvals live in the agent process and are bound to call arguments.** Codex binds them to the
   exact argv. LangChain's approvals depend on a checkpointer and on side-effect-free code before
   the pause.
5. **Parallel tool calls are normal.** One model message can produce several concurrent calls,
   including calls that touch the same resource.
6. **Tool call IDs are stable where it matters** (*inference*). The model message holding the tool
   call is part of the checkpointed state, so its tool call ID should survive tool retries, node
   retries and resume. It does not survive a re-sample that produces a new call for the same
   intention. To be confirmed by a test when the LangChain integration is built.

## Implications for Actraforge

These confirm existing decisions and give concrete inputs for later contracts.

- **Assume every call may arrive more than once.** Admission must be idempotent per request key and
  conflict-safe across keys (INV-08, ADR 0004); this is the normal case under harness retries, not
  an edge case.
- **Request key for framework integrations.** An integration should derive the request key from
  the thread or run identity plus the tool call ID. That makes tool retries, node retries and resume
  map to the same action. A re-sampled call with a new ID is a new request. Linking it to the same
  intention is the job of intent identity, never of similarity matching.
- **Machine-readable unknown and next step.** Harnesses offer the model only prose about partial
  execution. Agent responses must carry delivery status, attempt outcome and resolution as separate
  fields, plus one `recommended_next_step` (for example "check status" rather than "retry").
- **Retry safety cannot live in the harness.** Harness retry layers above Actraforge are harmless
  only because submission is idempotent; retries below it (the adapter's write) stay disabled
  (ADR 0002). Actraforge exposes a declared retry safety per action kind instead of inferring it
  from exceptions.
- **Harness approvals are not authorization.** They run in the agent process and can be removed.
  Actraforge's approvals are separate, bound to the canonical action scope, and granted only on the
  management interface (ADR 0003). Harness approval can still be useful as a first, agent-side
  filter.
- **Concurrent conflicting calls from one message** must resolve to a deterministic reservation
  conflict (ADR 0004), not to two dispatches.
- **Lab baseline.** "Plain tool calling" in Lab comparisons should model these harness defaults:
  retry on unknown exception types, re-execution on resume and no unknown state. Otherwise the
  baseline is weaker or stronger than what people actually run.

## Not verified

- Durability guarantees of LangGraph checkpointer backends (PostgreSQL, SQLite).
- The `ToolNode` error default as used through `create_agent` at these revisions (defined in
  LangGraph, configured from LangChain).
- The exact model-facing timeout text on Codex's unified exec path.
