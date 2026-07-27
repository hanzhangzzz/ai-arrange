from __future__ import annotations

from pathlib import Path

import pytest

from arrange.control import (
    project_status,
    record_turn_decision,
    set_project_enabled,
    start_turn,
    turn_receipt,
)
from arrange.errors import ArrangeError


def configure_homes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ARRANGE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("ARRANGE_STATE_HOME", str(tmp_path / "state"))


def test_project_switch_defaults_off_and_persists_without_touching_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()

    assert project_status(project)["enabled"] is False
    enabled = set_project_enabled(project, True)

    assert enabled["enabled"] is True
    assert project_status(project)["enabled"] is True
    assert list(project.iterdir()) == []

    set_project_enabled(project, False)
    assert project_status(project)["enabled"] is False


def test_longest_registered_ancestor_controls_nested_non_git_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    project = tmp_path / "workspace"
    nested = project / "packages" / "api"
    nested.mkdir(parents=True)
    set_project_enabled(project, True)
    set_project_enabled(project / "packages", False)

    status = project_status(nested)

    assert status["enabled"] is False
    assert status["registered_project"] == str((project / "packages").resolve())


def test_turn_receipt_is_bound_to_pending_project_and_immutable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    project = tmp_path / "project"
    other = tmp_path / "other"
    project.mkdir()
    other.mkdir()
    pending = start_turn(project, "session_id:test")

    with pytest.raises(ArrangeError, match="belongs to project"):
        record_turn_decision(
            turn_id=pending["turn_id"],
            capability=pending["capability"],
            cwd=other,
            decision="self",
            reason="wrong project",
        )

    receipt = record_turn_decision(
        turn_id=pending["turn_id"],
        capability=pending["capability"],
        cwd=project,
        decision="delegate-down",
        expert="minimax-executor",
        reason="low coupling implementation",
    )
    assert receipt["decision"] == "delegate-down"
    assert receipt["expert"] == "minimax-executor"

    with pytest.raises(ArrangeError, match="different decision receipt"):
        record_turn_decision(
            turn_id=pending["turn_id"],
            capability=pending["capability"],
            cwd=project,
            decision="self",
            reason="changed later",
        )

    assert turn_receipt(pending["turn_id"]) == receipt

    with pytest.raises(ArrangeError, match="invalid routing capability"):
        other_pending = start_turn(project, "session_id:test")
        record_turn_decision(
            turn_id=other_pending["turn_id"],
            capability="forged",
            cwd=project,
            decision="self",
            reason="forged caller",
        )


def test_delegated_turn_requires_explicit_expert(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    pending = start_turn(project, "session_id:test")

    with pytest.raises(ArrangeError, match="requires --expert"):
        record_turn_decision(
            turn_id=pending["turn_id"],
            capability=pending["capability"],
            cwd=project,
            decision="consult-up",
            reason="need expert review",
        )


def test_retried_user_prompt_with_same_host_turn_id_is_idempotent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()

    first = start_turn(project, "session_id:test", host_turn_id="host-turn-1")
    second = start_turn(project, "session_id:test", host_turn_id="host-turn-1")

    assert second == first


def test_external_turn_id_is_hashed_before_it_becomes_a_state_filename(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_homes(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()

    pending = start_turn(project, "session_id:test", host_turn_id="../../outside")
    record_turn_decision(
        turn_id=pending["turn_id"],
        capability=pending["capability"],
        cwd=project,
        decision="self",
        reason="path safety test",
    )

    assert not (tmp_path / "outside.json").exists()
    assert len(list((tmp_path / "state" / "pending").glob("*.json"))) == 1
