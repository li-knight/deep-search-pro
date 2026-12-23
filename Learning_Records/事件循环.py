import asyncio, threading

async def job(tag):
    print(f"    job({tag}) 实际执行的线程: {threading.current_thread().name}")
    return tag

print("== 情况C: 没有事件循环 ==")
print("  返回:", asyncio.run(job("C")))

print("== 情况A: 当前线程就是事件循环所在的线程 ==")
async def a():
    loop = asyncio.get_running_loop()
    print("  当前线程:", threading.current_thread().name)
    t = loop.create_task(job("A"))
    print("  create_task 返回:", type(t).__name__)
    await t
asyncio.run(a())

print("== 情况B: 当前线程不是事件循环所在的线程 ==")
def b(loop):
    print("  当前线程:", threading.current_thread().name)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        print("  get_running_loop() 抛 RuntimeError")
    f = asyncio.run_coroutine_threadsafe(job("B"), loop)
    print("  run_coroutine_threadsafe 返回:", type(f).__name__, "结果:", f.result())
async def bmain():
    await asyncio.to_thread(b, asyncio.get_running_loop())
asyncio.run(bmain())


import asyncio, threading, time
start = time.perf_counter()

def say(msg):
    print(f"  {time.perf_counter() - start:4.1f}s  {msg}")

def threads():
    return [t.name for t in threading.enumerate()]

def blocking_work():
    time.sleep(1.2)          # 模拟工具：等网络、等数据库返回

async def heartbeat():
    for i in range(1, 8):
        say(f"心跳 {i}")
        await asyncio.sleep(0.4)

async def main():
    say(f"刚启动时的线程: {threads()}")
    asyncio.create_task(heartbeat())
    await asyncio.sleep(0.6)
    say("(1) 阻塞的活直接在主线程干")
    blocking_work()
    say("(2) 阻塞的活交给线程池")
    await asyncio.to_thread(blocking_work)
    say(f"结束时的线程: {threads()}")

asyncio.run(main())