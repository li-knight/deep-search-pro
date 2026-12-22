## A 组：地基

**#1 — `@dataclass(eq=False)` + `field(default_factory=...)`**（`monitor.py:44-52`）

`@dataclass` 默认会生成按**字段值**比较的 `__eq__`。这有两个隐患：一是两个连到同一个 run 的不同连接，字段几乎一样（thread_id、run_id 相同），值比较会判定它们“相等”；二是 dataclass 一旦生成 `__eq__`，同时会把 `__hash__` 置为 `None`，实例变成**不可哈希**——没法放进 set。`eq=False` 让它退回 `object` 的默认行为：按身份（内存地址）比较和哈希。这正合这个类的用途：每个 `ConnectionState` 就该是“它自己”，不该有两个实例被误判为同一个。

`field(default_factory=dict)` 解决的是 Python 的经典陷阱：函数默认参数在定义时求值一次，如果写 `pending: Dict = {}`，所有实例会**共享同一个字典**。`default_factory` 让每个实例创建时各自调一次 `dict()`/`asyncio.Lock()` 造新对象（`:50-51` 的 `pending` 和 `send_lock` 都是这么写的）。

**#2 — `functools.wraps`**（`monitor.py:264`）

`traced_tool` 返回的 `wrapped` 会顶替原函数。如果不加 `@functools.wraps(function)`，`wrapped` 的 `__name__` 是 `"wrapped"`、docstring 是空的、`__wrapped__` 不存在。还记得第 4 步讲的装饰器叠放吗——`@tool` 拿到的就是 `wrapped`，它靠 `__name__` 生成工具名、靠 docstring 生成给 LLM 看的工具描述、靠 `inspect.signature` 生成参数 Schema。`functools.wraps` 会把这些元信息（包括 `__wrapped__` 指针）拷贝过来，`inspect.signature` 顺着 `__wrapped__` 穿透包装层拿到**原函数的签名**——所以工具 Schema 不会变成 `(*args, **kwargs)`。**忘了 wraps，工具对外暴露的名字和参数说明就全坏了，而且静默无报错。**

**#3 — `inspect.signature().bind()`**（`monitor.py:262, 266-271`）

埋点要记录“工具被传了什么参数”，但 `wrapped(*args, **kwargs)` 收到的是一坨位置参数，比如调用方传了 `internet_search("AI news", "news")`，你只知道 `args=("AI news", "news")`，不知道哪个对应 `query` 哪个对应 `topic`。`signature.bind(*args, **kwargs)` 按原函数签名把实参映射回参数名，`apply_defaults()` 再把没传的参数用默认值补齐——得到一个干净的 `{query: ..., topic: ..., max_results: 5, ...}` 字典，直接当事件的 `input`。`:270-271` 的 `except TypeError` 是兜底：万一绑定失败（比如函数签名里有 `*args` 透传的怪形态），退而求其次只记 kwargs。

**#4 — `__new__` 单例**（`monitor.py:248-253`）

```python
def __new__(cls):
    if cls._instance is None:
        instance = super().__new__(cls)
        instance.websocket_manager = None
        cls._instance = instance
    return cls._instance
```

单例的目的是：工具埋点在任何模块 `from api.monitor import monitor`，拿到的都必须是同一个对象（否则 websocket_manager 的绑定会丢）。`__new__` 是对象**创建**的钩子，每次 `ToolMonitor()` 都会先走它，第二次起直接返回缓存实例。注意这个类没定义 `__init__`，所以重复调用不会重置属性。实际这里还有双保险——文件末尾 `monitor.py:597-598` 的模块级 `monitor = ToolMonitor()` 意味着 Python 的模块缓存本身也保证了单份。

**#5 — 类型别名里的前向引用字符串**（`monitor.py:37-41`）

```python
EmissionResult = Union[
    TraceEvent,
    "asyncio.Task[TraceEvent]",
    "concurrent.futures.Future[TraceEvent]",
]
```

这个别名在模块加载时就求值，而后两项加了引号——引号让它们变成“惰性”的前向引用，**不在加载时真正执行下标运算**。为什么要在意？`asyncio.Task[...]` 这种泛型下标在 Python 3.9+ 才支持，加引号后老版本解释器也不会炸。这是类型标注兼容性写法，纯注解用途，运行时没有任何行为。

**#6 — 时区感知 UTC 时间 + 双时钟**（`monitor.py:274-275` 等）

Trace 里时间戳全是 `datetime.now(timezone.utc)`（aware），不用裸 `datetime.now()`（naive）。原因是 `trace_models.py:114-124` 的校验器**强制要求**带时区——naive 时间在不同时区的机器之间没有可比性，排序会错乱；统一转成 UTC 后全局单调可比。

另一个容易被忽略的搭配：代码里同时用了**两个时钟**——`started_at = datetime.now(timezone.utc)`（挂钟，给人看、写进事件）和 `started_monotonic = time.perf_counter()`（单调钟，算耗时用）。为什么算耗时不用挂钟差？因为挂钟会被 NTP 校时、夏令时拨动，“开始 10:00:00、结束 10:00:03”差值可能是 3 秒也可能是 1 小时；`perf_counter` 只进不退，专治 duration。这个“挂钟记时刻、单调钟算间隔”的双钟模式是通用最佳实践。

---

## B 组：asyncio 核心

**#7 — `create_task` 与 fire-and-forget**（`monitor.py:575`）

`loop.create_task(awaitable)` 把协程排进事件循环立刻返回一个 Task，调用方**不等它**就继续干自己的事。对埋点来说正合适：工具的执行不该被“发事件”拖住。代价是“发射后不管”的两个经典问题——① 任务炸了没人看见（下一点的解药）；② CPython 文档警告事件循环只持弱引用，任务可能被垃圾回收（解药是留一个强引用；这里任务生命周期极短且挂了回调，实践中可接受）。

**#8 — 单线程为什么还要 `asyncio.Lock`**（`monitor.py:63, 82, 102...`）

关键认知：**单线程 ≠ 没有并发**。并发来自 `await`——每个 await 点都是一次“让出控制权”，其他协程可以趁虚而入。拿 `broadcast_event` 举例：它要先遍历连接分类，再逐个发送。如果没有锁，协程 A 在遍历中途 `await` 了发送，协程 B 同时执行 `disconnect` 改掉了字典——A 正在迭代的集合被改了（字典在迭代中增删直接抛 `RuntimeError`）。`async with self._lock` 保证“分类”这个检查-然后-行动（check-then-act）的复合操作在 await 交错下不被打断。锁保护的从来不是 CPU 指令，而是**跨越 await 点的逻辑原子性**。

**#9 — `asyncio.wait_for` 超时**（`monitor.py:119-122, 222-225`）

`await asyncio.wait_for(state.websocket.send_json(payload), timeout=5)` 的语义：内部把 `send_json` 包成一个 Task，最多等 5 秒；到点就**取消那个 Task** 并抛 `TimeoutError`。为什么必须有它？WebSocket 的 `send` 写的是 TCP 缓冲区，如果客户端假死（断网但没挥手），写操作可能**无限期阻塞**——一个卡死的连接就能拖住整个广播循环。5 秒封顶后，卡死连接被判定为 failed → disconnect（见 #22）。

**#10 — `gather(..., return_exceptions=True)`**（`monitor.py:164-168, 200-203`）

广播要给 N 个连接并发发消息。`asyncio.gather` 默认行为是“第一个异常直接抛出”，但那会让**其他连接的发送结果被丢弃**、异常未被观察。`return_exceptions=True` 改为“所有任务都跑完，异常作为值放进结果列表”——一个连接发失败不影响其他连接收到消息。这里其实是双保险：`_send_to_state` 内部已经自己 try 住异常并负责 disconnect 了，gather 这层只是保证万一有漏网的也不炸调用方。

**#11 — `CancelledError` 的处理哲学**（`monitor.py:123-124, 226-227` 两处成对出现）

```python
except asyncio.CancelledError:
    raise
except Exception:
    failed = True
```

Python 3.8 起 `CancelledError` 改继承 `BaseException`——也就是说**它本来就不会被 `except Exception` 捕获**。那为什么还要显式写这两行？两个原因：① 兼容与自文档——3.7 及更早它继承 `Exception`，不显式抛出就会被吞；② 防御未来有人把 `except Exception` 改成 `except BaseException`。吞掉取消有多严重？`wait_for` 靠取消内部任务实现超时（#9），服务关闭靠取消清理后台任务——如果哪层把取消吞了，超时机制和优雅停机**全部失灵**。规则：取消信号只许传递，不许消化。

**#12 — `add_done_callback` + `task.exception()`**（`monitor.py:576, 585-594`）

fire-and-forget 的任务（#7）异常没人 await，就永远不会被观察到——Python 只会在日志里留一句冷漠的 "Task exception was never retrieved"。解药是完成回调：任务结束时自动调用 `_log_task_failure(task)`。注意回调里的顺序：**必须先查 `task.cancelled()`**，因为对已取消的任务调 `.exception()` 会抛 `CancelledError`；然后 `.exception()` 取出异常打日志。这个组合就是“后台任务 + 异常可观测”的标准姿势。

**#13 — `asyncio.run` 兜底**（`monitor.py:583`）

`_dispatch` 的第三级：当前线程既没有运行中的循环、manager 也没绑定循环（比如你单独写个脚本直接调 `generate_markdown.invoke(...)` 测试工具），就 `asyncio.run(awaitable)` 临时造一个循环把协程跑完跑干。注意它**只能**在没有循环时用——在服务器里嵌套调用会抛 "cannot be called from a running event loop"。这是让工具在“测试脚本”和“生产服务”两种环境都能跑的兼容设计。

---

## C 组：跨线程（最难的部分）

**#14 — 同步工具跑在线程池里，那个线程没有事件循环**

这是理解 `_dispatch` 为什么存在的**前提事实**。LangGraph 执行异步图时遇到同步工具（我们的 `@tool` 都是同步的），不会阻塞事件循环去直接跑，而是丢进线程池（executor）里执行。事件循环是**每线程至多一个**的东西，工作线程是从池子里借来的裸线程——**它没有、也不会有事件循环**。所以工具埋点想“发个异步事件”时，处境是：手里有个协程，但本线程没有任何东西能驱动它。怎么把它送到能驱动它的地方（主循环）？这就是接下来三点的主题。

**#15 — `asyncio.get_running_loop()` 探测**（`monitor.py:569-572`）

```python
try:
    current_loop = asyncio.get_running_loop()
except RuntimeError:
    current_loop = None
```

`get_running_loop()`：**当前线程**正在跑事件循环且代码处在协程里才返回它，否则抛 `RuntimeError`。这个 try/except 就是“我在哪”的探测器：返回了 → 我在主循环线程里（情况 A）；抛了 → 我在工作线程（情况 B）或裸脚本（情况 C）。注意别和老的 `get_event_loop()` 混淆——后者在主线程会“顺手创建”一个循环，语义模糊，已被弃用于这种用途；`get_running_loop()` 的“有就是有、没有就炸”才是干净的探测。

**#16 — `run_coroutine_threadsafe`**（`monitor.py:579-582`）

```python
future = asyncio.run_coroutine_threadsafe(awaitable, manager_loop)
```

这是从**任意线程**把协程安全投递到指定事件循环的标准 API。底层是 `loop.call_soon_threadsafe`（唯一允许跨线程触碰循环的入口），把协程包装成 Task 排进目标循环的队列。三个要点：

- 返回值是 **`concurrent.futures.Future`**（线程安全版），不是 asyncio.Task——因为调用方在工作线程，没法 await asyncio 对象；这里没人调 `.result()`，等于跨线程版的 fire-and-forget。
- `manager.loop` 是哪来的？`server.py:82-83` 启动时 `manager.set_loop(asyncio.get_running_loop())` 把主循环存下来。**没有这一步，情况 B 彻底没救**——工作线程手里有协程，却不知道该投给哪个循环。
- 如果目标循环没在跑（服务正在关闭），投递无效——`:580` 的 `manager_loop.is_running()` 检查就是在防这个。

**#17 — ContextVar 跨线程传播的不对称**（`monitor.py:276-281, 462-465`）

这是全文件最隐蔽的知识点。两个方向的行为**完全相反**：

- **主循环 → 工作线程**（工具执行）：`run_in_executor` / `asyncio.to_thread` 会把提交时的 contextvars 上下文**复制一份**带进工作线程。所以工具里 `get_thread_context()` 能读到主协程设置的 `thread_id`——第 9 步讲的“随管理局部变量”在工具里依然生效。
- **工作线程 → 主循环**（埋点投递）：`run_coroutine_threadsafe` **不复制**调用方上下文。协程被排进主循环后，运行在主循环自己的 context 里，工作线程 set 过的值一概看不见。

后果：如果 `emit_event` 协程内部才去 `get_thread_context()`，拿到的是 `None`——事件会变成 `thread_id="legacy"`，和真实 run 断开关联。解药就是 `:462-465` 那行注释说的："**Resolve ContextVars before a cross-thread coroutine is scheduled**"——在 `traced_tool` 和 `_emit` 里，趁还在工作线程、context 还活着的时候把值读出来，**作为普通参数**塞进事件数据，跨线程传参数而不是传上下文。

---

## D 组：并发正确性设计

**#18 — 二级连接注册表**（`monitor.py:58-61, 83`）

```python
active_connections: Dict[Optional[str], Dict[int, ConnectionState]]
# 外层键 run_id；内层键 id(websocket)
```

外层按 `run_id` 分组，还有一个特殊组 **`None`**：`/ws/{thread_id}` 不带 run_id 连进来的连接属于它，表示“监听整个会话，不挑 run”——广播时两组候补都会被检查（`:153-155`），再按 `thread_id` 二次过滤（`:157`）。内层为什么用 `id(websocket)`（一个整数）当键而不是 WebSocket 对象本身？`id()` 永远可用、天然唯一、不依赖对象可哈希性的实现细节。`disconnect`（`:131-147`）有两套路径：知道 run_id 就直奔那个组；不知道就全表扫描按 `id` 找——代价小（连接数少），换来接口宽容。组空了顺手摘除，避免 `None` 组之类的空壳累积。

**#19 ★ — replaying 状态机 + pending 缓冲**（`monitor.py:49, 86-129, 159-160`）

详细时序推演放在最后的总串讲里，这里先给设计思想的浓缩版：重连恢复最大的敌人是“**历史读取**”这个动作本身要花时间（它是异步的），而实时事件不会等你读完才产生。如果不做任何处理，“读历史”和“来新事件”这两个流会交错，结果不是丢事件就是乱序。解法是给连接加一个中间态 `replaying=True`：这个状态下的连接不参与实时广播，新事件全部暂存进 `state.pending`；等历史读完，在 `complete_replay` 里把两股水汇到一起（去重、排序），一次性放行。**本质是“用缓冲把并发的两条流串行化”。**

**#20 — 锁的获取顺序 + 锁内不做慢 I/O**（`monitor.py:101-116`）

看 `complete_replay` 的锁结构：

```python
async with state.send_lock:        # 外层：连接的私人锁
    async with self._lock:         # 内层：全局注册表锁
        # 只做内存操作：合并 payloads、清 pending、翻转 replaying
    # ↑ 全局锁在这里已释放
    for payload in ordered:        # 网络发送在全局锁外！
        await websocket.send_json(payload)
```

两个原则都在这段代码里：

- **锁顺序恒定**：永远 `send_lock → _lock`，从不反向。死锁的充分条件是“两个协程以不同顺序获取两把锁”（A 拿 1 等 2，B 拿 2 等 1）。全文件只有这一处嵌套拿锁，顺序唯一，死锁在结构上不可能发生。
- **临界区只放内存操作**：合并字典、翻标志位——微秒级。真正的网络 I/O（可能慢、可能超时 5 秒）发生在全局锁**之外**。如果发送也在全局锁里，一个慢连接会把 `broadcast_event` 的加锁请求全部堵住，全系统的广播都被它拖死。`send_lock` 的职责因此很纯粹：保证**这一条连接**上的补发和后续实时发送严格串行（补发没放完，实时消息插不进来）——这正是时序不乱的保证（详见总串讲）。

**#21 — 事件去重与排序**（`monitor.py:105-116`)

历史和缓冲可能各含同一条事件（总串讲里推演）。合并手法很 Python：`payloads` 以 `event_id` 为键的字典——历史先灌入，`payloads.update(state.pending)` 让缓冲中的同名键**覆盖**（同一事件内容一致，覆盖即去重）；然后 `sorted(..., key=sequence)` 统一排序。字典吃掉重复，排序恢复次序，两行完成“不重不乱”。

**#22 — 死连接治理**（`monitor.py:214-231, 128-129`）

TCP 对“对端拔网线”是无感的——不发数据就永远不知道对端死了，`send` 会一直“成功”（数据进缓冲区）直到缓冲区满才阻塞。治理策略是三段式：① 每次发送套 5 秒超时（#9），假死连接最迟 5 秒暴露；② 任何发送异常（含超时）→ 标记 failed；③ failed → `disconnect` 从注册表摘除。被摘除后，这个客户端的后续重连走正常的重连流程（第 10 步的指数退避）。**超时是唯一可靠的死活探测，主动断开是唯一的资源回收。**

---

## E 组：架构与工程原则

**#23 ★ — 落盘即边界**（`monitor.py:417-422`）

注释原文："Persistence is the delivery boundary: never broadcast an event that cannot subsequently be recovered from the trace store."（持久化是投递的边界：永远不广播一条事后无法从 store 恢复的事件。）实现上是严格的两步：`stored_event = await trace_store.append(trace_event)` → `broadcast_event(stored_event)`。注意广播的是 **append 的返回值**——store 在 `append` 时给它盖了 `sequence` 号（`trace_store.py:114-115`），客户端断点续传依赖的序号就是这么来的；广播裸事件（没有 sequence）客户端就没法记“我收到哪了”。顺序如果反过来（先广播后落盘）会出现什么裂缝？广播成功、落盘失败的瞬间断线——客户端见过这条事件、重连时却拉不到，时序直接断裂。而现在的顺序下，**广播失败无所谓**（事件已在 store，重连补发即可），HTTP 查询和 WS 推送读的是同一份数据，天然一致。详细推演见总串讲。

**#24 — 观测永不破坏业务，业务异常必须传播**（`monitor.py:353-362, 302-324`）

一句话版本：**监控的失败只许打日志，业务的失败必须上抛。**

- `traced_tool` 里真函数抛异常：`except BaseException` 接住 → 发 `TOOL_FAILED` 事件 → **`raise` 原样重抛**（`:324`）。不重抛会怎样？LangGraph 以为工具成功了，拿着错误堆栈当返回值继续推理，故障被静默美化。
- 反方向，`_dispatch_trace_event` 把整个派发 try 包死（`:356-362`），监控挂了只打一行日志。注意它的保护范围有个微妙边界：如果派发返回的是 Task（情况 A），try 只能捕获**同步调度阶段**的错误（比如循环已关），Task 里跑出来的异常要靠 #12 的 done callback 兜底——两道防线各管一段。
- `except BaseException`（而不是 `Exception`）在这里是刻意的：`KeyboardInterrupt`、取消等极端信号发生时，也该留一条 FAILED 事件再传播。

**#25 — 事件生命周期配对**（`monitor.py:273, 287-298, 326-347`）

每次工具调用生成一个 `tool_call_id`，`TOOL_STARTED` / `TOOL_COMPLETED` / `TOOL_FAILED` 三个事件**共用同一个 id**。主智能体循环（第 5 步）对子智能体的 `task` 调用做同样的事，只不过它用 LangGraph 天然的 ToolMessage id 配对。下游消费者靠这个 id 做两件事：前端 `state.js` 把 started 和终态**折叠成一条记录**（并把 started 里的 input 合并进来）；Inspector 里你看到的“耗时”就是配对两端的时间差。没有这个锚点，并发调用的开始/结束事件会交错成无法归组的散沙。

**#26 — 装饰器叠放顺序**（对照 `tools/tavily_tool.py:27-28`）

```python
@tool                          # 后生效：包装"已带埋点的函数"
@monitor.traced_tool("...")    # 先生效：包装裸函数
def internet_search(...):
```

自下而上生效：`traced_tool` 先把裸函数包成埋点版（`functools.wraps` 保住了名字、docstring、签名）；`@tool` 再基于这个埋点版构建 LangChain Tool。运行时调用链：LLM → `tool.invoke()` → 埋点层（发 STARTED）→ 真函数 → 埋点层（发 COMPLETED）。如果反过来写，`@tool` 先把**裸函数**变成了 Tool 对象，`traced_tool` 拿到的就是个 Tool 对象——它的 `signature.bind` 和 `wraps` 全部失灵，而且 LangGraph 调用 Tool 时根本不会路过埋点层。结果是**静默失效**：不报错，但 Trace 里永远看不到这个工具。凡是“功能靠装饰器叠加”的场景，顺序都是正确性的一部分。

**#27 — 遗留兼容层**（`monitor.py:450-565`）

`_emit` + `report_tool/report_assistant/report_task_result/report_session_dir` 是一组“翻译官”：老代码用旧事件名（`tool_start`、`assistant_call`、`task_result`……）和旧方法上报，`_emit` 把它们逐一映射成新的规范事件（`tool_start` → `TOOL_STARTED`，`assistant_call` → `AGENT_STARTED`……），并在 data 里塞 `metadata={"legacy_event": ...}` 留痕。兜底 ID（`thread_id or "legacy"`、`run_id or f"legacy-{uuid4()}"`，`:388-389`）解决的是“事件发生在 run 上下文之外”——比如单测里直接调工具，没有 run 可言；但 TraceEvent 模型**强制要求**这两个字段，与其崩溃，不如编一个隔离的假 id，让这些孤儿事件自成一组、不污染真实 run 的轨迹。

**#28 — `builtins.runtime` 外部钩子**（`monitor.py:30-33, 431-443`）

```python
try:
    import builtins
except ImportError:
    builtins = None
```

`builtins` 是 Python 3 内置模块，这个 try 永远成功——纯防御性残留。后面检查 `builtins.runtime.stream_writer` 是否存在：正常环境根本不存在，所以是空操作。它的用途是给某些**托管运行时**（往全局命名空间注入 `runtime` 对象、提供 `stream_writer` 让任意模块免 import 就能往外推流的环境，如某些 Agent 平台的沙箱）留一个旁路出口。读代码时识别出“这是给外部宿主留的钩子，本地为 no-op”就够了，别被它带偏主线。

---

## 总串讲：★19 + ★23 的完整时序推演

场景：一次 run 正在跑，用户中途刷新页面。看“一个事件从出生到不丢不重地送达”的全过程。

**第一阶段：正常运行，事件诞生（#23 的落盘边界）**

```
T1  Agent 产生事件 E_n
T2  monitor.emit_event: 清洗 → 构造冻结 TraceEvent（此时还没有 sequence）
T3  trace_store.append(E_n)        ← 全局 store 锁内：盖 sequence=n，入队
T4  broadcast_event(stored_event)  ← 广播的是带序号的存储副本
T5  各连接：replaying 的进 pending 缓冲；live 的直接 send
```

关键不变量：**任何被广播的事件，必然已经躺在 store 里**（T3 先于 T4/T5）。所以无论客户端何时断线，它的“已见序号”之后的内容永远能从 store 补回来。

**第二阶段：断线与重连**

```
T6  用户刷新，旧 socket 死亡（服务端靠 #22 的超时/异常最终摘除它）
T7  新页面 restore(): HTTP 拉历史 + 建立新 WS /ws/{thread_id}?run_id=xx&after_sequence=10
    （假设客户端最后收到的是 sequence=10）
```

**第三阶段：注册与读历史并发（竞态窗口打开）**

```
T8  server.py: manager.connect() → 连接以 replaying=True 注册进表   ← 先注册！
T9  server.py: await trace_store.list_events(run_id, after_sequence=10)
    ↑ 这是一个 await，事件循环此刻可以去干别的——包括驱动 Agent 继续跑
T10 Agent 恰在此刻产生事件 11、12：
      先 append 进 store（拿到 sequence 11、12）
      broadcast_event 发现这条连接 replaying=True → 不直接发，
      写入 state.pending[11.event_id]=payload、pending[12.event_id]=payload
T11 list_events 返回历史：[11, 12]   ← 11、12 在读快照时已在 store，也出现在历史里！
```

看 T10-T11：事件 11、12 **同时**出现在 pending 缓冲和历史结果里——这就是 `complete_replay` docstring（`monitor.py:91-98`）说的竞态。如果没有去重，客户端会收到两份。

**第四阶段：complete_replay 合流（#19/#20/#21 全体登场）**

```
T12 async with state.send_lock:                 ← 拿连接私人锁（从此实时发送在这条连接上排队）
T13     async with self._lock:                  ← 再拿全局锁；锁内全是内存操作
T14         确认连接还在表中（_contains_state_locked，防中途已被摘除）
T15         payloads = {event_id: 11, event_id: 12}   ← 历史灌入
T16         payloads.update(pending)                   ← 缓冲覆盖 → 去重，仍只有 11、12
T17         pending.clear(); replaying = False         ← 翻状态：此后的新事件走实时路径
T18     （全局锁释放——网络发送不占全局锁）
T19     sorted by sequence → [11, 12, ...pending 里更晚的 13...]
T20     逐条 wait_for(send_json, 5s)          ← 补发，仍持有 send_lock
```

T17 之后 Agent 又产生了事件 13：`broadcast_event` 走 live 路径调 `_send_to_state` → **也要先拿 `state.send_lock`**（`:220`）→ 而 T20 还持有它 → 13 排队等着，直到补发放完才发。**这就是 send_lock 存在的全部意义：把“补发流”和“实时流”在单条连接上串行化**，序号天然有序。

**第五阶段：收尾**

```
T21 补发完毕，send_lock 释放；13 立即发出 → 此后全实时
T22 任何一步发送失败 → disconnect → 客户端指数退避重连 → 整个流程重来
```

最终效果：客户端按 sequence 严格递增收到 11, 12, 13, 14…——**不丢**（缓冲兜住读历史期间的新事件）、**不重**（event_id 去重）、**不乱**（store 统一发号 + send_lock 串行化）。三条性质各有机制背书，缺一不可：

| 性质 | 靠什么保证 |
|------|-----------|
| 不丢 | persistence-before-broadcast（#23）+ replaying 缓冲（#19）+ after_sequence 续传 |
| 不重 | event_id 去重（#21）+ 前端 `addEvent` 二次兜底 |
| 不乱 | store 单调 sequence（#23）+ send_lock 串行化（#20）|

---

28 个点讲完了。建议你合上答案，自己走一遍 T1-T22 的推演——能独立复述出“为什么先注册再读历史”、“为什么 update 能去重”、“实时消息为什么要排队”这三问，这个文件就算真正吃透了。哪一块讲得不够透、或者想看某个点的变体场景（比如“补发中途又断线了会怎样”），随时点名。