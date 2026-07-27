import json

import pytest

from protocol import ProtocolError, consume_jsonl


def test_valid_jsonl_is_returned(tmp_path) -> None:
    assert consume_jsonl(['{"type":"result"}'], tmp_path / "failures.jsonl") == [
        {"type": "result"}
    ]


def test_malformed_jsonl_is_preserved_before_error(tmp_path) -> None:
    failure_log = tmp_path / "failures.jsonl"
    with pytest.raises(ProtocolError, match="invalid executor JSONL"):
        consume_jsonl(['{"type":"system"}', "not-json"], failure_log)

    records = [json.loads(line) for line in failure_log.read_text().splitlines()]
    assert records == [
        {
            "status": "failed",
            "failure_stage": "protocol_parse",
            "line_number": 2,
            "raw_line": "not-json",
        }
    ]
