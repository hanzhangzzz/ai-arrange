from pathlib import Path


readme = Path("README.md").read_text(encoding="utf-8")
expected = Path("cli-help.txt").read_text(encoding="utf-8").strip()

assert expected in readme, "README usage block is not synchronized with cli-help.txt"
assert "The CLI stores structured evidence for each delegated run." in readme
