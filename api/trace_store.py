import asyncio
import json
import os
import sqlite3
import threading
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Deque, Dict, List, Optional

from api.trace_models import (
    RunSummary,
    TraceEvent,
    TraceEventType,
    TraceStatus,
)


DEFAULT_MAX_EVENTS_PER_RUN = 5_000
DEFAULT_MAX_RUNS = 100


def _positive_env_int(name: str, default: int) -> int:
    raw_value = os.getenv(name)
    if raw_value is None:
        return default
    try:
        parsed = int(raw_value)
    except ValueError:
        return default
    return parsed if parsed > 0 else default


@dataclass
class _RunRecord:
    thread_id: str
    run_id: str
    # Deque用来定义双端队列
    events: Deque[TraceEvent]
    status: TraceStatus = TraceStatus.PENDING
    started_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    last_sequence: int = 0
    terminal_event_id: Optional[str] = None

    def summary(self) -> RunSummary:
        return RunSummary(
            thread_id=self.thread_id,
            run_id=self.run_id,
            status=self.status,
            started_at=self.started_at,
            ended_at=self.ended_at,
            event_count=len(self.events),
            last_sequence=self.last_sequence,
        )


class InMemoryTraceStore:
    """Capacity-bounded, process-local trace store.

    Runs are evicted oldest-first by insertion order. Within a run, the oldest
    retained event is evicted first while sequence numbers continue increasing.
    """

    def __init__(
        self,
        *,
        max_events_per_run: Optional[int] = None,
        max_runs: Optional[int] = None,
    ) -> None:
        self.max_events_per_run = (
            max_events_per_run
            if max_events_per_run is not None
            else _positive_env_int(
                "TRACE_MAX_EVENTS_PER_RUN",
                DEFAULT_MAX_EVENTS_PER_RUN,
            )
        )
        self.max_runs = (
            max_runs
            if max_runs is not None
            else _positive_env_int(
                "TRACE_MAX_RUNS",
                DEFAULT_MAX_RUNS,
            )
        )
        if self.max_events_per_run <= 0 or self.max_runs <= 0:
            raise ValueError("trace store capacities must be positive")

        """
        OrderedDict 是Python 标准库 collections 模块中的一个字典子类，核心特点是显式维护键的插入顺序，并提供一些普通dict没有的顺序
        相关方法。
        """
        self._runs: "OrderedDict[str, _RunRecord]" = OrderedDict()
        self._thread_runs: Dict[str, "OrderedDict[str, None]"] = {}
        self._lock = asyncio.Lock()

    async def reserve_run(self, thread_id: str, run_id: str) -> RunSummary:
        async with self._lock:
            existing = self._runs.get(run_id)
            if existing is not None:
                if existing.thread_id != thread_id:
                    raise ValueError("run_id is already assigned to another thread")
                return existing.summary()
            record = self._create_run_locked(thread_id, run_id)
            return record.summary()

    async def append(self, event: TraceEvent) -> TraceEvent:
        async with self._lock:
            record = self._runs.get(event.run_id)
            if record is None:
                record = self._create_run_locked(event.thread_id, event.run_id)
            elif record.thread_id != event.thread_id:
                raise ValueError("trace event thread_id does not match its run")

            is_terminal = event.event in {
                TraceEventType.RUN_COMPLETED,
                TraceEventType.RUN_FAILED,
            }
            if is_terminal and record.terminal_event_id is not None:
                raise ValueError("a run may contain only one terminal event")

            next_sequence = record.last_sequence + 1
            # model_copy是Pydantic V2 的模型实例方法，用来复制一个模型实例。
            stored_event = event.model_copy(update={"sequence": next_sequence})
            if len(record.events) >= self.max_events_per_run:
                record.events.popleft()
            record.events.append(stored_event)
            record.last_sequence = next_sequence
            self._update_summary_locked(record, stored_event)
            return stored_event

    async def list_events(
        self,
        run_id: str,
        after_sequence: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> List[TraceEvent]:
        async with self._lock:
            record = self._runs.get(run_id)
            if record is None:
                return []
            boundary = after_sequence if after_sequence is not None else -1
            events = [
                event for event in record.events if event.sequence > boundary
            ]
            if limit is not None:
                events = events[:limit]
            return list(events)

    async def list_runs(self, thread_id: str) -> List[RunSummary]:
        async with self._lock:
            run_ids = self._thread_runs.get(thread_id)
            if run_ids is None:
                return []
            summaries = [
                self._runs[run_id].summary()
                for run_id in run_ids
                if run_id in self._runs
            ]
            minimum = datetime.min.replace(tzinfo=timezone.utc)
            return sorted(
                summaries,
                key=lambda summary: summary.started_at or minimum,
                reverse=True,
            )

    async def get_run(self, run_id: str) -> Optional[RunSummary]:
        async with self._lock:
            record = self._runs.get(run_id)
            return record.summary() if record is not None else None

    async def clear_run(self, run_id: str) -> None:
        async with self._lock:
            self._remove_run_locked(run_id)

    async def clear_all(self) -> None:
        async with self._lock:
            self._runs.clear()
            self._thread_runs.clear()

    def _create_run_locked(self, thread_id: str, run_id: str) -> _RunRecord:
        while len(self._runs) >= self.max_runs:
            # 对OrderDict调用iter()得到按插入顺序排列的key迭代器，next()取第一个最早创建的run。
            oldest_run_id = next(iter(self._runs))
            self._remove_run_locked(oldest_run_id)
        record = _RunRecord(
            thread_id=thread_id,
            run_id=run_id,
            events=deque(),
        )
        self._runs[run_id] = record
        self._thread_runs.setdefault(thread_id, OrderedDict())[run_id] = None
        return record

    def _remove_run_locked(self, run_id: str) -> None:
        """
        不能直接self._runs.pop()：这个run_id同时存在于_thread_runs[thread_id] 里，只删_runs会留下"幽灵key"，
        该方法会把两张表一起清理，并且当某个thread下一个run都不剩时，顺手把那个空的OrderDict也删除掉，避免内存泄露。
        """
        record = self._runs.pop(run_id, None)
        if record is None:
            return
        thread_index = self._thread_runs.get(record.thread_id)
        if thread_index is None:
            return
        thread_index.pop(run_id, None)
        if not thread_index:
            self._thread_runs.pop(record.thread_id, None)

    @staticmethod
    def _update_summary_locked(record: _RunRecord, event: TraceEvent) -> None:
        if event.event == TraceEventType.RUN_STARTED:
            record.status = TraceStatus.RUNNING
            record.started_at = event.started_at or event.timestamp
        elif event.event == TraceEventType.RUN_COMPLETED:
            record.status = TraceStatus.COMPLETED
            record.ended_at = event.ended_at or event.timestamp
            record.terminal_event_id = event.event_id
        elif event.event == TraceEventType.RUN_FAILED:
            record.status = (
                TraceStatus.CANCELLED
                if event.status == TraceStatus.CANCELLED
                else TraceStatus.FAILED
            )
            record.ended_at = event.ended_at or event.timestamp
            record.terminal_event_id = event.event_id


class SqliteTraceStore:
    """SQLite-backed trace store: the persistent sibling of InMemoryTraceStore.

    对齐内存版语义的几个要点：

    - sequence 由 SQLite 的行级写入天然保证：append 在一个数据库事务里
      做"读 last_sequence + 写入"，sqlite 文件锁让并发 append 不可能拿到
      相同的 sequence（内存版靠 asyncio.Lock 达到同一效果）。
    - "一个 run 只允许一个终止事件"：靠先查后写实现，写入在一个事务内完成。
    - TraceEvent 是 frozen 的 pydantic 模型，用 model_dump_json 序列化成 JSON
      文本存行，读回时 model_validate 反序列化——存的是完整事件，字段增减
      不需要改表结构。
    - sqlite3 是同步 API，直接放进 async 方法会阻塞事件循环（emit_event 的
      广播链路就在后面排队），所以每次操作都经 asyncio.to_thread 丢进线程池。
    - 一条连接 + 一把可重入锁：全服务共享单例，也就共享同一条连接。Python 3.12
      的 sqlite3 是 threadsafety=3（序列化模式），C 层保证多线程共用一条连接
      执行语句不会崩——所以 Python 锁的作用不是内存安全，而是**事务完整性**：
      BEGIN..COMMIT 期间不能让别的线程的操作（包括只读 SELECT）插进来，否则
      同连接 = 同事务上下文，读线程会看到未提交的中间态（脏读）。
      因此所有公开 sync 方法都在 self._thread_lock（RLock）下串行执行；
      RLock 是因为存在"持锁后再调公开方法"的内部调用链（append→evict→
      remove_run、reserve→get_run）。
    """

    def __init__(
        self,
        db_path: Optional[str] = None,
        *,
        max_events_per_run: Optional[int] = None,
        max_runs: Optional[int] = None,
    ) -> None:
        self.db_path = str(
            db_path
            or os.getenv("TRACE_DB_PATH")
            or Path(__file__).parents[1] / "output" / "trace_store.db"
        )
        self.max_events_per_run = (
            max_events_per_run
            if max_events_per_run is not None
            else _positive_env_int(
                "TRACE_MAX_EVENTS_PER_RUN",
                DEFAULT_MAX_EVENTS_PER_RUN,
            )
        )
        self.max_runs = (
            max_runs
            if max_runs is not None
            else _positive_env_int(
                "TRACE_MAX_RUNS",
                DEFAULT_MAX_RUNS,
            )
        )
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        # 线程锁：配合 to_thread 的工作线程池。隔离级别=None 走手动事务，
        # 保证"读 sequence + 写事件 + 更新 run 行"原子完成。
        self._conn = sqlite3.connect(
            self.db_path,
            check_same_thread=False,
            isolation_level=None,
        )
        # RLock 而非 Lock：append 持锁后内部会调 evict→_remove_run_rows_sync，
        # reserve 持锁后会调 _get_run_sync。不可重入的 Lock 在这两条内部调用链上
        # 会当场死锁；RLock 允许同线程重复拿锁。
        self._thread_lock = threading.RLock()
        self._conn.execute("PRAGMA journal_mode=WAL")
        # 文件锁冲突时等待而非立刻报 SQLITE_BUSY。当前单进程用不上，
        # 但 uvicorn reload 期间新旧进程会短暂并存，这条是廉价保险。
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                thread_id TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at TEXT,
                ended_at TEXT,
                event_count INTEGER NOT NULL DEFAULT 0,
                last_sequence INTEGER NOT NULL DEFAULT 0,
                terminal_event_id TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_runs_thread
                ON runs(thread_id, created_at DESC);
            CREATE TABLE IF NOT EXISTS events (
                run_id TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                event_id TEXT NOT NULL UNIQUE,
                payload TEXT NOT NULL,
                PRIMARY KEY (run_id, sequence)
            );
            CREATE INDEX IF NOT EXISTS idx_events_run
                ON events(run_id, sequence);
            """
        )

    # ---------- 同步核心：以下方法都在 to_thread 的工作线程里执行 ----------

    def _append_sync(self, event: TraceEvent) -> TraceEvent:
        with self._thread_lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT last_sequence FROM runs WHERE run_id = ?",
                    (event.run_id,),
                ).fetchone()

                if row is None:
                    self._conn.execute(
                        "INSERT INTO runs (run_id, thread_id, status,"
                        " created_at) VALUES (?, ?, ?, ?)",
                        (
                            event.run_id,
                            event.thread_id,
                            TraceStatus.PENDING.value,
                            utc_now_iso(),
                        ),
                    )
                    last_sequence = 0
                    is_terminal_written = False
                else:
                    terminal = self._conn.execute(
                        "SELECT terminal_event_id FROM runs WHERE run_id = ?",
                        (event.run_id,),
                    ).fetchone()
                    is_terminal_written = terminal is not None and terminal[0] is not None
                    last_sequence = row[0]

                if is_terminal_written and event.event in {
                    TraceEventType.RUN_COMPLETED,
                    TraceEventType.RUN_FAILED,
                }:
                    raise ValueError("a run may contain only one terminal event")

                next_sequence = last_sequence + 1
                stored_event = event.model_copy(
                    update={"sequence": next_sequence}
                )
                # 超容量时淘汰同 run 内最旧的事件，sequence 继续增长（对齐内存版语义）
                self._conn.execute(
                    "DELETE FROM events WHERE run_id = ? AND sequence <= ?",
                    (event.run_id, next_sequence - self.max_events_per_run),
                )
                self._conn.execute(
                    "INSERT INTO events (run_id, sequence, event_id, payload)"
                    " VALUES (?, ?, ?, ?)",
                    (
                        event.run_id,
                        next_sequence,
                        stored_event.event_id,
                        stored_event.model_dump_json(),
                    ),
                )
                self._update_run_row(event, stored_event, next_sequence)
                # 超容量时淘汰最旧 run（对齐内存版"按插入顺序"语义）
                self._evict_oldest_runs_sync()
                self._conn.execute("COMMIT")
                return stored_event
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def _update_run_row(
        self,
        event: TraceEvent,
        stored_event: TraceEvent,
        next_sequence: int,
    ) -> None:
        # 非生命周期事件（tool/agent/plan...）的 status 是"事件自身状态"，
        # 不应覆盖 run 的状态；只有 run_* 三类事件才推进 run 状态机。
        status_update = None
        started_at = stored_event.started_at or stored_event.timestamp
        ended_at = None
        terminal_event_id = None

        if event.event == TraceEventType.RUN_STARTED:
            status_update = TraceStatus.RUNNING.value
        elif event.event == TraceEventType.RUN_COMPLETED:
            status_update = TraceStatus.COMPLETED.value
            ended_at = stored_event.ended_at or stored_event.timestamp
            terminal_event_id = stored_event.event_id
        elif event.event == TraceEventType.RUN_FAILED:
            status_update = (
                TraceStatus.CANCELLED.value
                if event.status == TraceStatus.CANCELLED
                else TraceStatus.FAILED.value
            )
            ended_at = stored_event.ended_at or stored_event.timestamp
            terminal_event_id = stored_event.event_id

        self._conn.execute(
            "UPDATE runs SET status = COALESCE(?, status),"
            " started_at = COALESCE(started_at, ?),"
            " ended_at = COALESCE(?, ended_at),"
            " event_count = event_count + 1,"
            " last_sequence = ?,"
            " terminal_event_id = COALESCE(?, terminal_event_id)"
            " WHERE run_id = ?",
            (
                status_update,
                started_at.isoformat(),
                ended_at.isoformat() if ended_at else None,
                next_sequence,
                terminal_event_id,
                event.run_id,
            ),
        )

    def _evict_oldest_runs_sync(self) -> None:
        run_count = self._conn.execute(
            "SELECT COUNT(*) FROM runs"
        ).fetchone()[0]
        if run_count <= self.max_runs:
            return
        stale = self._conn.execute(
            "SELECT run_id FROM runs ORDER BY created_at ASC LIMIT ?",
            (run_count - self.max_runs,),
        ).fetchall()
        for (run_id,) in stale:
            self._remove_run_rows_sync(run_id)

    def _remove_run_rows_sync(self, run_id: str) -> None:
        """底层删除：不持锁、不开事务，供已持锁的调用方在事务内复用。"""
        self._conn.execute(
            "DELETE FROM events WHERE run_id = ?", (run_id,)
        )
        self._conn.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))

    def _clear_run_sync(self, run_id: str) -> None:
        with self._thread_lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._remove_run_rows_sync(run_id)
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def _list_events_sync(
        self,
        run_id: str,
        after_sequence: Optional[int],
        limit: Optional[int],
    ) -> List[TraceEvent]:
        # 读也持锁的原因：同一连接 = 同一事务上下文。若读恰好落进另一个线程
        # 的 BEGIN..COMMIT 中间，会看到未提交的中间态（脏读）。
        # 持锁后所有操作串行，读到的永远是已提交的完整状态。
        with self._thread_lock:
            query = (
                "SELECT payload FROM events WHERE run_id = ? AND sequence > ?"
                " ORDER BY sequence"
            )
            params: list = [
                run_id,
                after_sequence if after_sequence is not None else -1,
            ]
            if limit is not None:
                query += " LIMIT ?"
                params.append(limit)
            rows = self._conn.execute(query, params).fetchall()
            return [TraceEvent.model_validate_json(row[0]) for row in rows]

    def _list_runs_sync(self, thread_id: str) -> List[RunSummary]:
        with self._thread_lock:
            rows = self._conn.execute(
                "SELECT run_id, thread_id, status, started_at, ended_at,"
                " event_count, last_sequence FROM runs WHERE thread_id = ?"
                " ORDER BY created_at DESC",
                (thread_id,),
            ).fetchall()
            return [self._summary_from_row(row) for row in rows]

    def _get_run_sync(self, run_id: str) -> Optional[RunSummary]:
        with self._thread_lock:
            row = self._conn.execute(
                "SELECT run_id, thread_id, status, started_at, ended_at,"
                " event_count, last_sequence FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            return self._summary_from_row(row) if row is not None else None

    def _reserve_run_sync(self, thread_id: str, run_id: str) -> RunSummary:
        with self._thread_lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT thread_id FROM runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if row is not None:
                    if row[0] != thread_id:
                        raise ValueError(
                            "run_id is already assigned to another thread"
                        )
                    summary = self._get_run_sync(run_id)
                    assert summary is not None
                    self._conn.execute("COMMIT")
                    return summary
                self._conn.execute(
                    "INSERT INTO runs (run_id, thread_id, status,"
                    " created_at) VALUES (?, ?, ?, ?)",
                    (run_id, thread_id, TraceStatus.PENDING.value, utc_now_iso()),
                )
                self._conn.execute("COMMIT")
                return RunSummary(
                    thread_id=thread_id,
                    run_id=run_id,
                    status=TraceStatus.PENDING,
                )
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _summary_from_row(row) -> RunSummary:
        return RunSummary(
            thread_id=row[1],
            run_id=row[0],
            status=TraceStatus(row[2]),
            started_at=_parse_iso(row[3]),
            ended_at=_parse_iso(row[4]),
            event_count=row[5],
            last_sequence=row[6],
        )

    # ---------- async 门面：把同步 sqlite 操作投递到线程池 ----------

    async def reserve_run(self, thread_id: str, run_id: str) -> RunSummary:
        return await asyncio.to_thread(self._reserve_run_sync, thread_id, run_id)

    async def append(self, event: TraceEvent) -> TraceEvent:
        return await asyncio.to_thread(self._append_sync, event)

    async def list_events(
        self,
        run_id: str,
        after_sequence: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> List[TraceEvent]:
        return await asyncio.to_thread(
            self._list_events_sync, run_id, after_sequence, limit
        )

    async def list_runs(self, thread_id: str) -> List[RunSummary]:
        return await asyncio.to_thread(self._list_runs_sync, thread_id)

    async def get_run(self, run_id: str) -> Optional[RunSummary]:
        return await asyncio.to_thread(self._get_run_sync, run_id)

    async def clear_run(self, run_id: str) -> None:
        await asyncio.to_thread(self._clear_run_sync, run_id)

    async def clear_all(self) -> None:
        def _clear() -> None:
            with self._thread_lock:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    self._conn.execute("DELETE FROM events")
                    self._conn.execute("DELETE FROM runs")
                    self._conn.execute("COMMIT")
                except BaseException:
                    self._conn.execute("ROLLBACK")
                    raise

        await asyncio.to_thread(_clear)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    return datetime.fromisoformat(value)


# 单例换成落盘实现：内存版保留在上方，既是对照也是 InMemory 单测的目标。
# 服务重启后 trace 事件从 output/trace_store.db 恢复，前端点旧会话即可回放。
trace_store = SqliteTraceStore()
