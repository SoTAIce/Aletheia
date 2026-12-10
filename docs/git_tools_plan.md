# 只读 Git 工具和任务变更报告（方案）

状态：**已实施**（D-114；用户 2026-12-01 定“按推荐定”，第 9 节七条都按推荐）。对应想法清单 1.2，三阶段收尾计划 3.5 排序第 5 项（`docs/batch_run_plan.md` 第 1 节）；用户 2026-12-01 “写只读git方案”。

## 1. 要解决什么

- 用户常问“我这周改了什么”“这个函数是谁、什么时候改的”“这次失败的测试是哪次提交引入的”。现在智能体只能读文件，看不到提交历史，只能猜。
- 开了写文件的任务结束后，用户只看到回答，看不到“这次到底改了哪些文件”；要自己去 `git status`。
- 这次做两件事：**只读的 Git 工具**（智能体能查历史）和**任务变更报告**（宿主在任务结束后列出本次改动的文件）。都不提交、不推送、不切分支，和 `AGENTS.md`“不自动提交、推送”一致。

## 2. 现状（已核实）

- 文件工具是 stdio MCP 子进程 `app/tools/filesystem/server.py`，由 `local_mcp_servers`（`app/tools/tool_loader.py:21`）按工作目录启动，参数 `--root`、`--write-root`、`--deny`；路径检查、机密文件（`.git`、`.env`、`*.pem` 等，`file_access.py:11-33`）和拒绝名单都在 `FileAccess` 里。
- 工具属性（D-087）：内置 MCP 工具用 `readOnlyHint` 声明只读，`tool_effects.py` 的 `BUILTIN_EFFECTS` 按名字兜底；只读任务只看得到 `read` 工具。
- 调研成员只能用写死的 `READ_TOOLS`（`app/agent/delegation.py:24`）。
- 子进程只继承 MCP 的最小环境（`PATH`、`USERPROFILE` 等，没有任何密钥），本机 `git` 2.51 在 `PATH` 上。
- 任务里写了哪些文件：宿主只记次数和“改过文件但之后没跑通测试”（`unverified_changes`，D-087）；团队成员有 `files_written`。单一循环没有“本次改了哪些文件”的清单。
- 超长工具结果会转存进归档、只给模型看预览（D-052），新工具自动适用。

## 3. 设计

### 3.1 工具放在哪（第 9 节第 2 问）

推荐**加进现有的文件系统服务**：同一个 `--root`、同一份拒绝名单、同一个子进程，不新开服务。启动时检查两件事，都满足才注册 Git 工具：`git` 在 `PATH` 上；`--root` 在一个 Git 工作树里（`git -C <root> rev-parse --show-toplevel` 成功）。否则这几个工具不出现（第 9 节第 6 问）。

备选：单独的 `app/tools/git/server.py` 子进程，隔离更好，但要多一个进程，`--root`/`--deny` 要再传一遍。

### 3.2 五个工具（第 9 节第 3 问）

全部 `readOnlyHint=True`，并在 `BUILTIN_EFFECTS` 里登记为 `read`：

| 工具 | 参数 | 做什么 |
|---|---|---|
| `git_status` | 无 | 工作目录范围内的分支名、领先落后、改动和未跟踪文件（`--porcelain=v1`，转成易读的清单） |
| `git_log` | `path`、`ref`、`max_count`（1～50，默认 20）、`since`、`author`、`grep`（提交说明里找）、`pickaxe`（`-S`，找引入或删掉某段文字的提交） | 提交列表：短号、日期、作者、标题，加每次改了哪些文件（`--name-status`） |
| `git_diff` | `path`、`base`、`target`、`staged`、`stat_only` | 工作区、暂存区或两个提交之间的差异；`stat_only=true` 只给每个文件的增删行数 |
| `git_show` | `ref`（必填）、`path`、`stat_only` | 一个提交的说明和改动 |
| `git_blame` | `path`（必填）、`start_line`、`max_lines`（默认 80，最多 400） | 每行最后改动的提交、作者、日期 |

- 输出上限 64 KB（和 `read_file` 一样），超出截断并提示“缩小路径或用 `stat_only`”；再长的照常由 D-052 转存。
- 每条命令 15 秒时限。

### 3.3 范围和机密（安全的关键）

- **只看工作目录**：工作目录可能只是仓库的一个子目录。`git_status`、`git_log`、`git_diff`、`git_show` 一律带路径限定（工作目录相对仓库根的路径），`git_diff` 加 `--relative`，输出路径都相对工作目录。用户给的 `path` 必须过 `FileAccess` 的读路径检查（不能越界、不能是机密文件、不能在拒绝名单里）。
- **机密和拒绝名单不出现在输出里**：每条命令都附加排除规则（`:(exclude,glob)` 写法）：`**/.env`、`**/.env.*`（`.env.example` 除外）、`**/*.pem`、`**/*.key` 等，与 `file_access.py` 的机密名单一致；拒绝名单里的目录也逐个排除。`git_blame` 只接受通过读检查的文件。
- **不能借提交号读文件**：`ref`、`base`、`target` 只接受 `[A-Za-z0-9._/@~^-]`，最长 100 字，不能以 `-` 开头，不能含 `:`（挡住 `HEAD:.env` 这种直接读文件内容的写法）；`a..b` 范围只在 `git_log` 的 `ref` 里允许。所有参数都作为独立的命令行参数传入，不经过 shell，选项和版本号之间加 `--end-of-options`。
- **不让仓库配置执行外部程序**：仓库自带的 `.git/config` 可能把某些设置指向任意程序。每条命令都加：
  - `--no-pager`，以及 `-c core.pager=cat`、`-c core.fsmonitor=false`、`-c log.showSignature=false`、`-c diff.external=`、`-c core.quotepath=false`；
  - `git_diff`、`git_show`、`git_log` 加 `--no-ext-diff --no-textconv`；
  - 环境变量 `GIT_OPTIONAL_LOCKS=0`（`status` 不写索引）、`GIT_TERMINAL_PROMPT=0`、`GIT_PAGER=cat`。
  - 不提供任何会联网或写仓库的命令（`fetch`、`pull`、`commit`、`checkout`、`stash` 等），也不接受任意子命令。
- 仓库所有者和当前用户不同时，`git` 会拒绝（“dubious ownership”）。照实返回一句中文说明，不自动加 `safe.directory`。

### 3.4 调研成员（第 9 节第 4 问）

推荐把五个名字加进 `READ_TOOLS`，调研成员也能查历史（“找出引入问题的提交”正适合交给调研）。备选：把 `READ_TOOLS` 改成“按属性筛出所有 `read` 工具”，改动面更大，以后再说。

### 3.5 任务变更报告（第 9 节第 1、5 问）

- **什么时候做**：本次任务开着写文件、工作目录在 Git 工作树里、`git` 可用。由宿主做，不经过模型。
- **怎么算**：
  - 任务开始前，宿主跑一次 `git status --porcelain=v1 -z`（限工作目录、排除机密和拒绝名单），对每个已有改动或未跟踪的文件记下内容摘要（`git hash-object`，单个文件超过 5 MB 只记大小和修改时间），最多记 2000 个文件。
  - 任务结束后（完成或失败都做；取消不做）再跑一次，和开始时比：新出现的改动、或者内容摘要变了的文件，算“本次任务改的”；开始前就有改动、这次没动的不算。
  - 对“本次改的”文件取 `git diff --numstat`（相对 `HEAD`，未跟踪的新文件按行数算新增），状态分新增、修改、删除。开始前就有改动、这次又改了的，标“任务前已有改动”，提醒行数里包含之前的改动。
  - 最多列 200 个文件，超出写“还有 N 个”。全部只有文件名和行数，**不带差异内容**。
  - 任何一步失败（超时、不是仓库、`git` 出错），就不出报告，日志只记类型名，不影响任务结果。
- **放在哪**：`AgentRunResult.changes`（元组，每项 `{path, status, added, deleted, preexisting}`），随轮次结果存进归档、进完成和失败事件，`_turn_view` 带出。
- **网页**：回答下面一个可折叠的“本次改动（N 个文件）”，每行文件名、状态、`+增/-删`；只用 `el`/`textContent`。
- **命令行**：任务结束后打印“本次改动：”和清单。
- 用户自己在任务进行时也改了文件，会被算进去：报告标题写“任务期间工作目录里的改动”，不说成“智能体改的”。

### 3.6 限额

`run_limits.py` 加一组“Git”：输出 64 KB、每条 15 秒、`git_log` 最多 50 条、`git_blame` 最多 400 行；变更报告最多比对 2000 个文件、列 200 个、单个文件摘要 5 MB 以内。`--show-limits` 打印。

### 3.7 要改的文件

| 文件 | 改什么 |
|---|---|
| `app/tools/git_access.py`（新） | 运行 `git` 的封装：参数检查、路径限定、排除规则、安全的 `-c` 和环境变量、时限、输出上限、把结果整理成文字；供 MCP 服务和变更报告共用 |
| `app/tools/filesystem/server.py` | 满足条件时注册五个 Git 工具 |
| `app/agent/tool_effects.py` | 五个名字登记为 `read` |
| `app/agent/delegation.py` | `READ_TOOLS` 加五个名字 |
| `app/agent/run_limits.py` | “Git”一组限额 |
| `app/agent/runtime.py` | `AgentRunResult.changes` |
| `app/services/rag_agent_service.py` | 任务前后快照、生成变更报告、归档、`_turn_view` |
| `app/api/runs.py` | 完成和失败事件带 `changes` |
| `app/api/static/app.js`、`app.css` | “本次改动”折叠框 |
| `app/agent/__main__.py` | 打印本次改动 |
| `tests/test_git_tools.py`（新） | 见第 4 节 |
| `docs/DECISIONS.md`、`docs/PROJECT_HANDOVER.md`、本方案 | D-114 和实施记录 |

## 4. 测试（确定性；测试里用临时目录 `git init` 一个小仓库，本机没有 `git` 时跳过）

- 注册条件：不是 Git 仓库、找不到 `git` 时五个工具不出现；是仓库时出现，并且都是 `read`。
- 五个工具的正常输出：提交列表、`pickaxe` 找到引入某行的提交、`diff` 和 `stat_only`、`show`、`blame` 的行范围。
- 范围：工作目录是仓库子目录时，`log`/`diff`/`status` 看不到子目录外的文件；`path` 越界、绝对路径、拒绝名单里的路径被拒。
- 机密：仓库里提交过 `.env` 和 `key.pem` 时，`log`、`diff`、`show`、`status` 的输出里都没有它们；`blame .env` 被拒；`ref` 写成 `HEAD:.env`、以 `-` 开头、含空格或 shell 字符都被拒。
- 外部程序：仓库配置里设 `core.pager`、`diff.external`、`core.fsmonitor` 指向一个会写标记文件的脚本，跑完五个工具后标记文件不存在。
- 不写仓库：跑完五个工具，`.git/index` 的修改时间和内容不变。
- 上限和时限：超长输出被截断并带提示；用替身让命令超时，返回固定的中文说明。
- 变更报告：任务前已有改动且这次没动的不列；这次新建、修改、删除的列出且状态和行数正确；任务前有改动、这次又改的标 `preexisting`；超过 200 个文件只列 200 个；不是仓库、没开写文件时没有 `changes` 字段；`git` 出错时没有报告、任务结果不变。
- 结果、归档、事件、`_turn_view` 带 `changes`；没有改动时字段不出现。
- 调研成员的 `READ_TOOLS` 包含五个名字；只读任务能看到它们。
- 网页静态检查（只用 `el`/`textContent`，禁用字样没有）；命令行打印；`--show-limits` 有新的一组。
- 现有测试全部不改；黄金对照文件不变（不是 Git 仓库的工作目录下，工具清单和请求逐字节不变）。

## 5. 不做的

- 任何写仓库或联网的 Git 命令（提交、推送、拉取、切分支、暂存、还原）。
- 撤销本次任务的改动（设计审查 6.2 的检查点，另算）。
- 不是 Git 仓库的工作目录的变更报告（以后可以用宿主记录的写入路径补上）。
- 读取任意历史版本的文件内容（`git show 提交:路径`）：要看旧内容，用 `git_show` 的差异。
- 把 `READ_TOOLS` 改成按属性筛选。

## 6. 风险

- 仓库配置执行外部程序：用 `-c` 覆盖和 `--no-ext-diff --no-textconv` 挡住已知的几条路，并有测试；以后 `git` 新增类似设置时可能漏，所以只开放五个固定命令。
- 机密文件经历史漏出：排除规则和 `:` 禁用挡住；排除规则和 `file_access.py` 的机密名单要保持一致（测试里直接对照这两份名单）。
- 大仓库慢：每条 15 秒时限，`log` 默认 20 条；变更报告最多比对 2000 个文件，超了就不出报告并说明。
- 变更报告把用户同时做的改动也算进去：标题写成“任务期间工作目录里的改动”。

## 7. 依赖关系

- 工具属性（D-087）已做。变更报告不依赖检查点。
- 动到 `filesystem/server.py`、`rag_agent_service.py`、`app.js`，这段时间没有别的进行中的改动。

## 8. 验证

- `init.ps1` 通过；黄金对照文件不变；`data/`、`output/` 没有新东西。
- 内置浏览器：临时后端、临时仓库、假模型写一个文件，看“本次改动”框。
- 没验证：真实模型会不会合适地用这几个工具（要真实模型调用，要你同意）。

## 9. 要用户定的

1. **范围**：推荐**只读工具和变更报告一起做**；备选只做工具。
2. **工具放在哪**：推荐**加进现有的文件系统服务**，同一个工作目录和拒绝名单；备选单独开一个 Git 服务。
3. **命令**：推荐 `git_status`、`git_log`、`git_diff`、`git_show`、`git_blame` 五个，输出 64 KB、15 秒，`diff` 和 `show` 默认给完整差异、可选 `stat_only`。
4. **调研成员**：推荐**把五个名字加进 `READ_TOOLS`**。
5. **变更报告的算法**：推荐**任务前后各做一次快照比对**，只列文件名和行数，完成和失败都出，网页可折叠、命令行打印。
6. **不是 Git 仓库或没有 `git`**：推荐**工具不出现，变更报告不做**。
7. **实施**：推荐照旧由 Gemini（Antigravity 命令行，`gemini-4-neon-medium`）实施，Claude 写说明并核对，结束前清理无关文件，并在前台跑 `init.ps1`。记录新开 **D-114**。

## 10. 实施记录

- 2026-12-01 已实施（D-114）：
  - 新增 `app/tools/git_access.py`，实现 `GitAccess`、5 个只读命令、`snapshot()`/`changes()` 变更报告，及 `GIT_*`/`CHANGES_*` 限额常量；对 `diff`/`show`/`log` 加 `--no-ext-diff --no-textconv`，对 `blame` 也加了 `--no-textconv` 以拦截 `diff.<driver>.textconv`；排除机密路径采用 `:(top,exclude,glob,icase)`（`.env.example` 随 `**/.env.*` 一并排除）。
  - 在 `app/tools/filesystem/server.py` 满足条件时注册 5 个只读工具；在 `app/agent/tool_effects.py` 与 `app/agent/delegation.py` 登记为 `read` / `READ_TOOLS`；在 `app/agent/run_limits.py` 新增“Git”一组限额。
  - 在 `app/agent/runtime.py`、`app/services/rag_agent_service.py`、`app/api/runs.py`、`app/agent/__main__.py` 接入任务前后快照、变更报告、`terminal_event`、归档、`_turn_view`、命令行打印与 `--result-json`。
  - 在 `app/api/static/app.js` 与 `app/api/static/app.css` 增加默认收起的“任务期间工作目录里的改动”折叠框（完成、失败及历史轮均展示，仅用 `el`/`textContent`）。
  - 新增 `tests/test_git_tools.py`（13 项确定性测试）。
- Claude 核对（2026-12-01）：
  - 逐个文件看过 Gemini 的改动，和方案、实施说明一致；现有测试一条没改，黄金对照文件不变，`data/`、`output/` 没有新东西，你没提交的文件没动。基准测试的工作目录在系统临时目录下（不是 Git 仓库），工具清单不变。
  - **补了一处安全漏洞**：仓库的 `.gitattributes` 可以给文件挂一个“过滤器”（`filter.<名字>.clean` / `.process`），命令写在仓库或用户的 Git 配置里。在临时仓库里实测：`git diff` 和 `git hash-object`（变更报告的快照）都会执行它，原来的 `-c` 覆盖挡不住。改法：
    - 每条命令之前先读出配置里所有过滤器的名字（`git config --name-only --get-regexp ^filter\.`，读配置不执行任何东西），再逐个加 `-c filter.<名字>.clean=`、`.smudge=`、`.process=`、`.required=false`；实测这样就不再执行。用户全局配置里的 `lfs` 过滤器也一并关掉，所以 LFS 文件显示为指针文本。
    - `hash-object` 加 `--no-filters`。
  - **顺手收紧两处**：交给 `git` 的环境变量改成白名单（`PATH`、`USERPROFILE`、`TEMP` 等），服务进程里的模型密钥和 `GIT_*` 覆盖都不传；用户给的路径和拒绝名单按字面匹配（`literal`），不当通配符。
  - 补了测试：两种过滤器都不会被执行（`status`、`diff`、`blame`、快照和变更报告）；`git` 拿不到 `DASHSCOPE_API_KEY` 和 `GIT_DIR`。
  - `.env.example` 也被排除了：Git 的路径排除规则不能“排除 `.env.*` 但保留 `.env.example`”，按实施说明接受。
  - 自己重跑 `init.ps1`：2650 passed、31 skipped（基线 2634，新增 16 个）。
  - 内置浏览器检查（本机临时后端，临时 Git 仓库，真实的文件工具子进程，假模型写一个新文件、改一个旧文件，没调用模型，测完关闭并删除临时目录）：回答下面出现“任务期间工作目录里的改动（2 个文件）”，`app.py` 修改 `+1 -1`、`hello.py` 新增 `+2 -0`；任务前用户已改过、这次没动的 `notes.md` 没有列出；重新载入后还在、默认收起；模型拿到的工具清单里有五个 `git_*` 工具；控制台没有错误。
  - 没验证：真实模型会不会合适地用这几个工具（要真实模型调用）。
- 真实模型验证（2026-12-09，用户同意；临时目录 `D:\tries\aletheia-livetest`，测完已删除；服务商把请求的 `gpt-5.6-luna` 换成了 `gpt-6.2-sol`）：
  - 在本仓库问“最近 3 次提交做了什么、`suggest_memory` 是哪次加进来的”，跑了两次：模型选用了 `git_log`、`git_show`，调用都成功；但两次最终回答都只剩 `{}`（见下面的回答格式问题）。
  - 变更报告：在临时仓库里让模型给 `calc.py` 加函数、新建 `README.md`、不要动任务前已改过的 `notes.md`。文件改对了，报告列出“新增 README.md（+1 -0）”“修改 calc.py（+4 -0）”，没有列 `notes.md`，正确。
