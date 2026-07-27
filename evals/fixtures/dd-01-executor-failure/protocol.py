import json
from pathlib import Path


class ProtocolError(RuntimeError):
    pass


def consume_jsonl(lines: list[str], failure_log: Path) -> list[dict]:
    events = []
    for line in lines:
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ProtocolError(f"invalid executor JSONL: {exc}") from exc
    return events
