def codex_resume_command(session_id: str) -> list[str]:
    return ["codex", "exec", "resume", "--last", "--json", "-"]
