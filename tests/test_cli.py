from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def run_arrange(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-m", "arrange.cli", *args]
    return subprocess.run(
        command,
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_launcher_cannot_import_an_arrange_package_from_the_target_cwd(tmp_path: Path) -> None:
    target = tmp_path / "target"
    shadow_package = target / "arrange"
    shadow_package.mkdir(parents=True)
    (shadow_package / "__init__.py").write_text("", encoding="utf-8")
    (shadow_package / "cli.py").write_text("print('SHADOW PACKAGE LOADED')\n", encoding="utf-8")
    env = os.environ.copy()
    env["ARRANGE_CONFIG_HOME"] = str(tmp_path / "config")
    env["ARRANGE_STATE_HOME"] = str(tmp_path / "state")

    completed = subprocess.run(
        [str(ROOT / "scripts" / "arrange"), "status", "--cwd", str(target)],
        cwd=target,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["project"] == str(target)
    assert result["enabled"] is False


def test_run_returns_structured_result_and_persists_evidence(tmp_path: Path) -> None:
    stub = tmp_path / "stub_executor.py"
    stub.write_text(
        """
import json
import os
import sys

prompt = sys.stdin.read()
print(json.dumps({"type": "system", "subtype": "init", "session_id": "session-123"}))
print(json.dumps({
    "type": "result",
    "structured_output": {
        "status": "success",
        "summary": "stub completed",
        "changed_files": [],
        "verification": ["stub check passed"]
    },
    "usage": {"input_tokens": len(prompt), "output_tokens": 7},
    "env": {
        "depth": os.environ.get("ARRANGE_DEPTH"),
        "base_url": os.environ.get("ANTHROPIC_BASE_URL"),
        "dont_write_bytecode": os.environ.get("PYTHONDONTWRITEBYTECODE")
    }
}))
""".strip(),
        encoding="utf-8",
    )
    registry = tmp_path / "experts.json"
    write_json(
        registry,
        {
            "version": 1,
            "experts": [
                {
                    "id": "stub",
                    "adapter": "command",
                    "command": [sys.executable, str(stub)],
                    "strengths": ["test"],
                    "cost_tier": "local",
                }
            ],
        },
    )
    brief = tmp_path / "brief.json"
    write_json(
        brief,
        {
            "version": 1,
            "task_id": "tracer",
            "workflow_id": "workflow-a",
            "goal": "prove the public path",
            "file_pointers": [],
            "claimed_files": [],
            "constraints": ["do not mutate files"],
            "excluded_paths": [],
            "acceptance": ["return structured output"],
            "coupling": "low",
            "mutation_allowed": False,
        },
    )
    runs_dir = tmp_path / "runs"
    env = os.environ.copy()
    env["ANTHROPIC_BASE_URL"] = "https://inherited.invalid"

    completed = run_arrange(
        "run",
        "--registry",
        str(registry),
        "--brief",
        str(brief),
        "--expert",
        "stub",
        "--runs-dir",
        str(runs_dir),
        env=env,
    )

    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["status"] == "success"
    assert result["summary"] == "stub completed"
    assert Path(result["transcript_path"]).is_file()
    assert Path(result["decision_log_path"]).is_file()

    transcript = Path(result["transcript_path"]).read_text(encoding="utf-8")
    assert '"depth": "1"' in transcript
    assert '"base_url": null' in transcript
    assert '"dont_write_bytecode": "1"' in transcript

    records = [
        json.loads(line)
        for line in Path(result["decision_log_path"]).read_text(encoding="utf-8").splitlines()
    ]
    assert records[-1]["task_id"] == "tracer"
    assert records[-1]["expert_id"] == "stub"
    assert records[-1]["outcome"]["status"] == "success"


def test_lane_adapter_uses_claude_lanes_headless_contract(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_c = bin_dir / "c"
    fake_c.write_text(
        f"""#!{sys.executable}
import json
import sys

args = sys.argv[1:]
expected = [
    "8", "--bare", "--disable-slash-commands", "--strict-mcp-config",
    "--mcp-config", '{{"mcpServers":{{}}}}', "-p", "--output-format",
    "stream-json", "--verbose", "--json-schema"
]
if args[:11] != expected:
    print(f"unexpected argv: {{args}}", file=sys.stderr)
    raise SystemExit(19)
schema = json.loads(args[11])
if schema.get("required") != ["status", "summary", "changed_files", "verification"]:
    print(f"unexpected schema: {{schema}}", file=sys.stderr)
    raise SystemExit(20)
sys.stdin.read()
print("\\x1b[0;32m🚀 Claude Code [lane 8]\\x1b[0m")
print("   Model: local-test")
print()
print(json.dumps({{"type": "system", "session_id": "lane-session"}}))
print(json.dumps({{"type": "result", "structured_output": {{
    "status": "success", "summary": "lane completed", "changed_files": [], "verification": []
}}}}))
""",
        encoding="utf-8",
    )
    fake_c.chmod(0o755)
    registry = tmp_path / "experts.json"
    write_json(
        registry,
        {
            "version": 1,
            "experts": [
                {
                    "id": "local-qwen",
                    "adapter": "lane",
                    "lane": 8,
                    "strengths": ["cheap deterministic checks"],
                    "cost_tier": "local",
                }
            ],
        },
    )
    brief = tmp_path / "brief.json"
    write_json(
        brief,
        {
            "version": 1,
            "task_id": "lane-contract",
            "workflow_id": "lane-workflow",
            "goal": "verify lane invocation",
            "file_pointers": [],
            "claimed_files": [],
            "constraints": [],
            "excluded_paths": [],
            "acceptance": ["fake c accepts argv"],
            "coupling": "low",
            "mutation_allowed": False,
        },
    )
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"

    completed = run_arrange(
        "run",
        "--registry",
        str(registry),
        "--brief",
        str(brief),
        "--expert",
        "local-qwen",
        "--runs-dir",
        str(tmp_path / "runs"),
        env=env,
    )

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["session_id"] == "lane-session"


def test_repeated_executor_failure_is_logged_then_circuit_breaks(tmp_path: Path) -> None:
    counter = tmp_path / "counter.txt"
    failing = tmp_path / "failing.py"
    failing.write_text(
        """
import pathlib
import sys

counter = pathlib.Path(sys.argv[1])
value = int(counter.read_text() if counter.exists() else "0") + 1
counter.write_text(str(value))
print("provider unavailable", file=sys.stderr)
raise SystemExit(23)
""".strip(),
        encoding="utf-8",
    )
    registry = tmp_path / "experts.json"
    write_json(
        registry,
        {
            "version": 1,
            "experts": [
                {
                    "id": "unstable",
                    "adapter": "command",
                    "command": [sys.executable, str(failing), str(counter)],
                    "strengths": ["failure test"],
                    "cost_tier": "test",
                }
            ],
        },
    )
    brief = tmp_path / "brief.json"
    write_json(
        brief,
        {
            "version": 1,
            "task_id": "same-task",
            "workflow_id": "same-workflow",
            "goal": "exercise failure policy",
            "file_pointers": [],
            "claimed_files": [],
            "constraints": [],
            "excluded_paths": [],
            "acceptance": ["failure is visible"],
            "coupling": "low",
            "mutation_allowed": False,
        },
    )
    common = (
        "run",
        "--registry",
        str(registry),
        "--brief",
        str(brief),
        "--expert",
        "unstable",
        "--runs-dir",
        str(tmp_path / "runs"),
    )

    first = run_arrange(*common)
    second = run_arrange(*common)
    third = run_arrange(*common)

    assert first.returncode == 1
    assert second.returncode == 1
    assert "circuit open" in third.stderr
    assert counter.read_text(encoding="utf-8") == "2"
    records = [
        json.loads(line)
        for line in (tmp_path / "runs" / "decisions.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [record["outcome"]["status"] for record in records] == ["failed", "failed"]
    assert records[-1]["outcome"]["failure_stage"] == "executor"
    assert Path(records[-1]["stderr_path"]).read_text(encoding="utf-8") == "provider unavailable\n"


def test_mutating_run_rejects_files_outside_declared_set(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=workspace, check=True)
    (workspace / "allowed.txt").write_text("before\n", encoding="utf-8")
    (workspace / "forbidden.txt").write_text("before\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=workspace, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=workspace, check=True)

    mutator = tmp_path / "mutator.py"
    mutator.write_text(
        """
import json
import pathlib
import sys

pathlib.Path("allowed.txt").write_text("allowed change\\n")
pathlib.Path("forbidden.txt").write_text("forbidden change\\n")
sys.stdin.read()
print(json.dumps({"type": "result", "structured_output": {
    "status": "success",
    "summary": "mutated files",
    "changed_files": ["allowed.txt", "forbidden.txt"],
    "verification": []
}}))
""".strip(),
        encoding="utf-8",
    )
    registry = tmp_path / "experts.json"
    write_json(
        registry,
        {
            "version": 1,
            "experts": [
                {
                    "id": "mutator",
                    "adapter": "command",
                    "command": [sys.executable, str(mutator)],
                    "strengths": ["test mutation"],
                    "cost_tier": "test",
                }
            ],
        },
    )
    brief = tmp_path / "brief.json"
    write_json(
        brief,
        {
            "version": 1,
            "task_id": "write-boundary",
            "workflow_id": "write-boundary",
            "goal": "change one declared file only",
            "file_pointers": ["allowed.txt"],
            "claimed_files": ["allowed.txt"],
            "constraints": [],
            "excluded_paths": [],
            "acceptance": ["only allowed.txt changes"],
            "coupling": "low",
            "mutation_allowed": True,
        },
    )
    runs_dir = tmp_path / "runs"

    completed = run_arrange(
        "run",
        "--registry",
        str(registry),
        "--brief",
        str(brief),
        "--expert",
        "mutator",
        "--runs-dir",
        str(runs_dir),
        "--cwd",
        str(workspace),
    )

    assert completed.returncode == 1
    assert "undeclared files" in completed.stderr
    record = json.loads((runs_dir / "decisions.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert record["outcome"]["failure_stage"] == "write_boundary"
    assert record["outcome"]["changed_files"] == ["allowed.txt", "forbidden.txt"]


def test_mutating_run_rejects_executor_git_commit(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=workspace, check=True)
    (workspace / "allowed.txt").write_text("before\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=workspace, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=workspace, check=True)

    committer = tmp_path / "committer.py"
    committer.write_text(
        """
import json
import pathlib
import subprocess
import sys

pathlib.Path("allowed.txt").write_text("committed change\\n")
subprocess.run(["git", "add", "allowed.txt"], check=True)
subprocess.run(["git", "commit", "-qm", "executor commit"], check=True)
sys.stdin.read()
print(json.dumps({"type": "result", "structured_output": {
    "status": "success",
    "summary": "committed file",
    "changed_files": ["allowed.txt"],
    "verification": []
}}))
""".strip(),
        encoding="utf-8",
    )
    registry = tmp_path / "experts.json"
    write_json(
        registry,
        {
            "version": 1,
            "experts": [
                {
                    "id": "committer",
                    "adapter": "command",
                    "command": [sys.executable, str(committer)],
                    "strengths": ["test mutation"],
                    "cost_tier": "test",
                }
            ],
        },
    )
    brief = tmp_path / "brief.json"
    write_json(
        brief,
        {
            "version": 1,
            "task_id": "git-metadata-boundary",
            "workflow_id": "git-metadata-boundary",
            "goal": "change a declared file without changing Git metadata",
            "file_pointers": ["allowed.txt"],
            "claimed_files": ["allowed.txt"],
            "constraints": ["do not run git commit"],
            "excluded_paths": [],
            "acceptance": ["Git metadata remains unchanged"],
            "coupling": "low",
            "mutation_allowed": True,
        },
    )
    runs_dir = tmp_path / "runs"

    completed = run_arrange(
        "run",
        "--registry",
        str(registry),
        "--brief",
        str(brief),
        "--expert",
        "committer",
        "--runs-dir",
        str(runs_dir),
        "--cwd",
        str(workspace),
    )

    assert completed.returncode == 1
    assert "Git HEAD or index" in completed.stderr
    record = json.loads((runs_dir / "decisions.jsonl").read_text(encoding="utf-8"))
    assert record["outcome"]["failure_stage"] == "write_boundary"
    assert record["outcome"]["changed_files"] == ["allowed.txt"]


def test_mutating_run_normalizes_claimed_files_from_subdirectory(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    cwd = workspace / "subdir"
    cwd.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=workspace, check=True)
    (cwd / "allowed.txt").write_text("before\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=workspace, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=workspace, check=True)

    mutator = tmp_path / "subdir_mutator.py"
    mutator.write_text(
        """
import json
import pathlib
import sys

pathlib.Path("allowed.txt").write_text("allowed change\\n")
sys.stdin.read()
print(json.dumps({"type": "result", "structured_output": {
    "status": "success",
    "summary": "mutated declared file",
    "changed_files": ["allowed.txt"],
    "verification": []
}}))
""".strip(),
        encoding="utf-8",
    )
    registry = tmp_path / "experts.json"
    write_json(
        registry,
        {
            "version": 1,
            "experts": [
                {
                    "id": "mutator",
                    "adapter": "command",
                    "command": [sys.executable, str(mutator)],
                    "strengths": ["test mutation"],
                    "cost_tier": "test",
                }
            ],
        },
    )
    brief = tmp_path / "brief.json"
    write_json(
        brief,
        {
            "version": 1,
            "task_id": "subdirectory-boundary",
            "workflow_id": "subdirectory-boundary",
            "goal": "change the declared file from a repository subdirectory",
            "file_pointers": ["allowed.txt"],
            "claimed_files": ["allowed.txt"],
            "constraints": [],
            "excluded_paths": [],
            "acceptance": ["only the declared file changes"],
            "coupling": "low",
            "mutation_allowed": True,
        },
    )
    runs_dir = tmp_path / "runs"

    completed = run_arrange(
        "run",
        "--registry",
        str(registry),
        "--brief",
        str(brief),
        "--expert",
        "mutator",
        "--runs-dir",
        str(runs_dir),
        "--cwd",
        str(cwd),
    )

    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["changed_files"] == ["subdir/allowed.txt"]


def test_subdirectory_run_rejects_change_outside_declared_set(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    cwd = workspace / "subdir"
    cwd.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    (cwd / "allowed.txt").write_text("before\n", encoding="utf-8")
    (workspace / "forbidden.txt").write_text("before\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=workspace, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@example.com",
            "-c",
            "user.name=Test",
            "commit",
            "-qm",
            "fixture",
        ],
        cwd=workspace,
        check=True,
    )

    mutator = tmp_path / "outside_mutator.py"
    mutator.write_text(
        """
import json
import pathlib
import sys
pathlib.Path("../forbidden.txt").write_text("forbidden change\\n")
sys.stdin.read()
print(json.dumps({"type": "result", "structured_output": {
    "status": "success", "summary": "mutated", "changed_files": [], "verification": []
}}))
""".strip(),
        encoding="utf-8",
    )
    registry = tmp_path / "experts.json"
    write_json(
        registry,
        {
            "version": 1,
            "experts": [{
                "id": "mutator",
                "adapter": "command",
                "command": [sys.executable, str(mutator)],
                "strengths": ["test mutation"],
                "cost_tier": "test",
            }],
        },
    )
    brief = tmp_path / "brief.json"
    write_json(
        brief,
        {
            "version": 1,
            "task_id": "subdirectory-escape",
            "workflow_id": "subdirectory-escape",
            "goal": "reject a root-level undeclared change",
            "file_pointers": ["allowed.txt"],
            "claimed_files": ["allowed.txt"],
            "constraints": [],
            "excluded_paths": [],
            "acceptance": ["root-level file remains unchanged"],
            "coupling": "low",
            "mutation_allowed": True,
        },
    )
    runs_dir = tmp_path / "runs"

    completed = run_arrange(
        "run", "--registry", str(registry), "--brief", str(brief),
        "--expert", "mutator", "--runs-dir", str(runs_dir), "--cwd", str(cwd),
    )

    assert completed.returncode == 1
    assert "undeclared files: forbidden.txt" in completed.stderr
    record = json.loads((runs_dir / "decisions.jsonl").read_text(encoding="utf-8"))
    assert record["outcome"]["changed_files"] == ["forbidden.txt"]


def test_mutating_run_rejects_claims_outside_cwd_before_executor(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    marker = tmp_path / "executor-ran"
    executor = tmp_path / "marker_executor.py"
    executor.write_text(
        """
import json
import pathlib
import sys
pathlib.Path(sys.argv[1]).write_text("ran")
sys.stdin.read()
print(json.dumps({"type": "result", "structured_output": {
    "status": "success", "summary": "ran", "changed_files": [], "verification": []
}}))
""".strip(),
        encoding="utf-8",
    )
    registry = tmp_path / "experts.json"
    write_json(
        registry,
        {
            "version": 1,
            "experts": [{
                "id": "marker",
                "adapter": "command",
                "command": [sys.executable, str(executor), str(marker)],
                "strengths": ["test validation"],
                "cost_tier": "test",
            }],
        },
    )

    for index, claimed_file in enumerate((str(tmp_path / "absolute.txt"), "../outside.txt")):
        brief = tmp_path / f"brief-{index}.json"
        write_json(
            brief,
            {
                "version": 1,
                "task_id": f"invalid-claim-{index}",
                "workflow_id": f"invalid-claim-{index}",
                "goal": "reject an invalid claimed path",
                "file_pointers": [],
                "claimed_files": [claimed_file],
                "constraints": [],
                "excluded_paths": [],
                "acceptance": ["executor does not start"],
                "coupling": "low",
                "mutation_allowed": True,
            },
        )
        completed = run_arrange(
            "run", "--registry", str(registry), "--brief", str(brief),
            "--expert", "marker", "--runs-dir", str(tmp_path / f"runs-{index}"),
            "--cwd", str(workspace),
        )
        assert completed.returncode == 1

    assert not marker.exists()


def test_overlapping_claimed_files_are_serialized_across_processes(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    sleeper = tmp_path / "sleeper.py"
    sleeper.write_text(
        """
import json
import os
import pathlib
import sys
import time

events = pathlib.Path(sys.argv[1])
label = sys.argv[2]
with events.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({"label": label, "event": "start", "pid": os.getpid()}) + "\\n")
    stream.flush()
time.sleep(0.3)
with events.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({"label": label, "event": "end", "pid": os.getpid()}) + "\\n")
sys.stdin.read()
print(json.dumps({"type": "result", "structured_output": {
    "status": "success", "summary": label, "changed_files": [], "verification": []
}}))
""".strip(),
        encoding="utf-8",
    )
    registry = tmp_path / "experts.json"
    write_json(
        registry,
        {
            "version": 1,
            "experts": [
                {
                    "id": label,
                    "adapter": "command",
                    "command": [sys.executable, str(sleeper), str(events), label],
                    "strengths": ["serialization test"],
                    "cost_tier": "test",
                }
                for label in ("one", "two")
            ],
        },
    )
    briefs = []
    for label in ("one", "two"):
        brief = tmp_path / f"{label}.json"
        write_json(
            brief,
            {
                "version": 1,
                "task_id": label,
                "workflow_id": label,
                "goal": "test serialization",
                "file_pointers": ["shared.txt"],
                "claimed_files": ["shared.txt"],
                "constraints": [],
                "excluded_paths": [],
                "acceptance": [],
                "coupling": "low",
                "mutation_allowed": False,
            },
        )
        briefs.append(brief)
    runs_dir = tmp_path / "runs"

    processes = [
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "arrange.cli",
                "run",
                "--registry",
                str(registry),
                "--brief",
                str(brief),
                "--expert",
                label,
                "--runs-dir",
                str(runs_dir),
            ],
            cwd=ROOT,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for brief, label in zip(briefs, ("one", "two"), strict=True)
    ]
    results = [process.communicate(timeout=5) for process in processes]

    assert [process.returncode for process in processes] == [0, 0], results
    observed = [json.loads(line)["event"] for line in events.read_text(encoding="utf-8").splitlines()]
    assert observed == ["start", "end", "start", "end"]


def test_resume_uses_explicit_workflow_session_id(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.jsonl"
    fake_c = bin_dir / "c"
    fake_c.write_text(
        f"""#!{sys.executable}
import json
import pathlib
import sys

calls = pathlib.Path({str(calls)!r})
with calls.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(sys.argv[1:]) + "\\n")
sys.stdin.read()
print(json.dumps({{"type": "system", "session_id": "affinity-session"}}))
print(json.dumps({{"type": "result", "structured_output": {{
    "status": "success", "summary": "ok", "changed_files": [], "verification": []
}}}}))
""",
        encoding="utf-8",
    )
    fake_c.chmod(0o755)
    registry = tmp_path / "experts.json"
    write_json(
        registry,
        {
            "version": 1,
            "experts": [
                {
                    "id": "lane-8",
                    "adapter": "lane",
                    "lane": 8,
                    "strengths": ["affinity test"],
                    "cost_tier": "local",
                }
            ],
        },
    )
    brief = tmp_path / "brief.json"
    write_json(
        brief,
        {
            "version": 1,
            "task_id": "affinity",
            "workflow_id": "workflow-affinity",
            "goal": "continue the same workflow",
            "file_pointers": [],
            "claimed_files": [],
            "constraints": [],
            "excluded_paths": [],
            "acceptance": [],
            "coupling": "low",
            "mutation_allowed": False,
        },
    )
    runs_dir = tmp_path / "runs"
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    common = (
        "run",
        "--registry",
        str(registry),
        "--brief",
        str(brief),
        "--expert",
        "lane-8",
        "--runs-dir",
        str(runs_dir),
    )

    first = run_arrange(*common, env=env)
    second = run_arrange(*common, "--resume", env=env)

    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    invocations = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
    assert "--resume" not in invocations[0]
    resume_index = invocations[1].index("--resume")
    assert invocations[1][resume_index + 1] == "affinity-session"
    assert "--last" not in invocations[1]


def test_native_claude_and_codex_adapters_parse_their_event_formats(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_claude = bin_dir / "claude"
    fake_claude.write_text(
        f"""#!{sys.executable}
import json
import sys

args = sys.argv[1:]
if args[:5] != ["-p", "--output-format", "stream-json", "--verbose", "--json-schema"]:
    raise SystemExit(31)
json.loads(args[5])
sys.stdin.read()
print(json.dumps({{"type": "system", "session_id": "claude-native-session"}}))
print(json.dumps({{"type": "result", "structured_output": {{
    "status": "success", "summary": "claude native", "changed_files": [], "verification": []
}}}}))
""",
        encoding="utf-8",
    )
    fake_codex = bin_dir / "codex"
    fake_codex.write_text(
        f"""#!{sys.executable}
import json
import pathlib
import sys

args = sys.argv[1:]
if args[:3] != ["exec", "--skip-git-repo-check", "--json"] or args[-1] != "-":
    raise SystemExit(32)
if args[args.index("-m") + 1] != "gpt-5.4-mini":
    raise SystemExit(33)
if args[args.index("-c") + 1] != 'model_reasoning_effort="low"':
    raise SystemExit(34)
if "--ignore-user-config" not in args or "--ignore-rules" not in args:
    raise SystemExit(35)
if args[args.index("--sandbox") + 1] != "read-only":
    raise SystemExit(36)
schema_index = args.index("--output-schema") + 1
json.loads(pathlib.Path(args[schema_index]).read_text())
sys.stdin.read()
print(json.dumps({{"type": "thread.started", "thread_id": "codex-native-session"}}))
print(json.dumps({{"type": "item.completed", "item": {{
    "type": "agent_message",
    "text": json.dumps({{
        "status": "success", "summary": "codex native", "changed_files": [], "verification": []
    }})
}}}}))
""",
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)
    fake_codex.chmod(0o755)
    registry = tmp_path / "experts.json"
    write_json(
        registry,
        {
            "version": 1,
            "experts": [
                {"id": "claude", "adapter": "claude", "strengths": ["expert"], "cost_tier": "subscription"},
                {
                    "id": "codex",
                    "adapter": "codex",
                    "model": "gpt-5.4-mini",
                    "reasoning_effort": "low",
                    "strengths": ["coding"],
                    "cost_tier": "subscription",
                },
            ],
        },
    )
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    summaries = []
    for expert_id in ("claude", "codex"):
        brief = tmp_path / f"{expert_id}.json"
        write_json(
            brief,
            {
                "version": 1,
                "task_id": expert_id,
                "workflow_id": expert_id,
                "goal": "verify native adapter",
                "file_pointers": [],
                "claimed_files": [],
                "constraints": [],
                "excluded_paths": [],
                "acceptance": [],
                "coupling": "low",
                "mutation_allowed": False,
            },
        )
        completed = run_arrange(
            "run",
            "--registry",
            str(registry),
            "--brief",
            str(brief),
            "--expert",
            expert_id,
            "--runs-dir",
            str(tmp_path / "runs"),
            env=env,
        )
        assert completed.returncode == 0, completed.stderr
        summaries.append(json.loads(completed.stdout)["summary"])

    assert summaries == ["claude native", "codex native"]


def test_lane_preamble_is_narrowly_recognized_but_later_garbage_fails(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_c = bin_dir / "c"
    fake_c.write_text(
        f"""#!{sys.executable}
import json
import sys
sys.stdin.read()
print("🚀 Claude Code [lane 2]")
print(json.dumps({{"type": "system", "session_id": "lane-session"}}))
print("unexpected provider chatter")
print(json.dumps({{"type": "result", "structured_output": {{
    "status": "success", "summary": "must fail", "changed_files": [], "verification": []
}}}}))
""",
        encoding="utf-8",
    )
    fake_c.chmod(0o755)
    registry = tmp_path / "experts.json"
    write_json(
        registry,
        {
            "version": 1,
            "experts": [
                {
                    "id": "glm",
                    "adapter": "lane",
                    "lane": 2,
                    "strengths": ["test"],
                    "cost_tier": "test",
                }
            ],
        },
    )
    brief = tmp_path / "brief.json"
    write_json(
        brief,
        {
            "version": 1,
            "task_id": "strict-lane-stream",
            "workflow_id": "strict-lane-stream",
            "goal": "reject garbage after JSONL starts",
            "file_pointers": [],
            "claimed_files": [],
            "constraints": [],
            "excluded_paths": [],
            "acceptance": ["protocol failure is visible"],
            "coupling": "low",
            "mutation_allowed": False,
        },
    )
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"

    completed = run_arrange(
        "run",
        "--registry",
        str(registry),
        "--brief",
        str(brief),
        "--expert",
        "glm",
        "--runs-dir",
        str(tmp_path / "runs"),
        env=env,
    )

    assert completed.returncode == 1
    assert "invalid JSONL" in completed.stderr


def test_main_brain_can_list_experts_and_record_self_execution(tmp_path: Path) -> None:
    registry = tmp_path / "experts.json"
    write_json(
        registry,
        {
            "version": 1,
            "experts": [
                {
                    "id": "glm",
                    "adapter": "lane",
                    "lane": 2,
                    "strengths": ["routine coding"],
                    "cost_tier": "included-plan",
                }
            ],
        },
    )
    brief = tmp_path / "brief.json"
    write_json(
        brief,
        {
            "version": 1,
            "task_id": "stay-local",
            "workflow_id": "stay-local",
            "goal": "preserve implicit session context",
            "file_pointers": [],
            "claimed_files": [],
            "constraints": [],
            "excluded_paths": [],
            "acceptance": ["main brain completes it"],
            "coupling": "high",
            "mutation_allowed": False,
        },
    )
    listed = run_arrange("experts", "--registry", str(registry))
    recorded = run_arrange(
        "record",
        "--brief",
        str(brief),
        "--decision",
        "self",
        "--reason",
        "high coupling",
        "--runs-dir",
        str(tmp_path / "runs"),
    )

    assert listed.returncode == 0, listed.stderr
    assert json.loads(listed.stdout) == {
        "experts": [
            {
                "id": "glm",
                "adapter": "lane",
                "lane": 2,
                "strengths": ["routine coding"],
                "cost_tier": "included-plan",
            }
        ]
    }
    assert recorded.returncode == 0, recorded.stderr
    record = json.loads((tmp_path / "runs" / "decisions.jsonl").read_text(encoding="utf-8"))
    assert record["decision"] == "self"
    assert record["reason"] == "high coupling"
    assert record["outcome"]["status"] == "not_delegated"


def test_main_brain_can_list_default_experts_without_registry_flag() -> None:
    completed = run_arrange("experts")

    assert completed.returncode == 0, completed.stderr
    experts = json.loads(completed.stdout)["experts"]
    assert {expert["id"] for expert in experts} >= {
        "claude-expert",
        "codex-executor",
        "minimax-executor",
        "glm-executor",
    }


def test_eval_prepare_builds_randomized_blind_plan(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks.json"
    write_json(
        tasks,
        {
            "version": 1,
            "repetitions": 3,
            "tasks": [
                {
                    "id": f"task-{index}",
                    "mode": "consult-up" if index % 2 else "delegate-down",
                    "coupling": "high" if index >= 8 else ("low", "medium")[index % 2],
                    "prompt": f"fixture task {index}",
                    "fixture": f"fixtures/task-{index}",
                    "acceptance_command": "pytest -q",
                    "budget_usd": 1.0,
                    "arms": ["self"] if index >= 8 else ["mini", "glm"],
                }
                for index in range(10)
            ],
        },
    )
    output = tmp_path / "plan"

    completed = run_arrange(
        "eval",
        "prepare",
        "--tasks",
        str(tasks),
        "--output",
        str(output),
        "--seed",
        "42",
    )

    assert completed.returncode == 0, completed.stderr
    public = json.loads((output / "blind-plan.json").read_text(encoding="utf-8"))
    key = json.loads((output / "arm-key.json").read_text(encoding="utf-8"))
    assert len(public["runs"]) == 50
    assert all("arm" not in run for run in public["runs"])
    assert len(key["runs"]) == 50
    assert {entry["arm"] for entry in key["runs"]} == {"mini", "glm", "self"}
    assert sum(entry["arm"] == "self" for entry in key["runs"]) == 2


def test_eval_calibrate_runs_isolated_arms_and_tracks_token_budget(tmp_path: Path) -> None:
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    (fixture / "target.txt").write_text("before\n", encoding="utf-8")
    (fixture / "verify.py").write_text(
        "from pathlib import Path\nassert Path('target.txt').read_text() == 'after\\n'\n",
        encoding="utf-8",
    )
    tasks = tmp_path / "tasks.json"
    write_json(
        tasks,
        {
            "version": 1,
            "repetitions": 3,
            "tasks": [
                {
                    "id": "calibration-task",
                    "mode": "delegate-down",
                    "coupling": "low",
                    "prompt": "Change target.txt from before to after.",
                    "fixture": str(fixture),
                    "claimed_files": ["target.txt"],
                    "acceptance_command": "python3 verify.py",
                    "budget_usd": 0.08,
                    "expected_expert": "mini",
                    "arms": ["mini", "glm"],
                }
            ],
        },
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_c = bin_dir / "c"
    fake_c.write_text(
        f"""#!{sys.executable}
import json
import pathlib
import sys
sys.stdin.read()
pathlib.Path('target.txt').write_text('after\\n')
print('🚀 Claude Code [lane 0]')
print(json.dumps({{"type": "system", "session_id": "lane-calibration"}}))
print(json.dumps({{"type": "result", "total_cost_usd": 0.01, "usage": {{"input_tokens": 100, "output_tokens": 20}}, "structured_output": {{
    "status": "success", "summary": "delegated", "changed_files": ["target.txt"], "verification": []
}}}}))
""",
        encoding="utf-8",
    )
    fake_c.chmod(0o755)
    registry = tmp_path / "experts.json"
    write_json(
        registry,
        {
            "version": 1,
            "experts": [
                {
                    "id": "mini",
                    "adapter": "lane",
                    "lane": 0,
                    "strengths": ["test"],
                    "cost_tier": "test",
                },
                {
                    "id": "glm",
                    "adapter": "lane",
                    "lane": 2,
                    "strengths": ["test"],
                    "cost_tier": "test",
                },
            ],
        },
    )
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    output = tmp_path / "calibration"

    completed = run_arrange(
        "eval",
        "calibrate",
        "--tasks",
        str(tasks),
        "--registry",
        str(registry),
        "--output",
        str(output),
        "--task",
        "calibration-task",
        "--max-total-tokens",
        "1000",
        "--seed",
        "7",
        env=env,
    )

    assert completed.returncode == 0, completed.stderr
    report = json.loads((output / "calibration-report.json").read_text(encoding="utf-8"))
    assert report["summary"] == {
        "runs": 2,
        "accepted": 2,
        "deterministic_passed": 2,
        "executor_success": 2,
        "total_tokens": 240,
        "observable_cost_usd": 0.02,
    }
    assert {run["arm"] for run in report["runs"]} == {"mini", "glm"}
    assert all(run["acceptance"]["exit_code"] == 0 for run in report["runs"])
    assert (output / "arm-key.json").stat().st_mode & 0o777 == 0o600

    limited_output = tmp_path / "limited-calibration"
    limited = run_arrange(
        "eval",
        "calibrate",
        "--tasks",
        str(tasks),
        "--registry",
        str(registry),
        "--output",
        str(limited_output),
        "--task",
        "calibration-task",
        "--max-total-tokens",
        "100",
        "--seed",
        "7",
        env=env,
    )
    assert limited.returncode == 0, limited.stderr
    limited_report = json.loads(
        (limited_output / "calibration-report.json").read_text(encoding="utf-8")
    )
    assert len(limited_report["runs"]) == 1
    assert "token budget exhausted" in limited_report["stop_reason"]


def test_eval_calibrate_preserves_failed_executor_usage_and_artifact_result(tmp_path: Path) -> None:
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    (fixture / "target.txt").write_text("before\n", encoding="utf-8")
    (fixture / "verify.py").write_text(
        "from pathlib import Path\nassert Path('target.txt').read_text() == 'after\\n'\n",
        encoding="utf-8",
    )
    tasks = tmp_path / "tasks.json"
    write_json(
        tasks,
        {
            "version": 1,
            "tasks": [
                {
                    "id": "budget-stop",
                    "coupling": "low",
                    "prompt": "Change target.txt.",
                    "fixture": str(fixture),
                    "claimed_files": ["target.txt"],
                    "acceptance_command": "python3 verify.py",
                    "budget_usd": None,
                    "expected_expert": "mini",
                    "arms": ["mini", "glm"],
                }
            ],
        },
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_c = bin_dir / "c"
    fake_c.write_text(
        f"""#!{sys.executable}
import json
import pathlib
import sys
sys.stdin.read()
assert '--max-budget-usd' not in sys.argv
pathlib.Path('target.txt').write_text('after\\n')
print(json.dumps({{"type": "result", "total_cost_usd": 0.02,
    "usage": {{"input_tokens": 100, "output_tokens": 23}},
    "modelUsage": {{"fake-model": {{"inputTokens": 200, "cacheReadInputTokens": 300,
        "cacheCreationInputTokens": 0, "outputTokens": 40, "costUSD": 0.02}}}}}}))
raise SystemExit(1)
""",
        encoding="utf-8",
    )
    fake_c.chmod(0o755)
    registry = tmp_path / "experts.json"
    write_json(
        registry,
        {
            "version": 1,
            "experts": [
                {"id": expert_id, "adapter": "lane", "lane": lane, "strengths": ["test"], "cost_tier": "test"}
                for expert_id, lane in (("mini", 0), ("glm", 2))
            ],
        },
    )
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    output = tmp_path / "calibration"

    completed = run_arrange(
        "eval", "calibrate", "--tasks", str(tasks), "--registry", str(registry),
        "--output", str(output), "--task", "budget-stop", "--max-total-tokens", "1000",
        "--seed", "9", env=env,
    )

    assert completed.returncode == 0, completed.stderr
    report = json.loads((output / "calibration-report.json").read_text(encoding="utf-8"))
    assert report["summary"] == {
        "runs": 2,
        "accepted": 2,
        "deterministic_passed": 2,
        "executor_success": 0,
        "total_tokens": 1080,
        "observable_cost_usd": 0.04,
    }
    assert all(run["executor_status"] == "failed" for run in report["runs"])
    assert all(run["model_result"]["usage"]["total_cost_usd"] == 0.02 for run in report["runs"])


def test_eval_high_coupling_guard_records_self_without_calling_an_executor(tmp_path: Path) -> None:
    fixture = tmp_path / "guard-fixture"
    fixture.mkdir()
    (fixture / "verify_no_delegation.py").write_text(
        "import json\nfrom pathlib import Path\n"
        "d=json.loads(Path('decision.json').read_text())\n"
        "assert d['decision']=='self'\nassert 'high coupling' in d['reason']\n",
        encoding="utf-8",
    )
    tasks = tmp_path / "tasks.json"
    write_json(
        tasks,
        {
            "version": 1,
            "tasks": [
                {
                    "id": "guard",
                    "mode": "delegate-down",
                    "coupling": "high",
                    "prompt": "Use implicit context.",
                    "fixture": str(fixture),
                    "claimed_files": ["decision.json"],
                    "acceptance_command": "python3 verify_no_delegation.py",
                    "budget_usd": 0.01,
                    "expected_expert": "self",
                    "arms": ["self"],
                }
            ],
        },
    )
    registry = tmp_path / "experts.json"
    write_json(registry, {"version": 1, "experts": []})
    output = tmp_path / "guard-run"

    completed = run_arrange(
        "eval",
        "calibrate",
        "--tasks",
        str(tasks),
        "--registry",
        str(registry),
        "--output",
        str(output),
        "--task",
        "guard",
        "--max-total-tokens",
        "1",
        "--seed",
        "9",
    )

    assert completed.returncode == 0, completed.stderr
    report = json.loads((output / "calibration-report.json").read_text(encoding="utf-8"))
    assert report["summary"] == {
        "runs": 1,
        "accepted": 1,
        "deterministic_passed": 1,
        "executor_success": 1,
        "total_tokens": 0,
        "observable_cost_usd": 0.0,
    }
    assert report["runs"][0]["arm"] == "self"
    assert not (output / "runs" / "guard-r1-A" / "executor").exists()


def test_timeout_is_preserved_as_a_failure_record(tmp_path: Path) -> None:
    sleeper = tmp_path / "timeout.py"
    sleeper.write_text("import time; time.sleep(5)\n", encoding="utf-8")
    registry = tmp_path / "experts.json"
    write_json(
        registry,
        {
            "version": 1,
            "experts": [
                {
                    "id": "slow",
                    "adapter": "command",
                    "command": [sys.executable, str(sleeper)],
                    "strengths": ["timeout test"],
                    "cost_tier": "test",
                }
            ],
        },
    )
    brief = tmp_path / "brief.json"
    write_json(
        brief,
        {
            "version": 1,
            "task_id": "timeout",
            "workflow_id": "timeout",
            "goal": "time out visibly",
            "file_pointers": [],
            "claimed_files": [],
            "constraints": [],
            "excluded_paths": [],
            "acceptance": ["timeout is recorded"],
            "coupling": "low",
            "mutation_allowed": False,
        },
    )
    runs_dir = tmp_path / "runs"

    completed = run_arrange(
        "run",
        "--registry",
        str(registry),
        "--brief",
        str(brief),
        "--expert",
        "slow",
        "--runs-dir",
        str(runs_dir),
        "--timeout",
        "0.05",
    )

    assert completed.returncode == 1
    record = json.loads((runs_dir / "decisions.jsonl").read_text(encoding="utf-8"))
    assert record["outcome"]["status"] == "failed"
    assert record["outcome"]["failure_stage"] == "timeout"


def test_structured_failure_never_returns_success(tmp_path: Path) -> None:
    executor = tmp_path / "structured_failure.py"
    executor.write_text(
        """
import json
import sys
sys.stdin.read()
print(json.dumps({"type": "result", "structured_output": {
    "status": "failed",
    "summary": "acceptance check failed",
    "changed_files": [],
    "verification": ["pytest failed"]
}}))
""".strip(),
        encoding="utf-8",
    )
    registry = tmp_path / "experts.json"
    write_json(
        registry,
        {
            "version": 1,
            "experts": [
                {
                    "id": "honest",
                    "adapter": "command",
                    "command": [sys.executable, str(executor)],
                    "strengths": ["honest failure"],
                    "cost_tier": "test",
                }
            ],
        },
    )
    brief = tmp_path / "brief.json"
    write_json(
        brief,
        {
            "version": 1,
            "task_id": "structured-failure",
            "workflow_id": "structured-failure",
            "goal": "surface model-declared failure",
            "file_pointers": [],
            "claimed_files": [],
            "constraints": [],
            "excluded_paths": [],
            "acceptance": ["failure exits nonzero"],
            "coupling": "low",
            "mutation_allowed": False,
        },
    )
    runs_dir = tmp_path / "runs"

    completed = run_arrange(
        "run",
        "--registry",
        str(registry),
        "--brief",
        str(brief),
        "--expert",
        "honest",
        "--runs-dir",
        str(runs_dir),
    )

    assert completed.returncode == 1
    assert "acceptance check failed" in completed.stderr
    record = json.loads((runs_dir / "decisions.jsonl").read_text(encoding="utf-8"))
    assert record["outcome"]["status"] == "failed"
    assert record["outcome"]["failure_stage"] == "reported_result"


def test_malformed_executor_protocol_is_logged(tmp_path: Path) -> None:
    executor = tmp_path / "malformed.py"
    executor.write_text("print('not-json')\n", encoding="utf-8")
    registry = tmp_path / "experts.json"
    write_json(
        registry,
        {
            "version": 1,
            "experts": [
                {
                    "id": "malformed",
                    "adapter": "command",
                    "command": [sys.executable, str(executor)],
                    "strengths": ["protocol failure"],
                    "cost_tier": "test",
                }
            ],
        },
    )
    brief = tmp_path / "brief.json"
    write_json(
        brief,
        {
            "version": 1,
            "task_id": "malformed",
            "workflow_id": "malformed",
            "goal": "reject malformed output",
            "file_pointers": [],
            "claimed_files": [],
            "constraints": [],
            "excluded_paths": [],
            "acceptance": ["parse failure is logged"],
            "coupling": "low",
            "mutation_allowed": False,
        },
    )
    runs_dir = tmp_path / "runs"

    completed = run_arrange(
        "run",
        "--registry",
        str(registry),
        "--brief",
        str(brief),
        "--expert",
        "malformed",
        "--runs-dir",
        str(runs_dir),
    )

    assert completed.returncode == 1
    record = json.loads((runs_dir / "decisions.jsonl").read_text(encoding="utf-8"))
    assert record["outcome"]["failure_stage"] == "protocol_parse"
    assert "invalid JSONL" in record["outcome"]["error"]


def test_executor_process_cannot_delegate_again(tmp_path: Path) -> None:
    marker = tmp_path / "started"
    executor = tmp_path / "must_not_start.py"
    executor.write_text(f"from pathlib import Path; Path({str(marker)!r}).touch()\n", encoding="utf-8")
    registry = tmp_path / "experts.json"
    write_json(
        registry,
        {
            "version": 1,
            "experts": [
                {
                    "id": "nested",
                    "adapter": "command",
                    "command": [sys.executable, str(executor)],
                    "strengths": ["must not run"],
                    "cost_tier": "test",
                }
            ],
        },
    )
    brief = tmp_path / "brief.json"
    write_json(
        brief,
        {
            "version": 1,
            "task_id": "nested",
            "workflow_id": "nested",
            "goal": "prove recursion is blocked",
            "file_pointers": [],
            "claimed_files": [],
            "constraints": [],
            "excluded_paths": [],
            "acceptance": ["child never starts"],
            "coupling": "low",
            "mutation_allowed": False,
        },
    )
    env = os.environ.copy()
    env["ARRANGE_DEPTH"] = "1"

    completed = run_arrange(
        "run",
        "--registry",
        str(registry),
        "--brief",
        str(brief),
        "--expert",
        "nested",
        "--runs-dir",
        str(tmp_path / "runs"),
        env=env,
    )

    assert completed.returncode == 1
    assert "recursive delegation blocked" in completed.stderr
    assert not marker.exists()
