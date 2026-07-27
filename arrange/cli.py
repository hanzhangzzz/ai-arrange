from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import random
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from arrange.errors import ArrangeError


SENSITIVE_LANE_ENV = {
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
    "CLAUDE_AUTH_TOKEN",
    "CLAUDE_MODEL_LABEL",
    "CLAUDE_PROTOCOL",
}

RESULT_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["success", "failed"]},
        "summary": {"type": "string"},
        "changed_files": {"type": "array", "items": {"type": "string"}},
        "verification": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["status", "summary", "changed_files", "verification"],
    "additionalProperties": False,
}

ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
LANE_PREAMBLE_PREFIXES = (
    "━━━━━━━━",
    "🚀 Claude Code [lane ",
    "API:",
    "Model:",
    "Protocol:",
    "Model override:",
    "Compact:",
    "Effort:",
    "✓ protocol router ready",
)


@dataclass(frozen=True)
class GitWorkspaceSnapshot:
    root: Path
    head: str | None
    index_hash: str
    files: dict[str, str]


def resolve_registry(path: Path | None) -> Path:
    if path is not None:
        return path
    default = Path(__file__).resolve().parents[1] / "config" / "experts.json"
    if not default.is_file():
        raise ArrangeError("default expert registry not found; pass --registry explicitly")
    return default


def read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ArrangeError(f"cannot read JSON from {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ArrangeError(f"expected a JSON object in {path}")
    return value


def require_fields(value: dict[str, Any], fields: tuple[str, ...], label: str) -> None:
    missing = [field for field in fields if field not in value]
    if missing:
        raise ArrangeError(f"{label} missing required fields: {', '.join(missing)}")


def load_brief(path: Path, *, allow_high: bool = False) -> dict[str, Any]:
    brief = read_json(path)
    require_fields(
        brief,
        (
            "version",
            "task_id",
            "workflow_id",
            "goal",
            "file_pointers",
            "claimed_files",
            "constraints",
            "excluded_paths",
            "acceptance",
            "coupling",
            "mutation_allowed",
        ),
        "brief",
    )
    if brief["coupling"] not in {"low", "medium", "high"}:
        raise ArrangeError("brief coupling must be low, medium, or high")
    if brief["coupling"] == "high" and not allow_high:
        raise ArrangeError("high-coupling tasks must stay in the main session")
    return brief


def load_expert(path: Path, expert_id: str) -> dict[str, Any]:
    registry = read_json(path)
    require_fields(registry, ("version", "experts"), "registry")
    experts = registry["experts"]
    if not isinstance(experts, list):
        raise ArrangeError("registry experts must be a list")
    for expert in experts:
        if isinstance(expert, dict) and expert.get("id") == expert_id:
            require_fields(expert, ("id", "adapter", "strengths", "cost_tier"), "expert")
            return expert
    raise ArrangeError(f"unknown expert: {expert_id}")


def build_prompt(brief: dict[str, Any]) -> str:
    lines = [
        "You are an execution agent receiving an explicit delegation brief.",
        "Do only the delegated work. Do not delegate again.",
        "Return a structured result matching the requested schema.",
        "",
        f"Goal: {brief['goal']}",
        f"File pointers: {json.dumps(brief['file_pointers'], ensure_ascii=False)}",
        f"Declared writable files: {json.dumps(brief['claimed_files'], ensure_ascii=False)}",
        f"Constraints: {json.dumps(brief['constraints'], ensure_ascii=False)}",
        f"Excluded approaches: {json.dumps(brief['excluded_paths'], ensure_ascii=False)}",
        f"Acceptance: {json.dumps(brief['acceptance'], ensure_ascii=False)}",
    ]
    return "\n".join(lines) + "\n"


def sanitized_environment(execution_token: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in SENSITIVE_LANE_ENV}
    try:
        depth = int(os.environ.get("ARRANGE_DEPTH", "0"))
    except ValueError as exc:
        raise ArrangeError("ARRANGE_DEPTH must be an integer") from exc
    if depth >= 1:
        raise ArrangeError("recursive delegation blocked: ARRANGE_DEPTH is already >= 1")
    env["ARRANGE_DEPTH"] = str(depth + 1)
    env["ARRANGE_EXECUTION"] = execution_token
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def command_for(
    expert: dict[str, Any],
    resume_id: str | None = None,
    schema_path: Path | None = None,
    max_budget_usd: float | None = None,
    mutation_allowed: bool = False,
) -> list[str]:
    adapter = expert["adapter"]
    if adapter == "command":
        if resume_id is not None:
            raise ArrangeError("command adapter does not support workflow resume")
        command = expert.get("command")
        if not isinstance(command, list) or not command or not all(isinstance(item, str) for item in command):
            raise ArrangeError("command expert requires a non-empty string array")
        return command
    if adapter == "lane":
        lane = expert.get("lane")
        if not isinstance(lane, int) or lane < 0:
            raise ArrangeError("lane expert requires a non-negative integer lane")
        command = [
            "c",
            str(lane),
            "--bare",
            "--disable-slash-commands",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
        ]
        if resume_id is not None:
            command.extend(["--resume", resume_id])
        command.extend([
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--json-schema",
            json.dumps(RESULT_SCHEMA, separators=(",", ":")),
        ])
        if max_budget_usd is not None:
            command.extend(["--max-budget-usd", str(max_budget_usd)])
        return command
    if adapter == "claude":
        command = ["claude"]
        if resume_id is not None:
            command.extend(["--resume", resume_id])
        command.extend(
            [
                "-p",
                "--output-format",
                "stream-json",
                "--verbose",
                "--json-schema",
                json.dumps(RESULT_SCHEMA, separators=(",", ":")),
            ]
        )
        if max_budget_usd is not None:
            command.extend(["--max-budget-usd", str(max_budget_usd)])
        return command
    if adapter == "codex":
        if schema_path is None:
            raise ArrangeError("codex adapter requires a schema path")
        model = expert.get("model")
        reasoning_effort = expert.get("reasoning_effort", "low")
        if not isinstance(model, str) or not model:
            raise ArrangeError("codex expert requires an explicit model")
        if reasoning_effort not in {"low", "medium", "high"}:
            raise ArrangeError("codex expert reasoning_effort must be low, medium, or high")
        lean_options = [
            "--ignore-user-config",
            "--ignore-rules",
            "--sandbox",
            "workspace-write" if mutation_allowed else "read-only",
            "-m",
            model,
            "-c",
            f'model_reasoning_effort="{reasoning_effort}"',
        ]
        if resume_id is None:
            return [
                "codex",
                "exec",
                "--skip-git-repo-check",
                "--json",
                *lean_options,
                "--output-schema",
                str(schema_path),
                "-",
            ]
        return [
            "codex",
            "exec",
            "resume",
            resume_id,
            "--skip-git-repo-check",
            "--json",
            *lean_options,
            "--output-schema",
            str(schema_path),
            "-",
        ]
    raise ArrangeError(f"unsupported adapter: {adapter}")


def event_usage(event: dict[str, Any]) -> dict[str, Any] | None:
    model_usage = event.get("modelUsage")
    if isinstance(model_usage, dict) and model_usage:
        entries = [entry for entry in model_usage.values() if isinstance(entry, dict)]
        usage: dict[str, Any] = {
            "input_tokens": sum(entry.get("inputTokens", 0) for entry in entries),
            "cache_creation_input_tokens": sum(
                entry.get("cacheCreationInputTokens", 0) for entry in entries
            ),
            "cache_read_input_tokens": sum(
                entry.get("cacheReadInputTokens", 0) for entry in entries
            ),
            "output_tokens": sum(entry.get("outputTokens", 0) for entry in entries),
        }
        cost = event.get("total_cost_usd")
        if isinstance(cost, (int, float)):
            usage["total_cost_usd"] = cost
        return usage
    raw_usage = event.get("usage")
    if not isinstance(raw_usage, dict):
        return None
    usage = raw_usage
    if isinstance(event.get("total_cost_usd"), (int, float)):
        usage = {**usage, "total_cost_usd": event["total_cost_usd"]}
    return usage


def parse_stream(
    stdout: str, *, allow_lane_preamble: bool = False
) -> tuple[dict[str, Any], str | None, dict[str, Any]]:
    structured: dict[str, Any] | None = None
    session_id: str | None = None
    usage: dict[str, Any] = {}
    jsonl_started = False
    for line_number, line in enumerate(stdout.splitlines(), start=1):
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            normalized = ANSI_ESCAPE.sub("", line).strip()
            if (
                allow_lane_preamble
                and not jsonl_started
                and (not normalized or normalized.startswith(LANE_PREAMBLE_PREFIXES))
            ):
                continue
            raise ArrangeError(f"executor emitted invalid JSONL at line {line_number}: {exc}") from exc
        if not isinstance(event, dict):
            continue
        jsonl_started = True
        candidate = event.get("session_id") or event.get("thread_id")
        if isinstance(candidate, str):
            session_id = candidate
        observed_usage = event_usage(event)
        if observed_usage is not None:
            usage = observed_usage
        if isinstance(event.get("structured_output"), dict):
            structured = event["structured_output"]
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
            try:
                codex_result = json.loads(item["text"])
            except json.JSONDecodeError:
                codex_result = None
            if isinstance(codex_result, dict):
                structured = codex_result
    if structured is None:
        raise ArrangeError("executor completed without structured_output")
    require_fields(structured, ("status", "summary", "changed_files", "verification"), "result")
    return structured, session_id, usage


def usage_from_stream(stdout: str) -> dict[str, Any]:
    """Recover observable usage even when an executor terminates unsuccessfully."""
    usage: dict[str, Any] = {}
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        observed_usage = event_usage(event)
        if observed_usage is not None:
            usage = observed_usage
    return usage


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            written = os.write(descriptor, payload)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError as exc:
        raise ArrangeError(f"decision log write failed: {exc}") from exc
    if written != len(payload):
        raise ArrangeError("decision log write failed: incomplete append")


def consecutive_failures(path: Path, fingerprint: str) -> int:
    if not path.exists():
        return 0
    try:
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    except (OSError, json.JSONDecodeError) as exc:
        raise ArrangeError(f"cannot read decision log {path}: {exc}") from exc
    count = 0
    for record in reversed(records):
        if record.get("task_fingerprint") != fingerprint:
            continue
        if record.get("outcome", {}).get("status") != "failed":
            break
        count += 1
    return count


def git_workspace_snapshot(cwd: Path) -> GitWorkspaceSnapshot:
    probe = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=False,
    )
    if probe.returncode != 0:
        raise ArrangeError("mutating delegation requires a Git worktree for write-boundary evidence")
    root = Path(probe.stdout.strip()).resolve()
    head_probe = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=root,
        text=True,
        capture_output=True,
        check=False,
    )
    head = head_probe.stdout.strip() if head_probe.returncode == 0 else None
    index_probe = subprocess.run(
        ["git", "ls-files", "--stage", "-z"],
        cwd=root,
        capture_output=True,
        check=False,
    )
    if index_probe.returncode != 0:
        raise ArrangeError(
            f"cannot inspect Git index: {index_probe.stderr.decode(errors='replace').strip()}"
        )
    status = subprocess.run(
        ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd=root,
        capture_output=True,
        check=False,
    )
    if status.returncode != 0:
        raise ArrangeError(f"cannot inspect Git worktree: {status.stderr.decode(errors='replace').strip()}")
    entries = status.stdout.decode(errors="surrogateescape").split("\0")
    paths: list[str] = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        if not entry:
            index += 1
            continue
        code = entry[:2]
        paths.append(entry[3:])
        if "R" in code or "C" in code:
            index += 1
            if index < len(entries) and entries[index]:
                paths.append(entries[index])
        index += 1
    snapshot: dict[str, str] = {}
    for relative in paths:
        path = root / relative
        if path.is_symlink():
            value = f"symlink:{os.readlink(path)}".encode()
        elif path.is_file():
            value = path.read_bytes()
        elif path.exists():
            value = b"<directory>"
        else:
            value = b"<missing>"
        snapshot[relative] = hashlib.sha256(value).hexdigest()
    return GitWorkspaceSnapshot(
        root=root,
        head=head,
        index_hash=hashlib.sha256(index_probe.stdout).hexdigest(),
        files=snapshot,
    )


def changed_paths(before: dict[str, str], after: dict[str, str]) -> list[str]:
    return sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))


def committed_paths(before: GitWorkspaceSnapshot, after: GitWorkspaceSnapshot) -> list[str]:
    if before.root != after.root:
        raise ArrangeError("Git worktree root changed during delegation")
    if before.head is None or after.head is None or before.head == after.head:
        return []
    diff = subprocess.run(
        ["git", "diff", "--name-only", "-z", before.head, after.head, "--"],
        cwd=before.root,
        capture_output=True,
        check=False,
    )
    if diff.returncode != 0:
        raise ArrangeError(f"cannot inspect committed changes: {diff.stderr.decode(errors='replace').strip()}")
    return sorted(
        path
        for path in diff.stdout.decode(errors="surrogateescape").split("\0")
        if path
    )


def normalize_claimed_paths(cwd: Path, root: Path, claimed_files: list[Any]) -> set[str]:
    resolved_cwd = cwd.resolve()
    try:
        resolved_cwd.relative_to(root)
    except ValueError as exc:
        raise ArrangeError(f"delegation cwd is outside Git worktree: {resolved_cwd}") from exc
    normalized: set[str] = set()
    for value in claimed_files:
        relative = Path(str(value))
        if relative.is_absolute():
            raise ArrangeError(f"claimed file must be relative to --cwd: {value}")
        resolved = (resolved_cwd / relative).resolve()
        try:
            resolved.relative_to(resolved_cwd)
            root_relative = resolved.relative_to(root)
        except ValueError as exc:
            raise ArrangeError(f"claimed file escapes --cwd or Git worktree: {value}") from exc
        normalized.add(root_relative.as_posix())
    return normalized


def acquire_claim_locks(runs_dir: Path, cwd: Path, claimed_files: list[Any]) -> list[int]:
    lock_dir = runs_dir / ".locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    identities = sorted({str((cwd / str(path)).resolve()) for path in claimed_files})
    descriptors: list[int] = []
    try:
        for identity in identities:
            name = hashlib.sha256(identity.encode()).hexdigest() + ".lock"
            descriptor = os.open(lock_dir / name, os.O_WRONLY | os.O_CREAT, 0o600)
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            descriptors.append(descriptor)
    except BaseException:
        release_claim_locks(descriptors)
        raise
    return descriptors


def release_claim_locks(descriptors: list[int]) -> None:
    for descriptor in reversed(descriptors):
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def workflow_state_path(runs_dir: Path, workflow_id: str) -> Path:
    name = hashlib.sha256(workflow_id.encode()).hexdigest() + ".json"
    return runs_dir / ".workflows" / name


def load_resume_id(runs_dir: Path, workflow_id: str, expert_id: str) -> str:
    path = workflow_state_path(runs_dir, workflow_id)
    if not path.exists():
        raise ArrangeError(f"no saved session for workflow: {workflow_id}")
    state = read_json(path)
    if state.get("expert_id") != expert_id:
        raise ArrangeError(
            f"workflow {workflow_id} is pinned to expert {state.get('expert_id')}, not {expert_id}"
        )
    session_id = state.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        raise ArrangeError(f"workflow {workflow_id} has no resumable session id")
    return session_id


def save_workflow_state(runs_dir: Path, workflow_id: str, expert_id: str, session_id: str) -> None:
    path = workflow_state_path(runs_dir, workflow_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    payload = {
        "schema_version": 1,
        "workflow_id": workflow_id,
        "expert_id": expert_id,
        "session_id": session_id,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        raise ArrangeError(f"workflow state write failed: {exc}") from exc


def run(args: argparse.Namespace) -> dict[str, Any]:
    brief = load_brief(args.brief)
    expert = load_expert(resolve_registry(args.registry), args.expert)
    prompt = build_prompt(brief)
    resume_id = (
        load_resume_id(args.runs_dir, brief["workflow_id"], expert["id"])
        if args.resume
        else None
    )
    run_id = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{uuid.uuid4().hex[:10]}"
    turn_id = getattr(args, "turn_id", None)
    run_dir = args.runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    schema_path = (run_dir / "result-schema.json").resolve()
    schema_path.write_text(json.dumps(RESULT_SCHEMA, indent=2) + "\n", encoding="utf-8")
    command = command_for(
        expert,
        resume_id,
        schema_path,
        args.max_budget_usd,
        mutation_allowed=brief["mutation_allowed"],
    )
    transcript_path = run_dir / "transcript.jsonl"
    stderr_path = run_dir / "stderr.log"
    decision_log_path = args.runs_dir / "decisions.jsonl"
    fingerprint = hashlib.sha256(
        json.dumps(brief, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    if consecutive_failures(decision_log_path, fingerprint) >= 2:
        raise ArrangeError("delegation circuit open: this task fingerprint failed twice consecutively")
    before_workspace = git_workspace_snapshot(args.cwd) if brief["mutation_allowed"] else None
    if before_workspace is not None:
        declared_paths = normalize_claimed_paths(
            args.cwd, before_workspace.root, brief["claimed_files"]
        )
        claim_locks = acquire_claim_locks(
            args.runs_dir, before_workspace.root, list(declared_paths)
        )
    else:
        declared_paths = {str(Path(path)) for path in brief["claimed_files"]}
        claim_locks = acquire_claim_locks(args.runs_dir, args.cwd, brief["claimed_files"])
    started = time.time()
    if turn_id is not None:
        from arrange.control import mark_turn_execution_attempt

        mark_turn_execution_attempt(turn_id=turn_id, expert=expert["id"], run_id=run_id)
    from arrange.control import register_execution

    execution_token = register_execution(
        run_id=run_id, cwd=args.cwd, guard_dir=args.runs_dir / ".execution-guards"
    )
    try:
        completed = subprocess.run(
            command,
            input=prompt,
            cwd=args.cwd,
            env=sanitized_environment(execution_token),
            text=True,
            capture_output=True,
            timeout=args.timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode(errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        transcript_path.write_text(stdout, encoding="utf-8")
        stderr_path.write_text(stderr, encoding="utf-8")
        duration_ms = round((time.time() - started) * 1000)
        append_jsonl(
            decision_log_path,
            {
                "schema_version": 1,
                "run_id": run_id,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "task_id": brief["task_id"],
                "task_fingerprint": fingerprint,
                "workflow_id": brief["workflow_id"],
                "coupling": brief["coupling"],
                "expert_id": expert["id"],
                "decision_basis": expert.get("strengths", []),
                "cost": {"tier": expert["cost_tier"], "usage": {}, "duration_ms": duration_ms},
                "outcome": {
                    "status": "failed",
                    "summary": f"executor timed out after {args.timeout} seconds",
                    "changed_files": [],
                    "verification": [],
                    "failure_stage": "timeout",
                    "error": str(exc),
                },
                "session_id": None,
                "transcript_path": str(transcript_path.resolve()),
                "stderr_path": str(stderr_path.resolve()),
            },
        )
        release_claim_locks(claim_locks)
        raise ArrangeError(f"executor timed out after {args.timeout} seconds") from exc
    transcript_path.write_text(completed.stdout, encoding="utf-8")
    stderr_path.write_text(completed.stderr, encoding="utf-8")
    duration_ms = round((time.time() - started) * 1000)
    if completed.returncode != 0:
        failure_usage = usage_from_stream(completed.stdout)
        failure = {
            "schema_version": 1,
            "run_id": run_id,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "task_id": brief["task_id"],
            "task_fingerprint": fingerprint,
            "workflow_id": brief["workflow_id"],
            "coupling": brief["coupling"],
            "expert_id": expert["id"],
            "decision_basis": expert.get("strengths", []),
            "cost": {
                "tier": expert["cost_tier"],
                "usage": failure_usage,
                "duration_ms": duration_ms,
            },
            "outcome": {
                "status": "failed",
                "summary": f"executor exited with {completed.returncode}",
                "changed_files": [],
                "verification": [],
                "failure_stage": "executor",
                "error": completed.stderr.rstrip(),
            },
            "session_id": None,
            "transcript_path": str(transcript_path.resolve()),
            "stderr_path": str(stderr_path.resolve()),
        }
        append_jsonl(decision_log_path, failure)
        release_claim_locks(claim_locks)
        raise ArrangeError(
            f"executor exited with {completed.returncode}; stderr preserved at {stderr_path}"
        )
    try:
        structured, session_id, usage = parse_stream(
            completed.stdout, allow_lane_preamble=expert["adapter"] == "lane"
        )
    except ArrangeError as exc:
        append_jsonl(
            decision_log_path,
            {
                "schema_version": 1,
                "run_id": run_id,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "task_id": brief["task_id"],
                "task_fingerprint": fingerprint,
                "workflow_id": brief["workflow_id"],
                "coupling": brief["coupling"],
                "expert_id": expert["id"],
                "decision_basis": expert.get("strengths", []),
                "cost": {"tier": expert["cost_tier"], "usage": {}, "duration_ms": duration_ms},
                "outcome": {
                    "status": "failed",
                    "summary": "executor protocol could not be parsed",
                    "changed_files": [],
                    "verification": [],
                    "failure_stage": "protocol_parse",
                    "error": str(exc),
                },
                "session_id": None,
                "transcript_path": str(transcript_path.resolve()),
                "stderr_path": str(stderr_path.resolve()),
            },
        )
        release_claim_locks(claim_locks)
        raise
    actual_changed: list[str] = []
    if brief["mutation_allowed"]:
        assert before_workspace is not None
        after_workspace = git_workspace_snapshot(args.cwd)
        actual_changed = sorted(
            set(changed_paths(before_workspace.files, after_workspace.files))
            | set(committed_paths(before_workspace, after_workspace))
        )
        git_metadata_changed = (
            before_workspace.head != after_workspace.head
            or before_workspace.index_hash != after_workspace.index_hash
        )
        undeclared = sorted(set(actual_changed) - declared_paths)
        if undeclared or git_metadata_changed:
            boundary_errors = []
            if undeclared:
                boundary_errors.append(f"undeclared files: {', '.join(undeclared)}")
            if git_metadata_changed:
                boundary_errors.append("Git HEAD or index changed")
            boundary_error = "; ".join(boundary_errors)
            failure_outcome = {
                "status": "failed",
                "summary": f"executor crossed the write boundary: {boundary_error}",
                "changed_files": actual_changed,
                "verification": structured.get("verification", []),
                "failure_stage": "write_boundary",
                "error": boundary_error,
            }
            append_jsonl(
                decision_log_path,
                {
                    "schema_version": 1,
                    "run_id": run_id,
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "task_id": brief["task_id"],
                    "task_fingerprint": fingerprint,
                    "workflow_id": brief["workflow_id"],
                    "coupling": brief["coupling"],
                    "expert_id": expert["id"],
                    "decision_basis": expert.get("strengths", []),
                    "cost": {"tier": expert["cost_tier"], "usage": usage, "duration_ms": duration_ms},
                    "outcome": failure_outcome,
                    "session_id": session_id,
                    "transcript_path": str(transcript_path.resolve()),
                    "stderr_path": str(stderr_path.resolve()),
                },
            )
            release_claim_locks(claim_locks)
            raise ArrangeError(f"executor crossed the write boundary: {boundary_error}")
        structured["changed_files"] = actual_changed
    reported_failure = structured["status"] == "failed"
    if reported_failure:
        structured["failure_stage"] = "reported_result"
    record = {
        "schema_version": 1,
        "run_id": run_id,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "task_id": brief["task_id"],
        "task_fingerprint": fingerprint,
        "workflow_id": brief["workflow_id"],
        "coupling": brief["coupling"],
        "expert_id": expert["id"],
        "decision_basis": expert.get("strengths", []),
        "cost": {"tier": expert["cost_tier"], "usage": usage, "duration_ms": duration_ms},
        "outcome": structured,
        "session_id": session_id,
        "transcript_path": str(transcript_path.resolve()),
        "stderr_path": str(stderr_path.resolve()),
    }
    append_jsonl(decision_log_path, record)
    if reported_failure:
        release_claim_locks(claim_locks)
        raise ArrangeError(structured["summary"])
    if session_id is not None:
        save_workflow_state(args.runs_dir, brief["workflow_id"], expert["id"], session_id)
    release_claim_locks(claim_locks)
    return {
        "run_id": run_id,
        **structured,
        "session_id": session_id,
        "transcript_path": str(transcript_path.resolve()),
        "decision_log_path": str(decision_log_path.resolve()),
    }


def list_experts(args: argparse.Namespace) -> dict[str, Any]:
    registry = read_json(resolve_registry(args.registry))
    require_fields(registry, ("version", "experts"), "registry")
    safe_fields = ("id", "adapter", "lane", "strengths", "cost_tier")
    experts = []
    for expert in registry["experts"]:
        if not isinstance(expert, dict):
            raise ArrangeError("registry expert entries must be objects")
        experts.append({field: expert[field] for field in safe_fields if field in expert})
    return {"experts": experts}


def record_decision(args: argparse.Namespace) -> dict[str, Any]:
    brief = load_brief(args.brief, allow_high=True)
    fingerprint = hashlib.sha256(
        json.dumps(brief, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    run_id = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{uuid.uuid4().hex[:10]}"
    record = {
        "schema_version": 1,
        "run_id": run_id,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "task_id": brief["task_id"],
        "task_fingerprint": fingerprint,
        "workflow_id": brief["workflow_id"],
        "coupling": brief["coupling"],
        "decision": args.decision,
        "reason": args.reason,
        "expert_id": None,
        "cost": {"tier": None, "usage": {}, "duration_ms": 0},
        "outcome": {
            "status": "not_delegated",
            "summary": args.reason,
            "changed_files": [],
            "verification": [],
        },
    }
    decision_log_path = args.runs_dir / "decisions.jsonl"
    append_jsonl(decision_log_path, record)
    return {"run_id": run_id, "decision_log_path": str(decision_log_path.resolve())}


def prepare_eval(args: argparse.Namespace) -> dict[str, Any]:
    definition = read_json(args.tasks)
    require_fields(definition, ("version", "repetitions", "tasks"), "eval task set")
    repetitions = definition["repetitions"]
    tasks = definition["tasks"]
    if not isinstance(repetitions, int) or repetitions < 3:
        raise ArrangeError("eval task set requires at least 3 repetitions")
    if not isinstance(tasks, list) or len(tasks) < 10:
        raise ArrangeError("eval task set requires at least 10 tasks")
    required = (
        "id",
        "mode",
        "coupling",
        "prompt",
        "fixture",
        "acceptance_command",
        "budget_usd",
        "arms",
    )
    seen_ids: set[str] = set()
    couplings: set[str] = set()
    rng = random.Random(args.seed)
    public_runs: list[dict[str, Any]] = []
    key_runs: list[dict[str, Any]] = []
    for task in tasks:
        if not isinstance(task, dict):
            raise ArrangeError("eval tasks must be objects")
        require_fields(task, required, f"eval task {task.get('id', '<unknown>')}")
        if task["id"] in seen_ids:
            raise ArrangeError(f"duplicate eval task id: {task['id']}")
        seen_ids.add(task["id"])
        couplings.add(task["coupling"])
        if task["coupling"] not in {"low", "medium", "high"}:
            raise ArrangeError(f"invalid coupling in eval task {task['id']}")
        budget_usd = task["budget_usd"]
        if budget_usd is not None and (
            not isinstance(budget_usd, (int, float)) or budget_usd <= 0
        ):
            raise ArrangeError(f"eval task {task['id']} budget_usd must be null or positive")
        if not isinstance(task["acceptance_command"], str) or not task["acceptance_command"].strip():
            raise ArrangeError(f"eval task {task['id']} requires an acceptance command")
        if not isinstance(task["arms"], list):
            raise ArrangeError(f"eval task {task['id']} arms must be a list")
        if task["coupling"] == "high":
            if task["arms"] != ["self"]:
                raise ArrangeError(f"high-coupling eval task {task['id']} must use the self arm")
            task_repetitions = 1
        else:
            if len(task["arms"]) < 2:
                raise ArrangeError(f"eval task {task['id']} requires at least two arms")
            task_repetitions = repetitions
        for repetition in range(1, task_repetitions + 1):
            shuffled_arms = list(task["arms"])
            rng.shuffle(shuffled_arms)
            for index, arm in enumerate(shuffled_arms):
                run_id = f"{task['id']}-r{repetition}-{chr(65 + index)}"
                public_runs.append(
                    {
                        "run_id": run_id,
                        "task_id": task["id"],
                        "variant": chr(65 + index),
                        "prompt": task["prompt"],
                        "fixture": task["fixture"],
                        "acceptance_command": task["acceptance_command"],
                        "budget_usd": task["budget_usd"],
                    }
                )
                key_runs.append({"run_id": run_id, "task_id": task["id"], "arm": arm})
    if couplings != {"low", "medium", "high"}:
        raise ArrangeError("eval task set must cover low, medium, and high coupling")
    args.output.mkdir(parents=True, exist_ok=True)
    public = {
        "schema_version": 1,
        "seed": args.seed,
        "judge_visibility": "final artifact and acceptance result only",
        "runs": public_runs,
    }
    key = {"schema_version": 1, "seed": args.seed, "runs": key_runs}
    (args.output / "blind-plan.json").write_text(
        json.dumps(public, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    key_path = args.output / "arm-key.json"
    key_path.write_text(json.dumps(key, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    key_path.chmod(0o600)
    return {
        "tasks": len(tasks),
        "runs": len(public_runs),
        "blind_plan": str((args.output / "blind-plan.json").resolve()),
        "arm_key": str(key_path.resolve()),
    }


def usage_tokens(usage: dict[str, Any]) -> int:
    fields = (
        "input_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
        "output_tokens",
    )
    return sum(value for field in fields if isinstance((value := usage.get(field)), int))


def initialize_fixture_workspace(fixture: Path, workspace: Path) -> None:
    if not fixture.is_dir():
        raise ArrangeError(f"eval fixture does not exist: {fixture}")
    shutil.copytree(
        fixture,
        workspace,
        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc"),
    )
    for command in (["git", "init", "-q"], ["git", "add", "."]):
        completed = subprocess.run(command, cwd=workspace, text=True, capture_output=True, check=False)
        if completed.returncode != 0:
            raise ArrangeError(f"cannot initialize eval fixture: {completed.stderr.strip()}")


def calibrate_eval(args: argparse.Namespace) -> dict[str, Any]:
    definition = read_json(args.tasks)
    require_fields(definition, ("version", "tasks"), "eval task set")
    tasks = definition["tasks"]
    if not isinstance(tasks, list):
        raise ArrangeError("eval tasks must be a list")
    selected_ids = set(args.task)
    selected = [task for task in tasks if isinstance(task, dict) and task.get("id") in selected_ids]
    missing = sorted(selected_ids - {task["id"] for task in selected})
    if missing:
        raise ArrangeError(f"unknown calibration tasks: {', '.join(missing)}")
    if args.output.exists():
        raise ArrangeError(f"calibration output already exists: {args.output}")
    args.output.mkdir(parents=True)
    rng = random.Random(args.seed)
    requested_arms = set(args.arm or ())
    run_specs: list[tuple[dict[str, Any], str, str]] = []
    arm_key: list[dict[str, str]] = []
    for task in selected:
        require_fields(
            task,
            (
                "id",
                "coupling",
                "prompt",
                "fixture",
                "claimed_files",
                "acceptance_command",
                "budget_usd",
                "expected_expert",
                "arms",
            ),
            f"eval task {task.get('id', '<unknown>')}",
        )
        arms = list(task["arms"])
        budget_usd = task["budget_usd"]
        if budget_usd is not None and (
            not isinstance(budget_usd, (int, float)) or budget_usd <= 0
        ):
            raise ArrangeError(f"calibration task {task['id']} budget_usd must be null or positive")
        if task["coupling"] == "high":
            if arms != ["self"] or task["expected_expert"] != "self":
                raise ArrangeError(f"high-coupling task {task['id']} must use the self arm")
        elif len(arms) != 2 or len(set(arms)) != 2:
            raise ArrangeError(f"calibration task {task['id']} requires two distinct executor arms")
        if task["coupling"] != "high":
            for expert_id in arms:
                expert = load_expert(args.registry, expert_id)
                if expert["adapter"] != "lane":
                    raise ArrangeError(f"calibration arm {expert_id} must use the lane adapter")
        rng.shuffle(arms)
        for index, arm in enumerate(arms):
            if requested_arms and arm not in requested_arms:
                continue
            run_id = f"{task['id']}-r1-{chr(65 + index)}"
            run_specs.append((task, arm, run_id))
            arm_key.append({"run_id": run_id, "task_id": task["id"], "arm": arm})
    key_path = args.output / "arm-key.json"
    key_path.write_text(
        json.dumps({"schema_version": 1, "seed": args.seed, "runs": arm_key}, indent=2) + "\n",
        encoding="utf-8",
    )
    key_path.chmod(0o600)
    results: list[dict[str, Any]] = []
    total_tokens = 0
    observable_cost = 0.0
    stop_reason: str | None = None
    for task, arm, run_id in run_specs:
        if total_tokens >= args.max_total_tokens:
            stop_reason = (
                f"calibration token budget exhausted before {run_id}: {total_tokens} >= {args.max_total_tokens}"
            )
            break
        run_dir = args.output / "runs" / run_id
        run_dir.mkdir(parents=True)
        workspace = run_dir / "workspace"
        fixture = Path(task["fixture"])
        if not fixture.is_absolute():
            fixture = args.tasks.parent / fixture
        initialize_fixture_workspace(fixture, workspace)
        brief = {
            "version": 1,
            "task_id": task["id"],
            "workflow_id": run_id,
            "goal": task["prompt"],
            "file_pointers": sorted(
                str(path.relative_to(workspace))
                for path in workspace.rglob("*")
                if path.is_file() and ".git" not in path.parts
            ),
            "claimed_files": task["claimed_files"],
            "constraints": [
                "work only inside the isolated fixture",
                "do not delegate",
                f"run acceptance command before reporting: {task['acceptance_command']}",
            ],
            "excluded_paths": ["do not change files outside claimed_files"],
            "acceptance": [task["acceptance_command"]],
            "coupling": task["coupling"],
            "mutation_allowed": True,
        }
        brief_path = run_dir / "brief.json"
        brief_path.write_text(json.dumps(brief, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        model_result: dict[str, Any]
        try:
            if arm == "self":
                decision = {
                    "decision": "self",
                    "reason": "high coupling requires implicit context to stay in the main session",
                }
                (workspace / "decision.json").write_text(
                    json.dumps(decision, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                model_result = {
                    "status": "success",
                    "summary": decision["reason"],
                    "changed_files": ["decision.json"],
                    "verification": [task["acceptance_command"]],
                    "usage": {},
                    "duration_ms": 0,
                }
            else:
                delegated_args = argparse.Namespace(
                    brief=brief_path,
                    registry=args.registry,
                    expert=arm,
                    runs_dir=run_dir / "executor",
                    cwd=workspace,
                    timeout=args.timeout,
                    max_budget_usd=float(budget_usd) if budget_usd is not None else None,
                    resume=False,
                )
                returned = run(delegated_args)
                record = json.loads(
                    (delegated_args.runs_dir / "decisions.jsonl")
                    .read_text(encoding="utf-8")
                    .splitlines()[-1]
                )
                model_result = {
                    **returned,
                    "usage": record["cost"].get("usage", {}),
                    "duration_ms": record["cost"].get("duration_ms", 0),
                }
        except (ArrangeError, subprocess.TimeoutExpired) as exc:
            usage: dict[str, Any] = {}
            duration_ms = 0
            failure_stage = "executor"
            decisions_path = run_dir / "executor" / "decisions.jsonl"
            if decisions_path.exists():
                try:
                    failure_record = json.loads(
                        decisions_path.read_text(encoding="utf-8").splitlines()[-1]
                    )
                    cost_record = failure_record.get("cost", {})
                    if isinstance(cost_record.get("usage"), dict):
                        usage = cost_record["usage"]
                    if isinstance(cost_record.get("duration_ms"), (int, float)):
                        duration_ms = cost_record["duration_ms"]
                    outcome_record = failure_record.get("outcome", {})
                    if isinstance(outcome_record.get("failure_stage"), str):
                        failure_stage = outcome_record["failure_stage"]
                except (OSError, json.JSONDecodeError, IndexError):
                    pass
            model_result = {
                "status": "failed",
                "summary": str(exc),
                "changed_files": [],
                "verification": [],
                "usage": usage,
                "duration_ms": duration_ms,
                "failure_stage": failure_stage,
            }
        acceptance = subprocess.run(
            shlex.split(task["acceptance_command"]),
            cwd=workspace,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            text=True,
            capture_output=True,
            timeout=args.acceptance_timeout,
            check=False,
        )
        (run_dir / "acceptance.stdout").write_text(acceptance.stdout, encoding="utf-8")
        (run_dir / "acceptance.stderr").write_text(acceptance.stderr, encoding="utf-8")
        usage = model_result.get("usage", {})
        tokens = usage_tokens(usage) if isinstance(usage, dict) else 0
        cost = usage.get("total_cost_usd", 0.0) if isinstance(usage, dict) else 0.0
        if not isinstance(cost, (int, float)):
            cost = 0.0
        total_tokens += tokens
        observable_cost += float(cost)
        results.append(
            {
                "run_id": run_id,
                "task_id": task["id"],
                "arm": arm,
                "status": "accepted" if acceptance.returncode == 0 else "failed",
                "executor_status": model_result.get("status", "failed"),
                "model_result": model_result,
                "acceptance": {
                    "command": task["acceptance_command"],
                    "exit_code": acceptance.returncode,
                    "stdout_path": str((run_dir / "acceptance.stdout").resolve()),
                    "stderr_path": str((run_dir / "acceptance.stderr").resolve()),
                },
                "workspace": str(workspace.resolve()),
            }
        )
    report = {
        "schema_version": 1,
        "seed": args.seed,
        "executor_arms": sorted({arm for _, arm, _ in run_specs}),
        "stop_reason": stop_reason,
        "summary": {
            "runs": len(results),
            "accepted": sum(run_result["status"] == "accepted" for run_result in results),
            "deterministic_passed": sum(
                run_result["acceptance"]["exit_code"] == 0 for run_result in results
            ),
            "executor_success": sum(
                run_result["executor_status"] == "success" for run_result in results
            ),
            "total_tokens": total_tokens,
            "observable_cost_usd": round(observable_cost, 6),
        },
        "runs": results,
    }
    report_path = args.output / "calibration-report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {**report["summary"], "report": str(report_path.resolve())}


def configure_project(args: argparse.Namespace) -> dict[str, Any]:
    from arrange.control import set_project_enabled

    return set_project_enabled(args.cwd, args.enabled)


def show_project_status(args: argparse.Namespace) -> dict[str, Any]:
    from arrange.control import project_status

    return project_status(args.cwd)


def decide_turn(args: argparse.Namespace) -> dict[str, Any]:
    from arrange.control import record_turn_decision

    return record_turn_decision(
        turn_id=args.turn_id,
        cwd=args.cwd,
        decision=args.decision,
        reason=args.reason,
        capability=args.capability,
        expert=args.expert,
    )


def run_hook(args: argparse.Namespace) -> dict[str, Any] | None:
    from arrange.hook import hook_main

    try:
        return hook_main(args.host)
    except ArrangeError as exc:
        return {
            "decision": "block",
            "reason": f"ai-arrange Hook 失败并按 fail-closed 阻断：{exc}",
        }


def configure_host_hook(args: argparse.Namespace) -> dict[str, Any]:
    from arrange.install import codex_hook_status, install_codex_hooks, remove_codex_hooks

    if args.host != "codex":
        raise ArrangeError("Claude Code lifecycle hooks are installed by its Plugin manifest")
    if args.hook_action == "install":
        return install_codex_hooks(args.config, args.plugin_root)
    if args.hook_action == "remove":
        return remove_codex_hooks(args.config)
    return codex_hook_status(args.config)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="arrange")
    subparsers = parser.add_subparsers(dest="command", required=True)
    run_parser = subparsers.add_parser("run", help="execute one delegation brief")
    run_parser.add_argument(
        "--registry", type=Path, help="expert registry; defaults to config/experts.json"
    )
    run_parser.add_argument("--brief", type=Path, required=True)
    run_parser.add_argument("--expert", required=True)
    run_parser.add_argument("--turn-id", help="bind this executor attempt to a hook-managed turn")
    run_parser.add_argument("--runs-dir", type=Path, default=Path(".arrange/runs"))
    run_parser.add_argument("--cwd", type=Path, default=Path.cwd())
    run_parser.add_argument("--timeout", type=float, default=1800)
    run_parser.add_argument("--max-budget-usd", type=float)
    run_parser.add_argument("--resume", action="store_true", help="resume this workflow's explicit session id")
    run_parser.set_defaults(handler=run)
    experts_parser = subparsers.add_parser("experts", help="list routing-safe expert metadata")
    experts_parser.add_argument(
        "--registry", type=Path, help="expert registry; defaults to config/experts.json"
    )
    experts_parser.set_defaults(handler=list_experts)
    record_parser = subparsers.add_parser("record", help="record an explicit non-delegation decision")
    record_parser.add_argument("--brief", type=Path, required=True)
    record_parser.add_argument("--decision", choices=("self",), required=True)
    record_parser.add_argument("--reason", required=True)
    record_parser.add_argument("--runs-dir", type=Path, default=Path(".arrange/runs"))
    record_parser.set_defaults(handler=record_decision)
    for command, enabled in (("on", True), ("enable", True), ("off", False), ("disable", False)):
        control_parser = subparsers.add_parser(
            command,
            help=f"{'enable' if enabled else 'disable'} ai-arrange for one project",
        )
        control_parser.add_argument("--cwd", type=Path, default=Path.cwd())
        control_parser.set_defaults(handler=configure_project, enabled=enabled)
    status_parser = subparsers.add_parser("status", help="show ai-arrange state for one project")
    status_parser.add_argument("--cwd", type=Path, default=Path.cwd())
    status_parser.set_defaults(handler=show_project_status)
    turn_parser = subparsers.add_parser("turn", help="manage the current hook-managed turn")
    turn_subparsers = turn_parser.add_subparsers(dest="turn_command", required=True)
    decide_parser = turn_subparsers.add_parser(
        "decide", help="record the current session model's routing decision"
    )
    decide_parser.add_argument("--turn-id", required=True)
    decide_parser.add_argument("--capability", required=True)
    decide_parser.add_argument("--cwd", type=Path, default=Path.cwd())
    decide_parser.add_argument(
        "--decision", choices=("self", "delegate-down", "consult-up"), required=True
    )
    decide_parser.add_argument("--expert")
    decide_parser.add_argument("--reason", required=True)
    decide_parser.set_defaults(handler=decide_turn)
    hook_parser = subparsers.add_parser("hook", help="run the ai-arrange host hook over stdin JSON")
    hook_parser.add_argument("--host", choices=("auto", "claude-code", "codex"), default="auto")
    hook_parser.set_defaults(handler=run_hook)
    hook_config_parser = subparsers.add_parser(
        "hook-config", help="install, inspect, or remove host lifecycle hook registration"
    )
    hook_config_subparsers = hook_config_parser.add_subparsers(
        dest="hook_action", required=True
    )
    for hook_action in ("install", "status", "remove"):
        action_parser = hook_config_subparsers.add_parser(hook_action)
        action_parser.add_argument("--host", choices=("codex",), required=True)
        action_parser.add_argument(
            "--config", type=Path, default=Path.home() / ".codex" / "hooks.json"
        )
        action_parser.add_argument(
            "--plugin-root", type=Path, default=Path(__file__).resolve().parents[1]
        )
        action_parser.set_defaults(handler=configure_host_hook)
    eval_parser = subparsers.add_parser("eval", help="prepare and validate offline evaluation plans")
    eval_subparsers = eval_parser.add_subparsers(dest="eval_command", required=True)
    prepare_parser = eval_subparsers.add_parser("prepare", help="create a randomized blind A/B plan")
    prepare_parser.add_argument("--tasks", type=Path, required=True)
    prepare_parser.add_argument("--output", type=Path, required=True)
    prepare_parser.add_argument("--seed", type=int, required=True)
    prepare_parser.set_defaults(handler=prepare_eval)
    calibrate_parser = eval_subparsers.add_parser(
        "calibrate", help="run a one-repetition cost and protocol calibration"
    )
    calibrate_parser.add_argument("--tasks", type=Path, required=True)
    calibrate_parser.add_argument("--registry", type=Path, required=True)
    calibrate_parser.add_argument("--output", type=Path, required=True)
    calibrate_parser.add_argument("--task", action="append", required=True)
    calibrate_parser.add_argument("--arm", action="append")
    calibrate_parser.add_argument("--max-total-tokens", type=int, required=True)
    calibrate_parser.add_argument("--seed", type=int, required=True)
    calibrate_parser.add_argument("--timeout", type=float, default=600)
    calibrate_parser.add_argument("--acceptance-timeout", type=float, default=120)
    calibrate_parser.set_defaults(handler=calibrate_eval)
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    try:
        result = args.handler(args)
    except (ArrangeError, subprocess.TimeoutExpired) as exc:
        print(f"arrange: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if result is not None:
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
