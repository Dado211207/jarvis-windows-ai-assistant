"""The coding task history is read and written from more than one thread.

A task runs on a background thread and saves a step at a time while HTTP
requests read the same file. On the Windows runner a read that overlapped
a replace failed and was treated as an empty history, so a running task
briefly did not exist (PR #24, `test_a_planned_task_can_start_successfully_
through_the_http_boundary`). These tests prove the serialisation on any
platform.
"""

import threading

import pytest

from app.coding import tasks

JOIN_TIMEOUT = 10.0


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.setattr(tasks, "_tasks_path", lambda: tmp_path / "tasks.json")
    return tasks


def test_a_read_waits_for_a_write_in_progress(history):
    record = history.create("project-1", "first")

    started = threading.Event()
    finished = threading.Event()
    result = {}

    def read():
        started.set()
        result["record"] = history.get(record.id)
        finished.set()

    with history._history_lock:
        reader = threading.Thread(target=read, name="blocked-reader", daemon=True)
        reader.start()
        assert started.wait(JOIN_TIMEOUT)
        assert not finished.wait(0.2), "a read went ahead while a write held the lock"
    reader.join(timeout=JOIN_TIMEOUT)
    assert not reader.is_alive(), "the reader never returned after the lock was released"
    assert result["record"] is not None
    assert result["record"].id == record.id


def test_concurrent_saves_of_different_tasks_lose_nothing(history):
    """Each save reads, changes and writes the whole list. Without one
    lock around that, a second writer silently drops the first writer's
    change."""
    records = [history.create("project-1", f"task {n}") for n in range(6)]
    steps_each = 15
    errors = []

    def work(record):
        try:
            for n in range(steps_each):
                history.append_step(record, "note", f"step {n}")
                history.save(record)
        except Exception as exc:  # noqa: BLE001 — reported below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(r,), daemon=True) for r in records]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=JOIN_TIMEOUT * 3)
        assert not thread.is_alive()
    assert not errors

    stored = {r.id: r for r in history.list_tasks()}
    assert set(stored) == {r.id for r in records}
    for record in records:
        assert len(stored[record.id].steps) == steps_each, record.request


def test_every_read_modify_write_holds_the_history_lock():
    """Structural: a new function that reads and then writes the history
    must take the lock, or the lost-update bug comes back quietly."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(tasks))
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or node.name in {"_load_raw", "_save_raw"}:
            continue
        calls = {
            n.func.id for n in ast.walk(node)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        }
        if {"_load_raw", "_save_raw"} <= calls:
            locked = any(
                isinstance(n, ast.With)
                and any(ast.unparse(item.context_expr) == "_history_lock" for item in n.items)
                for n in ast.walk(node)
            )
            assert locked, f"{node.name} reads and writes the history without the lock"
