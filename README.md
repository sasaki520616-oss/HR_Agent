# HR_Agent：基于 LangGraph 的 HR 助手

这是一个使用 Python、MySQL、DeepSeek API、LangGraph 和 RAG 技术实现的 HR 助手练习项目。项目目前主要用于学习和验证 Agent 工具调用、员工信息查询、制度文档检索，以及通过工单提交和人工审批处理有限的写操作。

> **项目状态说明：** 本 README 按当前仓库代码整理。它区分了已经实现的功能和仍在规划中的功能，不把计划中的能力描述为现有能力。

## 1. 当前已实现的功能

### 1.1 Agent 主流程

- 使用 `ChatOpenAI` 接口调用 DeepSeek 兼容 API（关闭思考模式）。
- 使用 LangGraph `StateGraph` 管理状态和执行流程，包含 6 个节点：`planner`、`executor`、`execute_tools`、`reflector`、`replanner`、`step_done`。
- 流程：
  - `START → planner → executor ⇄ execute_tools → reflector → step_done`
  - `reflector` 根据质检结果分流：`continue` 去 `step_done` 正常推进；`retry` 回到 `executor` 重试本步（受 `MAX_RETRY` 重试保护限制）；`suspend` 挂起结束等待用户；`replan` 进入 `replanner` 重排剩余步骤后回 `executor`。
  - `step_done` 按 `reflection.action` 与 `retry_count` 收尾：`continue` 标 `done`/写 `result`/推进游标/清零重试；`retry` 未超限空返，超限标 `failed`；`suspend` 空返；随后路由按 `action`、`retry_count` 与 `current_step < len(plan)` 决定回 `executor` 继续下一步或 `END`。
- **任务规划（Plan-and-Execute 混合模式）**：
  - `planner` 调用结构化输出 LLM（`PlanOutput`）判断问题复杂/简单；复杂问题拆出 `plan: list[PlanStep]`（最后一步为“汇总”纯推理步）。
  - `executor` 多步模式下按“当前步骤 goal + 本步工具往来”裁剪输入，避免看到完整用户问题导致越权；单步模式保留原 ReAct 行为。
- **质检与纠错（Reflection）**：
  - `reflector` 调用结构化输出 LLM（`ReflectionResult`）检查当前步产出是否满足 goal（四维度：目标达成 / 越权 / 追问挂起 / 工具异常），输出 `passed`、`action`、`reason`。单步模式暂不质检直接放行。
  - 重试保护：`retry_count` 达到 `MAX_RETRY` 后标记 `failed` 结束，防死循环。
  - `replanner` 调用结构化输出 LLM（`ReplanOutput`），根据失败原因重排剩余步骤（保留已完成步骤），并重置 `retry_count`。
- `AgentState` 采用**双轨上下文**：
  - 对话轨：`messages`（使用 `add_messages` reducer，保存对话历史）。
  - 步骤轨：`plan: list[PlanStep]`（每步含 `step_id` / `goal` / `status` / `result`）、`current_step`（游标）、`is_complex`（分叉开关）、`reflection`（质检结果 dict）、`retry_count`（重试计数）。
  - 两轨不合并；已完成步骤的结果通过 `build_completed_steps_block()` 拼成文本，动态注入 `executor` 的 `{execution_context}` 占位符。
- 启动时分别读取 `prompt/planner.md`、`prompt/executor.md`、`prompt/reflector.md`、`prompt/replanner.md` 作为对应节点提示词。
- 使用 `MemorySaver` 保存进程内的对话状态，并通过 `thread_id` 区分会话。

### 1.2 MySQL 查询工具

`tools/read_ops.py` 当前注册的查询工具包括：

| 工具 | 用途 |
|---|---|
| `get_current_date` | 获取当前日期 |
| `get_employee_info` | 查询员工部门、岗位和直属领导 |
| `get_employee_contact` | 查询员工电话和邮箱 |
| `get_employee_age` | 查询员工年龄和工龄 |
| `get_department_members` | 查询部门在职员工名单 |
| `get_employee_attendance` | 查询员工指定日期的考勤 |
| `get_employee_attendance_history` | 查询员工指定月份的考勤汇总 |
| `get_department_stats` | 查询部门人数、平均/最大/最小年龄、平均工龄和性别分布 |
| `calculate` | 使用 AST 白名单节点进行基础算术计算 |

部分按姓名查询的员工工具使用 `handle_multiple_matches` 装饰器：先按姓名查找员工；出现重名时返回候选信息；唯一匹配时将工号传给原查询函数。

部门统计由 SQL 聚合完成，不要求模型读取名单后自行计算。

### 1.3 写操作申请与人工审批系统 (HITL)

`tools/write_ops.py` 提供写操作申请工具（`request_offboard`、`request_update_phone`）。Agent 调用这些工具时**不会直接修改业务表**，而是通过 `submit_change_request()` 生成一条 `PENDING` 状态的工单插入 `change_requests` 表。在插入前，系统会抓取当前数据的 `old_data` 快照，并生成 `idempotency_key` 防重复提交。

工单审批与执行采用**基于状态机的双端解耦架构**（`worker/` 目录）：
当前的设计将“Agent 端申请”与“Worker 端执行”通过字典注册表（策略模式）解耦。这种设计带来了极高的隔离性，但代价是新增一个写操作工具需要同时修改两处代码： 
- 1.在 tools/write_ops.py 中新增提交工单的 @tool 函数。
- 2.在 worker/db_handlers.py 中新增对应的 SQL 执行逻辑，并注册到 action_handlers 字典中。
(未来优化方向：可将具体执行的 SQL 或目标表信息作为元数据直接写在工单的 payload 中，由执行端实现通用的数据变更逻辑，从而免去 Worker 端的代码修改。)

- **审批端 (`worker/review_service.py`)**：常驻轮询 `PENDING` 或 `HOLD` 工单（每次 `LIMIT 10` 遍历）。终端展示原数据快照与目标修改对比，支持操作：(y) 批准、(n) 拒绝、(p) 挂起(HOLD)。审批端仅负责状态流转，不执行具体 SQL。
- **执行端 (`worker/execute_service.py`)**：常驻轮询 `APPROVED` 工单。通过 `UPDATE ... WHERE status = 'APPROVED'` 实现**乐观锁抢单防并发**。执行逻辑通过 `worker/db_handlers.py` 中的**字典注册表（策略模式）**解耦调用，避免 `if/elif` 冗长分支。执行后校验 `cur.rowcount` 防止目标不存在或未更新却标记成功的伪逻辑。成功标记 `EXECUTED`，异常则回滚并标记 `FAILED`。


### 1.4 RAG 制度检索

当前 RAG 流程由 `rag/` 下的三个文件组成：

1. `build_index.py`：扫描文档目录，加载 PDF、Word、Markdown 文件；Markdown 先按标题切分，再使用递归切分器处理过长文本；其他文档使用递归切分器。
2. `embedding_server.py`：通过 FastAPI 暴露兼容 OpenAI Embeddings 格式的 `/v1/embeddings` 接口，使用本地 BGE-M3 模型生成 dense 向量。
3. `policy_tool.py`：加载本地 FAISS 索引，根据问题执行相似度检索，可选按来源文件过滤，并返回检索文本及来源。

当前检索使用 `similarity_search_with_score()`，代码中没有实现 BM25 与向量检索的双路召回。当前 Embedding 服务只返回 BGE-M3 的 dense 向量。

### 1.5 测试与验证

`tests/` 下的现有测试文件：

1. `test_rag.py`：验证向量检索能否召回正确的制度文档，以及**相似度阈值过滤（Threshold Filtering）**能否成功拦截无关问题。
2. `test_tools.py`：验证 MySQL 查询工具的正确性、重名处理逻辑，以及 AST 安全求值的恶意代码拦截。

W1/W2 的 Agent 流程（规划 / 质检 / 重试 / 挂起）当前通过 `python -m core.agent` 的真实样本手工验证，覆盖简单单步、多跳多步、重名挂起、越权重试、跨源（SQL + RAG）等场景；尚未固化为自动化单元测试。


## 2. 项目目录

```text
HR_Agent/
├── core/
│   └── agent.py             # LangGraph Agent 主程序
├── prompt/
│   ├── executor.md             # 执行器提示词模板
│   ├── planner.md              # 任务规划提示词
│   ├── reflector.md            # 质检节点提示词
│   └── replanner.md            # 重规划节点提示词
├── rag/
│   ├── build_index.py          # 文档加载、切分、向量化和 FAISS 索引构建
│   ├── embedding_server.py     # BGE-M3 FastAPI Embedding 服务
│   └── policy_tool.py          # FAISS 制度检索工具
├── tests/
│   ├── test_rag.py             # RAG 检索层测试
│   └── test_tools.py           # 工具层测试
├── tools/
│   ├── read_ops.py             # MySQL 查询工具、部门统计、AST 计算器
│   ├── write_ops.py            # 写操作申请工具、工单创建
│   └── utils.py                # 数据库连接、员工重名处理
├── worker/
│   ├── review_service.py       # 人工审批终端（状态流转，支持 HOLD 挂起）
│   ├── execute_service.py      # 后台执行器（乐观锁抢单，事务更新）
│   └── db_handlers.py          # 策略模式处理函数（具体业务 SQL 隔离）
├── config.py                   # 环境变量和路径配置
├── requirements.txt            # Python 依赖
└── README.md
```

## 3. 环境配置

建议在项目根目录创建 `.env` 文件。下面是变量名称示例，请按自己的环境填写，不要将真实密钥提交到 Git 仓库。

```dotenv
# 1. MySQL配置
DB_HOST=127.0.0.1
DB_PORT=3306
DB_NAME=your_database
DB_CONN_TIMEOUT=5

# 1.1 Agent 只读账号
AGENT_DB_USER=your_db_user
AGENT_DB_PASSWORD=your_db_password

# 1.2 Worker 管理账号
WORKER_DB_USER=your_db_user
WORKER_DB_PASSWORD=your_db_password

# 2. DeepSeek API
DEEPSEEK_API_KEY=your_deepseek_api_key
DEEPSEEK_BASE_URL=https://api.deepseek.com/v1
DEEPSEEK_MODEL=deepseek-chat

# 3. Embedding 服务客户端配置
EMBED_MODEL_NAME=bge-m3
EMBED_BASE_URL=http://127.0.0.1:8080/v1
EMBED_API_KEY=EMPTY

# 4. RAG 路径及检索参数
RAG_DOCS_DIR=data/docs
RAG_INDEX_DIR=data/faiss_index
RAG_CHUNK_SIZE=600
RAG_CHUNK_OVERLAP=100
RAG_TOP_K=3
```

## 4. 安装与运行

先创建并激活 Python 虚拟环境，再安装依赖：

```bash
python -3.11 -m venv .venv
pip install -r requirements.txt
```

运行前需要准备：

- 运行前请先执行 init.sql 创建表结构,并配置好项目使用的 MySQL 数据库及相关表。
- `.env` 中的数据库、DeepSeek 和 Embedding 配置正确。
- 本地 BGE-M3 模型文件可用。

建议按以下顺序操作：

**第一步：启动 Embedding 服务**

```bash
python -m rag.embedding_server
```

服务默认监听 `0.0.0.0:8080`，Embedding 客户端配置的 API 地址应与实际服务地址对应。

**第二步：构建 FAISS 索引**

将支持的制度文件放入 `RAG_DOCS_DIR` 指定的目录，然后执行：

```bash
python -m rag.build_index
```

构建完成后，索引保存到 `RAG_INDEX_DIR` 指定的位置。Agent 启动时会在导入 `policy_tool.py` 时加载该索引，因此首次运行 Agent 前应先完成索引构建。

**第三步：启动 Agent**

```bash
python -m core.agent
```

输入问题即可进行交互，输入 `exit`、`quit` 或 `退出` 结束。

**第四步：处理待审批工单**

在另外两个终端分别执行（按需启动）：

```bash
python -m worker.review_service
python -m worker.execute_service
```

**第五步：工具测试**
```bash
python -m tests.test_tools
python -m tests.test_rag
```

## 5. 当前未实现或需要完善的部分

以下内容属于后续规划，不应视为当前版本已经具备的功能：
- **HOLD 状态的长期死锁风险**：若员工一直不处理 HOLD 工单，系统不会自动清理。后续可增加 `review_count` 字段，超限时自动流转或告警。
- **审批交互终端化**：当前审批仅在终端进行 `input()` 交互，尚未接入 Web UI 或企业微信/飞书审批卡片，未来可做异步通知改造。
- **RAG** 尚未实现 BM25 与向量检索双路召回及融合排序。
- **MemorySaver** 是存在于内存的短期记忆模块，并发能力差，可能导致内存爆炸，未实现持久化存储机制。
- **FAISS** 加载使用 `allow_dangerous_deserialization=True`，只应加载可信来源、自己构建的本地索引文件。
- **挂起后续接**：`suspend → END` 后用户回复会从 `START → planner` 重新规划，原 plan 被覆盖，尚未实现“识别挂起态并跳过 planner 续接 executor”。
- **单步模式质检**：当前单步模式 reflector 直接放行不质检，待评测单步错误率后再决定是否启用。
- **replanner 自然触发验证**：`replan` 路径已实现并接入图，但缺少自然触发用例的实测验证。
- **重名装饰器与多步消歧**：`handle_multiple_matches` 遇重名直接返回候选要求用户确认；多步场景下可利用已完成步骤的部门等上下文自动消歧，暂未实现。
- **Agent 自动化测试**：`planner` / `reflector` 等节点的单元测试与评估集尚未固化。

## 6. 安全与使用边界

- **最小权限隔离**：Agent 数据库账号仅拥有 `SELECT` 和 `INSERT` 权限，无法直接修改业务表数据；后台 Worker 拥有修改权限，仅通过安全流转的工单执行变更。
- **数据审计与快照**：提交修改申请时自动留存 `old_data` 原数据快照，审批端可直观对比修改前后差异，避免误批，也为未来实现“一键回滚”提供数据基础。
- **并发与防重防御**：写操作使用 `idempotency_key` 幂等键防止大模型重复提交；执行端基于数据库乐观锁（状态流转校验）实现防并发抢单，防止多进程重复消费。
- **数据与隐私保护**：请勿将 `.env`、API Key、数据库密码、员工真实个人信息或未经脱敏的业务数据提交到公开仓库。
- **边界说明**：当前项目为学习和验证用途，虽已实现基础的状态机与并发防御，但投入真实企业环境前，仍需完善审批身份认证（如 SSO）、分布式锁（如 Redis）、审计日志落库及自动化集成测试。
