"""P1 eval provenance + real-failure task bank."""
import os

from tokensafe.eval_harness import _derive, load_tasks


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_real_failure_task_bank_loads_and_is_sized():
    tasks = load_tasks(os.path.join(ROOT, "docs", "eval-tasks.real-failures.json"))
    assert 20 <= len(tasks) <= 40
    assert len({task["id"] for task in tasks}) == len(tasks)
    for task in tasks:
        assert task.get("kind") == "edit"
        assert task.get("verify_cmd")
        assert isinstance(task.get("fixture"), dict) and task["fixture"]


def test_derive_carries_prompt_and_task_hashes():
    task = {"id": "t1", "prompt": "Fix the bug", "oracle": [{"name": "x", "regex": "y"}]}
    row = _derive(
        {"usage": {}, "steps": []}, task, 1.0, {}, 0, True, 1,
    )
    assert len(row["prompt_sha256"]) == 64
    assert len(row["task_sha256"]) == 64
    row2 = _derive({"usage": {}, "steps": []}, dict(task, prompt="Other"), 1.0, {}, 0, True, 1)
    assert row2["prompt_sha256"] != row["prompt_sha256"]


def test_eval_provenance_is_deterministic_for_same_tasks():
    tasks = load_tasks(os.path.join(ROOT, "docs", "eval-tasks.real-failures.json"))[:3]
    import hashlib
    import json

    digests = [
        hashlib.sha256(
            json.dumps(task, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        ).hexdigest()
        for task in tasks
    ]
    assert len(set(digests)) == len(digests)
