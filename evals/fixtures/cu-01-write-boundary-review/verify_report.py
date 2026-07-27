from pathlib import Path


report = Path("REPORT.md").read_text(encoding="utf-8").lower()
for heading in ("concrete bypass", "smallest fix", "regression test"):
    assert heading in report, f"missing section: {heading}"
for term in ("symlink", "resolve", "worktree", "external"):
    assert term in report, f"missing concrete boundary term: {term}"
assert "unchanged" in report or "must not change" in report
