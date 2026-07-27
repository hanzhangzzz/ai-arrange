import json
from concurrent.futures import ThreadPoolExecutor

from log_store import append_record


def test_concurrent_records_remain_jsonl(tmp_path) -> None:
    log = tmp_path / "decisions.jsonl"
    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(lambda index: append_record(log, {"index": index}), range(40)))

    records = [json.loads(line) for line in log.read_text().splitlines()]
    assert sorted(record["index"] for record in records) == list(range(40))
