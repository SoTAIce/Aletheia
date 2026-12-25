# Aletheia 项目交接：给 Claude / 下一位维护者

更新：2026-11-04；2026-11-11 按 D-076 改第 1、3、5、7 节（规划模式和骨架已删除）。此文整合现有 docs 的架构、决策和验收结论，并核对当前源码入口。无需依赖之前的聊天记录；原始报告与计划均保留，见 [完整索引](DOCUMENT_INDEX.md)。

## 1. 接手时先知道这六件事

1. Aletheia 是 Python Agent/RAG 项目。每个任务是一个循环：`LoopRun` 负责宿主保证，单一循环和团队负责人都是 `AgentLoopRunner`（D-076；原 Plan–Execute–Replan 骨架已在第 4 阶段删除）。
2. 团队模式只剩 V2（2026-11-05 删除 V1，决策 D-025）：负责人委派给全新上下文的执行者，宿主判定完成。在 parse_duration、fix_inventory 上严格交付好于普通模式，但样本少，见第 7 节。
3. ConversationMemory、`RunState`（任务真值）、长期记忆和 ContextManager 各有职责；不要再建一套重复 Memory 框架。
4. 历史原文可恢复；运行中任务只能在同一服务实例暂停恢复，不能跨进程恢复执行。
5. 用户刚清理了 tests、验证脚本与临时产物。1093 passed/2 skipped 是清理前的历史回归；当前可直接运行的是 init.ps1（静态/入口 + `tests/` 下的确定性 pytest）；当前 `tests/` 已恢复历史测试（D-030），init.ps1 运行它们（2026-11-11 为 1731 项通过、16 项跳过；真实容器测试需设 `ALETHEIA_DOCKER_TESTS=1`，历史开启记录为 1231 项通过，本轮未运行）。
6. 当前工作区有用户未提交源码与删除项，不能把它当成干净的冻结提交，也不能擅自 reset、commit 或 push。

## 2. 仓库状态与启动

本次核对：分支 `main`，HEAD `9138ac1e7e5a5fbc4d31a7503bec325fc8a3f683`，本地 Agent Team V1 冻结提交；前置 Multi-Runner 冻结提交 `adea10e`。不据此推断远端已同步，远端状态本轮未核实。

本轮开始时已有源码修改：

- `app/agent/planner.py`
- `app/agent/step_executor.py`
- `app/agent/tool_calling_step_runner.py`
- `app/services/context_manager.py`
- `app/services/rag_agent_service.py`

此外已有 README/docs 修改、未跟踪设计文件及 scripts/tests 删除项。长期记忆注入与上下文投影改动留在工作区，冻结提交特意未包含它们。请用 `git diff` 判断具体改动，不能将这些差异一并提交为“本轮 Harness”。

Windows 根目录 `D:\tries\agent`；Python 3.11–3.13。依赖声明在 `pyproject.toml`；沿用现有 `.venv`，不自动重装。

```powershell
git status --short
git log -1 --oneline
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ./init.ps1
```

`init.ps1` 只验证状态结构、源码语法和 CLI 导入，不连模型、Milvus/PostgreSQL 或 MCP。
配置由 `app/config.py` 从环境及 `.env` 读取。不要把配置类默认 `qwen-max`、历史报告 `qwen3.8-flash` 和本地当前有效配置混为一谈；本轮未打印或修改 `.env`。

以下是需要真实外部服务/模型的运行示例，不是本轮已执行的验收：

```powershell
# 读取你明确授权的目录；不配 RAG 时使用 --no-knowledge
.venv/Scripts/python.exe -m app.agent 'Read README.md and summarize it' --filesystem-root . --no-knowledge
# 显式选择 Team；默认仍是 single
.venv/Scripts/python.exe -m app.agent 'Review the supplied files' --execution-mode team --filesystem-root . --no-knowledge
```

网页后端（D-046，只在本机、单用户；需先在 `.env` 设 `WEB_ACCESS_TOKEN`，请求带 `Authorization: Bearer <令牌>`）：

```powershell
.venv/Scripts/python.exe -m app.api --filesystem-root . --no-knowledge
```

启动后在浏览器打开 `http://127.0.0.1:8000/`，输入令牌即可使用（D-047）。

`DASHSCOPE_API_KEY`/`RAG_MODEL` 配置主模型；`TAVILY_API_KEY` 启用 WebSearch；Filesystem 写操作还需明确 write root。RAG 需要现有 Milvus/embedding/reranker。Milvus 部署配置在 `deploy/milvus/compose.yaml`。
`CONVERSATION_STORAGE_DIR` 启用会话落盘；`--compress-history` 还需可用的摘要模型。未启用持久化时只是内存模式。

## 3. 核心执行链与阅读入口

```text
CLI / 调用方
  -> RagAgentService：身份、Turn、模型/工具生命周期、暂停恢复
       auto 模式：每个新任务先选模式（宿主规则，再一次模型判断，D-026）
  -> RunMemory(RunState + Resources)
  -> RunAssembler：选模式、只读收回、按模式选执行器工厂（没有注册表和路由，D-075）
  -> LoopRun：锁、预算、任务时限（唯一的外层时限，D-081）、副作用监视、重新绑定作废、取消不提交、事件和追踪（D-076）
       -> AgentLoopRunner：单一循环，纯文本即答案（D-072）；`--delegate` 时为 ExploreLoopRunner
       -> DelegatingLoopRunner：团队，负责人是单一循环，`delegate` 是宿主工具，成员是子循环，宿主判定完成
  -> StepRunOutput -> LoopRun 校验并提交 -> Task Completion / Turn outcome
```

| 模块 | 文件 | 职责与不可越界之处 |
| --- | --- | --- |
| 服务装配 | `app/services/rag_agent_service.py`、`run_assembler.py` | 创建/恢复会话，按 user/session 隔离，管理请求锁、模型、工具注册、任务的 `LoopRun` 与结果记录；`RunAssembler` 选模式并组装运行 |
| 任务状态 | `app/models/run_state.py`、`taskstate.py`、`resources.py` | `RunState`/`RunMemory` 是任务真值（目标、状态、约束、固定上下文、问题、失败）；`taskstate.py` 只剩值类型；证据/上下文资源 |
| 任务运行 | `app/agent/loop_run.py`、`runtime.py` | `LoopRun` 负责锁、重新绑定作废（`_BoundRunner`）、取消不提交、版本校验、预算、任务时限（D-081）、副作用监视、执行次数上限、失败分类和事件；`runtime.py` 只剩 `AgentRunResult` 和 `FAILURE_MESSAGES`（D-076） |
| 执行器接口 | `app/agent/step_models.py`、`step_runner.py` | 统一输出、上下文和异常类别；`RunnerDependencies`、`RunnerFactory` |
| 单一循环 | `app/agent/agent_loop.py` | 普通模式唯一的执行方式（D-062～D-064、D-072、D-076）：整任务一个循环，纯文本即最终答案，`todo`/`ask_user` 控制工具，不重新规划，阻塞恢复只在内存里 |
| 工作目录 | `app/services/workspace.py`、`app/tools/tool_loader.workspace_servers` | 按会话选择工作目录（D-074）：检查拒绝名单和禁止目录，系统盘要确认（服务端校验）；每次运行按目录启动文件和沙盒服务，禁止目录用 `--deny` 传给它们 |
| 追踪 | `app/agent/hooks.py`（`trace_scope`）、`trace_view.py`、`trace.py` | 事件带区间编号和父子关系（审计第 2 版，D-073）；`build_trace` 拼成树，命令行 `python -m app.agent.trace`、网页“执行记录”面板查看；不记原文 |
| 适配模型 | `app/agent/openai_compatible_tool_calling_model.py`、`tool_calling_model.py`、`json_output.py` | provider 适配、类型化错误、严格响应解析 |

`RunState` 的 state_version 与 Resources.context_version 有不同语义。旧绑定的迟到结果、执行期间被别处改过的状态都不能被提交（`StaleExecutionError`）。不要绕过 `LoopRun` 直接改任务状态。

循环的纯文本回复才完成任务；循环不重新规划，失败就按失败分类结束（[运行时文档](agent_runtime.md) 有对照表）。宿主修复有上限（工具参数、不可用工具、空回复各两次），不重复执行已有工具；只读工具抛异常时把错误（只有类型名）交回模型继续，同一次循环第 3 次才按 `tool` 结束；写入或运行类工具出错不自动重试。模型调用失败最多重试 4 次（1/2/4/8 秒带抖动，遵守 `Retry-After`）。失败类型新增 `tool`、`context`，`limit` 只表示次数用完（D-085）。

D-087 之后的变化：
- 工具是只读、写入、运行还是作用不明，由工具自己声明：本地工具写在定义里，MCP 工具读服务端注解；没声明的查 `app/agent/tool_effects.py` 里唯一的一张表，表里也没有的一律当作有副作用。
- 新工具 `edit_file` 按原文替换已有文件的一部分，进网页确认名单。
- 单一循环开了沙箱时，写过文件却没跑通过就交答案，会被提醒一次；第二次交答案照常完成，标为未验证，命令行和网页都会提示。

D-088 个性化人设（[方案](persona_plan.md)，第一步，含默认选项）：
- 存储在 `app/services/personas.py`：每个用户一个目录，每个人设一个 `.md` 文件（TOML 设置 + 指令正文），`state.json` 记会话绑定和最近一次 `/btw`。
- 服务层 `query_result` 给新任务解析人设：指令作为一条 `constraints` 加进任务（开头是宿主写的英文），默认设置只填请求没选的项，用不了的跳过并在 `persona` 事件里报告；续跑的任务不变。
- 命令行 `/persona`、`/btw`、`--persona` 在 `app/agent/persona_commands.py`；网页有 `/api/personas` 一组接口和“人设”面板，输入框里的 `/persona`、`/btw` 由页面拦下。
- 记忆分区（D-089，[方案](persona_memory_plan.md)）：每条长期记忆有归属，`persona_id` 为空是公共的。召回时只查公共的和当前人设的，“默认”人设只看公共的；过滤在 PostgreSQL 一侧做，Milvus 结构不变。`/remember` 记到当前人设下（`--shared` 记成公共的）；删除人设时它的记忆一起删，有记忆时先确认。
- 个人命令（D-090，[方案](personal_commands_plan.md)）：每个人设一套任务模板，`/review app/api` 这样运行。命令文件在人设目录下的 `commands/<人设编号>/`，第一次用时复制六个预置命令（`app/services/command_presets/`）。对话里记用户输入的那一行，拼好的模板作为约束跟在人设指令后面；命令可以固定执行模式，`write = false` 强制只读，`write = true` 在只读时不开始，命令从不打开写入。命令行 `/commands`，网页输入 `/` 补全、顶栏“命令”面板。
- 网页计量和阻塞过期（D-101，[方案](scheduled_tasks_plan.md)）：网页每次运行一个计量器（选模式那次调用也计入），可设 `WEB_RUN_MAX_TOKENS`、`WEB_RUN_MAX_SECONDS`；阻塞任务 `BLOCKED_TASK_TTL_SECONDS`（默认 24 小时）后过期。
- 定时任务（D-102，同一方案）：`schedules.toml` 写只读任务（时间、星期、目标、必填令牌上限），网页后端开着时到点跑，结果进 `schedule-<name>` 会话；启动时按指纹确认，重启后同一时间点不重跑，只补 12 小时内最近一次。没有用真实模型验证。
- 定时任务的结果（D-139，[方案](schedule_status_plan.md)）：存进 `data/schedules_state.json`，重启不丢；连续失败 3 次自动暂停，在网页顶栏的“定时任务”面板里看原因、点“恢复”。没有用真实模型验证。
- 评测对比（D-116，[方案](bench_compare_plan.md)）：离线脚本 `python -m bench.compare A.json B.json` 按题配对比较两份评测报告，给平均差和重抽样区间、置换检验、逐题胜负和要多少题的粗估；主结论只计智能体，划分不同就报错，有留出集时提醒。只读报告，不调用模型，不加依赖，`bench/run_bench.py` 不改。
- 提示注入的宿主侧防护（D-118，[方案](injection_taint_plan.md)）：任务第一次成功读到外部内容（联网搜索、知识库、附件、用户 MCP 工具）后打上标记，之后会把参数发到本机以外的调用（搜索查询、用户 MCP 工具、`external` 工具）先问用户，没人可问时拒绝并把原因交回模型；写入默认不问（`AGENT_TAINT_ASK_WRITES`）。规则文件显式规则优先，卡片有单独的“本任务都允许对外发送”，`AGENT_TAINT_GATE=false` 关闭。系统提示不改。2026-12-11 已用真实模型在命令行和网页验证。
- 任务上下文回声（D-119，[方案](context_echo_plan.md)）：模型把宿主发的任务上下文 JSON 原样当最终答案交回时，当作空回复：专门提醒，和空回复共用最多 2 次，再回声就失败，不再判为完成；总是检查，用量 `answer_envelope.echo` 只在发生过时出现。系统提示不改。
- `edit_file` 宽容匹配（D-120，[方案](edit_relaxed_match_plan.md)）：逐字找不到时依次按忽略行尾空白、忽略缩进（`new` 按同样的缩进差平移）、统一引号和特殊空格三档找整行，每档只认唯一命中；找不到时报错附最像的几行。用量 `usage.edit` 和轨迹记录用了哪一档、失败原因。系统提示不改，逐字命中时行为不变。没有真实模型验证。
- 提醒后仍交 JSON 的回答（D-125，[方案](json_answer_flag_plan.md)）：照收并标记，命令行和网页都提示一句，任务仍算完成。实验结果：中转站（`gpt-6.1-sol`）6 次第一份回答全被包成 JSON，4 次提醒后仍是 JSON；直连 `qwen3.8-flash` 2 次都是纯文字。换服务商由用户定。
- 工具报错不带本机路径（D-130，[方案](tool_error_paths_plan.md)）：文件工具服务端的每个工具都经过 `_host_free`，系统错误改写成固定说明加模型传入的路径；git 的错误行和沙箱输出里的本机路径也去掉。新的文件工具要用 `create_server` 里的 `tool(...)` 注册。
- 受保护路径不认别名（D-132、D-134，[方案](protected_alias_plan.md)）：写文件按真实文件名再查一次；沙箱不再盖住密钥，而是不挂载（`app/tools/sandbox/workspace_view.py`），工作目录里有密钥时用临时目录拼出 `/work`，运行后由宿主写回改动，没写回的列在结果末尾。
- 读、列目录、搜索不透露看不到的路径是否存在（D-131，[方案](outside_path_probe_plan.md)）：都经过 `FileAccess._resolve_inside`，最后才查存在。
- 输出写到上限时接着写（D-135，[方案](output_limit_plan.md)）：`app/agent/output_limit.py` 连续最多补救 2 次，整次运行最多 6 次（D-146），回答由宿主拼接，写了一半的工具调用绝不执行；拼接或没写完的回答带 `long_reply` 标志并提示用户。
- 回答的标志从 `answered_by` 读（D-136，[方案](answer_flags_plan.md)）：它是写出最终回答的循环，外层执行器只传出它，不逐个转发标志；成员没做完时，汇报里有宿主写的 `note`。
- 程序输出太长时留开头和结尾、省略中间（D-137，[方案](sandbox_output_plan.md)）：`app/tools/sandbox/output.py`；数据分析的包装脚本里有同样的一份，要一起改。
- 覆盖已有文件前，这个循环必须看过它现在的全文（D-138，[方案](overwrite_guard_plan.md)）：记录在文件工具进程里（`app/tools/filesystem/read_record.py`），循环编号由宿主放在 `_meta` 里附带过去。
- 成员汇报太长时留开头和结尾、写明省略了多少（D-140，[方案](member_report_plan.md)）：团队最多 4000 个字符，调研 3000；窗口快满时较早的汇报由 `model_view.shorten_output` 再缩短。用户拿到的最终答案不受影响。
- 持续集成和录制回放（D-129，[方案](ci_replay_plan.md)）：`.github/workflows/ci.yml` 在干净的 Windows 上跑 `init.ps1` 和客户端检查；`tests/test_replay.py` 用 `tests/fixtures/replay/` 里录下的模型响应离线重放整个任务。对照失败时的处理办法在 `bench/README.md` 的“录制回放”一节。
- 服务商适配（D-128，[方案](provider_adapter_plan.md)）：循环请求不再带 JSON 模式，只有路由选择要 JSON；格式修正（工具参数提醒、拆外壳、外壳提醒）收在 `app/agent/answer_repairs.py`，按档案 `answer_repairs` / `AGENT_ANSWER_REPAIRS` 开关，默认关，关掉时 JSON 回答照收并标记；评测报告写 `providers`，`bench/README.md` 有直连基线的跑法。
- 收尾管道和统一提示（D-127，[方案](finish_pipeline_plan.md)）：单循环的收尾检查移到 `app/agent/loop_finish.py`，按原顺序排成管道，行为由 `tests/test_finish_pipeline.py` 的 57 个对照钉住；完成门控第二次拒绝归为 `rejected`；回答提示的中文收在 `app/agent/notices.py`，随 `usage.notices` 下发，命令行、网页、桌面端只显示。加一种提示：收尾检查设标志，`notices.py` 加两行。
- 桌面客户端（D-126，[方案](desktop_client_plan.md)，代码在 `client/`）：Go + Wails v3 外壳、Svelte 界面，Go 拉起后端，令牌只在 Go 里，事件流经 Wails 事件逐条推送。M0（骨架、后端启动、转发、事件流验证）和 M1（对话界面）已完成，M1 已用真实模型发过消息（读 README 并概括，结果正确）；面板和设置（M2）还没做。
- 数据分析回答不链接容器路径（D-117，[方案](analysis_output_link_plan.md)）：`run_analysis` 的说明里加了一句，要求回答里不要链接或提到 `/tmp/out` 路径，按文件名称呼，宿主负责把文件附在回答下方。只改说明，不在宿主侧改写回答；没有真实模型验证，待复测。
- 最终回答的 JSON 外壳（D-115，[方案](answer_envelope_plan.md)）：中转服务换上的 `gpt-6.2-sol` 常把最终回答包成 JSON。单一循环收下答案前，单字段外壳由宿主拆开，空壳（如 `{}`）要求重答、最多 2 次后失败，其他 JSON 提醒一次；有输出契约或目标里写了 json 时不检查。系统提示不改。2026-12-09 真实模型复测：Git 问答和数据分析的回答都恢复成正常文字，各拆开 1 次。
- 只读 Git 工具和任务变更报告（D-114，[方案](git_tools_plan.md)）：工作目录在 Git 仓库里时，文件系统服务多出 `git_status`、`git_log`、`git_diff`、`git_show`、`git_blame` 五个只读工具（限工作目录，机密文件和拒绝名单排除，仓库配置里的分页器、外部 diff、过滤器等一律不执行）；开了写文件的任务结束后，宿主比对任务前后的快照，列出期间改动的文件和行数（`changes`），网页显示为可折叠框，命令行打印。2026-12-09 用真实模型验证过：工具选用和变更报告正确（当时回答被包成 JSON，由 D-115 处理）。
- 建议记住（D-113，[方案](memory_suggestion_plan.md)）：模型在任务里用 `suggest_memory` 提议（每任务最多 3 条，不写库），任务完成后网页回答下面的“建议记住”框或命令行 `/keep`、`/skip` 由用户确认，确认后走 `remember_explicit`（来源 `suggested`），处理结果记在归档的 `choice` 种类里、只处理一次。自动长期记忆（`remember()`、抽取器、判定器）冻结：代码和测试保留，不接入。2026-12-09 用真实模型验证过（长期记忆用内存替身）：用户说项目事实时会提议，纯知识问题不提议；顺口说的偏好没有提议，门槛偏高。
- 数据分析出图出表（D-112，[方案](data_analysis_plan.md)）：本地工具 `run_analysis` 在新镜像 `aletheia-sandbox:py313-data` 里跑 pandas 和 matplotlib，`/tmp/out` 里的文件经包装程序带回，存进归档的 `output` 种类，网页显示图片和表格并可下载，命令行用 `--save-outputs` 复制。镜像已在本机构建（2026-12-02），真实容器测试通过；在别的机器上要先按 `deploy/sandbox/Dockerfile.data` 构建，没有镜像时这个工具不出现。
- 更多文档格式（D-111，[方案](document_formats_plan.md)）：知识库和网页附件支持 PDF（`pypdf==6.18.0`，按页、引用带页码）、Word `.docx` 和本地网页 `.html`（标准库）；扫描件不做文字识别，如实提示；单个文件 20 MB、PDF 1000 页等界限见方案 3.2。
- 网页端知识库管理（D-110，[方案](knowledge_web_plan.md)）：状态栏“知识库”面板，看状态和来源、删来源、预演后确认建库、进度和取消；建库和删除只在本机地址开放，确认只执行预演单上的内容；写入后置空 BM25 索引。命令行建库照旧，共用 `app/services/knowledge_builder.py`。
- 命令行建库和网页后端（D-141，[方案](knowledge_refresh_plan.md)）：命令行结束时不再卸载 Milvus 集合；每次写入更新 `data/knowledge_version`，网页后端检索前比对，变了就重建关键词索引，不用重启。从另一个检出目录或另一台电脑建库时仍要重启。
- 服务时限（D-142，[方案](service_deadline_plan.md)）：Milvus 的每个请求都有时限（`MILVUS_TIMEOUT`，加载集合 60 秒），同时等连接的检索一起失败；模型客户端共用一份证书（`app/core/model_http.py`），任务开始时不再卡住后端。升级 `pymilvus` 时要跑 `tests/test_service_deadlines.py`。
- 真实验证后的修正（D-143，[方案](live_findings_plan.md)）：`list_directory` 的说明告诉模型受保护的文件从不列出；知识库面板没读到来源时显示“正在读取来源…”；步骤名在网页和桌面客户端显示成中文（两处 `STEP_TITLES` 要一致）。团队模式在没有沙箱时交付的程序常常是错的，改提示词没有改善，仍待解决。
- 团队写了代码却没有运行过时会说明（D-144，[方案](team_unrun_code_plan.md)）：回答下面显示“没有实际运行过”；没有沙箱时，网页、桌面客户端和命令行在选择团队模式时也提醒。这不提高正确率：不开沙箱时同一道题团队 5 次对 1 次，普通模式 5 次对 3 次，写代码最好开 `--sandbox`。
- 续写时的误报和补救次数（D-145、D-146，[方案](limit_followups_plan.md)）：禁用工具的请求，服务商计不计工具定义都算正常，不再误报“部分请求可能被丢弃”；写到输出上限后，成功改动过就重新计连续次数。两项都用真实模型验证过。
- 没有人可以确认的调用（D-147，[方案](unanswered_calls_plan.md)）：无人值守的任务读过外部内容后，默认不能再搜索；现在会告诉模型不会再放行，连续 3 轮白试就收尾（`cut_short` 为 `refused`），回答下面提示用户。要放行就在权限规则里允许 `search_web`。只有离线测试，真实模型没有触发。
- 回答开头的任务信息和评分规则（D-148、D-149，[方案](bench_findings_plan.md)）：模型先抄一遍宿主发的任务信息、再写正文时，宿主去掉开头那一段（`answer_repairs.cut_leading_echo`），正文照常交付，轨迹显示“外壳：去掉回声”；整个回答都是任务信息时（连抄几遍也算）仍按 D-119 提醒。评分放行 `from __future__ import …`，网页题的文本检查多认几种写法；报告头部的 `grading` 是评分规则的版本，不同就不能直接比，以后改评分规则要加 1。只有离线测试，没有跑真实模型。
- 建库跳过密钥文件和关闭的目录，检索移进线程（D-133，[方案](kb_secret_and_blocking_plan.md)）：筛选只在 `VectorIndexService.scan_files` 一处，切块前再查一次；旧块不自动删，只提示。检索、建关键词索引、载入精排、建客户端和首次导入都不占事件循环，取消和时限随时生效；Milvus 检索和读全库的时限用 `MILVUS_TIMEOUT`。没有用真实的 Milvus、嵌入接口和精排模型验证。
- 跨会话搜索历史（D-109，[方案](session_search_plan.md)）：网页侧栏搜索框（`/api/search`）、命令行 `/search`、智能体只读工具 `search_conversations` / `read_conversation_turn`（只搜当前人设、不含当前会话，和长期记忆同一开关）。现场扫归档、不建索引；以后加删除或隐藏会话时必须同时让搜索搜不到。
- 网页运行通知（D-108，[方案](run_notifications_plan.md)）：状态栏“通知”按钮（默认关，只对这个标签页有效），页面不在前台时，完成、等你回答、失败、等你确认四种事件发浏览器通知并改标题前缀；文字固定，不带模型内容。只覆盖当前会话正在跟踪的运行。
- 中转服务换模型（D-107，[方案](model_substitution_plan.md)）：模型档案可以列出认可的替换模型（`accepted_models`，默认档案用 `AGENT_ACCEPTED_MODELS`），提示写明请求和回答的模型名，设成 `on_model_mismatch = "stop"` 时遇到不认可的模型直接停下；工具参数被当成答案时提醒一次。当前中转服务每次都报告 `gpt-6.1-sol`，要不要写进认可列表由用户决定。
- 摘要不再卡住（D-106，[方案](summary_stall_plan.md)）：内容不合格的批次第二次就减半或跳过；同一批试满后冷却 10 分钟再试，不再在这次运行里永远放弃；摘要失败的日志只写类型名。2026-11-26 用网页后端、本机 Ollama 和真实主模型做过端到端测试（发现了这个问题）；修复后又做了一次端到端复测，积压全部摘要完；那次中转主模型两次答非所问，并带“回答所用模型和请求不同”的提示（D-079）。
- 摘要窗口（D-105，[方案](summary_fit_plan.md)）：摘要的输出上限、输入上限和批次大小按 `SUMMARY_MODEL_CONTEXT_TOKENS`（默认 4096，Ollama 的默认值）或档案的 `context_tokens` 算；输入超限也减半；摘要过长时重试一次，第二次还过长就收下。已用本机 Ollama 复测。
- 摘要质量（D-104，[方案](summary_quality_plan.md)）：摘要输出上限 1536；中文对话要求写中文；被截断的批次下次减半，单轮还截断就跳过，不再卡住后面。已用本机 Ollama 复测；复测时发现的两个遗留问题已由 D-105 处理。
- 摘要档案角色（D-103，[方案](summarizer_role_plan.md)）：`models.toml` 的 `[roles]` 可以写 `summarizer`，让后台摘要用档案里的模型（可以是远端，启动会提示原文发往哪个主机）；没写时照旧用本机 Ollama，不回落到 `main`。摘要仍不计入令牌上限（D-080）。没有用真实模型验证。
- 后台摘要（D-100，[方案](history_compression_plan.md)）：网页后端也能用 `--compress-history` 开历史压缩；开了时启动先检查本机摘要模型，不可用就提示并关掉这次的压缩；摘要模型的地址和名字用 `SUMMARY_MODEL_BASE_URL`、`SUMMARY_MODEL` 设置，只许本机地址。网页健康接口和顶栏显示压缩状态。`summarizer` 档案角色暂缓。没有用真实 Ollama 验证。
- 工具按需加载（D-099，[方案](tool_loading_plan.md)）：用户 MCP 工具超过 10 个时不进工具清单，模型用 `find_tools` 找、`call_tool` 调；工具清单和前两条消息整个任务不变（稳定区），已加载工具的定义每轮放在请求末尾、不进历史（波动区）。`delegate` 改为一直列出；`read_context_artifact` 可按 `pattern` 找。没有用真实模型验证。
- 引用核对（D-098，[方案](citation_check_plan.md)）：知识库引用编号整个任务连续，同一片段沿用原编号；单一循环交付前检查答案里的 `[ref:n]` 是否存在，无效就退回改一次，还错就照常交付并标出（只查编号存在，不查内容）。结果带 `citations` 和 `citation_problems`，网页可点开来源卡片，命令行列出来源。补了检索链测试。没有用真实模型验证。
- 批处理（D-097，[方案](batch_run_plan.md)）：`python -m app.agent.batch 清单.jsonl --out 结果.jsonl --max-tokens N`，或 `--each-file GLOB --goal 模板`。每项只读、不能追问、一个新会话，按顺序跑；整批令牌上限必填，开头确认（`--confirm-batch`）；结果按行追加，再跑同一清单只跑没完成的。方案第 1 节是 3.5 其余功能的排序。没有用真实模型验证。
- 项目说明文件（D-096，[方案](project_instructions_plan.md)）：工作目录根下的 `.aletheia/instructions.md` 或 `AGENTS.md`，确认后作为约束带进每个新任务（排在人设指令之后），上限 8000 字符。确认按目录和内容指纹记在 `data/instructions_confirmed.json`，内容一变就重新问；没确认时这次不带，只提示。网页在输入框上方确认，命令行交互模式当场问，单次任务用 `--trust-instructions`，`--no-instructions` 不读。没有用真实模型验证。
- 用户 MCP 服务（D-095，[方案](user_mcp_plan.md)）：`mcp.toml`（`MCP_SERVERS_FILE`）里配置自己的 stdio 服务，工具名加服务名前缀，属性只听配置的（`read` 或 `external`）。启动时列出命令要求确认（`--confirm-mcp`），按配置指纹记在 `data/mcp_confirmed.json`，确认后先试启动一次；运行时某个服务启动失败就跳过它。只在单一循环里用；`external` 工具在网页和命令行都要确认。`--show-mcp` 查看配置。没有用真实模型验证。
- 权限规则（D-094，[方案](permission_rules_plan.md)）：`permissions.toml`（`PERMISSIONS_FILE`）里写允许、询问、拒绝规则，按工具名、属性、路径前缀和每个任务的次数上限匹配，由门控 `RuleGate` 在每次调用工具前判断，拒绝优先。询问在网页走确认卡片，在命令行走终端确认，没有终端就拒绝。只写路径的拒绝规则同时交给文件和沙箱服务的 `--deny`。没有规则文件时行为不变；`--show-permissions` 打印规则表。没有用真实模型验证。
- 输出契约（D-093，[方案](output_contract_plan.md)）：调用方给一份 JSON Schema（`query_result(output_schema=)`、命令行 `--output-schema`、网页接口 `options.output_schema`），单一循环交答案前由宿主检查，不合格修一次，再不合格就是失败类型 `contract`；通过时解析出的文档在 `AgentRunResult.output`。只走单一循环，`auto` 直接选 single，团队拒绝。没有用真实模型验证。
- 原地打转（D-092，[方案](loop_stall_plan.md)）：单一循环和成员循环连续 3 轮只重读、重搜已经整份读过的文件时，提醒一次；再 3 轮就提前收尾。不带范围地重读没变的文件时，只回一句指向前一次结果的说明，被指向的全文在压缩时保留。`usage.stall` 计数，轨迹事件 `loop_stall`，`--show-limits` 多一行。直连跑过 10 次（方案第 10 节）：触发时都是真的在打转，但每题 1 次噪声太大，效果还没有结论；之后补上了目录规则：目录上的搜索只可能碰到已整读的文件时，算陈旧；完整列过的目录再列，也算陈旧（方案第 11 节）。2026-11-20 有规则和没规则各跑了 30 次（方案第 12 节）：令牌降到 27%，用满上限的次数从 12 降到 0，通过率看不出差别（8/30 对 7/30）。2026-11-20 补：搜索会报出跳过了几个链接（`links_skipped`），有链接时目录搜索不算陈旧；顺带修了 Windows 联接让搜索越过根目录的问题（方案第 13 节）。同日直连小模型开思考（临时档案，30 次）：通过 20/30，不开思考是 8/30；问答题 14/15，代码题 6/15，代码题失败多是答案混了说明文字；令牌少 44%，但输出令牌是 3.4 倍、时间约 2.6 倍（方案第 14 节）。
- 花费测量（D-091，[方案](cost_measurement_plan.md)）：每次模型调用按用途记账（`usage.by_purpose`：主循环、路由、收尾、团队负责人、成员、审查员、调研成员），查询改写和嵌入记在 `usage.auxiliary`，任务外的后台摘要等记进进程账本；这些都不进预算。评测报告多一个 `by_purpose` 汇总。第一轮上半（普通模式 24 次，2026-11-19）已跑：306,181 令牌全在主循环；服务商多算提示令牌的 7 次运行（heavy 4 次、padded 3 次）占约三分之二，24 次都报告模型被替换。同题直连 `qwen3.8-flash`（临时档案，不改 `.env`）全是 plain 档、没有换模型，证实隐藏内容在中转站一侧。但小模型轮数多（230 次调用，1,394,890 令牌，缓存命中 80%），通过 8/24。详见方案第 8 节。下半（auto 加沙箱 13 次，2026-11-20，中转站）：13 次都选了团队，381,444 令牌里成员占 90%、负责人 8%、路由 1.6%；13 次全是 plain 档，通过 12/13（方案 8.5 节）。把路由换成便宜办法最多省 1.6%。

具体分支以 `loop_run.py`、`agent_loop.py` 为准。

## 4. 工具、MCP 与 RAG

统一入口：`app/tools/tool.py`、`tool_registry.py`、`tool_loader.py`。
`open_tool_registry()` 将本地时钟、RAG、外加本地工具与 MCP 发现工具放入同一 Registry；重名报错，不静默覆盖。

MCP 链：`mcp_client.py` → `mcp_tool_loader.py` → `mcp_tool_adapter.py`。`local_mcp_servers()` 用当前 Python 启动 Filesystem/WebSearch stdio 服务。
连接在 `AsyncExitStack` 生命周期内保持有效；创建、执行、关闭同属一个 asyncio task。暂停后重新连接并 rebind，而不是保存活的旧 adapter。

Filesystem：`app/tools/filesystem/file_access.py`、`server.py`；WebSearch：`app/tools/web_search/web_search_service.py`、`models.py`、`server.py`。Tavily 密钥从启动环境传入，不硬编码。

RAG：`knowledge_registry_tool.py` → `rag_search_service.py` → query rewrite、向量/BM25/hybrid、RRF、rerank、context builder；证据进入 Resources。
基础设施在 `vector_embedding_service.py`、`vector_index_service.py`、`vector_store_manager.py`、`app/core/milvus_client.py`。建库命令是 `python -m app.knowledge 目录`，默认只预演，加 `--confirm` 才写入（D-068）。已有 Milvus 全局 alias 兼容逻辑，不能随意断开共享连接；建连接和断连接由 `MilvusClientManager` 的一把锁排队（D-133）。
不要为了长期记忆或 Team 建第二套工具注册/模型框架。`app/agent/aiops` 已于 2026-11-08 删除（cleanup-stage0-001）；`mcp_demo` 只剩测试用的 `time_server.py` 和 `web_search_client.py`。

## 5. Memory + Context 的职责划分

| 组件 | 核心代码 | 权威性和内容 |
| --- | --- | --- |
| ConversationTurn/Memory | `app/models/conversation_memory.py` | 一次用户交互及近期完整 Turns、阶段摘要索引；一个 Task 可跨多个 Turn |
| ConversationArchive | `app/services/conversation_archive.py` | 原始用户输入、不可变完成 sidecar、摘要正文、工具 artifact、来源引用；持久化权威 |
| RunState / RunMemory | `app/models/run_state.py` | 当前任务的目标、状态、约束、固定上下文、问题和失败，加上资源表；不是跨会话用户档案 |
| ContextManager | `app/services/context_manager.py` 及 `conversation_context.py`、`tool_result_projector.py`、`request_fitter.py`、`context_budget.py` | 从记忆构造预算内模型请求；不修改原始历史和任务真值；第 5 阶段拆成三个部分，`ContextManager` 是门面（D-082） |
| LLMCompressor | `app/services/memory_compression/llm_compressor.py` | 由原始 Turns 生成有结构、有来源但有损的摘要 |
| SummaryScheduler | `app/services/summary_scheduler.py` | 有界后台排队、合并通知、重试、超时与关闭 |
| LongTermMemoryService | `app/services/memory_service.py` | 跨会话可复用事实/偏好/项目背景；与会话摘要分开 |

### Turn 生命周期和恢复

先持久化精确用户输入 RECEIVED，再调用模型/工具；最终发布不可变完成 sidecar：COMPLETED/BLOCKED/FAILED/CANCELLED。
request_id 控制同次请求幂等：相同身份/原文/映射可回放结果，冲突拒绝；未完成原文不能自动重放不确定的外部操作。
BLOCKED 只结束这次交互。保持同一个服务实例，使用 `resume_task_id`（必要时 `question_id`）回答，形成关联同一 Task 的新 Turn。
重启可恢复历史和已完成结果，不能重建运行中的任务状态或团队执行检查点。`clear()` 清视图，不删磁盘。
原文 v1 与新 v2/sidecar 保持兼容；并发保障是单进程多实例锁，不是跨进程写者协调或抵抗恶意文件改写。

### 已落地的摘要和上下文

- add/save 的 I/O 优化复用元数据，近期/待摘要正文读取有界；文件枚举、stat/排序仍随历史增长，不是 O(1)。
- 近期默认保留 20 Turns；较老终结交互按 Task 分批，从原文生成摘要，不递归摘要旧摘要；RECEIVED 不覆盖为已摘要。
- 后台默认并行 2、队列 64、批次最多 8 Turns/估算 6000 tokens；最多 2 次尝试、有界关闭。生成不占会话锁，提交前校验来源/版本。
- 摘要保留 memory_id/title/description/storage_ref/source_turn_ids/session_id 和可选 task_id；失真可回查原文。
- ContextManager 自动加载相关摘要正文：默认至多 3 候选、2048 估算 tokens，并受总窗口约束；词法/CJK bigram 相关性不是语义检索。
- 请求预算包含 system、工具 schema、历史、结果和输出/安全预留；大型工具结果可外置并留预览/引用，按权限读取。
- 上下文超限按规则减小可选投影，再有限重试模型，不重放工具；token 数是估计，不是供应商精确 tokenizer。

已知限制：超大单 Turn 不自动切分，最老失败批次可阻塞后续摘要；只恢复已加载会话的后台工作。摘要语义和语言保持依赖模型，结构校验不证明事实完整。
本地摘要工厂在 `app/core/dependencies.py`，默认 `qwen3:4b-instruct`/Ollama。历史真实验证遇到缺失 GGUF 权重，显式注入远程模型完成实验；当前权重健康本轮未重测，不自动切换默认值。
三级 warm body cache 仍是设计，不要直接按设计文档实现。

## 6. 长期记忆：已有能力与未完成接入

阅读顺序：`app/models/longterm_memory.py` → `app/services/extrator.py`（保留现有拼写）→ `memory_store.py`/`postgres_memory_store.py` → `memory_vector_index.py` → `memory_retriever.py` → `memory_resolver.py` → `memory_service.py`。

- Extractor 一段 text 可产出 `list[MemoryCandidate]`；来源字段由调用方绑定。Prompt 已要求重要、明确、可长期保存，可返回空列表，但不是独立校准过的价值/质量门禁。
- Resolver 对候选与已检索记忆作 ADD/UPDATE/SKIP/CONFLICT；目标 ID 必须属于检索历史，冲突不静默覆盖。
- PostgreSQL 保存 MemoryRecord，包含 user_id、版本、来源和时间；更新使用乐观版本校验。
- Milvus 独立 `agent_memories` Collection，memory_id 主键、用户过滤、L2 距离、初始化兼容校验；连接/embeddings 由外层拥有。
- Retriever 并行 keyword/vector 后 RRF，回查 PostgreSQL，过滤过期/缺失/跨用户记录；score 是排名权重，不是可信度。
- Service 顺序处理候选，数据库先写再更新索引；批次不原子。MemoryIndexSyncError 标明 operation/database_changed，取消继续传播；不能自动回放 remember。

当前脏源码已含 `RagAgentService(longterm_memory=..., longterm_recall_limit=5, longterm_timeout_seconds=3.0)`、显式 user_id、身份隔离、recall 超时降级和 ContextManager.longterm_context 投影；冻结 HEAD 不含这些改动。
**不能因此说 Agent 长期记忆接入已完成验收**：入口尚需外层装配已初始化依赖；CLI 没有默认构造长期记忆；当前未见 Agent 服务 `remember_explicit` 接口。此前计划的 Tasks 1–4 不能统称已交付。
当前 longterm_context 默认预算 100 估算 tokens，可能使很多完整条目无法进入上下文；这是需用测试验证的风险，不是本轮已复现故障。

已通过受控 stand-in 复现的跨库边界：数据库较新更新之后，较旧索引写可能晚到；forget 后也可能出现迟到旧向量。CAS 不排序后续 Milvus 写。Retriever 回查权威行可挡住孤儿内容返回，但不能保证召回正确或索引同步。无 outbox/跨库事务或通用补偿；本轮不修业务代码。

## 7. Agent Team（第 3 阶段起为单一循环里的委派工具，D-075）

`app/agent/delegation.py` 的 `DelegatingLoopRunner`（执行器编号仍是 `agent_team`）。团队任务在 `LoopRun` 里作为一步运行（步骤文字 `TEAM_STEP`），整件任务交给团队。负责人是一个 `AgentLoopRunner`，没有工作区工具，只有宿主工具 `delegate`（可选 `review`）和 `todo`，不能向用户提问；每次委派都新建一个子循环成员，只拿到授予的工具，上下文是全新的，回纯文本报告；审查员用 `review_decision` 给结论。

完成由宿主判定：开启沙盒时，**本次运行写过文件**才要求最后一次写入之后有一次通过的 `run_tests`/`run_python`（`builtin_hooks.PassingRunGate`，挂在新的 `before_finish` 拦截事件上）；写过文件且条件满足时宿主直接结束，答案取该成员报告；没写文件时由负责人回答。工具结果由宿主自己记录，成员出错也不丢证据（D-023）。独立验收测试（`--team-acceptance`、`verify`）已删除。成员上下文按两档压缩，防止超窗（`model_view.py`）。

默认上限（`DelegationOptions`）：6 次委派、负责人 16 轮、成员 12 轮/24 次工具调用、180 秒。评测见 [第 3 阶段方案](stage3_team_delegate_plan.md) 第 10 节。`app/agent/team/` 只剩 `models.py`（`TeamError`、`WORKER_ONLY_TOOLS`、通过门槛函数）和 `diagnostics.py`（安全异常类型链）。

旧 V2 实现（`team_v2.py`）的真实评测和短板见 [V2 实现记录](harness/team-v2-2026-11-04.md)，代码见提交 `cefcd2d` 及更早版本；V1 见提交 `e20a6e1` 及更早版本。

## 8. 证据矩阵：不要把机制成功当成质量优势

以下是原始文档中的历史结果。本轮未重新调用模型或运行数据库；详细配置与失败样本以原报告为准。

| 对象 | 已记录证据 | 解释边界 |
| --- | --- | --- |
| 冻结候选/工作区 | 1093 passed/2 skipped，独立候选也通过；清理前再跑 1093/2 | 原 tests 已删除（现仅最小 harness 测试）；不是本轮 fresh regression |
| Multi-Runner 真连接 | 多工具、暂停/重连、Replan 三场景通过 | Replan 有验证专用 fail-fast 钩子；不是一般成功率 |
| 摘要正文真实使用 | 合成任务末步骤 6/6；严格最终 JSON 5/6；禁正文对照 0/6 完全正确 | 一条语言不符，局部末步骤正确不等于最终交付正确 |
| Team 合成完整链 | 完成、暂停恢复、显式种错后的审查返工通过 | seeded negative control 不是自然发现错误能力 |
| Reviewer 可靠性单例 | 一次真实审查完成，过长反馈被拒并修复，Worker v2 审批 | 未出现 provider length；截断修复只确定性验证，结论仍有误报 |
| 最近 3 组真实只读维护任务 | 普通 2/3，Team 0/3；42 请求；11 MCP scope 关闭；无同成员超额重读 | Reviewer 超长/修复耗尽和 JSON 是已观察瓶颈，无 Team 准确率优势 |
| 摘要性能 | 受控前台额外约 31ms 中位/35ms P95；远程小样本正文选择额外约 5ms 中位 | 不是本机 Ollama 并发推理或生产 SLA |
| 本轮 Harness | 只读入口、文档/状态/保护校验 | 只证明交接组织与当前静态入口，不证明 Agent 运行质量提升 |

读评测报告时注意（D-086 起）：
- 每次运行带自己的临时归档，和产品默认路径一致；
- 没通过的行标了 `attribution`（`provider`、`grader`、`agent`、`unknown`）；
- `by_split` 另给每题 k 次全过的题数，以及去掉服务商和评分失败后的通过率和区间；
- `headline` 是一行中文结论；
- `grading` 是评分规则的版本（D-149），没有这一项的算 1，版本不同的报告不能直接比。

比较两次评测时，用同样的题、同样的次数，并且只在同一服务商状态里比。

较早 I/O 报告的 7 个 math 失败属于当时基线，后续任务已修；不能据旧文档称当前仍有这 7 个失败。较早“摘要正文未接入”“只有一个 Runner”“PoC 不接生产”均是阶段事实，被后续阶段接续。

## 9. 当前风险和建议下一步（不是自动授权）

> 2026-11-09：当前主线和最新的下一步任务以 `handoff` 分支上 `session-handoff.md`（检出在 `.handoff/`，D-077）顶部的“新会话从这里开始”为准；下面几条是更早的建议，保留作背景。

1. **先保护可验证性**：TEMP 外部备份不是长期存储；在后续业务改动前确认可恢复必要测试和实验协议，勿仅靠语法检查。
2. **优先 Team 交付可靠性**：以冻结的真实任务为基线，定位 Reviewer 反馈修复/内层 JSON，保留严格宿主契约、预算和不重放约束；修复另成任务，不扩团队组件。
3. **长期记忆接入收尾**：先测试身份隔离、recall 降级、预算和外层装配，再考虑显式记忆写入；不先堆质量评分或换检索算法。
4. **暂缓架构扩张**：不实施 warm body cache、复杂并行、跨进程恢复、新 Agent 框架或复杂记忆系统，除非新任务给出具体证据和验收。

## 10. 文件保留、恢复和接手提示

全部原 docs 保留；[文档索引](DOCUMENT_INDEX.md) 指明当前/历史/设计状态。
tests/scripts/tmp 备份：`C:\Users\48174\AppData\Local\Temp\Aletheia-cleanup-jjfezytd\removed.zip`，相邻 manifest 有哈希。本轮确认备份可读、目录列出 68,384 条且包含 Team 测试；本轮未重新逐文件校验 zip 内容，逐文件校验是上次清理时的证据。未全量恢复，敏感实验日志不能随交接包公开上传。已跟踪测试/脚本另可从本地冻结提交查阅历史版本；未跟踪实验产物不能只靠 Git 恢复。
10 个权限阻塞的 tmp 目录残留曾在清理中记录，本轮不改 ACL。详见 [清理记录](project_cleanup.md)。
旧 AGENTS/功能表/进度/交接已存入 [管理状态归档](harness/history/2026-11-04-state-before.json)。当前入口是 [AGENTS.md](../AGENTS.md)，操作规范见 [Harness 手册](harness/README.md)。

可以给 Claude 的开场指令：

> 先读 CLAUDE.md、AGENTS.md、session-handoff.md 和 docs/PROJECT_HANDOVER.md，查看 Git 状态并运行 init.ps1。保留所有用户源码差异和文档。报告当前状态及验证边界，然后只执行我下一条明确指定的任务；不要把历史测试结果当作当前通过，不自动调用付费 API 或提交代码。
