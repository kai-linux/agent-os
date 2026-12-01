# Jira intake: Jira + Specter work orders + OpenCode

Agent OS normally uses GitHub Issues as the backlog and a GitHub Project as the
kanban board. Jira intake adds a second, equally supported control plane:

```
Jira issue (pointer only)
        │  JQL poll or Atlassian webhook
        ▼
jira_intake.py
  ├─ parse the specter-work-order pointer block
  ├─ load .specter/orders/<id>/work-order.json from a clean base-branch checkout
  ├─ specter work-order validate + canonical spec-hash check
  ├─ build mailbox task directly from the work order (no format_task / LLM call)
  └─ INBOX ──► existing queue/runner ──► agent (e.g. OpenCode)
                                      │
                                      ▼
                         specter verify-work-order
                         evidence commit + Jira attachment
                         Jira comment + status transition
```

The tracker item is a **pointer**, not the source of truth. Scope, acceptance
criteria, and the test plan live in the approved work order in the repository.
If the pointer is missing, malformed, or has drifted from its approval, no task
is dispatched and the Jira issue is moved to the configured blocked status.

The Atlassian MCP is a convenient way for an operator or a DSH agent to create
and inspect the Jira item. Agent OS itself runs headless from cron, so it talks
to the same Jira site through the REST v2 API using environment credentials.
Both surfaces read and write the same issue; there is no second tracker.

## Prerequisites

1. **Specter CLI** available on the runtime host:

   ```bash
   specter --help
   specter work-order validate --path .specter/orders/<id>/work-order.json --json
   ```

   If it is not on `PATH`, set `jira_intake.specter_bin` to an absolute path or a
   command such as `python -m specter`.

2. **A Jira Cloud or Jira Server/Data Center issue** whose description ends with
   the pointer block shown below.

3. **Jira credentials in the environment** (never in YAML, never in logs):

   | Variable | Purpose |
   |---|---|
   | `JIRA_BASE_URL` | Site URL, e.g. `https://example.atlassian.net` (or set `jira_intake.base_url`) |
   | `JIRA_EMAIL` | Account email for Basic auth |
   | `JIRA_API_TOKEN` | API token or personal access token |
   | `JIRA_WEBHOOK_SECRET` | Optional shared secret for the webhook receiver |

   With `auth: basic`, email and token are sent with HTTP Basic auth. With
   `auth: bearer`, only `JIRA_API_TOKEN` is required (Jira Server/Data Center PAT).
   The token is read at runtime by `JiraSettings.from_config`; it never enters a
   command line, a task file, or an exception message.

4. **A repository checkout** registered in `allowed_repos` and reachable through
   the existing `github_projects` entries (or `local_repo` on the Jira project).

## Pointer format

The work order is created and approved on the producer side (Specter grill /
compile). Handoff puts a short summary plus a pointer into the Jira description:

````text
```specter-work-order
{"id":"wo-20261201-demo-discount","path":".specter/orders/wo-20261201-demo-discount/work-order.json","sha256":"sha256:c4388f94..."}
```
````

Only this block is read from the description. Free-form text in the ticket is
never used as an instruction source, which keeps the contract immune to tracker
edits, sanitization, and prompt injection.

## Configuration

```yaml
jira_intake:
  enabled: true
  base_url: "https://your-site.atlassian.net"
  email_env: JIRA_EMAIL
  token_env: JIRA_API_TOKEN
  auth: basic
  jql: 'project = DEMO AND labels = "agent-os" AND status = "Ready" ORDER BY updated ASC'
  max_results: 10
  specter_bin: "specter"
  specter_timeout_seconds: 120
  verify_timeout_seconds: 1800
  fetch_before_load: true
  verification_dir: "runtime/jira_intake/verification"
  webhook:
    host: "127.0.0.1"
    port: 8787
    path: "/webhooks/jira"
    secret_env: JIRA_WEBHOOK_SECRET
  projects:
    DEMO:
      github_repo: "owner/repo"       # or local_repo: "/path/to/repo"
      base_branch: main
      ready_status: "Ready"
      in_progress_status: "In Progress"
      blocked_status: "Blocked"
      done_status: "Done"
      labels: ["agent-os", "specter"]
      agent: opencode
      task_type: implementation
      allow_push: true
```

If `jql` is omitted, agent-os derives a conservative query from the configured
projects, labels, and ready statuses:

```
project in (DEMO) AND labels in ("agent-os") AND status in ("Ready") ORDER BY updated ASC
```

`issue_acceptance()` applies the same project/label/status checks to webhook
deliveries, so a transition to `In Progress` cannot re-dispatch the issue.

Useful JQL variants:

```sql
project = DEMO AND labels = "agent-os" AND status = "Ready" ORDER BY priority DESC, created ASC
project in (DEMO, PLAT) AND labels in ("specter", "agent-os") AND status = "Ready"
project = DEMO AND labels = "agent-os" AND updated >= -15m ORDER BY updated ASC
```

## Task construction (no LLM formatter)

`build_work_order_task()` produces the mailbox task directly from the work
order. `orchestrator.task_formatter.format_task()` is never imported or called.
The task frontmatter carries the link back to Jira and to the approved contract:

```yaml
task_id: task-20261201-120000-wo-20261201-demo-discount
repo: /path/to/repo
agent: opencode
task_type: implementation
branch: agent/wo-20261201-demo-discount
base_branch: main
jira_intake: true
jira_issue_key: DEMO-1
jira_project_key: DEMO
work_order_id: wo-20261201-demo-discount
work_order_path: .specter/orders/wo-20261201-demo-discount/work-order.json
work_order_sha256: sha256:c4388f94...
work_order_evidence_path: .specter/orders/wo-20261201-demo-discount/evidence.json
max_attempts: 1
```

`max_attempts: 1` is deliberate: a plain queue retry would lose the Jira and
work-order metadata and bypass the approval gate. After fixing the contract or
the implementation, move the Jira issue back to the ready status; intake will
pick up the new revision because `updated` changed.

## Contract gate (before dispatch)

For each candidate issue, `prepare_work_order()`:

1. Fetches `origin/<base_branch>` (unless `fetch_before_load: false`) and creates
   a temporary detached worktree at that ref.
2. Reads `.specter/orders/<id>/work-order.json` from that checkout.
3. Verifies `work_order_id` matches the pointer id.
4. Runs `specter work-order validate --path ... --json` and requires exit 0 with
   no findings.
5. Recomputes the canonical spec hash over
   `{acceptance_criteria, artifacts, goal, non_goals, test_plan}` using the
   documented Specter serialization (UTF-8, sorted keys, compact JSON, trailing
   LF) and compares it to both `approval.spec_hash` and the pointer `sha256`.
6. Rejects artifacts that are missing, absolute, or escape the repository.

Any failure blocks the ticket **before an agent starts** and comments the exact
reason on Jira. The temporary worktree is removed immediately; the queue later
creates its own task worktree from the same base branch.

The prompt builder repeats the hash check in the actual task worktree. A
mismatch there raises `WorkOrderContractError`, which the queue turns into a
`contract_failure` blocked result before the agent runs.

## Post-run gate and Jira sync

After the agent exits and the queue has pushed the task branch, `queue.main()`
calls `finalize_jira_task()` when the frontmatter has `jira_issue_key`. The
function:

1. Runs `specter verify-work-order --work-order ... --repo <worktree>
   --evidence ... --evidence-out runtime/jira_intake/verification/<task>.json --json`.
   If the agent did not write red/green evidence, the verifier fails closed.
2. Commits and pushes the agent's `evidence.json` (and `.specter/ledger.jsonl`)
   when they changed, so the PR carries the TDD evidence.
3. Attaches the machine-readable `verification.json` to the Jira issue.
4. Comments with the gate result, every check, the spec hash, the branch, and
   the commit.
5. Transitions the issue:
   - verified + agent `complete` -> `done_status` (`Done` by default), label
     `specter-verified`;
   - verification failed, verifier unavailable, or agent partial -> `blocked_status`
     (`Blocked`), label `specter-verification-failed`, and the queue result is
     downgraded to `blocked` so an operator sees it.

A failed gate never marks a task complete and never merges anything. A Jira
outage during sync only logs a warning (`jira_sync_error`); it does not turn
verified code into a failed task.

### What the agent must write

The prompt includes the full approved work order, the spec files, and the test
commands. The agent must write red/green evidence in this shape:

```json
{
  "schema_version": 1,
  "work_order_id": "wo-20261201-demo-discount",
  "spec_hash": "sha256:...",
  "runs": [
    {
      "id": "red-1",
      "command_id": "cmd-test",
      "result": "fail",
      "started_at": "2026-12-01T10:00:00Z",
      "finished_at": "2026-12-01T10:01:00Z",
      "test_files": {"tests/test_demo.py": "sha256:<hex>"},
      "log": "short log; no secrets"
    },
    {
      "id": "green-1",
      "command_id": "cmd-test",
      "result": "pass",
      "started_at": "2026-12-01T10:05:00Z",
      "finished_at": "2026-12-01T10:06:00Z",
      "test_files": {"tests/test_demo.py": "sha256:<hex>"},
      "log": "short log; no secrets"
    }
  ]
}
```

Test-file hashes must match the post-green file content. Specter also rejects
secrets in artifacts, command output, and evidence logs.

Because the verifier runs every approved command in the task worktree, the test
plan must be runnable in a fresh checkout (for example `python -m pytest`, not a
path to an untracked developer venv). The agent may create a venv inside the
worktree during the task; the verifier then uses that same worktree.

## Polling and webhooks

### Poll (default)

```bash
# one JQL pass (cron-friendly)
bin/agentos jira poll

# validate without writing a task or touching Jira
bin/agentos jira poll --dry-run

# one specific issue, bypassing JQL
bin/agentos jira intake DEMO-1

# long-running polling loop
bin/agentos jira poll --watch --interval-seconds 60

# configuration/credential check (never prints secrets)
bin/agentos jira check
```

`bin/run_jira_intake.sh` wraps one pass for cron. A non-blocking file lock
(`runtime/jira_intake/intake.lock`) prevents two cron ticks from dispatching the
same issue. Intake state (`runtime/jira_intake/state.json`) records dispatched,
blocked, and complete issues; an existing mailbox task with the same
`jira_issue_key` is also detected if the state file is lost.

### Webhook (optional, lower latency)

Run the receiver under systemd/launchd (not cron):

```bash
export JIRA_WEBHOOK_SECRET="..."   # set via your secret manager
bin/agentos jira webhook --host 127.0.0.1 --port 8787
```

Create an Atlassian Automation rule that POSTs issue-created/updated events to
`http://<host>:8787/webhooks/jira` with header:

```
X-Agent-OS-Secret: <same secret>
```

(or `Authorization: Bearer <secret>`). The receiver:

- rejects non-matching secrets with HTTP 401;
- accepts only `jira:issue_*` events, ignores deletes;
- reads the full `issue` payload when present, otherwise fetches the issue;
- applies the same project/label/ready-status filter as polling;
- serializes intake with a per-process lock and responds with the intake result.

Binding to a non-loopback address without a shared secret is refused at startup.
Put the receiver behind a TLS-terminating proxy if it is not on localhost.

## OpenCode runner

`bin/agent_runner.sh` now supports `opencode` alongside `omp`, `claude`, `codex`,
and `gemini`:

```bash
opencode run --auto --file "$PROMPT" [--agent builder] [--model provider/model] \
  "Execute the attached task prompt. Work only inside the current repository."
```

- `OPENCODE_BIN` selects the binary (default `opencode`).
- `OPENCODE_AGENT` / `OPENCODE_MODEL` select the OpenCode agent and model.
- A work order's `execution.agent` and `execution.model` are passed through the
  task metadata to those environment variables for that task only.
- The prompt is attached as a file, never interpolated into a shell string.
- `--auto` approves permissions that OpenCode has not explicitly denied; the
  process still runs inside the task worktree and the queue timeout.

Select `opencode` per Jira project (`agent: opencode`) or add it to a fallback
chain in `agent_fallbacks`. The default fallback chains are unchanged, so an
installation without OpenCode keeps its existing routing.

## Status mapping

| Agent OS event | Jira action |
|---|---|
| Contract valid, task written | comment with task id + spec hash, transition to `in_progress_status`, label `agent-dispatched` |
| Pointer/contract/hash invalid | comment with reason, transition to `blocked_status`, label `specter-contract-failed` |
| Queue complete + Specter gate pass | attach `verification.json`, comment checks, label `specter-verified`, transition to `done_status` |
| Gate fail / verifier unavailable | comment checks, label `specter-verification-failed`, transition to `blocked_status` |
| Gate pass but agent reported partial | comment checks, label `specter-incomplete`, transition to `blocked_status` |
| Agent blocked before completion | comment summary, transition to `blocked_status` |

## Failure modes

| Condition | Result |
|---|---|
| No pointer block | skip; no dispatch, no Jira write |
| Pointer JSON invalid / path unsafe / hash malformed | block before dispatch |
| Work order missing from base branch | block before dispatch |
| `specter work-order validate` findings | block before dispatch |
| Pointer hash != `approval.spec_hash` | block before dispatch |
| Artifact content changed after approval | block before dispatch |
| Hash changes in the task worktree | `contract_failure` blocked result before the agent |
| Agent did not produce red/green evidence | verification fails; issue blocked |
| Specter CLI missing at post-run | `environment_failure`; issue blocked |
| Jira API unavailable | code result unchanged; warning + `jira_sync_error` |

## Security notes

- Credentials are environment variables only. The client reads them at runtime
  and never logs the token, authorization header, or request body.
- Tracker text is untrusted. Only the fenced pointer is parsed; the goal, ACs,
  test plan, and constraints come from the approved work order.
- Work-order and artifact paths must be relative and are resolved inside the
  repository. `..`, absolute paths, and backslashes are rejected.
- The webhook requires a shared secret off loopback and refuses to start without
  one.
- The post-run verifier scans artifacts, command output, and evidence logs for
  secret patterns before attaching anything to Jira.

## Tests

`tests/test_jira_intake.py` covers pointer parsing (including ADF descriptions),
the golden spec hash, Specter findings, hash drift, no-LLM task construction,
poll deduplication, webhook filtering, and the verified/failed post-run paths.
`tests/test_opencode_runner.py` covers the OpenCode argv, env selection, agent
availability, and queue wiring. No test requires a live Jira instance or the real
Specter CLI.
