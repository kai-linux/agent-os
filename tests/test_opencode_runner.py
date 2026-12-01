from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

import sys

sys.path.insert(0, str(Path(__file__).parent.parent))

from orchestrator import queue


REPO_ROOT = Path(__file__).parent.parent
RUNNER = REPO_ROOT / "bin" / "agent_runner.sh"


def _fake_opencode(tmp_path: Path) -> tuple[Path, Path]:
    log = tmp_path / "opencode-args.json"
    binary = tmp_path / "opencode"
    binary.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path
Path(os.environ["FAKE_OPENCODE_LOG"]).write_text(json.dumps(sys.argv[1:]))
""",
        encoding="utf-8",
    )
    binary.chmod(0o755)
    return binary, log


def test_agent_runner_builds_opencode_argv(tmp_path):
    binary, log = _fake_opencode(tmp_path)
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("do the work", encoding="utf-8")

    env = {
        **os.environ,
        "OPENCODE_BIN": str(binary),
        "OPENCODE_AGENT": "builder",
        "OPENCODE_MODEL": "provider/model",
        "FAKE_OPENCODE_LOG": str(log),
    }
    subprocess.run(
        ["bash", str(RUNNER), "opencode", str(workdir), str(prompt)],
        check=True,
        env=env,
        capture_output=True,
        text=True,
    )

    argv = json.loads(log.read_text(encoding="utf-8"))
    assert argv[:2] == ["run", "--auto"]
    assert "--file" in argv
    assert argv[argv.index("--file") + 1] == str(prompt)
    assert argv[argv.index("--agent") + 1] == "builder"
    assert argv[argv.index("--model") + 1] == "provider/model"
    assert argv[-1].startswith("Execute the attached task prompt")


def test_agent_runner_omits_empty_opencode_agent_and_model(tmp_path):
    binary, log = _fake_opencode(tmp_path)
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("do the work", encoding="utf-8")

    env = {
        **os.environ,
        "OPENCODE_BIN": str(binary),
        "FAKE_OPENCODE_LOG": str(log),
    }
    env.pop("OPENCODE_AGENT", None)
    env.pop("OPENCODE_MODEL", None)
    subprocess.run(
        ["bash", str(RUNNER), "opencode", str(workdir), str(prompt)],
        check=True,
        env=env,
        capture_output=True,
        text=True,
    )

    argv = json.loads(log.read_text(encoding="utf-8"))
    assert "--agent" not in argv
    assert "--model" not in argv


def test_agent_available_reads_opencode_bin(monkeypatch):
    monkeypatch.setenv("OPENCODE_BIN", "opencode-custom")
    with patch("orchestrator.queue.shutil.which") as which:
        which.return_value = "/usr/local/bin/opencode-custom"
        available, reason = queue.agent_available("opencode")
    assert available is True
    assert reason is None

    with patch("orchestrator.queue.shutil.which", return_value=None):
        available, reason = queue.agent_available("opencode")
    assert available is False
    assert "not found on PATH" in reason


def test_get_agent_chain_can_request_opencode():
    cfg = {
        "default_agent": "auto",
        "default_task_type": "implementation",
        "root_dir": "/tmp/nonexistent-agent-os-opencode-test",
        "agent_fallbacks": {"implementation": ["claude", "codex"]},
    }
    with patch("orchestrator.queue.agent_available", return_value=(True, None)):
        chain = queue.get_agent_chain({"agent": "opencode", "task_type": "implementation"}, cfg)
    assert chain[0] == "opencode"
    assert "claude" in chain


def test_run_agent_passes_work_order_opencode_selection_to_runner(tmp_path):
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env")

    with patch("orchestrator.queue.run", side_effect=fake_run):
        queue.run_agent(
            "opencode",
            tmp_path,
            tmp_path / "prompt.txt",
            tmp_path / "log.txt",
            10,
            REPO_ROOT,
            tmp_path / "summary.log",
            task_meta={
                "work_order_execution": {
                    "agent": "builder",
                    "model": "provider/model",
                }
            },
        )

    assert captured["cmd"][1] == "opencode"
    assert captured["env"]["OPENCODE_AGENT"] == "builder"
    assert captured["env"]["OPENCODE_MODEL"] == "provider/model"
