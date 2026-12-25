import asyncio
import concurrent.futures
import functools
import inspect
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union
from uuid import uuid4

from fastapi import WebSocket

from api.context import (
    get_current_agent_context,
    get_current_entity_context,
    get_current_parent_context,
    get_run_context,
    get_thread_context,
)
from api.trace_models import (
    TraceError,
    TraceEvent,
    TraceEventType,
    TraceNodeType,
    TraceStatus,
)
from api.trace_serializer import normalize_trace_error, sanitize_for_trace
from api.trace_store import trace_store

try:
    import builtins
except ImportError:
    builtins = None


SEND_TIMEOUT_SECONDS = 5.0
EmissionResult = Union[
    TraceEvent,
    "asyncio.Task[TraceEvent]",
    "concurrent.futures.Future[TraceEvent]",
]

'''
@dataclass 可以用来装饰存放数据的类，可以自动生成__eq__、__repr__、__init__等样板方法。
__eq__方法对比的是两个实例的字段只是否一致。两个客户端连接同一个thread_id、run_id时，需要返回两个WebSocket连接。但如果使用__eq__方法的话，因为两个实例字段值一致，只会返
回一个连接，不符合功能预期。所以设置eq=False，让对比回归object默认行为，对比内存地址，这样两个实例就完全都是独立的。

default_factory的作用是用来给dataclass字段指定一个工厂函数，在每次创建实例时调用它来生成默认值———关键是每个实例拿到独立的新对象，而不是共享同一个默认值。
'''
@dataclass(eq=False)
class ConnectionState:
    websocket: WebSocket
    thread_id: str
    run_id: Optional[str]
    # 控制缓冲回放期和直播期
    replaying: bool = True
    pending: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class ConnectionManager:
    """Broadcast WebSocket connections grouped by run, with thread fallback."""

    def __init__(self) -> None:
        self.active_connections: Dict[
            Optional[str],
            Dict[int, ConnectionState],
        ] = {}
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock = asyncio.Lock()

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop

        # monitor是模块级的全局变量，而函数里的名字是调用时才查找的，不是定义时
        monitor.set_websocket_manager(self)
        print(f"[Monitor] ConnectionManager bound to loop: {id(loop)}")

    async def connect(
        self,
        websocket: WebSocket,
        thread_id: str,
        run_id: Optional[str] = None,
    ) -> ConnectionState:
        await websocket.accept()
        state = ConnectionState(
            websocket=websocket,
            thread_id=thread_id,
            run_id=run_id,
        )
        async with self._lock:

            """
            active_connections 是两层字典，外层按 run_id 分组，内层一条连接一个条目。setdefault(key, {}) 的意思是“取出 key 对应的值，
            没有就先放一个空字典再返回”。所以这行就是：找到或新建这个 run 的分组，把当前连接登记进去。
            """
            self.active_connections.setdefault(run_id, {})[id(websocket)] = state
        return state

    async def complete_replay(
        self,
        state: ConnectionState,
        historical_events: List[TraceEvent],
    ) -> None:
        """Finish catch-up without a history/live gap.

        The connection is registered as ``replaying`` before history is read.
        Broadcasts that race with that read are buffered in ``state.pending``.
        A per-connection send lock serializes the sorted catch-up batch ahead of
        subsequent live sends. An event may be observed in both history and the
        pending buffer, so event_id is used to de-duplicate it.
        """

        failed = False
        async with state.send_lock:
            async with self._lock:
                if not self._contains_state_locked(state):
                    return
                payloads = {
                    # JSON兼容的dict
                    event.event_id: event.model_dump(mode="json")
                    for event in historical_events
                }
                # dict.update() 是字典的原地合并方法：把另一个字典（或键值对来源）的内容写进当前字典。
                payloads.update(state.pending)
                state.pending.clear()
                state.replaying = False

            ordered = sorted(
                payloads.values(),
                key=lambda payload: int(payload.get("sequence", 0)),
            )
            for payload in ordered:
                try:
                    await asyncio.wait_for(
                        state.websocket.send_json(payload),
                        timeout=SEND_TIMEOUT_SECONDS,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    failed = True
                    break
        if failed:
            await self.disconnect(state.websocket, state.run_id)

    async def disconnect(
        self,
        websocket: WebSocket,
        run_id: Optional[str] = None,
    ) -> None:
        async with self._lock:

            # 把这条连接从run_id分组中删除，如果删完之后run_id分组空了的话，把这个分组本身也删除掉
            if run_id in self.active_connections:

                # default: 如果key不存在，返回这个默认值，而不是抛异常
                self.active_connections[run_id].pop(id(websocket), None)
                if not self.active_connections[run_id]:
                    self.active_connections.pop(run_id, None)
                return

            # 当调用方给的run_id，在注册表的外层键里根本不存在时，进入下方判断，使用真正的身份键id(websocket)全注册表寻找该连接
            # dict.items() 返回字典的 键值对视图，返回的不是列表，不是元组，而是一个视图对象（View），<class 'dict_items'>
            for key, connections in list(self.active_connections.items()):
                if id(websocket) in connections:
                    connections.pop(id(websocket), None)
                    if not connections:
                        self.active_connections.pop(key, None)
                    return

    async def broadcast_event(self, event: TraceEvent) -> None:
        payload = event.model_dump(mode="json")
        live_states: List[ConnectionState] = []
        async with self._lock:
            candidates = list(
                self.active_connections.get(event.run_id, {}).values()
            ) + list(self.active_connections.get(None, {}).values())
            for state in candidates:
                if state.thread_id != event.thread_id:
                    continue
                if state.replaying:
                    state.pending[event.event_id] = payload
                else:
                    live_states.append(state)

        if live_states:
            await asyncio.gather(
                # 使用*进行解包，(self._send_to_state(state, payload) for state in live_states)为生成器表达式
                *(self._send_to_state(state, payload) for state in live_states),
                return_exceptions=True,
            )

    async def send_personal_message(
        self,
        message: str,
        websocket: WebSocket,
    ) -> None:
        await websocket.send_text(message)

    async def send_to_connection(
        self,
        state: ConnectionState,
        payload: Dict[str, Any],
    ) -> None:
        await self._send_to_state(state, sanitize_for_trace(payload))

    # 找到该thread_id下所有的state，向其下所有的state发送消息
    async def send_to_thread(
        self,
        message: Dict[str, Any],
        thread_id: str,
    ) -> None:
        """Compatibility broadcaster for non-trace messages."""

        payload = sanitize_for_trace(message)
        states: List[ConnectionState] = []
        async with self._lock:
            for connections in self.active_connections.values():
                """
                这里不能使用append，必须使用extend。原因是：
                - append(x): 把x本身当成一个元素放进去，列表长度 +1
                - extend(iterable): 把可迭代对象拆开，逐个元素放进去，长度 +N
                
                这个extend中是一个可迭代器对象，必须使用extend才行
                
                为什么这个迭代器外面没有()包裹呢？
                    因为生成器表达式作为函数调用的唯一位置参数时，可以省略自己的括号。
                """
                states.extend(
                    state
                    for state in connections.values()
                    if state.thread_id == thread_id and not state.replaying
                )
        await asyncio.gather(
            *(self._send_to_state(state, payload) for state in states),
            return_exceptions=True,
        )

    async def connection_count(self, run_id: Optional[str] = None) -> int:
        async with self._lock:
            if run_id is not None:
                return len(self.active_connections.get(run_id, {}))
            return sum(
                len(connections)
                for connections in self.active_connections.values()
            )

    async def _send_to_state(
        self,
        state: ConnectionState,
        payload: Dict[str, Any],
    ) -> None:
        failed = False

        # 这里使用锁的原因是保证一条消息的发送过程不可分割。因为send_json是一个协程，内部会await。await就意味着“我可能在这里被挂起，让别的协程先跑”。
        async with state.send_lock:
            try:
                await asyncio.wait_for(
                    state.websocket.send_json(payload),
                    timeout=SEND_TIMEOUT_SECONDS,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                failed = True
        if failed:
            await self.disconnect(state.websocket, state.run_id)

    """
    state是曾经拿到的引用，注册表是现在谁还活着的版本。
    这个函数的作用就是确认state引用仍然是注册表上当前的在册对象，不是的话，就拒绝为它做状态迁移和回放发送。
    """
    def _contains_state_locked(self, state: ConnectionState) -> bool:
        return (
            self.active_connections.get(state.run_id, {}).get(
                id(state.websocket)
            )
            is state
        )


class ToolMonitor:
    """Compatibility monitor backed by the canonical trace infrastructure."""

    """
    为什么要加""？
    
    用字符串 "ToolMonitor" 表示这是字符串形式的前向引用，Python 不会立刻求值这个注解，而是把它原样存起来，等以后需要解析时
    再延迟解析——那时候类已经定义好了，名字就能找到了。用字符串 "ToolMonitor" 表示这是字符串形式的前向引用，Python 不会立刻求值这个注解，
    而是把它原样存起来，等以后需要解析时再延迟解析——那时候类已经定义好了，名字就能找到了。
    
    函数签名里的类型注解，是在 def 语句执行的那一刻就立刻求值的，不是等函数被调用时才求值。
    注解不是在调用时求值的，而是在def语句执行时求值的————那时类体还没执行完，类名还没绑定，所以必须用字符串把求值推迟。
    
    推荐以下写法：
    from __future__ import annotations

    class ToolMonitor:
        _instance: Optional[ToolMonitor] = None   # 不加引号也不会报错
    
        def __new__(cls) -> ToolMonitor:
            ...
    """
    _instance: Optional["ToolMonitor"] = None
    websocket_manager: Optional[ConnectionManager]


    """
    __new__ 是真正"造对象"的地方，你重写它就得负责把对象造出来，所以必须调 super().__new__(cls) 让父类（最终是 object）帮你分配实例；
    用 super() 而不是写死 object，是为了让继承链正常工作；传 cls 是因为 __new__ 的第一个参数是"类"，不是实例。
    """
    def __new__(cls) -> "ToolMonitor":
        if cls._instance is None:
            instance = super().__new__(cls)
            instance.websocket_manager = None
            cls._instance = instance
        return cls._instance

    def set_websocket_manager(self, websocket_manager: ConnectionManager) -> None:
        self.websocket_manager = websocket_manager

    # 这是一个带参数的装饰器，所以包了两层decorator和wrapped
    def traced_tool(self, tool_name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Wrap a synchronous LangChain tool with paired trace events."""

        def decorator(function: Callable[..., Any]) -> Callable[..., Any]:

            # 使用标准库 inspect 获取可调用对象 function 的参数签名信息
            signature = inspect.signature(function)

            # 使用@functools.wraps(function)的作用是避免原函数的__name__、__doc__等会被wrapped覆盖
            @functools.wraps(function)
            def wrapped(*args: Any, **kwargs: Any) -> Any:
                try:
                    """
                    这样的目的是拿到结构化、规范化的tool_input，用于trace记录。
                    """

                    # 把调用时的位置参数+关键字参数按函数签名映射成BoundArguments对象。
                    # 比如函数是 def f(a, b=2)，调用 f(1, b=3) 后，bound_arguments.arguments 是 {'a': 1, 'b': 3}。
                    bound_arguments = signature.bind(*args, **kwargs)

                    # 把调用时没传但有默认值的参数补全。
                    # 比如调用 f(1)，补上 b=2，得到 {'a': 1, 'b': 2}。
                    bound_arguments.apply_defaults()

                    # 转成普通dict，作为tool_input记录到trace里。
                    tool_input: Dict[str, Any] = dict(bound_arguments.arguments)
                except TypeError:

                    # 如果bind失败（说明传入的参数和函数签名对不上，比如参数名写错、参数过多/过少），就降级为只记录kwargs，避免装饰器
                    # 本身把原本的调用搞挂————错误应由被包装的函数自己抛，而不是装饰器先抛。
                    tool_input = dict(kwargs)

                tool_call_id = str(uuid4())

                """
                datetime.now(timezone.utc) vs datetime.now()
                前者是"带时区的（aware）"，后者是"不带时区的（naive）"
                
                datetime.now() 用的是机器本地时间，但返回的对象不知道自己是哪个时区——它只是一串"年-月-日 时:分:秒"，
                没有"这是北京时间还是 UTC"的标记。这就是 naive（天真）datetime。
                datetime.now(timezone.utc) 返回的是 aware（有意识）datetime，明确标着 +00:00，表示这是 UTC 时间。
                
                datetime.now() 的结果依赖运行机器的时区设置。同样的代码，部署到不同时区的服务器，记录的时间完全不同，而且对象本身不告诉你它用的是哪个时区——你事后拿到这个值，根本没法还原。
                datetime.now(timezone.utc) 的结果是全局唯一的绝对时间点，跟机器时区无关，并且对象自带 +00:00 标记，任何时候都能还原成正确的绝对时刻。
                """
                started_at = datetime.now(timezone.utc)
                started_monotonic = time.perf_counter()
                thread_id = get_thread_context() or "legacy"
                run_id = get_run_context() or f"legacy-{uuid4()}"
                parent_id = (
                    get_current_agent_context()
                    or get_current_entity_context()
                )

                self._dispatch_trace_event(
                    event=TraceEventType.TOOL_STARTED,
                    node_type=TraceNodeType.TOOL,
                    status=TraceStatus.RUNNING,
                    entity_id=tool_call_id,
                    parent_id=parent_id,
                    tool_call_id=tool_call_id,
                    name=tool_name,
                    message=f"开始执行工具: {tool_name}",
                    started_at=started_at,
                    input=tool_input,
                    metadata={"legacy_event": "tool_start"},
                    data={"tool_name": tool_name},
                    thread_id=thread_id,
                    run_id=run_id,
                )

                try:
                    output = function(*args, **kwargs)
                except BaseException as exc:
                    self._dispatch_trace_event(
                        event=TraceEventType.TOOL_FAILED,
                        node_type=TraceNodeType.TOOL,
                        status=TraceStatus.FAILED,
                        entity_id=tool_call_id,
                        parent_id=parent_id,
                        tool_call_id=tool_call_id,
                        name=tool_name,
                        message=f"工具执行失败: {tool_name}",
                        started_at=started_at,
                        ended_at=datetime.now(timezone.utc),
                        duration_ms=int(
                            (time.perf_counter() - started_monotonic) * 1_000
                        ),
                        input=tool_input,
                        error=exc,
                        metadata={"legacy_event": "tool_error"},
                        data={"tool_name": tool_name},
                        thread_id=thread_id,
                        run_id=run_id,
                    )
                    raise

                self._dispatch_trace_event(
                    event=TraceEventType.TOOL_COMPLETED,
                    node_type=TraceNodeType.TOOL,
                    status=TraceStatus.COMPLETED,
                    entity_id=tool_call_id,
                    parent_id=parent_id,
                    tool_call_id=tool_call_id,
                    name=tool_name,
                    message=f"工具执行完成: {tool_name}",
                    started_at=started_at,
                    ended_at=datetime.now(timezone.utc),
                    duration_ms=int(
                        (time.perf_counter() - started_monotonic) * 1_000
                    ),
                    input=tool_input,
                    output=output,
                    metadata={"legacy_event": "tool_complete"},
                    data={"tool_name": tool_name},
                    thread_id=thread_id,
                    run_id=run_id,
                )
                return output

            return wrapped

        return decorator

    def _dispatch_trace_event(self, **kwargs: Any) -> None:
        """Schedule trace delivery without changing the wrapped tool outcome."""

        try:
            self._dispatch(self.emit_event(**kwargs))
        except Exception as exc:
            print(
                "[Monitor] Scheduled lifecycle trace emission failed: "
                f"{type(exc).__name__}"
            )

    async def emit_event(
        self,
        *,
        event: TraceEventType,
        node_type: Optional[TraceNodeType] = None,
        status: Optional[TraceStatus] = None,
        entity_id: Optional[str] = None,
        parent_id: Optional[str] = None,
        source_id: Optional[str] = None,
        target_id: Optional[str] = None,
        tool_call_id: Optional[str] = None,
        name: Optional[str] = None,
        message: Optional[str] = None,
        started_at: Optional[datetime] = None,
        ended_at: Optional[datetime] = None,
        duration_ms: Optional[int] = None,
        input: Any = None,
        output: Any = None,
        error: Union[TraceError, Dict[str, Any], str, BaseException, None] = None,
        metadata: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
        thread_id: Optional[str] = None,
        run_id: Optional[str] = None,
    ) -> TraceEvent:
        resolved_thread_id = thread_id or get_thread_context() or "legacy"
        resolved_run_id = run_id or get_run_context() or f"legacy-{uuid4()}"
        safe_metadata = sanitize_for_trace(metadata or {})
        safe_data = sanitize_for_trace(data or {})
        safe_name = sanitize_for_trace(name)
        safe_message = sanitize_for_trace(message)
        trace_event = TraceEvent(
            thread_id=resolved_thread_id,
            run_id=resolved_run_id,
            event=event,
            node_type=node_type,
            status=status,
            entity_id=entity_id or get_current_entity_context(),
            parent_id=parent_id or get_current_parent_context(),
            source_id=source_id,
            target_id=target_id,
            tool_call_id=tool_call_id,
            name=safe_name if isinstance(safe_name, str) else None,
            message=safe_message if isinstance(safe_message, str) else None,
            started_at=started_at,
            ended_at=ended_at,
            duration_ms=duration_ms,
            input=sanitize_for_trace(input),
            output=sanitize_for_trace(output),
            error=normalize_trace_error(error),
            metadata=safe_metadata if isinstance(safe_metadata, dict) else {},
            data=safe_data if isinstance(safe_data, dict) else {},
        )

        # Persistence is the delivery boundary: never broadcast an event that
        # cannot subsequently be recovered from the trace store.
        stored_event = await trace_store.append(trace_event)
        if self.websocket_manager is not None:
            try:

                await self.websocket_manager.broadcast_event(stored_event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(
                    "[Monitor] Trace broadcast failed "
                    f"for event_id={stored_event.event_id}: {type(exc).__name__}"
                )

        payload = stored_event.model_dump(mode="json")
        if (
            builtins is not None
            and hasattr(builtins, "runtime")
            and hasattr(builtins.runtime, "stream_writer")
        ):
            try:
                builtins.runtime.stream_writer(payload)
            except Exception as exc:
                print(
                    "[Monitor] Runtime stream writer failed "
                    f"for event_id={stored_event.event_id}: {type(exc).__name__}"
                )
        print(
            f"[Monitor:{stored_event.event.value}] "
            f"run_id={stored_event.run_id} sequence={stored_event.sequence}"
        )
        return stored_event

    def _emit(
        self,
        event_type: str,
        message: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> EmissionResult:
        """Compatibility adapter for the original monitor event names."""

        legacy_data = data or {}
        common = {
            "message": message,
            "data": legacy_data,
            "metadata": {"legacy_event": event_type},
            # Resolve ContextVars before a cross-thread coroutine is scheduled.
            "thread_id": get_thread_context(),
            "run_id": get_run_context(),
        }
        if event_type == "tool_start":
            tool_call_id = str(uuid4())
            awaitable = self.emit_event(
                event=TraceEventType.TOOL_STARTED,
                node_type=TraceNodeType.TOOL,
                status=TraceStatus.RUNNING,
                entity_id=tool_call_id,
                parent_id=(
                    get_current_agent_context()
                    or get_current_entity_context()
                ),
                tool_call_id=tool_call_id,
                name=legacy_data.get("tool_name"),
                input=legacy_data.get("args"),
                **common,
            )
        elif event_type == "assistant_call":
            # The legacy signal denotes invocation, so it maps to agent_started.
            entity_id = str(uuid4())
            awaitable = self.emit_event(
                event=TraceEventType.AGENT_STARTED,
                node_type=TraceNodeType.AGENT,
                status=TraceStatus.RUNNING,
                entity_id=entity_id,
                parent_id=get_current_entity_context(),
                name=legacy_data.get("assistant_name"),
                input=legacy_data.get("args"),
                **common,
            )
        elif event_type == "task_result":
            awaitable = self.emit_event(
                event=TraceEventType.RUN_COMPLETED,
                node_type=TraceNodeType.RUN,
                status=TraceStatus.COMPLETED,
                entity_id=get_run_context(),
                output=legacy_data.get("result"),
                **common,
            )
        elif event_type == "session_created":
            awaitable = self.emit_event(
                event=TraceEventType.SESSION_CREATED,
                node_type=TraceNodeType.RUN,
                status=TraceStatus.RUNNING,
                entity_id=get_run_context(),
                output={"path": legacy_data.get("path")},
                **common,
            )
        elif event_type == "error":
            awaitable = self.emit_event(
                event=TraceEventType.RUN_FAILED,
                node_type=TraceNodeType.RUN,
                status=TraceStatus.FAILED,
                entity_id=get_run_context(),
                error=message,
                **common,
            )
        else:
            try:
                canonical_event = TraceEventType(event_type)
            except ValueError:
                canonical_event = TraceEventType.MESSAGE_SENT
            awaitable = self.emit_event(event=canonical_event, **common)
        return self._dispatch(awaitable)

    def report_tool(
        self,
        tool_name: str,
        args: Optional[Dict[str, Any]] = None,
    ) -> EmissionResult:
        return self._emit(
            "tool_start",
            f"开始执行工具: {tool_name}",
            {"tool_name": tool_name, "args": args},
        )

    def report_assistant(
        self,
        assistant_name: str,
        args: Optional[Dict[str, Any]] = None,
    ) -> EmissionResult:
        return self._emit(
            "assistant_call",
            f"正在调用助手: {assistant_name}",
            {"assistant_name": assistant_name, "args": args},
        )

    def report_task_result(self, result: str) -> EmissionResult:
        return self._emit(
            "task_result",
            "任务执行完成",
            {"result": result},
        )

    def report_session_dir(self, path: str) -> EmissionResult:
        return self._emit(
            "session_created",
            f"工作目录已创建: {path}",
            {"path": path},
        )

    @staticmethod
    def _dispatch(awaitable: Awaitable[TraceEvent]) -> EmissionResult:
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        """
        - Task是协程的“运行态容器”：协程是说明书（协程对象本身只是描述了一段异步流程，它自己不会运行，也不绑定任何事件循环），Task是把它排进事件循环后拿到的
        “回执”，可以查询状态、等结果、取消它。
        
        - add_done_callback是必要的：这个后台任务没有await，如果它内部抛了异常，异常就臣在任务里没人管，进程退出时才打印'Task exception was never retrieved'。
        _log_task_failure在任务结束时主动调task.exception()————既打了日志，又“消费”了异常，让它在第一时间被处理，这事后台任务的标准礼仪。
        
        """
        if current_loop is not None:
            task = current_loop.create_task(awaitable)
            task.add_done_callback(ToolMonitor._log_task_failure)
            return task

        """
        LangGraph执行同步工具时不会阻塞事件循环去直接跑，而是丢进线程池里执行。工作线程没有事件循环，所以工具埋点想发送异步事件时，本线程没有事件循环
        来执行，只能送到主线程中的事件循环中执行。
        """
        # server.py 启动时 manager.set_loop(asyncio.get_running_loop()) 把主循环存下来
        manager_loop = manager.loop
        if manager_loop is not None and manager_loop.is_running():
            """
            这是从任意线程把携程安全投递到指定事件循环的标准API，把协程包装成Task排进目标循环的队列。
            """
            future = asyncio.run_coroutine_threadsafe(awaitable, manager_loop)
            return future
        return asyncio.run(awaitable)

    @staticmethod
    def _log_task_failure(task: "asyncio.Task[TraceEvent]") -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            print(
                "[Monitor] Scheduled trace emission failed: "
                f"{type(error).__name__}"
            )


monitor = ToolMonitor()
manager = ConnectionManager()
