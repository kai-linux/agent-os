from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent))

from orchestrator import jira_intake as ji
from orchestrator.paths import runtime_paths

FIXTURE = Path(__file__).parent / "fixtures" / "jira_intake"
WORK_ORDER_ID = "wo-20261201-demo-discount"
WORK_ORDER_REL = f".specter/orders/{WORK_ORDER_ID}/work-order.json"
GOLDEN_HASH = "sha256:c4388f9442fdf8b929685da3b621539834279863bbfd11eb6c238f279e75af9f"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.email", "tests@example.com")
    _git(repo, "config", "user.name", "Agent OS Tests")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "fixture")
    return repo


def _fake_specter(tmp_path: Path) -> Path:
    script = tmp_path / "specter"
    script.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
log = os.environ.get("FAKE_SPECTER_LOG")
if log:
    Path(log).write_text(json.dumps(args))
if "validate" in args:
    findings = json.loads(os.environ.get("FAKE_VALIDATE_FINDINGS", "[]"))
    print(json.dumps(findings))
    raise SystemExit(int(os.environ.get("FAKE_VALIDATE_EXIT", "0")))
if "verify-work-order" in args:
    out = Path(args[args.index("--evidence-out") + 1])
    ok = os.environ.get("FAKE_VERIFY_OK", "1") == "1"
    checks = [{"id": "spec_hash", "ok": True, "detail": "approval hash matches"}]
    if not ok:
        checks.append({"id": "red_green", "ok": False, "detail": "no failing (red) run"})
    payload = {
        "schema_version": 1,
        "ok": ok,
        "gate": "pass" if ok else "fail",
        "work_order_id": "wo-20261201-demo-discount",
        "spec_hash": "sha256:""" + "a" * 64 + """",
        "checks": checks,
        "commands": [],
        "evidence_out": str(out),
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload))
    print(json.dumps(payload))
    raise SystemExit(int(os.environ.get("FAKE_VERIFY_EXIT", "0" if ok else "1")))
print("[]")
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _cfg(tmp_path: Path, repo: Path, specter: Path, *, labels=("agent-os",)) -> dict:
    return {
        "root_dir": str(tmp_path / "runtime-root"),
        "mailbox_dir": str(tmp_path / "mailbox"),
        "logs_dir": str(tmp_path / "logs"),
        "allowed_repos": [str(repo)],
        "default_agent": "auto",
        "default_task_type": "implementation",
        "default_base_branch": "main",
        "default_allow_push": True,
        "default_max_attempts": 4,
        "max_runtime_minutes": 40,
        "jira_intake": {
            "enabled": True,
            "base_url": "https://example.atlassian.net",
            "specter_bin": str(specter),
            "fetch_before_load": False,
            "verification_dir": str(tmp_path / "verification"),
            "projects": {
                "DEMO": {
                    "local_repo": str(repo),
                    "github_repo": "owner/demo",
                    "ready_status": "Ready",
                    "in_progress_status": "In Progress",
                    "blocked_status": "Blocked",
                    "done_status": "Done",
                    "labels": list(labels),
                    "agent": "opencode",
                }
            },
        },
    }


def _pointer_block() -> str:
    return (
        "```specter-work-order\n"
        + json.dumps(
            {
                "id": WORK_ORDER_ID,
                "path": WORK_ORDER_REL,
                "sha256": GOLDEN_HASH,
            }
        )
        + "\n```"
    )


def _issue(description: str | None = None, *, status: str = "Ready", labels=None) -> dict:
    return {
        "key": "DEMO-1",
        "project_key": "DEMO",
        "summary": "Apply percentage discount",
        "description": description if description is not None else "Intro\n\n" + _pointer_block(),
        "status": status,
        "labels": labels if labels is not None else ["agent-os"],
        "priority": "High",
        "updated": "2026-12-01T12:00:00.000+0000",
        "url": "https://example.atlassian.net/browse/DEMO-1",
    }


def _raw_issue(description: str | None = None, *, status: str = "Ready") -> dict:
    issue = _issue(description, status=status)
    return {
        "key": issue["key"],
        "fields": {
            "summary": issue["summary"],
            "description": issue["description"],
            "status": {"name": issue["status"]},
            "labels": issue["labels"],
            "project": {"key": issue["project_key"]},
            "priority": {"name": issue["priority"]},
            "updated": issue["updated"],
        },
    }


class FakeJira:
    def __init__(self, issues: list[dict] | None = None):
        self.settings = SimpleNamespace(base_url="https://example.atlassian.net")
        self.issues = issues or []
        self.comments: list[tuple[str, str]] = []
        self.transitions: list[tuple[str, str]] = []
        self.labels: list[tuple[str, list[str]]] = []
        self.attachments: list[tuple[str, str, bytes]] = []
        self.jql = ""

    def search(self, jql: str, max_results: int = 10):
        self.jql = jql
        return self.issues[:max_results]

    def get_issue(self, key: str):
        for raw in self.issues:
            if raw.get("key") == key:
                return raw
        raise ji.JiraAPIError(f"missing {key}")

    def add_comment(self, key: str, body: str):
        self.comments.append((key, body))
        return {"id": "1"}

    def add_labels(self, key: str, labels: list[str]):
        self.labels.append((key, list(labels)))

    def transition(self, key: str, status: str):
        self.transitions.append((key, status))
        return True

    def add_attachment(self, key: str, filename: str, data: bytes):
        self.attachments.append((key, filename, data))
        return {}


def _frontmatter(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    _, raw, _ = text.split("---", 2)
    return yaml.safe_load(raw)


# ---------------------------------------------------------------------------
# Pointer and hash contract
# ---------------------------------------------------------------------------


def test_parse_work_order_pointer_accepts_valid_block():
    pointer, error = ji.parse_work_order_pointer("Text\n" + _pointer_block())
    assert error is None
    assert pointer is not None
    assert pointer.work_order_id == WORK_ORDER_ID
    assert pointer.path == WORK_ORDER_REL
    assert pointer.sha256 == GOLDEN_HASH


def test_parse_work_order_pointer_returns_none_without_block():
    pointer, error = ji.parse_work_order_pointer("plain issue")
    assert pointer is None
    assert error is None


@pytest.mark.parametrize(
    "body, expected",
    [
        ("```specter-work-order\n{not json}\n```", "not valid JSON"),
        (
            "```specter-work-order\n"
            + json.dumps({"id": WORK_ORDER_ID, "path": "../work-order.json", "sha256": GOLDEN_HASH})
            + "\n```",
            "must not contain",
        ),
        (
            "```specter-work-order\n"
            + json.dumps({"id": WORK_ORDER_ID, "path": WORK_ORDER_REL, "sha256": "bad"})
            + "\n```",
            "sha256",
        ),
    ],
)
def test_parse_work_order_pointer_rejects_malformed_blocks(body, expected):
    pointer, error = ji.parse_work_order_pointer(body)
    assert pointer is None
    assert expected in error


def test_parse_work_order_pointer_rejects_multiple_blocks():
    body = _pointer_block() + "\n" + _pointer_block()
    pointer, error = ji.parse_work_order_pointer(body)
    assert pointer is None
    assert "multiple" in error


def test_parse_work_order_pointer_reads_atlassian_document_code_block():
    payload = {"id": WORK_ORDER_ID, "path": WORK_ORDER_REL, "sha256": GOLDEN_HASH}
    description = {
        "type": "doc",
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "Intro"}]},
            {
                "type": "codeBlock",
                "attrs": {"language": ""},
                "content": [{"type": "text", "text": json.dumps(payload)}],
            },
        ],
    }

    pointer, error = ji.parse_work_order_pointer(description)

    assert error is None
    assert pointer == ji.WorkOrderPointer(WORK_ORDER_ID, WORK_ORDER_REL, GOLDEN_HASH)


def test_jira_settings_reads_only_named_env_vars():
    settings = ji.JiraSettings.from_config(
        {"jira_intake": {"enabled": True}},
        env={
            "JIRA_BASE_URL": "https://example.atlassian.net",
            "JIRA_EMAIL": "bot@example.com",
            "JIRA_API_TOKEN": "test-token-value",
        },
    )

    assert settings.base_url == "https://example.atlassian.net"
    assert settings.email == "bot@example.com"
    assert settings.token == "test-token-value"
    assert "test-token-value" not in repr(settings)


def test_compute_spec_hash_matches_approved_fixture():
    work_order = json.loads((FIXTURE / WORK_ORDER_REL).read_text(encoding="utf-8"))
    assert ji.compute_spec_hash(work_order, FIXTURE) == GOLDEN_HASH


def test_verify_contract_reports_hash_mismatch(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / ".specter/orders" / WORK_ORDER_ID / "brief.md").write_text("tampered\n")
    specter = _fake_specter(tmp_path)
    work_order = json.loads((repo / WORK_ORDER_REL).read_text(encoding="utf-8"))
    pointer = ji.WorkOrderPointer(WORK_ORDER_ID, WORK_ORDER_REL, GOLDEN_HASH)

    errors, computed = ji.verify_work_order_contract(
        work_order=work_order,
        work_order_path=repo / WORK_ORDER_REL,
        pointer=pointer,
        repo_root=repo,
        specter_bin=str(specter),
        specter_timeout_seconds=10,
    )

    assert computed != GOLDEN_HASH
    assert any("spec hash mismatch" in error for error in errors)


def test_verify_contract_reports_specter_findings(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    specter = _fake_specter(tmp_path)
    monkeypatch.setenv(
        "FAKE_VALIDATE_FINDINGS",
        json.dumps([{"code": "missing_field", "path": "goal", "message": "goal is required"}]),
    )
    monkeypatch.setenv("FAKE_VALIDATE_EXIT", "1")
    work_order = json.loads((repo / WORK_ORDER_REL).read_text(encoding="utf-8"))

    errors, _ = ji.verify_work_order_contract(
        work_order=work_order,
        work_order_path=repo / WORK_ORDER_REL,
        pointer=ji.WorkOrderPointer(WORK_ORDER_ID, WORK_ORDER_REL, GOLDEN_HASH),
        repo_root=repo,
        specter_bin=str(specter),
    )

    assert any("missing_field" in error for error in errors)


def test_verify_contract_reports_missing_specter(tmp_path):
    repo = _make_repo(tmp_path)
    work_order = json.loads((repo / WORK_ORDER_REL).read_text(encoding="utf-8"))
    errors, _ = ji.verify_work_order_contract(
        work_order=work_order,
        work_order_path=repo / WORK_ORDER_REL,
        pointer=ji.WorkOrderPointer(WORK_ORDER_ID, WORK_ORDER_REL, GOLDEN_HASH),
        repo_root=repo,
        specter_bin=str(tmp_path / "missing-specter"),
    )
    assert any("Specter CLI not found" in error for error in errors)


# ---------------------------------------------------------------------------
# Intake
# ---------------------------------------------------------------------------


def test_intake_dispatches_task_without_llm(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    specter = _fake_specter(tmp_path)
    cfg = _cfg(tmp_path, repo, specter)
    paths = runtime_paths(cfg)
    client = FakeJira()

    monkeypatch.setattr(
        "orchestrator.task_formatter.format_task",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("format_task must not run")),
    )

    result = ji.intake_issue(cfg, _issue(), paths=paths, client=client)

    assert result.status == "dispatched"
    task_path = paths["INBOX"] / f"{result.task_id}.md"
    assert task_path.is_file()
    meta = _frontmatter(task_path)
    assert meta["agent"] == "opencode"
    assert meta["jira_issue_key"] == "DEMO-1"
    assert meta["work_order_id"] == WORK_ORDER_ID
    assert meta["work_order_sha256"] == GOLDEN_HASH
    assert meta["max_attempts"] == 1
    body = task_path.read_text(encoding="utf-8")
    assert "AC-1" in body
    assert "TDD evidence file" in body
    assert client.transitions == [("DEMO-1", "In Progress")]
    assert any("dispatched" in comment for _, comment in client.comments)


def test_intake_blocks_on_hash_mismatch(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / ".specter/orders" / WORK_ORDER_ID / "brief.md").write_text("tampered\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "tamper")
    specter = _fake_specter(tmp_path)
    cfg = _cfg(tmp_path, repo, specter)
    paths = runtime_paths(cfg)
    client = FakeJira()

    result = ji.intake_issue(cfg, _issue(), paths=paths, client=client)

    assert result.status == "blocked"
    assert "spec hash mismatch" in result.reason
    assert not list(paths["INBOX"].glob("*.md"))
    assert client.transitions == [("DEMO-1", "Blocked")]
    assert any("blocked intake" in comment for _, comment in client.comments)


def test_intake_blocks_malformed_pointer_without_touching_git(tmp_path):
    repo = _make_repo(tmp_path)
    specter = _fake_specter(tmp_path)
    cfg = _cfg(tmp_path, repo, specter)
    paths = runtime_paths(cfg)
    client = FakeJira()

    result = ji.intake_issue(
        cfg,
        _issue("```specter-work-order\n{bad json}\n```"),
        paths=paths,
        client=client,
    )

    assert result.status == "blocked"
    assert "not valid JSON" in result.reason
    assert not list(paths["INBOX"].glob("*.md"))


def test_intake_skips_issue_without_pointer(tmp_path):
    repo = _make_repo(tmp_path)
    cfg = _cfg(tmp_path, repo, _fake_specter(tmp_path))
    paths = runtime_paths(cfg)

    result = ji.intake_issue(cfg, _issue("plain description"), paths=paths, client=FakeJira())

    assert result.status == "skipped"
    assert "no specter-work-order" in result.reason
    assert not list(paths["INBOX"].glob("*.md"))


def test_poll_once_dedupes_repeated_issues(tmp_path):
    repo = _make_repo(tmp_path)
    specter = _fake_specter(tmp_path)
    cfg = _cfg(tmp_path, repo, specter)
    paths = runtime_paths(cfg)
    raw = _raw_issue()
    client = FakeJira([raw])

    first = ji.poll_once(cfg, client=client, paths=paths)
    second = ji.poll_once(cfg, client=client, paths=paths)

    assert first["count"] == 1
    assert first["results"][0]["status"] == "dispatched"
    assert second["results"][0]["status"] == "skipped"
    assert len(list(paths["INBOX"].glob("*.md"))) == 1


def test_poll_once_builds_jql_from_projects(tmp_path):
    repo = _make_repo(tmp_path)
    cfg = _cfg(tmp_path, repo, _fake_specter(tmp_path))
    cfg["jira_intake"].pop("jql", None)
    paths = runtime_paths(cfg)
    client = FakeJira([])

    summary = ji.poll_once(cfg, client=client, paths=paths)

    assert 'project in (DEMO)' in summary["jql"]
    assert 'labels in ("agent-os")' in summary["jql"]
    assert 'status in ("Ready")' in summary["jql"]


# ---------------------------------------------------------------------------
# Prompt section
# ---------------------------------------------------------------------------


def test_work_order_prompt_section_contains_contract_and_specs(tmp_path):
    repo = _make_repo(tmp_path)
    meta = {
        "work_order_id": WORK_ORDER_ID,
        "work_order_path": WORK_ORDER_REL,
        "work_order_sha256": GOLDEN_HASH,
        "work_order_evidence_path": f".specter/orders/{WORK_ORDER_ID}/evidence.json",
    }

    section = ji.work_order_prompt_section(repo, meta)

    assert "# Specter Work Order (authoritative)" in section
    assert WORK_ORDER_ID in section
    assert "TDD Evidence" in section
    assert "apply_discount(100, 10)" in section
    assert "Demo percentage discount" in section


def test_work_order_prompt_section_rejects_tampering(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / ".specter/orders" / WORK_ORDER_ID / "brief.md").write_text("tampered\n")
    meta = {
        "work_order_id": WORK_ORDER_ID,
        "work_order_path": WORK_ORDER_REL,
        "work_order_sha256": GOLDEN_HASH,
    }

    with pytest.raises(ji.WorkOrderContractError, match="hash mismatch"):
        ji.work_order_prompt_section(repo, meta)


# ---------------------------------------------------------------------------
# Webhook
# ---------------------------------------------------------------------------


def test_webhook_secret_comparison():
    assert ji.verify_webhook_secret("s3cret", None, "s3cret")
    assert ji.verify_webhook_secret(None, "Bearer s3cret", "s3cret")
    assert not ji.verify_webhook_secret("wrong", None, "s3cret")
    assert ji.verify_webhook_secret(None, None, "")


def test_process_webhook_payload_dispatches(tmp_path):
    repo = _make_repo(tmp_path)
    cfg = _cfg(tmp_path, repo, _fake_specter(tmp_path))
    paths = runtime_paths(cfg)
    client = FakeJira([_raw_issue()])

    result = ji.process_webhook_payload(
        cfg,
        {"webhookEvent": "jira:issue_created", "issue": _raw_issue()},
        client=client,
        paths=paths,
    )

    assert result["status"] == "dispatched"
    assert len(list(paths["INBOX"].glob("*.md"))) == 1


def test_process_webhook_payload_ignores_non_ready_status(tmp_path):
    repo = _make_repo(tmp_path)
    cfg = _cfg(tmp_path, repo, _fake_specter(tmp_path))
    paths = runtime_paths(cfg)
    client = FakeJira([_raw_issue(status="In Progress")])

    result = ji.process_webhook_payload(
        cfg,
        {"webhookEvent": "jira:issue_updated", "issue": _raw_issue(status="In Progress")},
        client=client,
        paths=paths,
    )

    assert result["status"] == "skipped"
    assert not list(paths["INBOX"].glob("*.md"))


# ---------------------------------------------------------------------------
# Post-run finalize
# ---------------------------------------------------------------------------


def _meta(repo: Path) -> dict:
    return {
        "task_id": "task-20261201-120000-wo-20261201-demo-discount",
        "repo": str(repo),
        "branch": "agent/wo-20261201-demo-discount",
        "allow_push": False,
        "jira_issue_key": "DEMO-1",
        "jira_project_key": "DEMO",
        "work_order_id": WORK_ORDER_ID,
        "work_order_path": WORK_ORDER_REL,
        "work_order_sha256": GOLDEN_HASH,
        "work_order_evidence_path": f".specter/orders/{WORK_ORDER_ID}/evidence.json",
    }


def test_finalize_verified_attaches_evidence_and_marks_done(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    specter = _fake_specter(tmp_path)
    cfg = _cfg(tmp_path, repo, specter)
    meta = _meta(repo)
    evidence = repo / meta["work_order_evidence_path"]
    evidence.write_text(
        json.dumps({"schema_version": 1, "work_order_id": WORK_ORDER_ID, "runs": []}),
        encoding="utf-8",
    )
    client = FakeJira()
    specter_log = tmp_path / "specter-args.json"
    monkeypatch.setenv("FAKE_VERIFY_OK", "1")
    monkeypatch.setenv("FAKE_SPECTER_LOG", str(specter_log))

    result = ji.finalize_jira_task(
        cfg,
        meta,
        {"status": "complete", "summary": "done"},
        repo,
        "deadbeef",
        client=client,
    )

    assert result["status"] == "complete"
    assert client.transitions[-1] == ("DEMO-1", "Done")
    assert any("verification passed" in comment for _, comment in client.comments)
    assert len(client.attachments) == 1
    assert client.labels[-1] == ("DEMO-1", ["specter-verified"])
    assert Path(client.attachments[0][1]).suffix == ".json"
    argv = json.loads(specter_log.read_text(encoding="utf-8"))
    assert argv[0] == "verify-work-order"
    assert argv[argv.index("--work-order") + 1].endswith(WORK_ORDER_REL)
    assert argv[argv.index("--repo") + 1] == str(repo)
    assert argv.index("--evidence") < argv.index("--evidence-out")


def test_finalize_failed_gate_blocks_result(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    specter = _fake_specter(tmp_path)
    cfg = _cfg(tmp_path, repo, specter)
    meta = _meta(repo)
    (repo / meta["work_order_evidence_path"]).write_text(
        json.dumps({"schema_version": 1, "work_order_id": WORK_ORDER_ID, "runs": []}),
        encoding="utf-8",
    )
    client = FakeJira()
    monkeypatch.setenv("FAKE_VERIFY_OK", "0")
    monkeypatch.setenv("FAKE_VERIFY_EXIT", "1")

    result = ji.finalize_jira_task(
        cfg,
        meta,
        {"status": "complete", "summary": "done"},
        repo,
        "deadbeef",
        client=client,
    )

    assert result["status"] == "blocked"
    assert result["blocker_code"] == "work_order_verification_failed"
    assert client.transitions[-1] == ("DEMO-1", "Blocked")
    assert any("verification failed" in comment for _, comment in client.comments)
    assert client.labels[-1] == ("DEMO-1", ["specter-verification-failed"])


def test_finalize_skips_gate_for_blocked_agent_result(tmp_path):
    repo = _make_repo(tmp_path)
    cfg = _cfg(tmp_path, repo, _fake_specter(tmp_path))
    meta = _meta(repo)
    client = FakeJira()

    result = ji.finalize_jira_task(
        cfg,
        meta,
        {"status": "blocked", "summary": "agent blocked"},
        repo,
        None,
        client=client,
    )

    assert result["status"] == "blocked"
    assert client.transitions[-1] == ("DEMO-1", "Blocked")
    assert any("Agent OS blocked" in comment for _, comment in client.comments)


# ---------------------------------------------------------------------------
# Queue prompt wiring
# ---------------------------------------------------------------------------


def test_queue_write_prompt_includes_verified_work_order(tmp_path, monkeypatch):
    from orchestrator import queue

    worktree = tmp_path / "worktree"
    shutil.copytree(FIXTURE, worktree)
    meta = {
        **_meta(worktree),
        "repo": str(worktree),
        "prompt_snapshot_path": str(tmp_path / "prompts" / "task.txt"),
        "max_runtime_minutes": 40,
    }

    monkeypatch.setattr(queue, "read_codebase_context", lambda _worktree: "")
    monkeypatch.setattr(queue, "build_execution_context", lambda *args: "")
    monkeypatch.setattr(queue, "gather_recent_git_state", lambda *args: "")
    monkeypatch.setattr(queue, "load_config", lambda: {})
    monkeypatch.setattr(queue, "gather_objective_alignment", lambda *args: "")
    monkeypatch.setattr(queue, "read_sprint_directives", lambda *args: "")
    monkeypatch.setattr(queue, "resolve_tools_for", lambda *args: {})
    monkeypatch.setattr(queue, "_web_task_kind", lambda *args: None)
    monkeypatch.setattr(
        "orchestrator.delivery_contract.delivery_prompt",
        lambda *args, **kwargs: "",
    )

    prompt_file = queue.write_prompt(
        "task-20261201-120000-wo-20261201-demo-discount",
        meta,
        "# Goal\nDemo",
        "opencode",
        [],
        tmp_path,
        worktree=worktree,
    )

    prompt = prompt_file.read_text(encoding="utf-8")
    assert "# Specter Work Order (authoritative)" in prompt
    assert "TDD Evidence" in prompt
    assert WORK_ORDER_ID in prompt


def test_finalize_runs_gate_even_when_jira_credentials_missing(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    specter = _fake_specter(tmp_path)
    cfg = _cfg(tmp_path, repo, specter)
    cfg["jira_intake"].pop("base_url", None)
    meta = _meta(repo)
    (repo / meta["work_order_evidence_path"]).write_text(
        json.dumps({"schema_version": 1, "work_order_id": WORK_ORDER_ID, "runs": []}),
        encoding="utf-8",
    )
    specter_log = tmp_path / "specter-args.json"
    monkeypatch.setenv("FAKE_VERIFY_OK", "1")
    monkeypatch.setenv("FAKE_SPECTER_LOG", str(specter_log))
    monkeypatch.delenv("JIRA_BASE_URL", raising=False)
    monkeypatch.delenv("JIRA_API_TOKEN", raising=False)

    result = ji.finalize_jira_task(
        cfg,
        meta,
        {"status": "complete", "summary": "done"},
        repo,
        "deadbeef",
    )

    assert result["status"] == "complete"
    assert "jira_sync_error" in result
    assert specter_log.is_file()
    assert json.loads(specter_log.read_text())[0] == "verify-work-order"


def test_process_webhook_payload_fetches_key_only_payload(tmp_path):
    repo = _make_repo(tmp_path)
    cfg = _cfg(tmp_path, repo, _fake_specter(tmp_path))
    paths = runtime_paths(cfg)
    client = FakeJira([_raw_issue()])

    result = ji.process_webhook_payload(
        cfg,
        {"webhookEvent": "jira:issue_updated", "issue_key": "DEMO-1"},
        client=client,
        paths=paths,
    )

    assert result["status"] == "dispatched"
    assert len(list(paths["INBOX"].glob("*.md"))) == 1
