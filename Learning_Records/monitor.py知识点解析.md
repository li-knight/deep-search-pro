## A 组：地基

### #1 `@dataclass(eq=False)` + `field(default_factory=...)`（`monitor.py:44-52`）

**场景**：两个浏览器标签页连到同一个 run，它们的 `thread_id`、`run_id` 一模一样，只有背后的 WebSocket 对象不同。

**不这样写会怎样**：`@dataclass` 默认生成按**字段值**比较的 `__eq__`，这两个连接会被判定“相等”——放进 `set` 去重时第二个直接被丢掉。更隐蔽的是，dataclass 一旦生成 `__eq__`，会把 `__hash__` 置为 `None`，实例变成**不可哈希**，当字典键或进 `set` 直接抛 `TypeError`。你以为在管两条连接，实际只剩一条。

**写法与原理**：`eq=False` 让 dataclass 退回 `object` 的默认行为——按**身份**（内存地址）比较和哈希，每个 `ConnectionState` 就是“它自己”。另一半是 `field(default_factory=dict)`：如果写 `pending: Dict = {}`，Python 的默认参数只在定义时求值一次，所有实例**共享同一个字典**，一个连接清空 pending 另一个也跟着空。`default_factory` 让每个实例创建时各自调一次 `dict()` / `asyncio.Lock()` 造新对象（`:50-51` 的 `pending` 和 `send_lock` 都是这么写的）。

**设计意图**：这个类的身份语义是“一条物理连接”，不是“一组字段值”。`eq=False` 守身份，`default_factory` 守隔离，缺一个都会在并发连接下出诡异 bug。

---

### #2 `functools.wraps`（`monitor.py:264`）

**场景**：你写了个 `traced_tool` 装饰器返回 `wrapped` 顶替原函数，外面再套一层 `@tool`，让 LangChain 把它变成给 LLM 用的工具。

**不这样写会怎样**：`wrapped` 的 `__name__` 是 `"wrapped"`，docstring 是空的，`__wrapped__` 不存在。而 `@tool` 恰恰靠 `__name__` 生成工具名、靠 docstring 生成给 LLM 看的工具描述、靠 `inspect.signature` 生成参数 Schema。结果工具名变成 `wrapped`，描述空白，Schema 退化成 `(*args, **kwargs)`——LLM 不知道该传什么。**最要命的是静默无报错**，你只会看到“模型怎么老调不对工具”，查半天才发现是装饰器没带 wraps。

**写法与原理**：`@functools.wraps(function)` 把原函数的元信息（`__name__`、`__doc__`、`__module__`，以及关键的 `__wrapped__` 指针）拷到 `wrapped` 上。`inspect.signature` 会顺着 `__wrapped__` 穿透包装层，拿到**原函数的签名**，所以 Schema 不会变成 `*args, **kwargs`。它不改变运行时行为，只修补“包装后函数还像不像原函数”。

**设计意图**：装饰器的本质是“替换函数但保留对外契约”，wraps 就是那份契约的载体——没有它，工具对 LLM 暴露的接口全坏。

---

### #3 `inspect.signature().bind()`（`monitor.py:262, 266-271`）

**场景**：埋点要记录“工具被传了什么参数”。调用方执行了 `internet_search("AI news", "news")`，而 `wrapped(*args, **kwargs)` 收到的只是一坨位置参数 `args=("AI news", "news")`。

**不这样写会怎样**：你只知道有两个位置参数，不知道哪个对应 `query`、哪个对应 `topic`。记录下来的 `input` 就是一堆无名字的值，前端没法展示、下游没法按参数名分析，埋点等于白做。

**写法与原理**：`signature.bind(*args, **kwargs)` 按原函数签名把实参映射回参数名，`apply_defaults()` 再把没传的参数用默认值补齐——得到一个干净的 `{query: ..., topic: ..., max_results: 5, ...}` 字典，直接当事件的 `input`。`:270-271` 的 `except TypeError` 是兜底：万一绑定失败（比如签名里有 `*args` 透传的怪形态），退而求其次只记 kwargs。

**设计意图**：埋点要的是“参数名→值”的可读字典，而不是调用现场的原始位置元组。bind 就是那层翻译。

---

### #4 `__new__` 单例（`monitor.py:248-253`）

**场景**：工具埋点在任何模块里 `from api.monitor import monitor`，拿到的都必须是**同一个对象**。

**不这样写会怎样**：如果每次 `ToolMonitor()` 都造新实例，那么 `server.py` 启动时给 `manager` 绑定的 `websocket_manager` 只挂在其中一个实例上；工具模块拿到的是另一个空实例，它发的事件找不到 WebSocket 管理器——**事件静默丢失**，Trace 里一片空白。

**写法与原理**：`__new__` 是对象**创建**的钩子，每次 `ToolMonitor()` 都会先走它。代码里 `if cls._instance is None` 才真正 `super().__new__(cls)` 并初始化 `websocket_manager = None`，第二次起直接返回缓存实例。这个类没定义 `__init__`，所以重复调用不会重置属性。实际还有双保险——文件末尾 `monitor.py:597-598` 的模块级 `monitor = ToolMonitor()`，Python 的模块缓存本身也保证了单份。

**设计意图**：单例保证“管理器绑定”和“事件发射”走的是同一个对象，这是跨模块埋点能工作的前提。

---

### #5 类型别名里的前向引用字符串（`monitor.py:37-41`）

**场景**：你定义一个类型别名 `EmissionResult`，里面要引用 `asyncio.Task[TraceEvent]` 和 `concurrent.futures.Future[TraceEvent]`。

**不这样写会怎样**：这个别名在模块加载时就求值。`asyncio.Task[...]` 这种泛型下标在 Python 3.9+ 才支持，老版本解释器加载模块时直接炸 `TypeError`——**整个 monitor 模块 import 失败**，服务起不来。

**写法与原理**：给后两项加引号——`"asyncio.Task[TraceEvent]"`、`"concurrent.futures.Future[TraceEvent]"`。引号让它们变成“惰性”的前向引用，**不在加载时真正执行下标运算**，只是字符串占位，留给类型检查器去解析。这是类型标注的兼容性写法，运行时没有任何行为。

**设计意图**：让类型注解在新老解释器上都能安全加载，同时保留给静态检查器的完整类型信息。纯注解用途，别在运行时找它的行为。

---

### #6 时区感知 UTC 时间 + 双时钟（`monitor.py:274-275` 等）

**场景**：Trace 里每条事件都带时间戳，还要算工具耗时。

**不这样写会怎样**：两个坑。① 用裸 `datetime.now()`（naive，不带时区），不同时区机器产生的时间没有可比性，排序会错乱——而 `trace_models.py:114-124` 的校验器**强制要求**带时区，naive 直接校验失败。② 算耗时用挂钟差：挂钟会被 NTP 校时、夏令时拨动，“开始 10:00:00、结束 10:00:03”差值可能是 3 秒也可能是 1 小时，duration 完全不可信。

**写法与原理**：时间戳统一用 `datetime.now(timezone.utc)`（aware），全局单调可比。耗时则另起一个时钟：`started_monotonic = time.perf_counter()`，`perf_counter` 只进不退，专治 duration。这就是“**挂钟记时刻、单调钟算间隔**”的双钟模式。

**设计意图**：时刻要“给人看、跨机器可比”，间隔要“只进不退、不受校时影响”。两种需求天生需要两个时钟，硬用一个必然有一个场景出错。

---

## B 组：asyncio 核心

### #7 `create_task` 与 fire-and-forget（`monitor.py:575`）

**场景**：工具执行完了要发埋点事件。发事件是异步的，但工具不应该等它发完才返回。

**不这样写会怎样**：如果 `await` 发事件，每个工具的响应时间都加上一次网络/落盘往返，埋点拖慢了业务。而 `loop.create_task(awaitable)` 把协程排进事件循环立刻返回一个 Task，调用方**不等它**就继续干——但“发射后不管”有两个经典代价：① 任务炸了没人看见；② CPython 文档警告事件循环只持弱引用，任务可能被垃圾回收。

**写法与原理**：`create_task` 正是 fire-and-forget 的标准入口。这里任务生命周期极短且挂了完成回调（#12 的 `_log_task_failure`），实践上弱引用回收的风险可接受；异常观测靠 done callback 兜底。

**设计意图**：埋点绝不能拖慢工具执行，但也不能静默丢异常——create_task 给速度，配套回调给可观测性。

---

### #8 单线程为什么还要 `asyncio.Lock`（`monitor.py:63, 82, 102...`）

**场景**：`broadcast_event` 要先遍历连接分类，再逐个发送。这中间有 `await`。

**不这样写会怎样**：关键认知是**单线程 ≠ 没有并发**——并发来自 `await`，每个 await 点都是一次“让出控制权”，其他协程可以趁虚而入。协程 A 在遍历中途 `await` 了发送，协程 B 同时执行 `disconnect` 改掉了字典——A 正在迭代的集合被改，字典在迭代中增删直接抛 `RuntimeError`。

**写法与原理**：`async with self._lock` 保证“分类”这个检查-然后-行动（check-then-act）的复合操作在 await 交错下不被打断。锁保护的从来不是 CPU 指令，而是**跨越 await 点的逻辑原子性**。

**设计意图**：asyncio 的锁不是为了防多线程竞争，而是防协程在 await 点交错破坏复合操作的中间状态。

---

### #9 `asyncio.wait_for` 超时（`monitor.py:119-122, 222-225`）

**场景**：广播时给某个客户端 `await websocket.send_json(payload)`。客户端断网了，但 TCP 没挥手。

**不这样写会怎样**：WebSocket 的 `send` 写的是 TCP 缓冲区，如果客户端假死，写操作可能**无限期阻塞**——一个卡死的连接就能拖住整个广播循环，所有其他客户端都收不到消息。而且 TCP 对“对端拔网线”无感，不发数据永远不知道对端死了。

**写法与原理**：`await asyncio.wait_for(state.websocket.send_json(payload), timeout=5)` 把 `send_json` 包成 Task，最多等 5 秒；到点**取消那个 Task** 并抛 `TimeoutError`。卡死连接最迟 5 秒暴露 → 判 failed → disconnect（#22）。

**设计意图**：超时是唯一可靠的死活探测。一个连接不能因为对端假死就无限占用广播路径。

---

### #10 `gather(..., return_exceptions=True)`（`monitor.py:164-168, 200-203`）

**场景**：广播要给 N 个连接并发发消息。

**不这样写会怎样**：`asyncio.gather` 默认行为是“第一个异常直接抛出”，那会让**其他连接的发送结果被丢弃**、异常未被观察。一个连接发失败，整个广播就炸，其他本来能收到消息的连接也收不到。

**写法与原理**：`return_exceptions=True` 改为“所有任务都跑完，异常作为值放进结果列表”——一个连接发失败不影响其他连接。这里其实是双保险：`_send_to_state` 内部已经自己 try 住异常并负责 disconnect，gather 这层只是保证万一有漏网的也不炸调用方。

**设计意图**：广播是“一对多”的容错操作，单个接收方失败必须被隔离，不能连坐。

---

### #11 `CancelledError` 的处理哲学（`monitor.py:123-124, 226-227`）

**场景**：`wait_for` 超时会取消内部任务（#9），服务关闭靠取消清理后台任务。代码里两处成对出现：

```python
except asyncio.CancelledError:
    raise
except Exception:
    failed = True
```

**不这样写会怎样**：Python 3.8 起 `CancelledError` 改继承 `BaseException`——它本来就不会被 `except Exception` 捕获。那为什么还显式写？① 兼容与自文档——3.7 及更早它继承 `Exception`，不显式抛出就会被吞；② 防御未来有人把 `except Exception` 改成 `except BaseException`。吞掉取消有多严重？超时机制和优雅停机**全部失灵**，因为 `wait_for` 的超时就是靠取消实现的。

**写法与原理**：规则是“取消信号只许传递，不许消化”。显式 `raise` 把取消原样上抛，下面 `except Exception` 只管业务异常。

**设计意图**：取消是 asyncio 的底层控制流，任何一层吞掉它都会让超时和停机这类机制静默失效。

---

### #12 `add_done_callback` + `task.exception()`（`monitor.py:576, 585-594`）

**场景**：fire-and-forget 的任务（#7）异常没人 await，就永远不会被观察到。

**不这样写会怎样**：Python 只会在日志里留一句冷漠的 "Task exception was never retrieved"，线上你根本不知道埋点什么时候在炸。

**写法与原理**：任务结束时自动调用 `_log_task_failure(task)`。回调里顺序很关键：**必须先查 `task.cancelled()`**，因为对已取消的任务调 `.exception()` 会抛 `CancelledError`；然后 `.exception()` 取出异常打日志。

**设计意图**：这就是“后台任务 + 异常可观测”的标准姿势，给 fire-and-forget 补上唯一的异常出口。

---

### #13 `asyncio.run` 兜底（`monitor.py:583`）

**场景**：你单独写个脚本直接调 `generate_markdown.invoke(...)` 测试工具。当前线程既没有运行中的循环，manager 也没绑定循环。

**不这样写会怎样**：手里有个协程，却没有任何东西能驱动它——埋点事件发不出去，测试脚本里 Trace 永远是空的。

**写法与原理**：`_dispatch` 的第三级兜底，`asyncio.run(awaitable)` 临时造一个循环把协程跑完跑干。注意它**只能**在没有循环时用——在服务器里嵌套调用会抛 "cannot be called from a running event loop"。

**设计意图**：让工具在“测试脚本”和“生产服务”两种环境都能跑，这是兼容性设计而非主路径。

---

## C 组：跨线程（最难的部分）

### #14 同步工具跑在线程池里，那个线程没有事件循环

**场景**：LangGraph 执行异步图时遇到同步工具（我们的 `@tool` 都是同步的）。

**不这样写会怎样**：它不会阻塞事件循环去直接跑，而是丢进线程池（executor）。事件循环是**每线程至多一个**的东西，工作线程是从池子里借来的裸线程——**它没有、也不会有事件循环**。所以工具埋点想“发个异步事件”时，处境是：手里有个协程，但本线程没有任何东西能驱动它。理解不了这一点，就看不懂 `_dispatch` 为什么存在。

**写法与原理**：这不是一段代码，而是一个**前提事实**。接下来 #15/#16/#17 都是在回答“怎么把协程送到能驱动它的地方（主循环）”。

**设计意图**：跨线程投递是这类埋点系统的核心难题，`_dispatch` 的三级路径就是围绕这个事实设计的。

---

### #15 `asyncio.get_running_loop()` 探测（`monitor.py:569-572`）

**场景**：埋点要发事件，先得知道“我现在在哪”——是在主循环线程里，还是在工作线程，还是在裸脚本里。

**不这样写会怎样**：用老的 `get_event_loop()` 会在主线程“顺手创建”一个循环，语义模糊，你分不清返回的是真在跑的循环还是刚造的。判断错路径，投递就失败。

**写法与原理**：`get_running_loop()`：**当前线程**正在跑事件循环且代码处在协程里才返回它，否则抛 `RuntimeError`。try/except 就是“我在哪”的探测器：返回了 → 我在主循环线程里（情况 A）；抛了 → 我在工作线程（情况 B）或裸脚本（情况 C）。“有就是有、没有就炸”才是干净的探测。

**设计意图**：三条投递路径的分流依据就是这次探测的结果，它是 `_dispatch` 决策树的入口。

---

### #16 `run_coroutine_threadsafe`（`monitor.py:579-582`）

**场景**：探测结果是“我在工作线程”（情况 B），手里有协程，目标是把协程送回主循环执行。

**不这样写会怎样**：工作线程没法直接 await asyncio 对象，也没法直接碰主循环——随便调会跨线程破坏循环的内部状态。

**写法与原理**：`asyncio.run_coroutine_threadsafe(awaitable, manager_loop)` 是**从任意线程**把协程安全投递到指定事件循环的标准 API，底层是 `loop.call_soon_threadsafe`（唯一允许跨线程触碰循环的入口）。三个要点：返回值是 **`concurrent.futures.Future`**（线程安全版）不是 asyncio.Task，因为调用方在工作线程没法 await；`manager.loop` 来自 `server.py:82-83` 启动时 `manager.set_loop(asyncio.get_running_loop())` 存下的主循环——**没有这一步情况 B 彻底没救**；`:580` 的 `manager_loop.is_running()` 检查防目标循环正在关闭。

**设计意图**：这是跨线程投递的唯一正门，`manager.loop` 是投递地址，两者缺一不可。

---

### #17 ContextVar 跨线程传播的不对称（`monitor.py:276-281, 462-465`）

**场景**：工具里要读 `thread_id`（第 9 步讲的“随管理局部变量”），埋点又要把它带进事件。

**不这样写会怎样**：这是全文件最隐蔽的知识点，两个方向行为**完全相反**。**主循环 → 工作线程**：`run_in_executor` / `asyncio.to_thread` 会把提交时的 contextvars 上下文**复制一份**带进工作线程，所以工具里 `get_thread_context()` 能读到主协程设置的 `thread_id`。**工作线程 → 主循环**：`run_coroutine_threadsafe` **不复制**调用方上下文，协程排进主循环后运行在主循环自己的 context 里，工作线程 set 过的值一概看不见。后果：如果 `emit_event` 协程内部才去 `get_thread_context()`，拿到的是 `None`——事件变成 `thread_id="legacy"`，和真实 run 断开关联。

**写法与原理**：解药就是 `:462-465` 那行注释说的 "**Resolve ContextVars before a cross-thread coroutine is scheduled**"——在 `traced_tool` 和 `_emit` 里，趁还在工作线程、context 还活着的时候把值读出来，**作为普通参数**塞进事件数据，跨线程传参数而不是传上下文。

**设计意图**：ContextVar 不是为跨线程设计的。跨线程时必须在“上下文还活着”的一侧把值固化成参数，这是这个文件里最容易踩、也最难 debug 的坑。

---

## D 组：并发正确性设计

### #18 二级连接注册表（`monitor.py:58-61, 83`）

**场景**：连接有两种：带 run_id 的 `/ws/{thread_id}?run_id=xx`，和不带 run_id 的 `/ws/{thread_id}`。

**不这样写会怎样**：如果只用一个扁平字典按连接存，广播时想“给某个 run 的所有连接发”就得全表扫描过滤，而且不带 run_id 的连接（监听整个会话）没有归属。

**写法与原理**：`active_connections: Dict[Optional[str], Dict[int, ConnectionState]]`，外层按 `run_id` 分组，还有一个特殊组 **`None`** 装不带 run_id 的连接，表示“监听整个会话，不挑 run”。广播时两组候补都会被检查（`:153-155`），再按 `thread_id` 二次过滤（`:157`）。内层用 `id(websocket)`（整数）当键而不是 WebSocket 对象本身：`id()` 永远可用、天然唯一、不依赖对象可哈希性的实现细节。`disconnect`（`:131-147`）有两套路径：知道 run_id 直奔那个组；不知道就全表扫描按 `id` 找——代价小，换来接口宽容。组空了顺手摘除，避免空壳累积。

**设计意图**：两级分组让“按 run 广播”和“按会话监听”两种订阅模式能共存，`None` 组是会话级监听的落点。

---

### ★#19 replaying 状态机 + pending 缓冲（`monitor.py:49, 86-129, 159-160`）

**场景**：用户正在看一次 run 的实时输出，中途刷新页面。新连接要做两件事：**读历史**（`await trace_store.list_events(...)`，异步、要花时间）和**接实时**（广播来的新事件）。而 Agent 不会等你读完历史，它还在继续产生事件。

**不这样写会怎样**：两种朴素写法都出事。① **先注册成 live 再读历史**：读历史期间新事件 11、12 直接实时发给连接，随后历史返回里也含 11、12——客户端收到**重复且可能乱序**。② **先读历史再注册**：读历史期间产生的事件没人接，直接**丢**。丢和重，你只能二选一，除非引入中间态。

**写法与原理**：给连接加一个 `replaying=True` 的中间态。连接**先注册**，注册时就是 replaying；这个状态下它不参与实时广播，新事件全部暂存进 `state.pending`。等历史读完，`complete_replay` 把两股水汇到一起：拿 `state.send_lock` → 再拿全局 `_lock`，锁内只做内存操作——历史灌入 `payloads`，`payloads.update(pending)` 用 `event_id` 覆盖去重，`sorted(..., key=sequence)` 排序，`pending.clear()`，`replaying=False`；释放全局锁后，仍在 `send_lock` 内逐条 `wait_for(send_json, 5s)` 补发。补发期间新来的实时事件，发送也要拿同一把 `state.send_lock`，自动排队等补发放完。**本质是用缓冲把“读历史”和“来新事件”这两条并发流串行化。**

**设计意图**：重连恢复的核心矛盾是“历史读取要时间，实时事件不等你”。replaying + pending 就是兜住竞态窗口的那层缓冲，让“不丢”和“不重”同时成立。

---

### #20 锁的获取顺序 + 锁内不做慢 I/O（`monitor.py:101-116`）

**场景**：`complete_replay` 要拿两把锁，还要做网络发送。

**不这样写会怎样**：两个坑。① 如果两把锁的获取顺序在不同地方不一致，死锁的充分条件就满足了（A 拿 1 等 2，B 拿 2 等 1）。② 如果把网络发送放进全局锁里，一个慢连接（可能阻塞 5 秒）会把 `broadcast_event` 的加锁请求全堵住，**全系统的广播都被它拖死**。

**写法与原理**：看 `complete_replay` 的锁结构——

```python
async with state.send_lock:        # 外层：连接的私人锁
    async with self._lock:         # 内层：全局注册表锁
        # 只做内存操作：合并 payloads、清 pending、翻转 replaying
    # ↑ 全局锁在这里已释放
    for payload in ordered:        # 网络发送在全局锁外！
        await websocket.send_json(payload)
```

两条原则都在这段里：**锁顺序恒定**，永远 `send_lock → _lock` 从不反向，全文件只有这一处嵌套拿锁，死锁在结构上不可能；**临界区只放内存操作**，合并字典、翻标志位是微秒级，真正的网络 I/O 在全局锁之外。`send_lock` 的职责因此很纯粹：保证**这一条连接**上的补发和后续实时发送严格串行，这正是时序不乱的保证（#19）。

**设计意图**：全局锁保护注册表的一致性，连接私人锁保护单连接的发送顺序，两者职责分离，慢 I/O 绝不进全局临界区。

---

### #21 事件去重与排序（`monitor.py:105-116`）

**场景**：`complete_replay` 里，历史结果和 pending 缓冲可能各含同一条事件（总串讲 T10-T11 的竞态）。

**不这样写会怎样**：直接拼接两个列表，同一事件出现两次，客户端收到重复；或者不排序，补发顺序和 sequence 对不上，前端时序错乱。

**写法与原理**：合并手法很 Python——`payloads` 以 `event_id` 为键的字典，历史先灌入，`payloads.update(state.pending)` 让缓冲中的同名键**覆盖**（同一事件内容一致，覆盖即去重）；然后 `sorted(..., key=sequence)` 统一排序。字典吃掉重复，排序恢复次序，两行完成“不重不乱”。

**设计意图**：用数据结构本身解决去重（字典键唯一）和排序（sorted），比手写去重循环更简洁可靠。

---

### #22 死连接治理（`monitor.py:214-231, 128-129`）

**场景**：客户端拔网线，但 TCP 不会挥手。

**不这样写会怎样**：TCP 对“对端拔网线”无感——不发数据就永远不知道对端死了，`send` 会一直“成功”（数据进缓冲区）直到缓冲区满才阻塞。死连接越积越多，占用注册表条目和广播开销，最终拖慢整个系统。

**写法与原理**：三段式治理。① 每次发送套 5 秒超时（#9），假死连接最迟 5 秒暴露；② 任何发送异常（含超时）→ 标记 failed；③ failed → `disconnect` 从注册表摘除。被摘除后客户端的后续重连走正常的重连流程（指数退避）。

**设计意图**：超时是唯一可靠的死活探测，主动断开是唯一的资源回收——两者配合让注册表不会无限膨胀。

---

## E 组：架构与工程原则

### ★#23 落盘即边界（`monitor.py:417-422`）

**场景**：Agent 产生事件，要落盘也要广播。客户端断线重连靠 `after_sequence` 从 store 补历史。

**不这样写会怎样**：如果顺序反过来（先广播后落盘），广播成功、落盘失败的瞬间断线——客户端见过这条事件、重连时却拉不到，**时序直接断裂**。广播的如果是裸事件（没有 sequence），客户端也没法记“我收到哪了”。

**写法与原理**：注释原文 "Persistence is the delivery boundary: never broadcast an event that cannot subsequently be recovered from the trace store." 实现是严格两步：`stored_event = await trace_store.append(trace_event)` → `broadcast_event(stored_event)`。广播的是 **append 的返回值**——store 在 `append` 时给它盖了 `sequence` 号（`trace_store.py:114-115`），客户端断点续传依赖的序号就是这么来的。在这个顺序下，广播失败无所谓（事件已在 store，重连补发即可），HTTP 查询和 WS 推送读的是同一份数据，天然一致。

**设计意图**：把“持久化”定为投递的边界条件——任何发出去的事件必须事后可恢复，这是不丢、不乱的总源头。

---

### #24 观测永不破坏业务，业务异常必须传播（`monitor.py:353-362, 302-324`）

**场景**：`traced_tool` 里真函数抛异常，或者监控派发本身挂了。

**不这样写会怎样**：两个方向都可能出错。① 真函数抛异常时如果不重抛，LangGraph 以为工具成功了，拿着错误堆栈当返回值继续推理，**故障被静默美化**。② 监控派发挂了如果往上传，埋点这个“旁路系统”反而把业务主流程搞崩，本末倒置。

**写法与原理**：一句话版本：**监控的失败只许打日志，业务的失败必须上抛**。`traced_tool` 里 `except BaseException` 接住 → 发 `TOOL_FAILED` 事件 → **`raise` 原样重抛**（`:324`）。反方向，`_dispatch_trace_event` 把整个派发 try 包死（`:356-362`），监控挂了只打一行日志。注意保护范围的微妙边界：如果派发返回的是 Task（情况 A），try 只能捕获**同步调度阶段**的错误，Task 里跑出来的异常要靠 #12 的 done callback 兜底——两道防线各管一段。`except BaseException`（而非 `Exception`）是刻意的：`KeyboardInterrupt`、取消等极端信号发生时也该留一条 FAILED 事件再传播。

**设计意图**：观测系统和业务系统必须故障隔离——观测可以坏，但绝不能拖垮业务；业务必须诚实，不能把错误伪装成成功。

---

### #25 事件生命周期配对（`monitor.py:273, 287-298, 326-347`）

**场景**：一次工具调用会产生开始和结束两类事件，并发调用时它们会交错。

**不这样写会怎样**：没有锚点，并发调用的开始/结束事件交错成无法归组的散沙，前端不知道哪个完成对应哪个开始，耗时也算不出来。

**写法与原理**：每次工具调用生成一个 `tool_call_id`，`TOOL_STARTED` / `TOOL_COMPLETED` / `TOOL_FAILED` 三个事件**共用同一个 id**。主智能体循环对子智能体的 `task` 调用做同样的事，只不过它用 LangGraph 天然的 ToolMessage id 配对。下游消费者靠这个 id 做两件事：前端 `state.js` 把 started 和终态**折叠成一条记录**（并把 started 里的 input 合并进来）；Inspector 里你看到的“耗时”就是配对两端的时间差。

**设计意图**：并发事件流的归组必须靠一个稳定锚点，`tool_call_id` 就是这个锚点。

---

### #26 装饰器叠放顺序（对照 `tools/tavily_tool.py:27-28`）

**场景**：一个工具函数要同时加埋点（`@monitor.traced_tool`）和注册成 LangChain 工具（`@tool`）。

**不这样写会怎样**：顺序反了写，`@tool` 先把**裸函数**变成了 Tool 对象，`traced_tool` 拿到的就是个 Tool 对象——它的 `signature.bind` 和 `wraps` 全部失灵，而且 LangGraph 调用 Tool 时根本不会路过埋点层。结果是**静默失效**：不报错，但 Trace 里永远看不到这个工具。

**写法与原理**：正确写法——

```python
@tool                          # 后生效：包装"已带埋点的函数"
@monitor.traced_tool("...")    # 先生效：包装裸函数
def internet_search(...):
```

自下而上生效：`traced_tool` 先把裸函数包成埋点版（`functools.wraps` 保住名字、docstring、签名）；`@tool` 再基于这个埋点版构建 LangChain Tool。运行时调用链：LLM → `tool.invoke()` → 埋点层（发 STARTED）→ 真函数 → 埋点层（发 COMPLETED）。

**设计意图**：凡是“功能靠装饰器叠加”的场景，顺序就是正确性的一部分——反了不报错但功能静默丢失。

---

### #27 遗留兼容层（`monitor.py:450-565`）

**场景**：老代码还在用旧事件名（`tool_start`、`assistant_call`、`task_result`……）和旧方法上报。

**不这样写会怎样**：要么改所有老调用点（成本高、易漏），要么新旧事件名混进 Trace 让下游解析崩溃。另外，事件可能发生在 run 上下文之外（比如单测里直接调工具），但 TraceEvent 模型**强制要求** `thread_id` 和 `run_id` 两个字段——直接填 `None` 会校验失败。

**写法与原理**：`_emit` + `report_tool/report_assistant/report_task_result/report_session_dir` 是一组“翻译官”：把旧事件名逐一映射成新的规范事件（`tool_start` → `TOOL_STARTED`，`assistant_call` → `AGENT_STARTED`……），并在 data 里塞 `metadata={"legacy_event": ...}` 留痕。兜底 ID（`thread_id or "legacy"`、`run_id or f"legacy-{uuid4()}"`，`:388-389`）解决“事件发生在 run 上下文之外”——与其崩溃，不如编一个隔离的假 id，让孤儿事件自成一组、不污染真实 run 的轨迹。

**设计意图**：新旧协议并行期需要翻译层和兜底 ID，既兼容老代码又不让孤儿事件污染真实轨迹。

---

### #28 `builtins.runtime` 外部钩子（`monitor.py:30-33, 431-443`）

**场景**：代码里 `try: import builtins except ImportError: builtins = None`，后面还检查 `builtins.runtime.stream_writer`。

**不这样写会怎样**：`builtins` 是 Python 3 内置模块，这个 try 永远成功——纯防御性残留。正常环境根本不存在 `builtins.runtime`，所以后面那段是空操作。读代码时如果不懂它的来历，会以为漏了什么关键逻辑，被它带偏主线。

**写法与原理**：它的用途是给某些**托管运行时**（往全局命名空间注入 `runtime` 对象、提供 `stream_writer` 让任意模块免 import 就能往外推流的环境，如某些 Agent 平台的沙箱）留一个旁路出口。本地为 no-op，有宿主时走旁路。

**设计意图**：读代码时识别出“这是给外部宿主留的钩子，本地为 no-op”就够了——它是可移植性设计，不是主线逻辑。

---

28 个点全部按“四步因果链”讲完了。每个点都独立成篇：先给会出错的场景，再讲后果，再给写法原理，最后落到设计意图。读的时候建议每个点先看“场景”和“不这样写会怎样”两段，自己先猜原因，再看“写法与原理”验证——这样比直接读定义记得牢。