from __future__ import annotations

import base64
import fcntl
import hashlib
import hmac
import json
import os
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from arrange.errors import ArrangeError


DECISIONS = {"self", "delegate-down", "consult-up"}


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def config_home() -> Path:
    override = os.environ.get("ARRANGE_CONFIG_HOME")
    if override:
        return Path(override).expanduser().resolve(strict=False)
    return Path.home() / ".config" / "ai-arrange"


def state_home() -> Path:
    override = os.environ.get("ARRANGE_STATE_HOME")
    if override:
        return Path(override).expanduser().resolve(strict=False)
    return Path.home() / ".local" / "state" / "ai-arrange"


def resolve_project(path: Path | str) -> Path:
    candidate = Path(path).expanduser().resolve(strict=False)
    if candidate.is_file():
        candidate = candidate.parent
    if candidate.is_dir():
        probe = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=candidate,
            text=True,
            capture_output=True,
            check=False,
        )
        if probe.returncode == 0 and probe.stdout.strip():
            return Path(probe.stdout.strip()).resolve(strict=False)
    return candidate


def project_id(project: Path | str) -> str:
    resolved = resolve_project(project)
    slug = "".join(character if character.isalnum() or character in "._-" else "-" for character in resolved.name)
    slug = slug.strip("-") or "workspace"
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:16]
    return f"{slug}-{digest}"


def _project_config_path(project: Path | str) -> Path:
    return config_home() / "projects" / f"{project_id(project)}.json"


def _read_project_entry(path: Path, expected_project: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ArrangeError(f"cannot read project config {path}: {exc}") from exc
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise ArrangeError(f"invalid project config schema in {path}")
    stored_project = value.get("project")
    if stored_project != str(expected_project):
        raise ArrangeError(
            f"project config identity mismatch in {path}: expected {expected_project}, got {stored_project}"
        )
    if not isinstance(value.get("enabled"), bool):
        raise ArrangeError(f"project config enabled flag must be boolean in {path}")
    return value


def _atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise ArrangeError(f"cannot write JSON state {path}: {exc}") from exc


def set_project_enabled(cwd: Path | str, enabled: bool) -> dict[str, Any]:
    project = resolve_project(cwd)
    path = _project_config_path(project)
    lock_path = path.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with lock_path.open("a+b") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            _atomic_write_json(
                path,
                {
                    "schema_version": 1,
                    "project": str(project),
                    "enabled": enabled,
                    "updated_at": utc_now(),
                },
            )
    except OSError as exc:
        raise ArrangeError(f"cannot update project config {path}: {exc}") from exc
    return {
        "project": str(project),
        "enabled": enabled,
        "config_path": str(path),
    }


def project_status(cwd: Path | str) -> dict[str, Any]:
    project = resolve_project(cwd)
    for registered in (project, *project.parents):
        path = _project_config_path(registered)
        if not path.exists():
            continue
        entry = _read_project_entry(path, registered)
        return {
            "project": str(project),
            "registered_project": str(registered),
            "enabled": entry["enabled"],
            "updated_at": entry.get("updated_at"),
            "config_path": str(path),
        }
    return {
        "project": str(project),
        "registered_project": None,
        "enabled": False,
        "config_path": None,
    }


def session_key(payload: dict[str, Any]) -> str:
    for field in ("session_id", "thread_id", "transcript_path"):
        value = payload.get(field)
        if isinstance(value, str) and value.strip():
            return f"{field}:{value.strip()}"
    raise ArrangeError("hook payload has no stable session_id, thread_id, or transcript_path")


def _session_path(project: Path, key: str) -> Path:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return state_home() / "projects" / project_id(project) / "sessions" / f"{digest}.json"


def _turn_state_name(turn_id: str) -> str:
    return hashlib.sha256(turn_id.encode("utf-8")).hexdigest()


def _pending_path(turn_id: str) -> Path:
    return state_home() / "pending" / f"{_turn_state_name(turn_id)}.json"


def _receipt_path(turn_id: str) -> Path:
    return state_home() / "receipts" / f"{_turn_state_name(turn_id)}.json"


def _routing_secret() -> bytes:
    path = state_home() / "routing-secret"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a+b") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            if not path.exists():
                temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
                temporary.write_text(uuid.uuid4().hex + uuid.uuid4().hex, encoding="ascii")
                temporary.chmod(0o600)
                os.replace(temporary, path)
            return path.read_bytes()
    except OSError as exc:
        raise ArrangeError(f"cannot read routing secret {path}: {exc}") from exc


def _turn_capability(turn_id: str, session_hash: str) -> str:
    message = f"{turn_id}\0{session_hash}".encode("utf-8")
    return hmac.new(_routing_secret(), message, hashlib.sha256).hexdigest()


def start_turn(project: Path | str, key: str, host_turn_id: str | None = None) -> dict[str, Any]:
    resolved = resolve_project(project)
    turn_id = host_turn_id.strip() if isinstance(host_turn_id, str) and host_turn_id.strip() else uuid.uuid4().hex
    session_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()
    capability = _turn_capability(turn_id, session_hash)
    pending = {
        "schema_version": 1,
        "turn_id": turn_id,
        "project": str(resolved),
        "session_key_hash": session_hash,
        "capability_hash": hashlib.sha256(capability.encode("ascii")).hexdigest(),
        "created_at": utc_now(),
    }
    pending_path = _pending_path(turn_id)
    if pending_path.exists():
        existing = _read_state(pending_path, "pending turn")
        stable_fields = {
            "schema_version",
            "turn_id",
            "project",
            "session_key_hash",
            "capability_hash",
        }
        if {field: existing.get(field) for field in stable_fields} != {
            field: pending.get(field) for field in stable_fields
        }:
            raise ArrangeError(f"turn id already belongs to another pending turn: {turn_id}")
        pending = existing
    else:
        _atomic_write_json(pending_path, pending)
    session_path = _session_path(resolved, key)
    session_lock = session_path.with_suffix(".lock")
    session_lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        with session_lock.open("a+b") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            turn_ids: list[str] = []
            if session_path.exists():
                previous = _read_state(session_path, "session")
                raw_turn_ids = previous.get("turn_ids", [previous.get("turn_id")])
                if not isinstance(raw_turn_ids, list) or not all(
                    isinstance(item, str) and item for item in raw_turn_ids
                ):
                    raise ArrangeError(f"invalid session turn queue in {session_path}")
                turn_ids = raw_turn_ids
            if turn_id not in turn_ids:
                turn_ids.append(turn_id)
            _atomic_write_json(
                session_path,
                {
                    "schema_version": 1,
                    "project": str(resolved),
                    "turn_id": turn_id,
                    "turn_ids": turn_ids,
                    "updated_at": utc_now(),
                },
            )
    except OSError as exc:
        raise ArrangeError(f"cannot update session state {session_path}: {exc}") from exc
    return {**pending, "capability": capability}


def _read_state(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ArrangeError(f"cannot read {label} state {path}: {exc}") from exc
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise ArrangeError(f"invalid {label} state schema in {path}")
    return value


def current_turn(project: Path | str, key: str) -> dict[str, Any] | None:
    path = _session_path(resolve_project(project), key)
    if not path.exists():
        return None
    return _read_state(path, "session")


def reset_session(project: Path | str, key: str) -> None:
    path = _session_path(resolve_project(project), key)
    lock_path = path.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with lock_path.open("a+b") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            path.unlink(missing_ok=True)
    except OSError as exc:
        raise ArrangeError(f"cannot reset session state {path}: {exc}") from exc


def session_turn_ids(project: Path | str, key: str) -> list[str]:
    session = current_turn(project, key)
    if session is None:
        return []
    raw = session.get("turn_ids", [session.get("turn_id")])
    if not isinstance(raw, list) or not all(isinstance(item, str) and item for item in raw):
        raise ArrangeError("current session has an invalid turn queue")
    return raw


def turn_receipt(turn_id: str) -> dict[str, Any] | None:
    path = _receipt_path(turn_id)
    if not path.exists():
        return None
    return _read_state(path, "turn receipt")


def mark_turn_gate_failed(turn_id: str, reason: str) -> None:
    pending_path = _pending_path(turn_id)
    if not pending_path.exists():
        raise ArrangeError(f"cannot mark unknown turn as gate-failed: {turn_id}")
    pending = _read_state(pending_path, "pending turn")
    path = _receipt_path(turn_id)
    lock_path = path.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with lock_path.open("a+b") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            receipt = (
                _read_state(path, "turn receipt")
                if path.exists()
                else {
                    "schema_version": 1,
                    "turn_id": turn_id,
                    "project": pending.get("project"),
                    "session_key_hash": pending.get("session_key_hash"),
                    "decision": "gate-failed",
                    "reason": reason,
                    "expert": None,
                    "decided_at": utc_now(),
                }
            )
            receipt["terminal_gate_failure"] = {
                "reason": reason,
                "recorded_at": utc_now(),
            }
            _atomic_write_json(path, receipt)
    except OSError as exc:
        raise ArrangeError(f"cannot mark turn gate failure {path}: {exc}") from exc


def record_control_turn(
    *, project: Path | str, key: str, action: str, host_turn_id: str | None = None
) -> dict[str, Any]:
    pending = start_turn(project, key, host_turn_id)
    receipt = {
        "schema_version": 1,
        "turn_id": pending["turn_id"],
        "project": pending["project"],
        "session_key_hash": pending["session_key_hash"],
        "decision": "control",
        "reason": f"project control: {action}",
        "expert": None,
        "decided_at": utc_now(),
    }
    path = _receipt_path(pending["turn_id"])
    if path.exists():
        existing = _read_state(path, "turn receipt")
        if existing.get("decision") != "control" or existing.get("reason") != receipt["reason"]:
            raise ArrangeError(f"turn {pending['turn_id']} already has a different receipt")
        return existing
    _atomic_write_json(path, receipt)
    return receipt


def record_turn_decision(
    *,
    turn_id: str,
    cwd: Path | str,
    decision: str,
    reason: str,
    capability: str,
    expert: str | None = None,
) -> dict[str, Any]:
    if decision not in DECISIONS:
        raise ArrangeError(f"turn decision must be one of: {', '.join(sorted(DECISIONS))}")
    if not reason.strip():
        raise ArrangeError("turn decision reason must not be empty")
    if decision == "self" and expert:
        raise ArrangeError("self decision must not select an expert")
    if decision != "self" and not expert:
        raise ArrangeError(f"{decision} decision requires --expert")
    pending_path = _pending_path(turn_id)
    if not pending_path.exists():
        raise ArrangeError(f"unknown or expired turn id: {turn_id}")
    pending = _read_state(pending_path, "pending turn")
    expected_capability_hash = pending.get("capability_hash")
    supplied_capability_hash = hashlib.sha256(capability.encode("utf-8")).hexdigest()
    if not isinstance(expected_capability_hash, str) or not hmac.compare_digest(
        expected_capability_hash, supplied_capability_hash
    ):
        raise ArrangeError(f"invalid routing capability for turn {turn_id}")
    project = resolve_project(cwd)
    expected = Path(str(pending.get("project", ""))).resolve(strict=False)
    try:
        project.relative_to(expected)
    except ValueError as exc:
        raise ArrangeError(f"turn {turn_id} belongs to project {expected}, not {project}") from exc
    receipt = {
        "schema_version": 1,
        "turn_id": turn_id,
        "project": str(expected),
        "session_key_hash": pending.get("session_key_hash"),
        "decision": decision,
        "reason": reason.strip(),
        "expert": expert,
        "decided_at": utc_now(),
    }
    path = _receipt_path(turn_id)
    lock_path = path.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with lock_path.open("a+b") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            if path.exists():
                existing = _read_state(path, "turn receipt")
                receipt_fields = {
                    "schema_version",
                    "turn_id",
                    "project",
                    "session_key_hash",
                    "decision",
                    "reason",
                    "expert",
                }
                comparable = {key: existing.get(key) for key in receipt_fields}
                desired = {key: receipt.get(key) for key in receipt_fields}
                if comparable != desired:
                    raise ArrangeError(f"turn {turn_id} already has a different decision receipt")
                return existing
            _atomic_write_json(path, receipt)
    except OSError as exc:
        raise ArrangeError(f"cannot update turn receipt {path}: {exc}") from exc
    return receipt


def register_execution(
    *, run_id: str, cwd: Path | str, guard_dir: Path | None = None
) -> str:
    secret = uuid.uuid4().hex + uuid.uuid4().hex
    directory = guard_dir or state_home() / "executions"
    path = directory.resolve(strict=False) / f"{hashlib.sha256(secret.encode('ascii')).hexdigest()}.json"
    _atomic_write_json(
        path,
        {
            "schema_version": 1,
            "run_id": run_id,
            "project": str(resolve_project(cwd)),
            "owner_pid": os.getpid(),
            "secret_hash": hashlib.sha256(secret.encode("ascii")).hexdigest(),
            "created_at": utc_now(),
        },
    )
    payload = json.dumps({"path": str(path), "secret": secret}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")


def execution_is_active(token: str, cwd: Path | str) -> bool:
    try:
        decoded = json.loads(base64.urlsafe_b64decode(token.encode("ascii")))
    except (ValueError, UnicodeError, json.JSONDecodeError):
        return False
    if not isinstance(decoded, dict):
        return False
    raw_path = decoded.get("path")
    secret = decoded.get("secret")
    if not isinstance(raw_path, str) or not isinstance(secret, str):
        return False
    path = Path(raw_path).resolve(strict=False)
    if not path.exists():
        return False
    record = _read_state(path, "execution")
    expected_secret_hash = hashlib.sha256(secret.encode("utf-8")).hexdigest()
    if not hmac.compare_digest(str(record.get("secret_hash", "")), expected_secret_hash):
        return False
    if record.get("project") != str(resolve_project(cwd)):
        return False
    pid = record.get("owner_pid")
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def mark_turn_execution_attempt(*, turn_id: str, expert: str, run_id: str) -> dict[str, Any]:
    path = _receipt_path(turn_id)
    if not path.exists():
        raise ArrangeError(f"turn {turn_id} has no routing decision receipt")
    lock_path = path.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with lock_path.open("a+b") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            receipt = _read_state(path, "turn receipt")
            decision = receipt.get("decision")
            if decision == "self":
                raise ArrangeError(f"turn {turn_id} chose self and cannot invoke an executor")
            if receipt.get("expert") != expert:
                raise ArrangeError(
                    f"turn {turn_id} is pinned to expert {receipt.get('expert')}, not {expert}"
                )
            attempts = receipt.get("execution_attempts", [])
            if not isinstance(attempts, list):
                raise ArrangeError(f"turn {turn_id} has invalid execution attempt state")
            if not any(isinstance(item, dict) and item.get("run_id") == run_id for item in attempts):
                attempts.append(
                    {
                        "run_id": run_id,
                        "expert": expert,
                        "attempted_at": utc_now(),
                    }
                )
                receipt["execution_attempts"] = attempts
                _atomic_write_json(path, receipt)
    except OSError as exc:
        raise ArrangeError(f"cannot update turn receipt {path}: {exc}") from exc
    return receipt
