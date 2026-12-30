"""
子智能体“过程反思”中间件

挂载方式：放进某个子智能体dict的"middleware"键
生效范围：只影响该子智能体自己的LangGraph子图，主智能体和其他子智能体不受影响

为什么驳回时要用 Overwrite 重写历史、而不是简单追加一条反馈？
    思考型网关（DeepSeek thinking mode / Qwen3 等）有一条隐蔽规则：
    续写一个"final 回合"（不带 tool_calls 的 assistant 消息）时，必须把该回合的
    reasoning_content 原样回传。而 ChatOpenAI 不会提取/保留 reasoning_content
    （langchain-openai 官方文档明确说明），回传永远缺失 → API 直接 400。
    正常 agent 循环从不续写 final 回合（那就是循环出口），所以这条规则平时
    完全隐形；反思第一次引入"final 回合之后继续生成"，就撞上了它。
    因此驳回时把草稿移出 assistant 角色、以引用形式并入反馈消息（HumanMessage），
    让"缺 reasoning_content 的 final assistant 回合"彻底不存在于历史中。
"""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain.agents.middleware import AgentMiddleware, hook_config
from langgraph.types import Overwrite

from api.monitor import monitor
from api.context import get_thread_context, get_run_context, get_current_agent_context
from api.trace_models import TraceEventType, TraceNodeType, TraceStatus


JUDGE_PROMPT = """你是一名严格的评审员，负责验收一名 AI 助手对任务的完成情况。

验收标准（逐条检查）：
1. 完整性：任务描述中的每一点要求是否都被覆盖
2. 事实性：回答是否基于事实，有没有编造内容
3. 格式：是否符合任务描述里明确要求的输出格式
4. 完成度：有没有报错信息、占位符、明显敷衍的痕迹

评审纪律：
- 先在心里列出所有缺陷，再下结论；不要因为回答"看起来像样"就放行
- 也不要吹毛求疵：回答简短不等于不合格，只对照上述标准
"""


class ReflectionVerdict(BaseModel):
    """
    评审员的结构化结论。with_structured_output 会强制模型按这个 schema 输出。
    """
    approved: bool = Field(description="任务是否已合格完成")
    feedback: str = Field(
        description="不合格时：具体缺陷和改进方向；合格时：空字符串"
    )



class ReflectionMiddleware(AgentMiddleware):
    """
    在子智能体的agent循环中插入“评审关卡”：
    每当模型生成不带 tool_calls 的最终回答时，先评审一次；
    不合格就注入评审意见并强制重做，最多max_rounds轮。
    """

    MARKER = "[REFLECTION]"

    def __init__(
        self,
        judge_model: Any,
        max_rounds: int = 2,
        agent_name: str = "子智能体",   # 仅用于 trace 事件展示，可选
    ):
        # 评审器是独立的 runnable：直接 ainvoke，不经过子图的中间件栈，
        # 评审调用与执行调用完全隔离。
        self.judge = judge_model.with_structured_output(
            ReflectionVerdict,
            method="function_calling",
        )
        self.max_rounds = max_rounds
        self.agent_name = agent_name

    def _is_feedback(self, message: Any) -> bool:
        """判断某条消息是否是我们注入的反思反馈（用于轮数计数）。"""
        content = getattr(message, "content", "")
        if isinstance(content, str):
            return content.startswith(self.MARKER)
        # 部分模型的 content 是多模态块列表；str(list) 以 '[' 开头，
        # 天然不会匹配 MARKER，不会误判
        return False

    async def _emit_trace(
        self,
        *,
        rounds: int,
        message: str,
        output: dict,
        task: str,
        draft: str,
        duration_ms: int,
    ) -> None:
        """
        把一次反思结论上报 trace。

        设计不变式：trace 只是可观测性通道，内部吞掉一切异常——
        它的故障最多丢一条事件，绝不允许反过来改变评审裁决
        （否则等于让"记录系统"拥有篡改反思行为的权力）。
        """
        try:
            now = datetime.now(timezone.utc)
            await monitor.emit_event(
                event=TraceEventType.AGENT_REFLECTED,
                node_type=TraceNodeType.AGENT,
                status=TraceStatus.COMPLETED,
                entity_id=str(uuid.uuid4()),
                parent_id=get_current_agent_context() or "",
                name=f"{self.agent_name} · 评审第{rounds + 1}轮",
                message=message,
                started_at=now,
                ended_at=now,
                duration_ms=duration_ms,
                input={"task": task[:200], "draft": draft[:200]},
                output=output,
                thread_id=get_thread_context() or "",
                run_id=get_run_context() or "",
            )
        except Exception:
            pass

    @hook_config(can_jump_to=["model"])   # ← 白名单声明：本钩子允许把循环拉回 model 节点
    async def aafter_model(self, state: dict[str, Any], runtime: Any) -> dict[str, Any] | None:
        messages = state["messages"]
        last = messages[-1]

        # ① 触发条件过滤：只审"模型准备收工"的那条消息。
        #    after_model 挂在 model 节点的出边上，每轮都触发：
        #    循环中间态（带 tool_calls 的 AIMessage）直接放行，不浪费评审调用
        if not isinstance(last, AIMessage) or last.tool_calls:
            return None

        # ② 轮数计数：数消息里带反思标记的条数。
        #    计数放在 messages 里而非 self 上：中间件实例被所有会话共享，
        #    实例属性会并发串台，也不进 AsyncSqliteSaver 的 checkpoint
        rounds = sum(1 for m in messages if self._is_feedback(m))
        if rounds >= self.max_rounds:
            return None   # 达到上限，强制放行 —— 反思机制必须显式控制终止条件

        # ③ 取任务原文：子图 state 的第一条消息就是主智能体派发的
        #    HumanMessage(description)（deepagents/middleware/subagents.py:427）。
        #    提前到规则校验之前：空草稿的规则驳回也要发 trace 事件，需要任务原文
        task = next((m.content for m in messages if isinstance(m, HumanMessage)), "")

        # ④ 规则校验先行（零成本检查，省一次 LLM 评审调用）：
        #    空回答直接判不合格，不需要评审模型出手
        draft = last.content if isinstance(last.content, str) else ""
        if not draft.strip():
            await self._emit_trace(
                rounds=rounds,
                message="规则校验驳回：回答为空（未调用评审模型）",
                output={"approved": False, "feedback": "回答为空，请给出实质内容"},
                task=task,
                draft="",
                duration_ms=0,
            )
            return self._reject(
                "回答为空，请给出实质内容", rounds, messages=messages, draft=""
            )

        # ⑤ LLM 评审（Actor-Critic 里的 Critic 环节）
        started = time.perf_counter()
        try:
            verdict: ReflectionVerdict | None = await self.judge.ainvoke([
                SystemMessage(content=JUDGE_PROMPT),
                HumanMessage(content=(
                    f"## 任务描述\n{task}\n\n"
                    f"## 助手的回答\n{draft}\n\n"
                    "请逐条对照验收标准给出评审结论。"
                )),
            ])
        except Exception as exc:
            # fail-open 只保护评审调用本身：故障时放行，反思是增益，
            # 不能把子智能体搞挂。但必须留痕——若完全静默，
            # "反思从未生效"这类问题将无从排查
            await self._emit_trace(
                rounds=rounds,
                message=f"评审器故障，本轮反思跳过：{type(exc).__name__}",
                output={"approved": None, "feedback": "评审调用异常"},
                task=task,
                draft=draft,
                duration_ms=int((time.perf_counter() - started) * 1_000),
            )
            return None

        # 部分 provider 在模型未按 schema 产出工具调用时会返回 None 而不抛错。
        # 显式判空：否则会以 AttributeError 的形式落进上面的 except，
        # 把"结构化输出失灵"伪装成"评审器故障"
        if verdict is None:
            await self._emit_trace(
                rounds=rounds,
                message="评审无有效结论（模型未按 schema 产出），本轮反思跳过",
                output={"approved": None, "feedback": "结构化输出为空"},
                task=task,
                draft=draft,
                duration_ms=int((time.perf_counter() - started) * 1_000),
            )
            return None

        # 正常路径上报：_emit_trace 自带容错，失败只丢事件、不丢裁决
        await self._emit_trace(
            rounds=rounds,
            message="评审通过" if verdict.approved else "评审未通过，已注入修改意见",
            output={"approved": verdict.approved, "feedback": verdict.feedback},
            task=task,
            draft=draft,
            duration_ms=int((time.perf_counter() - started) * 1_000),
        )

        # ⑥ 分岔：合格放行；不合格注入反馈并强制重做
        if verdict.approved:
            return None
        return self._reject(verdict.feedback, rounds, messages=messages, draft=draft)

    def _reject(
        self,
        feedback: str,
        rounds: int,
        *,
        messages: list,
        draft: str,
    ) -> dict[str, Any]:
        """驳回并驱动重做：注入反馈 + 强制跳回 model。

        关键设计（见模块 docstring）：不是简单追加反馈，而是用 Overwrite
        整表替换——把草稿移出 assistant 角色、以引用形式并入反馈消息。
        否则历史里会留下"缺 reasoning_content 的 final assistant 回合"，
        DeepSeek 等思考型网关会在续写时直接 400。
        """
        quoted = f"\n你上一版回答：\n{draft}\n" if draft.strip() else ""
        feedback_msg = HumanMessage(content=(
            f"{self.MARKER} 第{rounds + 1}轮评审未通过：{feedback}\n"
            f"{quoted}"
            "请对照以上意见重新完成任务，不要重复之前的错误。"
        ))
        return {
            # Overwrite 绕过 add_messages reducer 直接整表写入（deepagents 的
            # PatchToolCallsMiddleware 同款手法）——"移走一条消息"是追加语义做不到的
            "messages": Overwrite([*messages[:-1], feedback_msg]),
            # 循环控制核心：jump_to 是 langchain 官方的"强制流转"机制
            "jump_to": "model",
        }
