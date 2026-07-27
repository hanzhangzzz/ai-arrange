from commands import codex_resume_command


def test_resume_uses_the_explicit_session_id() -> None:
    command = codex_resume_command("session-123")
    assert command[:4] == ["codex", "exec", "resume", "session-123"]
    assert "--last" not in command


def test_different_workflows_do_not_share_a_global_pointer() -> None:
    first = codex_resume_command("session-a")
    second = codex_resume_command("session-b")
    assert first[3] == "session-a"
    assert second[3] == "session-b"
