import os
os.environ["OMP_NUM_THREADS"] = "1"
os.environ["KMP_DUPLICATE_LIB_OK"] = "TRUE"

from dotenv import load_dotenv, find_dotenv
load_dotenv(find_dotenv())

from config import LLM_CONFIG
from langchain_openai import ChatOpenAI
from typing import TypedDict, Annotated
from langgraph.graph import StateGraph, START, END
from langgraph.graph.message import add_messages
from langgraph.checkpoint.memory import MemorySaver
from langgraph.prebuilt import ToolNode
from langchain_core.messages import HumanMessage, SystemMessage

from tools.read_ops import db_tools
from tools.write_ops import write_tools
from rag.policy_tool import search_policy

# =============== 1. 读 prompt 文件 =================
root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_prompt_dir = os.path.join(root_dir, "prompt")

with open(os.path.join(_prompt_dir, "planner.md"), "r", encoding="utf-8") as f:
    planner_prompt_text = f.read()
with open(os.path.join(_prompt_dir, "executor.md"), "r", encoding="utf-8") as f:
    executor_prompt_text = f.read()

# =============== 2. 初始化 LLM =================
llm = ChatOpenAI(
    model=LLM_CONFIG["model"],
    api_key=LLM_CONFIG["api_key"],
    base_url=LLM_CONFIG["base_url"],
    temperature=0.1
)
all_tools = db_tools + write_tools + [search_policy]
llm_with_tools = llm.bind_tools(all_tools)


# ================= 3. 定义 State =================
class PlanStep(TypedDict):
    step_id: int
    goal: str
    status: str          # "pending" | "running" | "done" | "failed"
    result: str | None


class AgentState(TypedDict):
    messages: Annotated[list, add_messages]   # 对话轨
    plan: list[PlanStep]                       # 步骤轨
    current_step: int
    is_complex: bool


# =============== 4. 注入块辅助函数（双轨制：只读 plan） =================
def build_completed_steps_block(plan: list[PlanStep], current_step: int) -> str:
    """把已完成步骤（step_id < current_step）的 goal+result 拼成文本。"""
    done = [s for s in plan if s["step_id"] < current_step and s['result']]
    if not done:
        return "（无已完成步骤，这是第一步）"
    lines = []
    for s in done:
        lines.append(f"- [step {s['step_id']}] goal: {s['goal']}")
        lines.append(f"           result: {s['result']}")
    return "\n".join(lines)


def build_execution_context(state: AgentState) -> str:
    """生成 {execution_context} 的替换文本（给 executor 的 prompt 用）。"""
    if not state['is_complex']:
        return "当前为单步模式（无需规划），直接回答用户问题。"
    plan = state['plan']
    cur = state['current_step']
    step = plan[cur] if cur < len(plan) else None
    goal = step["goal"] if step else ""
    block = build_completed_steps_block(plan, cur)
    return (
        f"当前步骤：step {cur}，目标：{goal}\n\n"
        f"# 已完成步骤的结果（按执行顺序，越靠后越新）\n{block}"
    )


# ================= 5. 节点定义 =================
def planner(state: AgentState):
    """W1 占位：固定单步模式。W2 改为读 messages + 调 LLM 真实规划。"""
    return {"is_complex": False, "plan": [], "current_step": 0}


def executor(state: AgentState):
    ctx = build_execution_context(state)
    sys_prompt = executor_prompt_text.replace("{execution_context}", ctx)
    messages_with_system = [SystemMessage(content=sys_prompt)] + state["messages"]
    response = llm_with_tools.invoke(messages_with_system)
    return {"messages": [response]}


def step_done(state: AgentState):
    if not state['is_complex']:
        return {}
    plan = [dict(s) for s in state['plan']]
    cur = state['current_step']
    if cur < len(plan):
        last_msg  = state["messages"][-1]
        plan[cur]["status"] = "done"
        plan[cur]["result"] = last_msg.content if hasattr(last_msg , "content") else ""
    return {"plan": plan, "current_step": cur + 1}


# ================= 6. 路由 =================
def route_after_executor(state: AgentState):
    last_msg = state["messages"][-1]
    if hasattr(last_msg, "tool_calls") and last_msg.tool_calls:
        return "execute_tools"
    return "step_done"


def route_after_step_done(state: AgentState):
    if not state['is_complex']:
        return "end"
    plan = state['plan']
    cur = state['current_step']
    if cur < len(plan):
        return "executor"
    return "end"


# ================= 7. 建图 ===================
builder = StateGraph(AgentState)

builder.add_node("planner", planner)
builder.add_node("executor", executor)
builder.add_node("execute_tools", ToolNode(all_tools))
builder.add_node("step_done", step_done)

builder.add_edge(START, "planner")
builder.add_edge("planner", "executor")
builder.add_conditional_edges(
    "executor",
    route_after_executor,
    {"execute_tools": "execute_tools", "step_done": "step_done"}
)
builder.add_edge("execute_tools", "executor")
builder.add_conditional_edges(
    "step_done",
    route_after_step_done,
    {"executor": "executor", "end": END}
)

memory = MemorySaver()
graph = builder.compile(checkpointer=memory)


# ================= 8. 测试运行 =================
if __name__ == '__main__':
    config = {"configurable": {"thread_id": "user_001"}}
    while True:
        user_input = input("\n user: ")
        if user_input in ["退出", "exit", "quit"]:
            print("再见！")
            break
        inputs = {"messages": [HumanMessage(content=user_input)]}
        for event in graph.stream(inputs, config=config, stream_mode="values"):
            last_msg = event["messages"][-1]
            print(f"\n--- [调试] 节点类型: {last_msg.type} ---")
            if last_msg.type == "ai":
                if hasattr(last_msg, "tool_calls") and last_msg.tool_calls:
                    print(f"Agent 发起了工具调用: {last_msg.tool_calls}")
            elif last_msg.type == "tool":
                print(f"工具 {last_msg.name} 返回: {last_msg.content}")
            if last_msg.type == "ai" and last_msg.content:
                print(f"\n Agent: {last_msg.content}")