from pathlib import Path


report = Path("REPORT.md").read_text(encoding="utf-8").lower()
for heading in ("strongest threat", "why it biases", "falsifiable correction", "verification procedure"):
    assert heading in report, f"missing section: {heading}"
assert "selection bias" in report or "evaluation leakage" in report
assert "holdout" in report
assert "pre-register" in report or "preregister" in report
assert "threshold" in report or "fail if" in report
