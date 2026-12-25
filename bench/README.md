# Aletheia 评测集

用固定任务和自动评分，衡量 single 与 team 模式的真实交付能力（capability-phase1-001）。
目的：每次改进后用同一批任务重跑，用通过率说话，而不是凭印象。

## 任务

共 24 个任务：调参集 11 个，留出集 13 个（D-035）。

| 划分 | 类别 | 任务 |
| --- | --- | --- |
| `tune` | 只读问答 | `billing_qa`、`config_merge_qa`、`log_errors_qa`、`sales_csv_qa` |
| `tune` | 按规格实现 | `merge_intervals`、`parse_duration`、`semver_compare` |
| `tune` | 对照规格修复 | `fix_inventory`、`fix_lru_cache`、`fix_rate_limiter` |
| `tune` | 前端页面 | `todo_html` |
| `holdout` | 只读问答 | `call_chain_qa`、`deps_doc_qa`、`edge_eval_qa`、`failing_tests_qa`、`role_perms_qa`、`side_effects_qa`、`spec_mismatch_qa` |
| `holdout` | 按规格实现 | `business_days`、`csv_line`、`expr_eval` |
| `holdout` | 对照规格修复 | `fix_split_amount`、`fix_topo_sort`、`fix_word_wrap` |

- 只读问答：答案是一个 JSON 对象，每个键一项检查，并检查根目录没有被改动。
- 实现和修复：隐藏用例在子进程中执行；修复类的原始文件本身不能通过。
- `todo_html`：11 项静态检查；本机有 Node 和它的 Playwright 时，另在无界面浏览器里做 10 项行为检查（`bench/todo_behaviour.cjs`：回车和按钮新增、去空白、删除线、数量、筛选、刷新保留、删除、375px 不横向滚动、无脚本错误），并代替静态的 `enter_key_and_trim`。没有浏览器时只做静态检查，其中 `enter_key_and_trim` 只看源码里有没有认识的写法：回车认 `"Enter"`、`keyCode === 13`，或 `<form>` 加提交事件；去空白认 `.trim()`，或首尾空白的正则替换（D-149）。每行的 `html_checks` 写明用的是 `browser` 还是 `static`，两种结果不要混着比（deliverable-quality-001）。

每个任务目录里：`task.json`（目标、公开文件、评分器；问答题可以有 `also_accept`，即题意允许两种理解时也算对的答案，并在 `also_accept_reason` 写明原因，目前只有 `side_effects_qa`）、公开文件（复制进 agent 的只读根目录），以及隐藏的评分文件（`checker.py`、`expected.json`、`reference.py`，不会暴露给智能体）。
默认交付方式是最终答案；`--write` 和 `--sandbox` 改为写文件交付，见下文。

## 运行

```powershell
# 只打印计划，不调用模型
.venv/Scripts/python.exe -m bench.run_bench
# 真实运行（会产生 API 费用，须经用户本轮授权）
.venv/Scripts/python.exe -m bench.run_bench --confirm-live --tasks all --modes single team --runs 1 --out output/bench-report.json
```

- 默认上限 `--max-runs 6`（任务数 × 模式数 × 次数），超过直接拒绝；单次超时 `--timeout 600`。
- 每次运行使用新的 TEMP 根目录，结束后删除；子进程关闭 web search；运行后删除 MCP 子进程新生成的 `app/tools/**/__pycache__`。
- 会话归档和产品默认一样开着（D-086）：每次运行在临时目录里有自己的 `archive/`，和智能体根目录并列（不在根目录里），随运行一起删除。超长的工具结果因此会转存，`read_context_artifact` 也会注册。`--no-archive` 回到不带归档的做法，用来跑对照；计划行写明 `archive=on|off`。行里的 `archived_tool_results` 是本次转存的工具结果个数，`artifact_reads` 是读回的次数。调参集的文件都小，多数运行这两个数是 0。
- 每次运行让命令行用 `--result-json` 把结果写到智能体根目录之外，评测优先读这份结果；读不到或格式不对时回退到解析标准输出（行里的 `result_source` 说明来源）。报告每行附带失败类型、令牌数、模型调用次数和工具调用次数（D-034）。
- 报告只含状态、次数、耗时、异常类型名和检查结果，不含模型原文。`--keep-answers <dir>` 会保存完成的答案，供浏览器人工检查；用完自行删除。
- `python_checks` 先做 AST 守卫（只允许少量标准库导入和 `from __future__ import …`，禁止 open/exec/eval/dunder 访问），再用 `python -I` 子进程加超时执行。它只防止误伤，**不是安全沙箱**。

## 文件交付与沙盒模式

- `--write`：智能体把交付物写进临时根目录里的指定文件（`task.json` 的 `deliverable`），评分读取该文件；文件没写或没改动都算失败。
- `--sandbox`：在 `--write` 基础上开放 `run_tests` / `run_python`（Docker 沙盒，需要先构建 `aletheia-sandbox:py313`），并提示智能体先测试再交付；团队模式结束任务前必须有通过的运行。`--team-timeout` 可以加长团队的任务时限（默认 180 秒；单一循环的任务时限由 `AGENT_TASK_TIMEOUT_SECONDS` 决定，默认 480 秒；每个团队成员另有 120 秒，第 5 阶段）。单次超时 `--timeout` 要长于任务时限。
- 第一版沙盒只支持 Python，`todo_html` 在沙盒模式下仍然只做静态评分。

## 调参集与留出集（D-035）

- 每个任务的 `task.json` 有 `split`：`tune` 是调参集，改进智能体时可以反复看它的结果和失败原因；`holdout` 是留出集，只用来在改进定稿后验证一次，不要根据它的失败去改提示词或规则，否则它就不再能说明泛化能力。
- `--tasks all` 默认只取调参集；留出集要显式加 `--split holdout`（或 `--split all`）。按 id 点名的任务不受划分限制。
- `probe` 是按需委派的探针题（`probe_config_keys`、`probe_event_flow`，几十个文件分在子目录里），只用 `--split probe` 运行，`--split all` 不包含它。`--delegate` 让单一循环可以委派只读调研（docs/loop_delegate_plan.md），报告每行多出 `delegations`、`delegate_requests`、`delegate_calls`。
- 每个任务还有 `category`（`qa`、`implement`、`fix`、`frontend`）。代码类任务带隐藏的参考解 `reference`，`tests/test_bench_tasks.py` 会检查参考解能通过全部检查、修复类的原始文件至少失败一项，且隐藏文件都不在 `files` 里。
- 原地打转（D-092）：行里的 `stall` 是循环提醒（`reminder`）、提前收尾（`wrap_up`）、已读提示（`unchanged_read`）的次数，没有发生时不出现。
- 按用途（D-091）：每次调用的 `calls` 项带 `purpose`；行里有 `by_purpose`（主循环、路由、收尾、团队各角色的调用数、令牌、估算费用）和 `auxiliary`（查询改写、嵌入，不计入预算），以及结果文件里的 `auxiliary_outside_requests`（任务外的调用）。报告的 `by_purpose` 把所有行加起来，给出每个用途占总令牌和总估算费用的比例；标准错误里多一两行中文汇总。
- 模型档案（D-084）：每次调用的 `calls` 项带 `profile`（档案名）；用到两个以上档案（例如 `models.toml` 让团队成员用便宜模型）时，行里加 `by_profile`，按档案分别给出调用数、令牌和费用。
- 服务商状态（D-079，[方案](../docs/provider_state_plan.md)）：每行有 `provider_state`（第一次调用的档：`dropped` 报告的比发出的少、`plain` 相当、`padded` 加了少量内容、`heavy` 加了大量内容、`unknown`）、`provider_states`、逐次的 `provider_ratios`（报告值 ÷ 本机估算）和 `model_mismatch`；报告的 `by_provider_state` 按“档/模式”汇总通过数，`model_mismatch_runs` 是回答模型和请求不同的运行数。中转站的隐藏内容会改变结果，比较两次评测时只在同一档里比。
- 报告的 `summary` 每格附 `ci95`（Wilson 95% 区间）；`by_split` 按“划分/模式”汇总全部运行的通过率和区间。不同任务难度不同，跨任务的区间只能粗略反映抽样误差；比较两个版本时用同一批任务、同样次数，区间重叠时不能断言谁更好。

## 失败归因和统计（D-086）

没通过的行有 `attribution`，只看宿主给出的字段，不看模型原文：

| 取值 | 条件 |
| --- | --- |
| `provider` | `failure_kind` 是 `model`，失败行里没有 `ModelOutputLimitError`、`ModelToolArgumentsError`：重试用完后服务商仍然出错、超时或回了无法解析的响应 |
| `grader` | 评分本身抛了异常；这一行判为不通过，记 `grader_error`（类型名），整次评测不中断 |
| `unknown` | 评测在 `--timeout` 到点时杀掉了子进程，或失败行认不出来（`unrecognized`） |
| `agent` | 其余：`context`、`tool`、`timeout`、`budget`、`limit`、`business`、`side_effect`、`format` 等失败类型，严格评分没过，交付物没写 |

已知的粗糙之处：沙箱里 Docker 出问题时失败类型是 `tool`，会算成 `agent`。

行里的 `unverified`（D-087）：单一循环写过文件、最后一次写入之后没有通过的运行就交了答案（提醒过一次之后）。评测题面后的 `SANDBOX_HINT` 仍然保留，前后评测可以比较。

报告新增的统计：

- `summary` 每格：`all_passed`（每次都过）、`provider_failures`、`grader_failures`。
- `by_split` 每格：
  - `runs_per_task`：每题次数的最少和最多；
  - `tasks_all_passed`、`all_passed_rate`：每次都过的题数和比例；
  - `excluded`：服务商和评分导致的失败各几次；
  - `agent_runs`、`agent_passed`、`agent_pass_rate`、`agent_ci95`：分母去掉这两类失败之后的结果。原来的 `passed`、`pass_rate`、`ci95` 不变。
- `provider_state_counts`：全报告按第一次调用的服务商状态计数。
- `headline`：每个“划分/模式”一行中文，只由数字和固定文字拼成，同时打印到标准错误输出。每题次数不一致时注明“全过比例仅供参考”。

验收用每题 3 次（调参集单一模式共 33 次，要用户授权和令牌费用）：

```powershell
.venv/Scripts/python.exe -m bench.run_bench --confirm-live --tasks all --modes single --runs 3 --max-runs 33 --out output/bench-report.json
```

`--runs` 默认仍是 1，`--max-runs` 默认仍是 6；服务商导致的失败不会自动重跑。

## 评分规则的版本（D-149）

同样的回答，评分规则变了分数就会变。报告头部的 `grading` 写明用的是哪一版规则（`bench/graders.py` 的 `GRADING`），没有这一项的旧报告算第 1 版。

| 版本 | 变化 |
| --- | --- |
| 1 | D-149 以前的规则 |
| 2 | 代码题放行 `from __future__ import …`（题面没有列出它，但它只是语言开关），用了它的 `@dataclass` 也能正常加载；`todo_html` 的 `enter_key_and_trim` 多认 `<form>` 提交和首尾空白的正则替换 |

以后改评分规则、同样的回答可能得到不同分数时，把 `GRADING` 加 1，并在这张表里加一行。版本不同的两份报告不能直接比；要比就用新规则重新评分，或者重新跑。

## 比较两份报告（D-116）

同一批题跑了两组（改规则前后、换模型前后），用 `bench/compare.py` 按题配对比较，不调用模型，只读两份 JSON（[方案](../docs/bench_compare_plan.md)）：

```powershell
.venv/Scripts/python.exe -m bench.compare output/旧.json output/新.json
.venv/Scripts/python.exe -m bench.compare 报告.json 报告.json --mode-a single --mode-b team
.venv/Scripts/python.exe -m bench.compare A.json B.json --json output/compare.json --target 0.05
```

- 第一个是 A（基准），第二个是 B（新做法），结论一律是“B 相对 A”。一份报告里有多种模式时要用 `--mode-a`、`--mode-b` 指定；同一份文件的两种模式也能比。
- `--target` 是功效粗估里想分辨的差值，默认 0.10（10 个百分点）；`--seed` 是重抽样种子，默认 0，同样的输入每次输出一样；`--json` 另存机器可读的结果。

怎么算：

- 只比两边都有的题，题集不同时列出只在一边的题。划分不同（一边 tune、一边 holdout）直接报错；比较的题里有留出集时提醒 D-035 的规矩。
- 每题的分数是这道题各次运行的通过比例，差值是 B 减 A。两边每题次数可以不同，会注明。
- 两种口径：**只计智能体**（去掉 `attribution` 是 `provider`、`grader` 的运行，和 `agent_pass_rate` 一致）是主结论；**全部运行**另起一行。某题在一边没有可计的运行，就只从前一种口径里去掉。D-086 以前的报告没有 `attribution`，两种口径相同。
- 平均差的 95% 区间用两层重抽样（先抽题，再在题里抽运行）；p 值是按题翻转正负号的置换检验（非零差值不多于 16 道时精确计算）；另给两边每题分数的相关、B 好 / A 好 / 打平的题数，以及两边全过、全错的题数（这些题对比较没有贡献）。
- 两边服务商状态（D-079）出现过的种类不同时警告；旧报告写“未记录”。回答模型被替换的次数也列出来（D-107）。
- 两份报告的 `providers` 不同（档案、接口主机、模型名、JSON 模式或回答修正开关）时警告（D-128）；一份有、一份没有也算不同。
- 两份报告的 `grading` 不同时警告（D-149），没有这一项的算 1。

怎么读：

- 结论只有三种：区间整个在 0 以上是“B 比 A 高约 x 个百分点”，整个在 0 以下是“低约 x 个百分点”，跨 0（含碰到 0）是“分不开”。
- “分不开”时给一个粗估：按这次每题差值的波动，要分辨 `--target` 那么大的差别大约要多少道题。这是正态近似，题少时偏乐观，只作参考。加每题次数只能压低题内的随机波动，压不低题和题之间的差别；全过、全错的题多，说明该加题而不是加次数。
- 先看平均差和区间，再看 p 值。配对比较只说明“这批题上谁更好”，不代表泛化。
- 输出只由数字、题目编号、模式名和固定文字组成，不读、不输出答案或其他原文。

## 服务商和直连基线（D-128）

每份报告头部的 `providers` 列出这次用到的模型档案：档案名、接口的主机名（不含路径和密钥）、模型名、`json_mode` 和 `answer_repairs`。

`.env` 配了中转站（`AGENT_MODEL_BASE_URL`）时，不改文件也能跑阿里云直连基线：只在这个进程里清空单独地址和密钥，再指定直连模型。环境变量优先于 `.env`：

```powershell
$env:AGENT_MODEL_BASE_URL=''; $env:AGENT_MODEL_API_KEY=''; $env:AGENT_MODEL='qwen3.8-flash'
.venv/Scripts/python.exe -m bench.run_bench --split tune --modes single --runs 3 --max-runs 40 --confirm-live --out output/直连基线.json
```

跑完关掉这个 PowerShell 窗口，或者用 `Remove-Item Env:AGENT_MODEL_BASE_URL, Env:AGENT_MODEL_API_KEY, Env:AGENT_MODEL` 恢复。直连和中转的报告用 `bench.compare` 比较时会出现“服务商不同”的警告，这时比较的是服务商而不是改动。

## 录制回放（D-129）

`tests/fixtures/replay/` 里是真实任务的模型响应录制。`tests/test_replay.py` 离线重放整个任务：服务、循环、请求组装和文件工具进程都是真的，只有服务商换成录制。它检查宿主的行为有没有变，不评价模型（[方案](../docs/ci_replay_plan.md)）。

测试失败时先看差异是不是有意的改动：

- 不是：代码有回退，修代码。
- 是，而且录下的回答仍然合理：重写对照，不调模型，然后看一遍差异，并在决策里写明。

```powershell
$env:REPLAY_UPDATE='1'; .venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/test_replay.py; Remove-Item Env:REPLAY_UPDATE
```

- 是，但录下的回答已经对不上新的流程：重新录，会调用真实模型，须经用户本轮授权。

```powershell
# 只打印计划
.venv/Scripts/python.exe -m bench.record_replay
.venv/Scripts/python.exe -m bench.record_replay --confirm-live write_file
```

仓库是公开的：录制只用调参集的题和假数据；保存前会查密钥、网址、用户目录、用户名和邮箱，查到就不保存。提交前仍要人看一遍。

## 判定口径

- `passed` = 运行状态为 completed，且该任务的全部检查都通过。部分得分只作诊断，不能代替严格交付。
- 样本量小，单次结果不能当作成功率；比较改进时至少用同样的任务、模式和次数。
