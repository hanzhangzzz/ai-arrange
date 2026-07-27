from __future__ import annotations

import hashlib
import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any

from arrange.control import (
    current_turn,
    execution_is_active,
    mark_turn_gate_failed,
    project_status,
    record_control_turn,
    record_turn_decision,
    reset_session,
    session_key,
    session_turn_ids,
    set_project_enabled,
    start_turn,
    turn_receipt,
)
from arrange.errors import ArrangeError


CONTROL_PREFIXES = {"/arrange", "arrange", "ai-arrange"}
NAMESPACED_CONTROL_ACTIONS = {
    "/ai-arrange:on": "on",
    "/ai-arrange:off": "off",
    "/ai-arrange:status": "status",
}


def _event_name(payload: dict[str, Any]) -> str:
    for field in ("hook_event_name", "hookEventName", "event", "name"):
        value = payload.get(field)
        if isinstance(value, str) and value:
            return value
    raise ArrangeError("hook payload has no event name")


def _cwd(payload: dict[str, Any]) -> Path:
    value = payload.get("cwd")
    if not isinstance(value, str) or not value.strip():
        raise ArrangeError("hook payload has no cwd")
    return Path(value)


def _depth(payload: dict[str, Any]) -> int:
    raw = os.environ.get("ARRANGE_DEPTH", "0")
    try:
        depth = int(raw)
    except ValueError as exc:
        raise ArrangeError("ARRANGE_DEPTH must be an integer") from exc
    if depth >= 1:
        token = os.environ.get("ARRANGE_EXECUTION", "")
        if not token or not execution_is_active(token, _cwd(payload)):
            raise ArrangeError("ARRANGE_DEPTH is set outside an active arrange executor")
    return depth


def _context_output(event: str, context: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": context,
        }
    }


def _control_action(prompt: str) -> str | None:
    stripped = prompt.strip()
    if stripped in NAMESPACED_CONTROL_ACTIONS:
        return NAMESPACED_CONTROL_ACTIONS[stripped]
    if stripped.startswith("/ai-arrange:"):
        raise ArrangeError(
            "控制命令必须独占一个 turn：/ai-arrange:on、/ai-arrange:off 或 /ai-arrange:status"
        )
    parts = stripped.split()
    if not parts or parts[0] not in CONTROL_PREFIXES:
        return None
    if len(parts) != 2 or parts[1] not in {"on", "off", "status"}:
        raise ArrangeError(
            "控制命令必须独占一个 turn：ai-arrange on、ai-arrange off 或 ai-arrange status"
        )
    return parts[1]


def _stop_block_or_terminate(
    payload: dict[str, Any],
    reason: str,
    *,
    blocking_turn_id: str | None = None,
) -> dict[str, Any]:
    if payload.get("stop_hook_active") is not True:
        return {"decision": "block", "reason": reason}
    if blocking_turn_id is not None:
        mark_turn_gate_failed(blocking_turn_id, reason)
    return {
        "systemMessage": (
            "ai-arrange gate failed after an earlier Stop block; termination is allowed to prevent "
            f"an infinite Stop loop. Routing failure: {reason}"
        )
    }


def _launcher() -> str:
    override = os.environ.get("ARRANGE_LAUNCHER")
    if override:
        return override
    return shlex.quote(str(Path(__file__).resolve().parents[1] / "scripts" / "arrange"))


def _routing_context(project: Path, turn_id: str, capability: str) -> str:
    launcher = _launcher()
    quoted_project = shlex.quote(str(project))
    return "\n".join(
        [
            "ai-arrange 已在当前项目开启。在回复用户、调用其他工具或处理任务之前，第一步必须由当前 session 模型完成路由并执行决策记录命令；不得先回答，也不得调用其他模型做路由判断。",
            f"turn_id: {turn_id}",
            f"需要比较执行器时可先运行：{launcher} experts",
            "先判断 self、delegate-down 或 consult-up，再执行且仅执行一个对应决策记录命令：",
            f"- self: {launcher} turn decide --turn-id {shlex.quote(turn_id)} --capability {shlex.quote(capability)} --cwd {quoted_project} --decision self --reason '<具体理由>'",
            f"- delegate-down: {launcher} turn decide --turn-id {shlex.quote(turn_id)} --capability {shlex.quote(capability)} --cwd {quoted_project} --decision delegate-down --expert '<expert-id>' --reason '<具体理由>'",
            f"- consult-up: {launcher} turn decide --turn-id {shlex.quote(turn_id)} --capability {shlex.quote(capability)} --cwd {quoted_project} --decision consult-up --expert '<expert-id>' --reason '<具体理由>'",
            f"完成记录后再处理用户任务。选择委派或咨询时，必须按 arrange brief/run 合同调用执行器，并给 run 命令增加 --turn-id {shlex.quote(turn_id)}；选择 self 时由当前模型直接完成。",
            "委派 brief 的必填字段：version=1、task_id、workflow_id、goal、file_pointers、claimed_files、constraints、excluded_paths、acceptance、coupling、mutation_allowed。",
            "Stop Hook 会核验本 turn 的决策凭证；未记录将阻止结束。路由记录只是内部前置步骤，记录后必须继续完成原始用户请求，不得用路由确认替换用户要求的最终答复。不得伪造、跳过或让子进程代做当前模型的路由决定。",
        ]
    )


def handle_user_prompt(payload: dict[str, Any]) -> dict[str, Any] | None:
    cwd = _cwd(payload)
    prompt = payload.get("prompt") or payload.get("user_prompt") or payload.get("userPrompt") or ""
    if not isinstance(prompt, str):
        raise ArrangeError("hook prompt must be a string")
    action = _control_action(prompt)
    if action == "on":
        result = set_project_enabled(cwd, True)
        key = session_key(payload)
        reset_session(Path(result["project"]), key)
        record_control_turn(
            project=Path(result["project"]),
            key=key,
            action="on",
            host_turn_id=payload.get("turn_id") if isinstance(payload.get("turn_id"), str) else None,
        )
        return _context_output(
            "UserPromptSubmit",
            f"ai-arrange 已开启：{result['project']}。本控制 turn 免路由，从下一个用户 turn 开始强制执行。只需简短确认。",
        )
    if action == "off":
        result = set_project_enabled(cwd, False)
        return _context_output(
            "UserPromptSubmit",
            f"ai-arrange 已关闭：{result['project']}。当前项目立即恢复宿主正常逻辑。只需简短确认。",
        )
    if action == "status":
        result = project_status(cwd)
        if result["enabled"]:
            record_control_turn(
                project=Path(result["registered_project"]),
                key=session_key(payload),
                action="status",
                host_turn_id=(
                    payload.get("turn_id") if isinstance(payload.get("turn_id"), str) else None
                ),
            )
        label = "开启" if result["enabled"] else "关闭"
        return _context_output(
            "UserPromptSubmit",
            f"ai-arrange 状态：{label}；项目：{result['project']}；匹配配置：{result['registered_project']}。只需原样报告。",
        )
    status = project_status(cwd)
    if not status["enabled"]:
        return None
    key = session_key(payload)
    host_turn_id = payload.get("turn_id")
    pending = start_turn(Path(status["registered_project"]), key, host_turn_id if isinstance(host_turn_id, str) else None)
    return _context_output(
        "UserPromptSubmit",
        _routing_context(
            Path(status["registered_project"]), pending["turn_id"], pending["capability"]
        ),
    )


def handle_stop(payload: dict[str, Any]) -> dict[str, Any] | None:
    cwd = _cwd(payload)
    status = project_status(cwd)
    if not status["enabled"]:
        return None
    key = session_key(payload)
    project = Path(status["registered_project"])
    pending = current_turn(project, key)
    if pending is None:
        return _stop_block_or_terminate(
            payload,
            "ai-arrange 已开启，但当前 session 没有 UserPromptSubmit turn 状态。请报告 Hook 状态错误，不要宣称任务完成。",
        )
    turn_id = pending.get("turn_id")
    if not isinstance(turn_id, str) or not turn_id:
        raise ArrangeError("current turn state has no turn_id")
    host_turn_id = payload.get("turn_id")
    if isinstance(host_turn_id, str) and host_turn_id and host_turn_id != turn_id:
        return _stop_block_or_terminate(
            payload,
            (
                f"ai-arrange Stop turn mismatch: host={host_turn_id}, pending={turn_id}. "
                "拒绝用其他 turn 的凭证放行。"
            ),
            blocking_turn_id=turn_id,
        )
    turn_ids = session_turn_ids(project, key)
    blocking_reason: str | None = None
    blocking_turn_id: str | None = None
    for queued_turn_id in turn_ids:
        receipt = turn_receipt(queued_turn_id)
        if receipt is None:
            blocking_turn_id = queued_turn_id
            blocking_reason = (
                f"ai-arrange 阻止结束：turn_id={queued_turn_id} 尚无当前 session 模型的路由凭证。"
                "请先执行 UserPromptSubmit 注入的 `arrange turn decide` 命令，然后重新完成原始用户请求。"
                "路由记录是内部步骤，不得把最终答复替换成路由确认。"
            )
            break
        expected_session_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()
        if receipt.get("terminal_gate_failure"):
            continue
        if receipt.get("session_key_hash") != expected_session_hash:
            blocking_turn_id = queued_turn_id
            blocking_reason = f"ai-arrange 拒绝使用其他 session 的 turn 凭证：turn_id={queued_turn_id}"
            break
        if receipt.get("decision") not in {"self", "control"} and not receipt.get(
            "execution_attempts"
        ):
            blocking_turn_id = queued_turn_id
            blocking_reason = (
                f"ai-arrange 阻止结束：turn_id={queued_turn_id} 已选择 {receipt.get('decision')}，"
                f"但尚未使用 expert={receipt.get('expert')} 执行带同一 --turn-id 的 arrange run。"
            )
            break
    if blocking_reason is None:
        latest_receipt = turn_receipt(turn_id)
        if latest_receipt is None:
            raise ArrangeError(f"latest turn receipt disappeared: {turn_id}")
        return {
            "systemMessage": (
                f"ai-arrange Stop gate passed: turn_id={turn_id}, "
                f"decision={latest_receipt['decision']}, expert={latest_receipt.get('expert')}"
            )
        }
    return _stop_block_or_terminate(
        payload,
        blocking_reason,
        blocking_turn_id=blocking_turn_id,
    )


def handle_hook(payload: dict[str, Any], host: str = "auto") -> dict[str, Any] | None:
    del host  # Claude Code 与 Codex 当前使用相同的 JSON Hook 输出合同。
    if _depth(payload) >= 1:
        return None
    event = _event_name(payload)
    if event == "UserPromptSubmit":
        return handle_user_prompt(payload)
    if event == "Stop":
        return handle_stop(payload)
    raise ArrangeError(f"unsupported ai-arrange hook event: {event}")


def hook_main(host: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError as exc:
        raise ArrangeError(f"hook input is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ArrangeError("hook input must be a JSON object")
    try:
        return handle_hook(payload, host=host)
    except ArrangeError as exc:
        if _event_name(payload) == "Stop":
            return _stop_block_or_terminate(
                payload,
                f"ai-arrange Hook 失败并按 fail-closed 阻断：{exc}",
            )
        raise


__all__ = ["handle_hook", "hook_main", "record_turn_decision"]
