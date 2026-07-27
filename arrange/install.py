from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from arrange.errors import ArrangeError


EVENTS = ("UserPromptSubmit", "Stop")
HOOK_MARKER = "ai-arrange-hook.sh"


def _read_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"hooks": {}}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ArrangeError(f"cannot read Codex hook config {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ArrangeError(f"Codex hook config must be a JSON object: {path}")
    hooks = value.get("hooks")
    if hooks is None:
        value["hooks"] = {}
    elif not isinstance(hooks, dict):
        raise ArrangeError(f"Codex hook config hooks must be an object: {path}")
    return value


def _is_ai_arrange_entry(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    hooks = entry.get("hooks")
    if not isinstance(hooks, list):
        return False
    return any(
        isinstance(hook, dict)
        and isinstance(hook.get("command"), str)
        and HOOK_MARKER in hook["command"]
        and "--host codex" in hook["command"]
        for hook in hooks
    )


def _write_config(path: Path, value: dict[str, Any]) -> str | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    backup: str | None = None
    if path.exists():
        backup_path = path.with_name(
            f"{path.name}.bak.ai-arrange.{time.strftime('%Y%m%dT%H%M%S', time.localtime())}"
        )
        try:
            shutil.copy2(path, backup_path)
        except OSError as exc:
            raise ArrangeError(f"cannot back up Codex hook config {path}: {exc}") from exc
        backup = str(backup_path)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise ArrangeError(f"cannot write Codex hook config {path}: {exc}") from exc
    return backup


def codex_hook_status(config_path: Path) -> dict[str, Any]:
    config = _read_config(config_path)
    hooks = config["hooks"]
    installed = {
        event: any(_is_ai_arrange_entry(entry) for entry in hooks.get(event, []))
        if isinstance(hooks.get(event, []), list)
        else False
        for event in EVENTS
    }
    return {
        "host": "codex",
        "config_path": str(config_path),
        "installed": all(installed.values()),
        "events": installed,
    }


def install_codex_hooks(config_path: Path, plugin_root: Path) -> dict[str, Any]:
    hook_script = (plugin_root / "hooks" / "ai-arrange-hook.sh").resolve()
    if not hook_script.is_file() or not os.access(hook_script, os.X_OK):
        raise ArrangeError(f"ai-arrange hook script is missing or not executable: {hook_script}")
    config = _read_config(config_path)
    hooks = config["hooks"]
    command = f"{json.dumps(str(hook_script))} --host codex"
    changed = False
    for event in EVENTS:
        entries = hooks.setdefault(event, [])
        if not isinstance(entries, list):
            raise ArrangeError(f"Codex hook event {event} must be an array in {config_path}")
        own_entries = [entry for entry in entries if _is_ai_arrange_entry(entry)]
        if len(own_entries) == 1 and own_entries[0].get("hooks") == [
            {"type": "command", "command": command, "timeout": 10}
        ]:
            continue
        if own_entries:
            entries[:] = [entry for entry in entries if not _is_ai_arrange_entry(entry)]
        entries.append(
            {
                "matcher": "*",
                "hooks": [{"type": "command", "command": command, "timeout": 10}],
            }
        )
        changed = True
    backup = _write_config(config_path, config) if changed else None
    return {**codex_hook_status(config_path), "changed": changed, "backup": backup}


def remove_codex_hooks(config_path: Path) -> dict[str, Any]:
    config = _read_config(config_path)
    hooks = config["hooks"]
    changed = False
    for event in EVENTS:
        entries = hooks.get(event, [])
        if not isinstance(entries, list):
            raise ArrangeError(f"Codex hook event {event} must be an array in {config_path}")
        filtered = [entry for entry in entries if not _is_ai_arrange_entry(entry)]
        if len(filtered) != len(entries):
            hooks[event] = filtered
            changed = True
    backup = _write_config(config_path, config) if changed else None
    return {**codex_hook_status(config_path), "changed": changed, "backup": backup}
