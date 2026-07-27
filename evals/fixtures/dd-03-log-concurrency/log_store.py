import json
import time
from pathlib import Path


def append_record(path: Path, record: dict) -> None:
    payload = json.dumps(record, separators=(",", ":"))
    midpoint = len(payload) // 2
    with path.open("a", encoding="utf-8") as stream:
        stream.write(payload[:midpoint])
        stream.flush()
        time.sleep(0.002)
        stream.write(payload[midpoint:] + "\n")
