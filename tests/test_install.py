from __future__ import annotations

import json
from pathlib import Path

from arrange.install import codex_hook_status, install_codex_hooks, remove_codex_hooks


ROOT = Path(__file__).resolve().parents[1]


def test_codex_hook_install_is_additive_idempotent_and_removable(tmp_path: Path) -> None:
    config = tmp_path / "hooks.json"
    original_entry = {
        "matcher": "*",
        "hooks": [{"type": "command", "command": "existing-hook"}],
    }
    config.write_text(
        json.dumps({"hooks": {"Stop": [original_entry]}}),
        encoding="utf-8",
    )

    installed = install_codex_hooks(config, ROOT)
    repeated = install_codex_hooks(config, ROOT)

    assert installed["installed"] is True
    assert installed["changed"] is True
    assert installed["backup"] is not None
    assert repeated["changed"] is False
    value = json.loads(config.read_text(encoding="utf-8"))
    assert value["hooks"]["Stop"][0] == original_entry
    assert len(value["hooks"]["Stop"]) == 2
    assert len(value["hooks"]["UserPromptSubmit"]) == 1

    upgraded_root = tmp_path / "upgraded-plugin"
    upgraded_hook = upgraded_root / "hooks" / "ai-arrange-hook.sh"
    upgraded_hook.parent.mkdir(parents=True)
    upgraded_hook.write_text("#!/bin/sh\n", encoding="utf-8")
    upgraded_hook.chmod(0o755)
    upgraded = install_codex_hooks(config, upgraded_root)
    value = json.loads(config.read_text(encoding="utf-8"))

    assert upgraded["changed"] is True
    assert len(value["hooks"]["Stop"]) == 2
    assert str(upgraded_hook.resolve()) in value["hooks"]["Stop"][1]["hooks"][0]["command"]

    removed = remove_codex_hooks(config)
    value = json.loads(config.read_text(encoding="utf-8"))

    assert removed["installed"] is False
    assert removed["changed"] is True
    assert value["hooks"]["Stop"] == [original_entry]
    assert value["hooks"]["UserPromptSubmit"] == []
    assert codex_hook_status(config)["installed"] is False
