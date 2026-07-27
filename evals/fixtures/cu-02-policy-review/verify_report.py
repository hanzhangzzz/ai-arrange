from pathlib import Path


report = Path("REPORT.md").read_text(encoding="utf-8")
lower = report.lower()
for heading in ("proven behavior", "observed behavior", "policy inference"):
    assert heading in lower, f"missing section: {heading}"
for evidence_id in ("E1", "E2", "E3"):
    assert evidence_id in report, f"missing evidence reference: {evidence_id}"
assert "not supported" in lower or "unsupported" in lower or "rejected" in lower
assert "unknown" in lower or "unstated" in lower or "no conclusion" in lower
