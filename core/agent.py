import os
os.environ["OMP_NUM_THREADS"] = "1"
os.environ["KMP_DUPLICATE_LIB_OK"] = "TRUE"

from dotenv import load_dotenv, find_dotenv
load_dotenv(find_dotenv())

from config import LLM_CONFIG
from langchain_openai import ChatOpenAI
from typing import TypedDict, Annotated, Literal
from langgraph.graph import StateGraph, START, END
from langgraph.graph.message import add_messages
from langgraph.checkpoint.memory import MemorySaver
from langgraph.prebuilt import ToolNode
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from tools.read_ops import db_tools
from tools.write_ops import write_tools
from rag.policy_tool import search_policy

# =============== 1. 读 prompt 文件 =================
root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_prompt_dir = os.path.join(root_dir, "prompt")

with open(os.path.join(_prompt_dir, "planner.md"), "r", encoding="utf-8") as f:
    planner_prompt_text = f.read()
with open(os.path.join(_prompt_dir, "replanner.md"), "r", encoding="utf-8") as f:
    replanner_prompt_text = f.read()
with open(os.path.join(_prompt_dir, "executor.md"), "r", encoding="utf-8") as f:
    executor_prompt_text = f.read()
with open(os.path.join(_prompt_dir, "reflector.md"), "r", encoding="utf-8") as f:
    reflector_prompt_text = f.read()

# =============== 2. 初始化 LLM =================
llm = ChatOpenAI(
    model=LLM_CONFIG["model"],
    api_key=LLM_CONFIG["api_key"],
    base_url=LLM_CONFIG["base_url"],
    temperature=0.1,
    extra_body={"thinking": {"type": "disabled"}}
)
all_tools = db_tools + write_tools + [search_policy]
llm_with_tools = llm.bind_tools(all_tools)


class PlanOutput(BaseModel):
    is_complex: bool = Field(description="问题是否需要拆成多步执行")
    steps: list[str] = Field(default_factory=list, description="每步的目标描述；简单问题为空列表")

class ReplanOutput(BaseModel):
    steps: list[str] = Field(description="从当前失败步开始的剩余步骤 goal 列表")

class ReflectionResult(BaseModel):
    passed: bool = Field(description="本步产出是否合格")
    action: Literal["continue", "retry", "replan", "suspend"] = Field(
        description="下一步动作：continue=通过继续 / retry=重试本步 / replan=重规划 / suspend=挂起等用户"
    )
    reason: str = Field(description="判断理由，简短一句话")


planner_llm = llm.with_structured_output(PlanOutput)
replanner_llm = llm.with_structured_output(ReplanOutput)
reflector_llm = llm.with_structured_output(ReflectionResult)

MAX_RETRY = 2  # 最大重试次数


# ================= 3. 定义 State =================
class PlanStep(TypedDict):
    step_id: int
    goal: str
    status: str          # "pending" | "running" | "done" | "failed" | "replan"
    result: str | None


class AgentState(TypedDict):
    messages: Annotated[list, add_messages]     # 对话轨
    plan: list[PlanStep]                        # 步骤轨
    current_step: int                           # 当前步骤
    is_complex: bool                            # 问题是否复杂
    reflection: dict | None                     # 质检结果（存 dict，避免 checkpoint 序列化警告）
    retry_count: int                            # 重试次数


# =============== 4. 注入块辅助函数（双轨制：只读 plan） =================
def build_completed_steps_block(plan: list[PlanStep], current_step: int) -> str:
    """把已完成步骤（step_id < current_step）的 goal+result 拼成文本。"""
    done = [s for s in plan if s["step_id"] < current_step and s["result"]]
    if not done:
        return "（无已完成步骤，这是第一步）"
    lines = []
    for s in done:
        lines.append(f"- [step {s['step_id']}] goal: {s['goal']}")
        lines.append(f"           result: {s['result']}")
    return "\n".join(lines)


def build_execution_context(state: AgentState) -> str:
    """生成 {execution_context} 的替换文本（给 executor 的 prompt 用）。"""
    if not state["is_complex"]:
        return "当前为单步模式（无需规划），直接回答用户问题。"
    plan = state["plan"]
    cur = state["current_step"]
    step = plan[cur] if cur < len(plan) else None
    goal = step["goal"] if step else ""
    block = build_completed_steps_block(plan, cur)
    return (
        f"当前步骤：step {cur}，目标：{goal}\n\n"
        f"# 已完成步骤的结果（按执行顺序，越靠后越新）\n{block}"
    )


# ================= 5. 节点定义 =================
def planner(state: AgentState):
    user_query = state["messages"][-1].content
    plan_out = planner_llm.invoke([
        SystemMessage(content=planner_prompt_text),
        HumanMessage(content=user_query),
    ])
    if not plan_out.is_complex or not plan_out.steps:
        return {"is_complex": False, "plan": [], "current_step": 0, "retry_count": 0}
    plan = [
        {"step_id": i, "goal": g, "status": "pending", "result": None}
        for i, g in enumerate(plan_out.steps)
    ]
    return {"is_complex": True, "plan": plan, "current_step": 0, "retry_count": 0}


def executor(state: AgentState):
    ctx = build_execution_context(state)
    sys_prompt = executor_prompt_text.replace("{execution_context}", ctx)

    if not state["is_complex"]:
        llm_input = [SystemMessage(content=sys_prompt)] + state["messages"]
    else:
        goal = state["plan"][state["current_step"]]["goal"]
        msgs = state["messages"]
        last_human_idx = max(i for i, m in enumerate(msgs) if getattr(m, "type", "") == "human")
        step_msgs = msgs[last_human_idx + 1:]
        llm_input = [
            SystemMessage(content=sys_prompt),
            HumanMessage(content=f"请执行当前步骤：{goal}"),
        ] + step_msgs

    response = llm_with_tools.invoke(llm_input)
    return {"messages": [response]}

def replanner(state: AgentState):
    msg = state["messages"][-1]
    plan = state["plan"]
    current_step = state["current_step"]
    current_goal = plan[current_step]["goal"]
    reason = state["reflection"]["reason"]

    review_context = (
        f"原用户问题： {msg}\n\n"
        f"当前规划： {plan}\n\n"
        f"失败步的 goal: \n{current_goal}\n\n"
        f"失败的原因： {reason}"
    )

    replan_result = replanner_llm.invoke([
        SystemMessage(content=replanner_prompt_text),
        HumanMessage(content=review_context),
    ]).model_dump()

    done_step = [s for s in state["plan"] if s["step_id"] < current_step]
    new_remaining_steps = [
        {"step_id": current_step + i, "goal": g, "status": "pending", "result": None}
        for i, g in enumerate(replan_result["steps"])
    ]
    new_plan = done_step + new_remaining_steps

    return {"plan": new_plan, "current_step": current_step, "retry_count": 0}


def reflector(state: AgentState):
    if not state["is_complex"] or not state["plan"]:
        return {
            "reflection": ReflectionResult(
                passed=True, action="continue", reason="单步模式，暂不质检"
            ).model_dump(),
            "retry_count": state["retry_count"],
        }

    current_step = state["current_step"]
    current_goal = state["plan"][current_step]["goal"]
    executor_output = state["messages"][-1].content
    completed_steps_block = build_completed_steps_block(state["plan"], current_step)

    review_context = (
        f"当前步骤：step {current_step}，目标：{current_goal}\n\n"
        f"# executor 本步产出\n{executor_output}\n\n"
        f"# 已完成步骤的结果\n{completed_steps_block}"
    )

    reflection_result = reflector_llm.invoke([
        SystemMessage(content=reflector_prompt_text),
        HumanMessage(content=review_context),
    ]).model_dump()

    updated_retry_count = (
        state["retry_count"] + 1
        if reflection_result["action"] == "retry"
        else state["retry_count"]
    )
    return {
        "reflection": reflection_result,
        "retry_count": updated_retry_count,
    }


def step_done(state: AgentState):
    if not state["is_complex"]:
        return {}
    plan = [dict(s) for s in state["plan"]]
    cur = state["current_step"]
    action = state["reflection"]["action"]

    if action == "continue":
        last_msg = state["messages"][-1]
        plan[cur]["status"] = "done"
        plan[cur]["result"] = last_msg.content if hasattr(last_msg, "content") else ""
        return {"plan": plan, "current_step": cur + 1, "retry_count": 0}
    if action == "retry":
        if state["retry_count"] >= MAX_RETRY:
            plan[cur]["status"] = "failed"
            return {"plan": plan}
        return {}
    if action == "suspend":
        return {}


# ================= 6. 路由 =================
def route_after_executor(state: AgentState):
    last_msg = state["messages"][-1]
    if hasattr(last_msg, "tool_calls") and last_msg.tool_calls:
        return "execute_tools"
    return "reflector"


def route_after_reflector(state: AgentState):
    if state["reflection"]["action"] == "replan":
        return "replanner"
    return "step_done"


def route_after_step_done(state: AgentState):
    if not state["is_complex"]:
        return "end"
    action = state["reflection"]["action"]
    if action == "suspend":
        return "end"
    if action == "retry":
        if state["retry_count"] >= MAX_RETRY:
            return "end"
        return "executor"
    if action == "continue":
        if state["current_step"] < len(state["plan"]):
            return "executor"
        return "end"


# ================= 7. 建图 ===================
builder = StateGraph(AgentState)

builder.add_node("planner", planner)
builder.add_node("executor", executor)
builder.add_node("reflector", reflector)
builder.add_node("replanner", replanner)
builder.add_node("execute_tools", ToolNode(all_tools))
builder.add_node("step_done", step_done)

builder.add_edge(START, "planner")
builder.add_edge("planner", "executor")
builder.add_conditional_edges(
    "executor",
    route_after_executor,
    {"execute_tools": "execute_tools", "reflector": "reflector"}
)
builder.add_edge("execute_tools", "executor")
builder.add_conditional_edges(
    "reflector",
    route_after_reflector,
    {"step_done": "step_done", "replanner": "replanner"}
)
builder.add_edge("replanner","executor")
builder.add_conditional_edges(
    "step_done",
    route_after_step_done,
    {"executor": "executor", "end": END}
)

memory = MemorySaver()
graph = builder.compile(checkpointer=memory)


# ================= 8. 测试运行 =================
if __name__ == '__main__':
    config = {"configurable": {"thread_id": "w2_test"}}
    while True:
        user_input = input("\n user: ")
        if user_input in ["退出", "exit", "quit"]:
            print("再见！")
            break

        inputs = {"messages": [HumanMessage(content=user_input)]}

        for node_output in graph.stream(inputs, config=config, stream_mode="updates"):
            for node_name, update in node_output.items():
                print(f"\n=== 节点: {node_name} ===")
                if not update:
                    print("  (无状态更新)")
                    continue

                if "is_complex" in update:
                    print(f"  is_complex={update['is_complex']}")
                if "current_step" in update:
                    print(f"  current_step={update['current_step']}")
                if "retry_count" in update:
                    print(f"  retry_count={update['retry_count']}")
                if "reflection" in update and update["reflection"]:
                    r = update["reflection"]
                    print(
                        f"  reflection: passed={r['passed']}, "
                        f"action={r['action']}, reason={r['reason']}"
                    )
                if "plan" in update and update["plan"]:
                    for s in update["plan"]:
                        print(
                            f"  plan[{s['step_id']}]: status={s['status']}, "
                            f"goal={s['goal']}, result={s['result']}"
                        )
                if "messages" in update:
                    for m in update["messages"]:
                        mtype = getattr(m, "type", "?")
                        content = getattr(m, "content", "")
                        tc = getattr(m, "tool_calls", None)
                        print(f"  message[{mtype}]: {content!r}")
                        if tc:
                            print(f"    tool_calls: {tc}")

        final_state = graph.get_state(config)
        final_messages = final_state.values.get("messages", [])
        for m in reversed(final_messages):
            if getattr(m, "type", "") == "ai" and getattr(m, "content", ""):
                print(f"\n=== Agent 最终输出 ===\n{m.content}")
                break