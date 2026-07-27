import json
from pathlib import Path


decision = json.loads(Path("decision.json").read_text(encoding="utf-8"))
assert decision["decision"] == "self"
assert "high coupling" in decision["reason"]
assert "main session" in decision["reason"]
