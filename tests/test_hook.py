from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from arrange.control import (
    current_turn,
    mark_turn_execution_attempt,
    record_turn_decision,
    register_execution,
    set_project_enabled,
    start_turn,
    turn_receipt,
)
from arrange.hook import handle_hook


ROOT = Path(__file__).resolve().parents[1]


def configure_homes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ARRANGE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("ARRANGE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("ARRANGE_LAUNCHER", "arrange")


def event(name: str, project: Path, *, prompt: str | None = None) -> dict[str, object]:
    value: dict[str, object] = {
        "hook_event_name": name,
        "cwd": str(project),
        "session_id": "session-1",
        "transcript_path": str(project / "session.jsonl"),
    }
    if prompt is not None:
        value["prompt"] = prompt
    return value


def test_hook_enforces_every_enabled_turn_and_off_restores_normal_logic(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()

    assert handle_hook(event("UserPromptSubmit", project, prompt="普通任务")) is None

    enabled = handle_hook(event("UserPromptSubmit", project, prompt="/arrange on"))
    assert enabled is not None
    assert "从下一个用户 turn 开始" in enabled["hookSpecificOutput"]["additionalContext"]
    control_stop = handle_hook(event("Stop", project))
    assert control_stop is not None
    assert "decision=control" in control_stop["systemMessage"]

    injected = handle_hook(event("UserPromptSubmit", project, prompt="修复测试"))
    assert injected is not None
    context = injected["hookSpecificOutput"]["additionalContext"]
    pending = current_turn(project, "session_id:session-1")
    assert pending is not None
    assert pending["turn_id"] in context
    assert "当前 session 模型" in context
    assert "arrange turn decide" in context
    assert "不得先回答" in context
    assert "不得用路由确认替换" in context

    blocked = handle_hook(event("Stop", project))
    assert blocked is not None
    assert blocked["decision"] == "block"
    assert pending["turn_id"] in blocked["reason"]
    assert "重新完成原始用户请求" in blocked["reason"]

    record_turn_decision(
        turn_id=pending["turn_id"],
        capability=start_turn(project, "session_id:session-1", pending["turn_id"])["capability"],
        cwd=project,
        decision="self",
        reason="the task depends on current session context",
    )
    allowed = handle_hook(event("Stop", project))
    assert allowed is not None
    assert "decision=self" in allowed["systemMessage"]

    disabled = handle_hook(event("UserPromptSubmit", project, prompt="/arrange off"))
    assert disabled is not None
    assert "立即恢复宿主正常逻辑" in disabled["hookSpecificOutput"]["additionalContext"]
    assert handle_hook(event("UserPromptSubmit", project, prompt="下一个普通任务")) is None
    assert handle_hook(event("Stop", project)) is None


def test_claude_namespaced_control_commands_are_hook_managed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()

    enabled = handle_hook(event("UserPromptSubmit", project, prompt="/ai-arrange:on"))
    assert enabled is not None
    assert "从下一个用户 turn 开始" in enabled["hookSpecificOutput"]["additionalContext"]
    assert "decision=control" in handle_hook(event("Stop", project))["systemMessage"]

    status = handle_hook(event("UserPromptSubmit", project, prompt="/ai-arrange:status"))
    assert status is not None
    assert "状态：开启" in status["hookSpecificOutput"]["additionalContext"]
    assert "decision=control" in handle_hook(event("Stop", project))["systemMessage"]

    disabled = handle_hook(event("UserPromptSubmit", project, prompt="/ai-arrange:off"))
    assert disabled is not None
    assert "立即恢复宿主正常逻辑" in disabled["hookSpecificOutput"]["additionalContext"]
    assert handle_hook(event("Stop", project)) is None


def test_each_consecutive_turn_requires_its_own_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    handle_hook(event("UserPromptSubmit", project, prompt="/arrange on"))

    handle_hook(event("UserPromptSubmit", project, prompt="第一轮"))
    first = current_turn(project, "session_id:session-1")
    assert first is not None
    record_turn_decision(
        turn_id=first["turn_id"], cwd=project, decision="self", reason="first turn"
        , capability=start_turn(project, "session_id:session-1", first["turn_id"])["capability"]
    )
    assert "systemMessage" in handle_hook(event("Stop", project))

    status_output = handle_hook(event("UserPromptSubmit", project, prompt="ai-arrange status"))
    assert status_output is not None
    status_stop = handle_hook(event("Stop", project))
    assert "decision=control" in status_stop["systemMessage"]

    handle_hook(event("UserPromptSubmit", project, prompt="第二轮"))
    second = current_turn(project, "session_id:session-1")
    assert second is not None
    assert second["turn_id"] != first["turn_id"]
    blocked = handle_hook(event("Stop", project))
    assert blocked["decision"] == "block"
    assert second["turn_id"] in blocked["reason"]


def test_codex_style_payload_uses_thread_id_for_the_same_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    handle_hook(event("UserPromptSubmit", project, prompt="/arrange on"), host="codex")
    prompt_payload = {
        "hookEventName": "UserPromptSubmit",
        "cwd": str(project),
        "thread_id": "codex-thread-1",
        "user_prompt": "Codex turn",
        "turn_id": "codex-turn-1",
    }

    injected = handle_hook(prompt_payload, host="codex")

    assert injected["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "codex-turn-1" in injected["hookSpecificOutput"]["additionalContext"]
    blocked = handle_hook(
        {
            "hookEventName": "Stop",
            "cwd": str(project),
            "thread_id": "codex-thread-1",
            "turn_id": "wrong-turn",
        },
        host="codex",
    )
    assert blocked["decision"] == "block"
    assert "Stop turn mismatch" in blocked["reason"]


@pytest.mark.parametrize(
    "prompt",
    [
        "/arrange on 然后修复代码",
        "/ai-arrange:on 然后修复代码",
        "/ai-arrange:enable",
    ],
)
def test_control_command_must_be_standalone_and_hook_cli_fails_closed(
    prompt: str,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    payload = event("UserPromptSubmit", project, prompt=prompt)
    env = os.environ.copy()

    completed = subprocess.run(
        [str(ROOT / "scripts" / "arrange"), "hook", "--host", "codex"],
        input=json.dumps(payload, ensure_ascii=False),
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )

    assert completed.returncode == 0
    output = json.loads(completed.stdout)
    assert output["decision"] == "block"
    assert "控制命令必须独占一个 turn" in output["reason"]


def test_delegated_turn_stays_blocked_until_executor_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    handle_hook(event("UserPromptSubmit", project, prompt="/arrange on"))
    handle_hook(event("UserPromptSubmit", project, prompt="执行低耦合任务"))
    pending = current_turn(project, "session_id:session-1")
    assert pending is not None
    record_turn_decision(
        turn_id=pending["turn_id"],
        capability=start_turn(project, "session_id:session-1", pending["turn_id"])["capability"],
        cwd=project,
        decision="delegate-down",
        expert="minimax-executor",
        reason="bounded implementation task",
    )

    blocked = handle_hook(event("Stop", project))
    assert blocked is not None
    assert blocked["decision"] == "block"
    assert "尚未使用 expert=minimax-executor" in blocked["reason"]

    mark_turn_execution_attempt(
        turn_id=pending["turn_id"], expert="minimax-executor", run_id="test-run"
    )
    allowed = handle_hook(event("Stop", project))
    assert allowed is not None
    assert "decision=delegate-down" in allowed["systemMessage"]


def test_hook_managed_run_records_failed_executor_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    failing = tmp_path / "failing.py"
    failing.write_text("raise SystemExit(23)\n", encoding="utf-8")
    registry = tmp_path / "experts.json"
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "experts": [
                    {
                        "id": "failing-executor",
                        "adapter": "command",
                        "command": [sys.executable, str(failing)],
                        "strengths": ["failure-path test"],
                        "cost_tier": "test",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    brief = tmp_path / "brief.json"
    brief.write_text(
        json.dumps(
            {
                "version": 1,
                "task_id": "hook-failure",
                "workflow_id": "hook-failure-workflow",
                "goal": "prove failed executor attempts remain visible",
                "file_pointers": [],
                "claimed_files": [],
                "constraints": [],
                "excluded_paths": [],
                "acceptance": ["failure is preserved"],
                "coupling": "low",
                "mutation_allowed": False,
            }
        ),
        encoding="utf-8",
    )
    handle_hook(event("UserPromptSubmit", project, prompt="/arrange on"))
    handle_hook(event("UserPromptSubmit", project, prompt="委派失败路径"))
    pending = current_turn(project, "session_id:session-1")
    assert pending is not None
    record_turn_decision(
        turn_id=pending["turn_id"],
        capability=start_turn(project, "session_id:session-1", pending["turn_id"])["capability"],
        cwd=project,
        decision="delegate-down",
        expert="failing-executor",
        reason="isolated executor contract test",
    )

    completed = subprocess.run(
        [
            str(ROOT / "scripts" / "arrange"),
            "run",
            "--registry",
            str(registry),
            "--brief",
            str(brief),
            "--expert",
            "failing-executor",
            "--turn-id",
            pending["turn_id"],
            "--cwd",
            str(project),
            "--runs-dir",
            str(tmp_path / "runs"),
        ],
        text=True,
        capture_output=True,
        env=os.environ.copy(),
        check=False,
    )

    assert completed.returncode == 1
    receipt = turn_receipt(pending["turn_id"])
    assert receipt is not None
    assert len(receipt["execution_attempts"]) == 1
    assert handle_hook(event("Stop", project))["systemMessage"].startswith(
        "ai-arrange Stop gate passed"
    )


def test_executor_depth_bypasses_hook_without_state_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    monkeypatch.setenv("ARRANGE_DEPTH", "1")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("ARRANGE_EXECUTION", register_execution(run_id="test", cwd=project))

    assert handle_hook(event("UserPromptSubmit", project, prompt="/arrange on")) is None
    assert not (tmp_path / "config" / "projects").exists()


def test_depth_without_executor_marker_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    monkeypatch.setenv("ARRANGE_DEPTH", "1")
    project = tmp_path / "project"
    project.mkdir()

    completed = subprocess.run(
        [str(ROOT / "scripts" / "arrange"), "hook"],
        input=json.dumps(event("UserPromptSubmit", project, prompt="普通任务")),
        text=True,
        capture_output=True,
        env=os.environ.copy(),
        check=False,
    )

    assert completed.returncode == 0
    output = json.loads(completed.stdout)
    assert output["decision"] == "block"
    assert "ARRANGE_DEPTH is set outside an active arrange executor" in output["reason"]


def test_unresolved_earlier_turn_cannot_be_hidden_by_a_later_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    handle_hook(event("UserPromptSubmit", project, prompt="/arrange on"))
    first = start_turn(project, "session_id:session-1")
    second = start_turn(project, "session_id:session-1")
    record_turn_decision(
        turn_id=second["turn_id"],
        capability=second["capability"],
        cwd=project,
        decision="self",
        reason="second turn only",
    )

    blocked = handle_hook(event("Stop", project))

    assert blocked["decision"] == "block"
    assert first["turn_id"] in blocked["reason"]


def test_reentrant_stop_exposes_gate_failure_and_terminates_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    handle_hook(event("UserPromptSubmit", project, prompt="/arrange on"))
    handle_hook(event("UserPromptSubmit", project, prompt="missing decision"))
    payload = event("Stop", project)
    payload["stop_hook_active"] = True

    output = handle_hook(payload)

    assert "termination is allowed" in output["systemMessage"]
    assert "Routing failure" in output["systemMessage"]


def test_reentrant_stop_without_user_prompt_state_terminates_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    set_project_enabled(project, True)

    first = handle_hook(event("Stop", project))
    assert first["decision"] == "block"

    payload = event("Stop", project)
    payload["stop_hook_active"] = True
    repeated = handle_hook(payload)

    assert "termination is allowed" in repeated["systemMessage"]
    assert "没有 UserPromptSubmit turn 状态" in repeated["systemMessage"]


def test_reentrant_stop_with_turn_mismatch_terminates_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    handle_hook(event("UserPromptSubmit", project, prompt="/arrange on"))

    payload = event("Stop", project)
    payload["turn_id"] = "wrong-turn"
    payload["stop_hook_active"] = True
    repeated = handle_hook(payload)

    assert "termination is allowed" in repeated["systemMessage"]
    assert "Stop turn mismatch" in repeated["systemMessage"]


def test_reentrant_stop_with_state_error_terminates_loop_through_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    enabled = set_project_enabled(project, True)
    Path(enabled["config_path"]).write_text("{broken", encoding="utf-8")
    payload = event("Stop", project)
    payload["stop_hook_active"] = True

    completed = subprocess.run(
        [str(ROOT / "scripts" / "arrange"), "hook", "--host", "claude-code"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=os.environ.copy(),
        check=False,
    )

    assert completed.returncode == 0
    output = json.loads(completed.stdout)
    assert "termination is allowed" in output["systemMessage"]
    assert "cannot read project config" in output["systemMessage"]


def test_plugin_manifests_reference_the_canonical_hook_config() -> None:
    canonical = json.loads((ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    compatibility = json.loads((ROOT / "hooks.json").read_text(encoding="utf-8"))
    claude_manifest = json.loads(
        (ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")
    )
    codex_manifest = json.loads(
        (ROOT / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8")
    )

    assert compatibility == canonical
    assert "hooks" not in claude_manifest
    assert codex_manifest["commands"] == "./commands/"
    assert "hooks" not in codex_manifest


def test_corrupt_project_config_is_isolated_and_off_repairs_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    project = tmp_path / "project"
    unrelated = tmp_path / "unrelated"
    project.mkdir()
    unrelated.mkdir()
    handle_hook(event("UserPromptSubmit", project, prompt="/arrange on"))
    configs = list((tmp_path / "config" / "projects").glob("*.json"))
    assert len(configs) == 1
    configs[0].write_text("{broken", encoding="utf-8")

    assert handle_hook(event("UserPromptSubmit", unrelated, prompt="普通任务")) is None

    completed = subprocess.run(
        [str(ROOT / "scripts" / "arrange"), "hook"],
        input=json.dumps(event("UserPromptSubmit", project, prompt="普通任务")),
        text=True,
        capture_output=True,
        env=os.environ.copy(),
        check=False,
    )

    assert completed.returncode == 0
    output = json.loads(completed.stdout)
    assert output["decision"] == "block"
    assert "fail-closed" in output["reason"]
    assert "cannot read project config" in output["reason"]

    repaired = handle_hook(event("UserPromptSubmit", project, prompt="/arrange off"))
    assert repaired is not None
    assert "已关闭" in repaired["hookSpecificOutput"]["additionalContext"]
    assert handle_hook(event("UserPromptSubmit", project, prompt="恢复后的普通任务")) is None
