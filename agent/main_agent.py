from agent.subagents.knowledge_base_agent import knowledge_base_agent
from agent.subagents.database_query_agent import database_query_agent
from agent.subagents.network_search_agent import network_search_agent
from agent.subagents.weather_query_agent import weather_query_agent

# main_agent tool导入
from tools.markdown_tools import generate_markdown
from tools.pdf_tools import convert_md_to_pdf
from tools.upload_file_read_tool import read_file_content

from deepagents import create_deep_agent

from agent.llm import model
from agent.prompts import main_agent_content

from api.monitor import monitor
import asyncio
import uuid
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import aiosqlite
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from api.context import (
    reset_current_agent_context,
    reset_current_entity_context,
    reset_run_context,
    reset_session_context,
    reset_thread_context,
    set_current_agent_context,
    set_current_entity_context,
    set_run_context,
    set_session_context,
    set_thread_context,
)
from api.trace_models import TraceEventType, TraceNodeType, TraceStatus


# checkpoint 落盘位置：output/ 已被 .gitignore 归为运行时数据，
# 且 /api/files 只按显式 path 列 session 目录，不会把该文件暴露给前端。
checkpoint_db_path = Path(__file__).parents[1] / "output" / "checkpoints.db"


async def build_main_agent() -> Any:
    """
    异步工厂：为什么不能在模块顶层直接构造？

    1. AsyncSqliteSaver 的 __init__ 调用了 asyncio.get_running_loop()，
       需要"已运行的事件循环"，而 import 发生在事件循环启动之前（uvicorn 加载模块时）。
    2. aiosqlite 的连接同样要在循环里创建，它的所有操作都会被投递回这个循环。
    3. main_agent 以前是模块级单例；改用懒加载后，第一次调用本工厂时才真正
       建连接、建表（setup 在首次使用时自动触发）、编译图。

    缓存到全局后，后续调用直接复用同一个 saver 和图实例——
    sqlite 连接不能被重复创建，否则同一个 thread_id 的写入会分散在多个连接上。
    """
    global main_agent

    if main_agent is not None:
        return main_agent

    checkpoint_db_path.parent.mkdir(parents=True, exist_ok=True)
    checkpoint_conn = await aiosqlite.connect(str(checkpoint_db_path))
    checkpointer = AsyncSqliteSaver(checkpoint_conn)

    main_agent = create_deep_agent(
       model = model,
       system_prompt=main_agent_content['system_prompt'],
       tools= [generate_markdown,convert_md_to_pdf,read_file_content],
       checkpointer=checkpointer,
       subagents=[
           database_query_agent,
           network_search_agent,
           knowledge_base_agent,
           weather_query_agent
       ]
    )
    return main_agent


# 模块级引用保留为 None，由 build_main_agent() 懒加载填充。
# api/server.py 和本文件的 run_deep_agent 都改为先 await build_main_agent()。
main_agent = None

# 执行
"""
  1. 执行主智能体 一定选异步，原因：对应多个客户端
  2. 什么时候触发我们智能体的调用或者执行？？？
  3. 客户端 -》 api/task -> fastapi 接口 -》 异步执行 -》 main_agent的运行 （异步方法）
  4. main_agent执行stream流式处理 -》 调用工具 -》 已经埋好了点  
                                   调用子智能体 -》 结果解析 -》 name = task -> monitor -> 发送子智能体
                                   调用最终结果 -》 结果 -》 monitor -> 发送结果的方法
                                   开启调用以后 -》 当前会话 -》 文件夹地址 -》 推送到前端
"""



project_root_path = Path(__file__).parents[1].resolve() # 绝对 解析路径标识以及软连接
# project_root_path = Path(__file__).parents[1].absolute() # 绝对
# main_agent.invoke()
# main_agent.stream()
# main_agent.astream() [选他]
async def run_deep_agent(
    task_query: str,
    session_id: Optional[str] = None,
    run_id: Optional[str] = None,
) -> None:
    """
    定义流式+异步执行主智能体！！
    执行过程中，返回  会话文件化返回  调用子智能体  调用最终结果 （monitor）
    task_query: 前端提问的问题
    session_id: 每个前端会话对应的标识 （1.存储session_id ContextVars 2.session_id 给他创建对应的output输出地址）
    """
    session_id = session_id or str(uuid.uuid4())
    run_id = run_id or str(uuid.uuid4())
    root_entity_id = run_id
    started_at = datetime.now(timezone.utc)
    started_monotonic = time.perf_counter()
    final_output = None
    pending_agents: Dict[str, Dict[str, Any]] = {}

    session_id_token = set_thread_context(session_id)
    run_id_token = set_run_context(run_id)
    entity_id_token = set_current_entity_context(root_entity_id)
    agent_id_token = set_current_agent_context(root_entity_id)
    session_dir_token = None

    async def settle_agent(
        task_call_id: str,
        *,
        output: Any = None,
        error: Any = None,
        cancelled: bool = False,
    ) -> None:
        pending = pending_agents.pop(task_call_id, None)
        if pending is None:
            return

        ended_at = datetime.now(timezone.utc)
        duration_ms = int(
            (time.perf_counter() - pending["started_monotonic"]) * 1_000
        )
        if error is None:
            await monitor.emit_event(
                event=TraceEventType.AGENT_COMPLETED,
                node_type=TraceNodeType.AGENT,
                status=TraceStatus.COMPLETED,
                entity_id=pending["entity_id"],
                parent_id=root_entity_id,
                tool_call_id=task_call_id,
                name=pending["name"],
                message=f"助手执行完成: {pending['name']}",
                started_at=pending["started_at"],
                ended_at=ended_at,
                duration_ms=duration_ms,
                input=pending["input"],
                output=output,
                data={"assistant_name": pending["name"]},
                thread_id=session_id,
                run_id=run_id,
            )
            return

        await monitor.emit_event(
            event=TraceEventType.AGENT_FAILED,
            node_type=TraceNodeType.AGENT,
            status=TraceStatus.CANCELLED if cancelled else TraceStatus.FAILED,
            entity_id=pending["entity_id"],
            parent_id=root_entity_id,
            tool_call_id=task_call_id,
            name=pending["name"],
            message=f"助手执行失败: {pending['name']}",
            started_at=pending["started_at"],
            ended_at=ended_at,
            duration_ms=duration_ms,
            input=pending["input"],
            error=error,
            data={"assistant_name": pending["name"]},
            thread_id=session_id,
            run_id=run_id,
        )

    async def settle_all_agents(
        *,
        output: Any = None,
        error: Any = None,
        cancelled: bool = False,
    ) -> None:
        for task_call_id in list(pending_agents):
            await settle_agent(
                task_call_id,
                output=output,
                error=error,
                cancelled=cancelled,
            )

    print(
        "当前会话的main_agent开始执行了！ "
        f"会话id:{session_id} run_id:{run_id}"
    )
    try:
        await monitor.emit_event(
            event=TraceEventType.RUN_STARTED,
            node_type=TraceNodeType.RUN,
            status=TraceStatus.RUNNING,
            entity_id=root_entity_id,
            name="deep_search",
            message="智能体任务已开始",
            started_at=started_at,
            input={"query": task_query},
            thread_id=session_id,
            run_id=run_id,
        )

        # 准备会话目录、上传文件和智能体工作目录提示词。
        session_dir = project_root_path / "output" / f"session_{session_id}"
        session_dir.mkdir(parents=True, exist_ok=True)
        session_dir_str = str(session_dir).replace("\\", "/")
        relative_session_dir_str = str(
            session_dir.relative_to(project_root_path)
        ).replace("\\", "/")

        updated_dir_path = project_root_path / "updated" / f"session_{session_id}"
        updated_info_prompt = ""
        if updated_dir_path.exists():
            files = [
                file.name
                for file in updated_dir_path.iterdir()
                if file.is_file()
            ]
            if files:
                for filename in files:
                    shutil.copy2(
                        updated_dir_path / filename,
                        session_dir / filename,
                    )
                updated_info_prompt = (
                    "\n    [已上传文件] 已加载到工作目录:\n"
                    + "\n".join([f"    - {filename}" for filename in files])
                    + "\n    请优先使用工具（read_file_content）读取并参考这些文件。"
                )

        session_dir_token = set_session_context(session_dir_str)
        session_created_at = datetime.now(timezone.utc)
        await monitor.emit_event(
            event=TraceEventType.SESSION_CREATED,
            node_type=TraceNodeType.RUN,
            status=TraceStatus.COMPLETED,
            entity_id=root_entity_id,
            message=f"工作目录已创建: {session_dir_str}",
            started_at=session_created_at,
            ended_at=session_created_at,
            duration_ms=0,
            input={},
            output={"path": session_dir_str},
            data={"path": session_dir_str},
            thread_id=session_id,
            run_id=run_id,
        )

        config = {
            "configurable": {
                "thread_id": session_id,
            }
        }

        # 懒加载：首次调用时才建 sqlite 连接并编译图；之后复用缓存的实例。
        agent = await build_main_agent()

        path_instruction = f"""
    【工作环境指令】
    工作目录: {relative_session_dir_str}
    {updated_info_prompt}

    规则：
    0. 无论任务复杂程度，开始执行前必须先调用 write_todos 工具制定待办清单，并在每完成一个阶段后更新待办状态。此项为强制要求，不受任何"简单任务可以跳过"的指引影响。
    1. 新生成文件必须保存到工作目录：'{relative_session_dir_str}/filename'
    2. 读取已上传的文件时，请直接将文件名（例如：'开篇.txt'）作为 filename 参数传入（read_file_content）读取工具，不要带上任何目录前缀。
    3. 使用相对路径，禁止使用绝对路径
    4. 若存在上传文件，请先分析内容
    """

        async for chunk in agent.astream({
            "messages":[
                {
                    "role":"user","content":task_query+path_instruction
                }
            ]
        },config=config):
            # {"model [大模型决定调用工具 子智能体  最终结果] / tools" : {messages:[xxx...]}}
            for node_name,state in chunk.items():
                if not state or "messages" not in state: continue
                messages = state["messages"]
                if messages and isinstance(messages,list):
                    last_msg = messages[-1]
                    if node_name == 'model':
                        if last_msg.tool_calls:
                            # 工具和子智能体
                            for tool_call in last_msg.tool_calls:
                                """
                                子智能体的调用其实是以工具调用的形式进行的，工具调用的名称为task
                                  tool_call = {
                                      name: task
                                      args:{
                                          subagent_type:子智能体的名字
                                          description:子智能体的描述
                                      }
                                  }                                
                                """
                                if tool_call['name'] == 'task':
                                    # ``task`` returns a ToolMessage with the same ID.
                                    # Keep that ID to close this agent span when it returns.
                                    task_call_id = str(
                                        tool_call.get("id") or uuid.uuid4()
                                    )
                                    agent_args = tool_call['args']
                                    agent_name = agent_args['subagent_type']
                                    agent_started_at = datetime.now(timezone.utc)
                                    agent_entity_id = str(uuid.uuid4())
                                    pending_agents[task_call_id] = {
                                        "entity_id": agent_entity_id,
                                        "name": agent_name,
                                        "input": agent_args,
                                        "started_at": agent_started_at,
                                        "started_monotonic": time.perf_counter(),
                                    }
                                    await monitor.emit_event(
                                        event=TraceEventType.AGENT_STARTED,
                                        node_type=TraceNodeType.AGENT,
                                        status=TraceStatus.RUNNING,
                                        entity_id=agent_entity_id,
                                        parent_id=root_entity_id,
                                        tool_call_id=task_call_id,
                                        name=agent_name,
                                        message=f"正在调用助手: {agent_name}",
                                        started_at=agent_started_at,
                                        input=agent_args,
                                        metadata={"legacy_event": "assistant_call"},
                                        data={"assistant_name": agent_name},
                                        thread_id=session_id,
                                        run_id=run_id,
                                    )
                                elif tool_call['name'] == 'write_todos':
                                    write_todos_call_id = str(
                                        tool_call.get("id") or uuid.uuid4()
                                    )
                                    # args 形如 {"todos": [{"content": ..., "status": ...}]}
                                    # 工具签名是 write_todos(todos, tool_call_id)，后者由
                                    # InjectedToolCallId 注入，不会出现在模型产出的 args 里
                                    todos = tool_call['args'].get("todos") or []
                                    started_at = datetime.now(timezone.utc)
                                    entity_id = str(uuid.uuid4())
                                    await monitor.emit_event(
                                        event=TraceEventType.PLAN_UPDATED,
                                        node_type=TraceNodeType.PLAN,
                                        status=TraceStatus.COMPLETED,
                                        entity_id=entity_id,
                                        parent_id=root_entity_id,
                                        tool_call_id=write_todos_call_id,
                                        name="任务计划",
                                        message=f"计划已更新，共 {len(todos)} 项待办",
                                        started_at=started_at,
                                        input={"todos": todos},
                                        thread_id=session_id,
                                        run_id=run_id,
                                    )
                        elif last_msg.content:
                            print("主智能体已生成最终结果")
                            final_output = last_msg.content
                    elif node_name == 'tools':
                        """
                        这里使用for循环的原因是：
                        tools 节点一次执行 = 模型上一条消息里 N 个 tool_calls 的并发执行结果，N 条 ToolMessage 打包在同一个 update 里（LangGraph 用 
                        asyncio.gather 并发跑）。for 循环逐条取出结果、按 tool_call_id 找回 pending_agents 里注册的子智能体 span 并逐个关闭——model 分
                        支“放”（注册 N 个 pending），tools 分支“收”（逐条 pop 配对）。没有这个循环，并行子智能体的 trace 就永远闭合不了。
                        对比记忆：model 一步只产 1 条 AIMessage（取 [-1]），tools 一步可产 N 条 ToolMessage（必须遍历）。
                        """
                        for tool_message in messages:
                            task_call_id = getattr(
                                tool_message,
                                "tool_call_id",
                                None,
                            )
                            if isinstance(tool_message, dict):
                                task_call_id = tool_message.get(
                                    "tool_call_id",
                                    task_call_id,
                                )
                            if not task_call_id:
                                continue

                            result = getattr(tool_message, "content", None)
                            status = getattr(tool_message, "status", None)
                            if isinstance(tool_message, dict):
                                result = tool_message.get("content", result)
                                status = tool_message.get("status", status)
                            if status == "error":
                                await settle_agent(
                                    str(task_call_id),
                                    error=result or "子智能体任务失败",
                                )
                            else:
                                await settle_agent(
                                    str(task_call_id),
                                    output=result,
                                )

        await settle_all_agents()

        ended_at = datetime.now(timezone.utc)
        duration_ms = int((time.perf_counter() - started_monotonic) * 1_000)
        await monitor.emit_event(
            event=TraceEventType.RUN_COMPLETED,
            node_type=TraceNodeType.RUN,
            status=TraceStatus.COMPLETED,
            entity_id=root_entity_id,
            name="deep_search",
            message="智能体任务执行完成",
            started_at=started_at,
            ended_at=ended_at,
            duration_ms=duration_ms,
            input={"query": task_query},
            output=final_output,
            data={},
            thread_id=session_id,
            run_id=run_id,
        )
    except asyncio.CancelledError as exc:
        ended_at = datetime.now(timezone.utc)
        try:
            await settle_all_agents(error=exc, cancelled=True)
            await monitor.emit_event(
                event=TraceEventType.RUN_FAILED,
                node_type=TraceNodeType.RUN,
                status=TraceStatus.CANCELLED,
                entity_id=root_entity_id,
                name="deep_search",
                message="智能体任务已取消",
                started_at=started_at,
                ended_at=ended_at,
                duration_ms=int(
                    (time.perf_counter() - started_monotonic) * 1_000
                ),
                input={"query": task_query},
                error=exc,
                thread_id=session_id,
                run_id=run_id,
            )
        except Exception as trace_error:
            print(
                "[Agent] Failed to record cancelled run: "
                f"{type(trace_error).__name__}"
            )
        raise
    except Exception as exc:
        ended_at = datetime.now(timezone.utc)
        try:
            await settle_all_agents(error=exc)
            await monitor.emit_event(
                event=TraceEventType.RUN_FAILED,
                node_type=TraceNodeType.RUN,
                status=TraceStatus.FAILED,
                entity_id=root_entity_id,
                name="deep_search",
                message="执行主智能体时发生异常",
                started_at=started_at,
                ended_at=ended_at,
                duration_ms=int(
                    (time.perf_counter() - started_monotonic) * 1_000
                ),
                input={"query": task_query},
                error=exc,
                thread_id=session_id,
                run_id=run_id,
            )
        except Exception as trace_error:
            print(
                "[Agent] Failed to record failed run: "
                f"{type(trace_error).__name__}"
            )
        # 保留原实现的异常处理语义：记录失败后结束后台任务。
    finally:
        if session_dir_token is not None:
            reset_session_context(session_dir_token)
        reset_current_agent_context(agent_id_token)
        reset_current_entity_context(entity_id_token)
        reset_run_context(run_id_token)
        reset_thread_context(session_id_token)
