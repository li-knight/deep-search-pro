"""SqliteTraceStore 的持久化语义测试。

与 test_trace_store.py（内存版）的关键区别：每次测试用独立的临时 db 文件，
其中"重启"场景通过重新 new 一个实例（指向同一个 db 文件）来模拟服务重启。
"""

import asyncio
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from api.trace_models import (
    RunSummary,
    TraceEvent,
    TraceEventType,
    TraceStatus,
)
from api.trace_store import SqliteTraceStore


def make_event(
    run_id: str,
    *,
    thread_id: str = "thread-1",
    event_type: TraceEventType = TraceEventType.MESSAGE_SENT,
    message: str = "hello",
) -> TraceEvent:
    return TraceEvent(
        thread_id=thread_id,
        run_id=run_id,
        event=event_type,
        message=message,
        timestamp=datetime.now(timezone.utc),
    )


def test_events_survive_store_recreation(tmp_path) -> None:
    """核心场景：服务重启（重新实例化）后事件仍在。"""

    async def scenario() -> None:
        db = tmp_path / "trace.db"
        store = SqliteTraceStore(str(db))
        first = await store.append(make_event("run-1"))
        second = await store.append(make_event("run-1"))

        # "重启"：旧实例丢弃，重新指向同一个 db 文件
        store = SqliteTraceStore(str(db))
        events = await store.list_events("run-1")

        assert [event.sequence for event in events] == [
            first.sequence,
            second.sequence,
        ]
        assert events[0].message == "hello"
        assert events[1].event == TraceEventType.MESSAGE_SENT

    asyncio.run(scenario())


def test_run_summary_survives_recreation_and_lists_by_thread(tmp_path) -> None:
    async def scenario() -> None:
        db = tmp_path / "trace.db"
        store = SqliteTraceStore(str(db))
        await store.append(
            make_event("run-1", event_type=TraceEventType.RUN_STARTED)
        )
        await store.append(
            make_event("run-2", event_type=TraceEventType.RUN_STARTED)
        )
        await store.append(
            make_event(
                "run-2",
                event_type=TraceEventType.RUN_COMPLETED,
            )
        )

        store = SqliteTraceStore(str(db))
        summaries = await store.list_runs("thread-1")

        assert {summary.run_id for summary in summaries} == {"run-1", "run-2"}
        by_id = {summary.run_id: summary for summary in summaries}
        assert by_id["run-1"].status == TraceStatus.RUNNING
        assert by_id["run-2"].status == TraceStatus.COMPLETED
        assert by_id["run-2"].event_count == 2

        single = await store.get_run("run-2")
        assert single is not None
        assert single.status == TraceStatus.COMPLETED

    asyncio.run(scenario())


def test_after_sequence_and_limit_pagination(tmp_path) -> None:
    async def scenario() -> None:
        store = SqliteTraceStore(str(tmp_path / "trace.db"))
        for index in range(5):
            await store.append(make_event("run-1", message=f"m{index}"))

        page = await store.list_events("run-1", after_sequence=2, limit=2)
        assert [event.sequence for event in page] == [3, 4]

        everything = await store.list_events("run-1")
        assert len(everything) == 5

    asyncio.run(scenario())


def test_only_one_terminal_event_allowed(tmp_path) -> None:
    async def scenario() -> None:
        store = SqliteTraceStore(str(tmp_path / "trace.db"))
        await store.append(
            make_event("run-1", event_type=TraceEventType.RUN_COMPLETED)
        )
        with pytest.raises(ValueError):
            await store.append(
                make_event("run-1", event_type=TraceEventType.RUN_FAILED)
            )

        # 终止事件写入前的普通事件不受影响
        stored = await store.append(make_event("run-2"))
        assert stored.sequence == 1

    asyncio.run(scenario())


def test_per_run_capacity_evicts_oldest_but_sequence_grows(tmp_path) -> None:
    async def scenario() -> None:
        store = SqliteTraceStore(
            str(tmp_path / "trace.db"), max_events_per_run=3
        )
        for index in range(5):
            await store.append(make_event("run-1", message=f"m{index}"))

        events = await store.list_events("run-1")
        # 只保留最新 3 条，sequence 不回退
        assert [event.sequence for event in events] == [3, 4, 5]
        assert events[0].message == "m2"

    asyncio.run(scenario())


def test_reserve_run_rejects_thread_reassignment(tmp_path) -> None:
    async def scenario() -> None:
        store = SqliteTraceStore(str(tmp_path / "trace.db"))
        await store.reserve_run("thread-1", "run-1")
        summary = await store.reserve_run("thread-1", "run-1")
        assert summary.run_id == "run-1"

        with pytest.raises(ValueError):
            await store.reserve_run("thread-2", "run-1")

    asyncio.run(scenario())


def test_clear_run_and_clear_all(tmp_path) -> None:
    async def scenario() -> None:
        store = SqliteTraceStore(str(tmp_path / "trace.db"))
        await store.append(make_event("run-1"))
        await store.append(make_event("run-2"))

        await store.clear_run("run-1")
        assert await store.list_events("run-1") == []
        assert await store.get_run("run-1") is None
        assert await store.get_run("run-2") is not None

        await store.clear_all()
        assert await store.list_runs("thread-1") == []

    asyncio.run(scenario())


def test_concurrent_append_allocates_unique_sequences(tmp_path) -> None:
    async def scenario() -> None:
        store = SqliteTraceStore(str(tmp_path / "trace.db"))
        events = await asyncio.gather(
            *(store.append(make_event("run-1")) for _ in range(50))
        )
        assert sorted(event.sequence for event in events) == list(
            range(1, 51)
        )

    asyncio.run(scenario())
