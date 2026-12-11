# 数据分析：在沙箱里出图出表（方案）

日期：2026-12-01。状态：**已实施**（D-112）。镜像已构建（2026-12-02），真实容器测试已通过。第 9 节八条按推荐定（用户 2026-12-01）。三阶段收尾计划第三阶段排序第 10 项（想法清单 5.2）。拟记为 D-112。

下面的现状按当前代码（`bf1e1e0`）核实过。本文件没有加进 `docs/DOCUMENT_INDEX.md`，因为那个文件里有你自己没提交的改动。

## 1. 要解决什么

例如：“读这份销售 CSV，按月汇总，画趋势图，再给我一张汇总表。”

现在智能体能在沙箱里跑 Python（`run_python_code`），但有三处做不到：

- **出不了图**：沙箱镜像里只有 Python 标准库和 pytest，没有 pandas、matplotlib。
- **文件带不出来**：容器只读，只有 `/tmp` 可写，运行完容器连同 `/tmp` 一起删掉；结果只有标准输出，而且最多 2 万字。
- **网页上看不到**：没有地方显示生成的图片和表格，也没法下载。

## 2. 现状

- **沙箱**（`app/tools/sandbox/executor.py`）。容器参数固定：
  - 无网络、只读根文件系统，`/tmp` 是 64 MB 的内存盘；
  - 普通用户、去掉所有特权；
  - 512 MB 内存、1 个 CPU、128 个进程、30 秒；
  - 输出最多 2 万字。
  - `run_python_code` 把工作目录**只读**挂载（D-028），只读任务也能用。
  - 镜像 `aletheia-sandbox:py313` 由 `deploy/sandbox/Dockerfile` 构建，只装了 `pytest==8.3.4`。
- **沙箱工具的接入方式**：现在是独立的 MCP 子进程（`app/tools/sandbox/server.py`），只返回文字。那个进程拿不到对话归档。
- **本地工具**：任务开始时宿主会注入本地工具（`ContextArchiveTool`、D-109 的搜索工具）。它们在宿主进程里运行，能读写当前会话的归档，同样经过钩子和权限门控。
- **工具出错**：只读工具出错会交回模型（D-085），不会结束任务。审查 2.1 节已经处理。
- **归档**：只追加、原子发布。现在的种类有 `tool`、`summary`、`upload`，都是文字。
- **网页**：
  - 安全策略里，图片只允许同源和 `data:` 地址（`app/api/app.py:39`）；
  - 接口都要带令牌，所以 `<img src=接口地址>` 拿不到图（带不了令牌头）。
- **本机现状**：
  - Docker Desktop 现在没开；
  - `aletheia-sandbox:py313` 镜像是否还在，没法确认；
  - 真实容器测试（`ALETHEIA_DOCKER_TESTS=1`）在交接记录里还没跑过。

## 3. 设计

### 3.1 数据分析镜像（第 9 节第 1 问）

- 新建 `deploy/sandbox/Dockerfile.data`，镜像名 `aletheia-sandbox:py313-data`。
  - 以现有镜像的写法为基础，加装 `numpy`、`pandas`、`matplotlib`，**都固定版本**；
  - 再加中文字体 `fonts-noto-cjk`，否则图里的中文会显示成方块；
  - 把 matplotlib 默认后端设成 `Agg`，不需要显示器。
- **现有镜像和 `run_tests`、`run_python`、`run_python_code` 都不改。**
- 构建这个镜像要从 Debian 和 PyPI 下载，大约几百 MB，**需要你同意，并且要在你开着 Docker Desktop 时进行**。具体版本号在构建前和你确认：取当时支持 Python 3.13 的稳定版。
- 镜像不存在时，新工具不出现，`--show-limits` 和启动提示里会写怎么构建。

### 3.2 结果怎么带出容器（第 9 节第 2 问）

不挂载宿主目录。容器里由宿主固定的一段包装程序负责，它不是模型写的代码：

1. 建好 `/tmp/out`，把模型代码作为子进程运行，工作目录仍是只读的工作区。告诉模型：要交出来的文件写进 `/tmp/out`。
2. 子进程结束后，包装程序只收 `/tmp/out` 第一层的**普通文件**：
   - 不跟随符号链接，不进子目录；
   - 按下面的界限挑选；
   - 用固定的分隔标记，把“运行输出”和“base64 编码的文件”打包成一段 JSON，写到标准输出。
3. 宿主为这个工具单独放宽读取上限（只针对这个工具），解析 JSON，再校验一遍界限、文件类型和文件头。不合格的文件丢掉，并在结果里说明。

**界限**（第 9 节第 5 问）：

| 项目 | 上限 |
|---|---|
| 文件数 | 10 个 |
| 单个文件 | 5 MB |
| 合计 | 20 MB |
| 允许的类型 | `.png`、`.svg`、`.csv`、`.json`、`.txt`、`.md` |

另外：

- PNG 要核对文件头；SVG 必须是 UTF-8 文本，并且以 `<svg` 或 `<?xml` 开头；
- 文件名只保留字母、数字、`-`、`_`、`.` 和中文，长度不超过 100。

这样做的好处：容器照旧是只读根加内存盘；宿主上没有任何可写挂载，也就不存在“往宿主写满磁盘”或“符号链接指向宿主文件”的问题。

### 3.3 新工具 `run_analysis`（第 9 节第 3 问）

- 宿主本地工具，和 `ContextArchiveTool` 一样在任务开始时注入。它直接调用 `DockerSandbox`，用数据分析镜像，所以能拿到当前会话的归档。
- 参数：`code`，最多 8000 字。工作区只读挂载，和 `run_python_code` 一样。
- 限制：**60 秒、1 GB 内存**（pandas 和 matplotlib 比纯 Python 吃资源），其他容器参数不变。
- 只读任务和写任务都提供；只在同时满足下面三个条件时出现：
  - 启动时开了沙箱（`--sandbox`）；
  - 有对话归档；
  - 数据分析镜像存在。
- 工具属性标为只读、不联网（D-087）。权限规则（D-094）照常生效，可以对它设“询问”或“拒绝”。
- **返回给模型的只是文字**：
  - 退出码、耗时、运行输出（最多 2 万字）；
  - 生成的文件清单：名字、类型、大小、归档引用；
  - CSV 文件附前 20 行预览。
  - 模型**看不到图片本身**（现在的模型接口只收文字）。工具说明会提醒它把关键数字打印出来再下结论；需要时可以用 `read_context_artifact` 读完整的 CSV 或 JSON。

### 3.4 归档（第 9 节第 4 问）

- 新种类 `output`。新增 `ConversationArchive.save_bytes(data, *, kind, metadata)`，照现有文字产物的写法：先写临时文件，再原子改名，只追加不覆盖。
- 元数据：名字、类型、大小、`sha256`、产生它的任务编号。
- 宿主层对单个会话设上限（例如 500 MB），超过就不再收新文件，并告诉模型。旧文件不删。

### 3.5 网页

- 任务完成时，结果里带上 `outputs`：每个文件的名字、类型、大小和引用，都是宿主写的字段，不含模型原文。会话历史接口对这一轮也返回 `outputs`，所以重新打开会话还能看到。
- 新接口 `GET /api/sessions/{id}/outputs/{ref}`，要带令牌，返回原文件，并带固定的类型头和 `Content-Disposition: attachment`。
- 前端在答案下面显示生成的文件：
  - **图片**：用带令牌的请求取回，转成 `data:` 地址放进 `<img>`。安全策略不用改。SVG 也只作为 `<img>` 显示，里面的脚本不会执行。
  - **CSV**：显示前 20 行表格，用 `textContent` 填。
  - **每个文件**都有“下载”按钮。

### 3.6 命令行

- 任务结束后列出生成的文件：名字、大小、归档引用。
- 新参数 `--save-outputs 目录`：给了才把文件复制到这个目录，不给就不往磁盘上别处写。

### 3.7 要改的文件

- 新增：
  - `deploy/sandbox/Dockerfile.data`
  - `app/tools/sandbox/analysis_wrapper.py`：容器里的包装程序，用卷挂载以只读方式放进容器，或者构建时复制进镜像，实施时二选一
  - `app/tools/analysis_tool.py`
  - `tests/test_data_analysis.py`
- 修改：
  - `app/tools/sandbox/executor.py`：单个工具的读取上限、时限、内存和镜像可以覆盖
  - `app/services/conversation_archive.py`：`save_bytes` 和读取
  - `app/services/rag_agent_service.py`：注入工具、结果带 `outputs`
  - `app/agent/runtime.py`：结果对象加 `outputs` 字段
  - `app/api/app.py`、`app/api/runs.py`：接口和事件
  - `app/api/static/app.js`、`app.css`：显示
  - `app/agent/__main__.py`：命令行列表和 `--save-outputs`
  - `app/agent/run_limits.py`：`--show-limits` 加一组“数据分析”
- 不改：现有镜像、现有三个沙箱工具、MCP 适配器、依赖（`pyproject.toml` 不加任何东西；新库只装在镜像里）。

## 4. 测试

**确定性测试**（不需要 Docker、不调模型）：

- 用替身执行器返回预先做好的包装程序输出，检查：
  - 文件进归档，元数据正确，原子发布；
  - 超过数量、大小、合计上限的文件被丢弃并说明；
  - 类型不在白名单、PNG 文件头不对、SVG 不是文本的，都被丢弃；
  - 文件名被清洗；
  - 输出里没有分隔标记，或者 JSON 坏了，都按“没有文件”处理，运行输出照常返回；
  - 模型看到的文字只有清单和预览，没有 base64。
- **包装程序本身**用本机 Python 直接跑（不进容器）：
  - 只收普通文件，不跟随符号链接，不进子目录；
  - 模型代码出错时退出码照实传回；
  - 模型代码往标准输出里打印假的分隔标记时，宿主不会被骗。做法是标记里带一个每次运行随机生成的值。
- 工具注入条件：没开沙箱、没有归档、镜像不存在时不出现。
- 归档：`save_bytes` 只追加、超过会话上限时拒绝。
- 网页：
  - `outputs` 接口要令牌，只能取本会话的文件，引用不能跨会话；
  - 返回头正确；
  - 会话历史带 `outputs`；
  - `app.js` 静态检查和 `node --check`。
- 命令行：清单格式；`--save-outputs` 只在给了参数时写文件。
- 现有测试全部照旧通过，断言不改。

**真实容器测试**（`ALETHEIA_DOCKER_TESTS=1`，需要 Docker 和新镜像）：

- 跑一段 pandas 加 matplotlib 代码，画带中文标题的图，并写一个 CSV；
- 检查两个文件都带回来了，图里中文正常（PNG 非空即可，中文显示要人眼看一次）；
- 超时、内存超限时结果照实返回。

## 5. 不做的

- 让模型“看”图（多模态输入）。
- 交互式图表（HTML、JavaScript 图表），以及 Excel、PDF 报告这类输出格式。
- 让数据分析联网，或者安装镜像以外的包。
- 写回工作区：生成的文件只进归档；要放进工作区，由用户下载或者用 `--save-outputs`。
- 改动现有沙箱工具和镜像。

## 6. 风险

- 模型看不到图，图画错了它也不知道，只能靠它打印的数字自查。网页上会显示原图，由你自己看。
- pandas 和 matplotlib 第一次导入要几秒，60 秒对大数据可能不够。数据量大时会超时，并且照实告诉模型。
- 镜像变大（估计 500 MB 以上），第一次构建要联网。
- 包装程序要把“模型代码的输出”和“打包的文件”分开，分隔标记必须防伪造（见第 4 节）。

## 7. 依赖关系

- 审查 2.1 节（工具出错不结束任务）：D-085 已做。
- 审查 5.2 节（非文本结果）：这次绕开了。文件不经过 MCP，由宿主本地工具直接处理，MCP 适配器不改。
- 真实容器测试需要你开 Docker Desktop 并同意构建镜像。在那之前，所有确定性测试都能先做完。

## 8. 验证

- 离线：新测试，加 `init.ps1`；黄金对照文件不变；`data/`、`output/` 没有新文件。
- 内置浏览器：用临时后端，加一个替身沙箱（启动参数只在测试里用，不对外开放），看图片、CSV 预览、下载按钮。不调模型。
- 真实容器：你开 Docker 并同意构建后，跑第 4 节的真实容器测试。
- 真实端到端（主模型用真实数据出图）：需要你另外同意，也可以留给你平时用时顺便看。

## 9. 要用户定的

1. **新镜像**：推荐**另建 `aletheia-sandbox:py313-data`，装固定版本的 numpy、pandas、matplotlib 和中文字体**，现有镜像不动。构建要联网下载，等你开 Docker 时再做，版本号到时候和你确认。
2. **结果怎么带出来**：推荐**容器内的包装程序把文件打包、经标准输出传回**，宿主上不挂任何可写目录。
3. **工具**：推荐**新的宿主本地工具 `run_analysis`**（工作区只读，60 秒，1 GB），现有三个沙箱工具不变。
4. **存放**：推荐**归档新种类 `output`**，单个会话上限 500 MB；网页和命令行从归档取。
5. **界限**：推荐按 3.2 节：10 个文件、单个 5 MB、合计 20 MB，只收 png、svg、csv、json、txt、md。
6. **网页显示**：推荐**图片转成 `data:` 地址显示**（安全策略不改）、CSV 显示前 20 行、每个文件可下载；命令行只有给了 `--save-outputs` 才往磁盘写。
7. **顺序**：推荐**先做全部代码和确定性测试**（不需要 Docker）；镜像构建和真实容器测试等你开 Docker、同意下载后再做。
8. **实施**：推荐照旧由 Gemini（Antigravity 命令行，`gemini-4-neon-medium`）实施，Claude 写说明并核对，结束前清理无关文件，并在前台跑 `init.ps1`。记录新开 **D-112**。

## 10. 实施记录

日期：2026-12-01（代码和确定性测试；镜像构建与真实容器测试留待后续开启 Docker 后进行）。

- **镜像与容器内包装程序**：
  - 新增 `deploy/sandbox/Dockerfile.data`（`aletheia-sandbox:py313-data`，含 `fonts-noto-cjk`、`numpy`、`pandas`、`matplotlib`、`MPLBACKEND=Agg`、`MPLCONFIGDIR=/tmp/mpl`；仅写文件，未构建）。
  - 新增 `app/tools/sandbox/analysis_wrapper.py`（仅用标准库，宿主通过 `python -c` 传入，无需挂载卷；运行模型代码后只收 `/tmp/out` 第一层普通文件，用随机前缀单行 JSON 封包输出）。
- **沙箱执行器与本地工具**：
  - 修改 `app/tools/sandbox/executor.py`：`build_command`/`_execute`/`_execute_with` 支持覆盖镜像、限额和字节读取上限（现有三个工具不传参数，命令逐项不变）；新增 `run_analysis`（60 秒、1 GB、只读工作区、30 MB 原始读取上限）与 `image_available`。
  - 新增 `app/tools/analysis_tool.py`：`AnalysisTool`（`run_analysis`，`effect='read'`）、`parse_envelope`、`validate_file`（PNG 头、SVG/文本 UTF-8、文件名清洗、单次与会话 500 MB 上限、CSV 前 20 行预览，结果不含 base64）。
  - 修改 `app/agent/run_limits.py`：`--show-limits` 增加“数据分析”一组限额与镜像构建命令提示。
- **归档、运行时与服务层**：
  - 修改 `app/services/conversation_archive.py`：允许 `output` 种类经 `save_bytes` 原子写入（以 `data_b64` 存入同套 JSON 记录，单次 `os.replace` 保证元数据与内容一致、只追加），新增 `read_bytes`、`output_bytes_total`；`read_text`/`artifact_info` 对文本类 `output` 正常解码返回，对图片类报 `ValueError`。
  - 修改 `app/agent/runtime.py` 与 `app/services/rag_agent_service.py`：`AgentRunResult` 增加 `outputs`；服务层在沙箱开启、有归档且镜像可用时注入 `run_analysis`（镜像检查按服务缓存一次）；结果归档和 `session_turns` 带 `outputs`（无输出时省略键以保持既有测试兼容）；新增 `read_output` 校验用户与会话归属。
- **网页接口、前端与命令行**：
  - 修改 `app/api/runs.py` 与 `app/api/app.py`：`terminal_event` 完成事件带 `outputs`；新增 `GET /api/sessions/{session_id}/outputs/{ref}`（鉴权、会话隔离、`Content-Disposition: attachment`、SVG 附加 `Content-Security-Policy: sandbox`，全局安全策略头不变）。
  - 修改 `app/api/static/app.js` 与 `app/api/static/app.css`：在答案与引用下方显示生成的文件（图片经带令牌请求转 `data:` 地址、CSV 表格前 20 行、下载按钮），完成事件和历史轮均支持。
  - 修改 `app/agent/__main__.py`：结果清单打印生成的文件，新增 `--save-outputs DIR`（不覆盖同名文件，无归档时给提示不报错）。
- **测试**：
  - 新增 `tests/test_data_analysis.py`，覆盖全部确定性检查，另含 2 项默认跳过的真实容器测试（需设 `ALETHEIA_DOCKER_TESTS=1` 且镜像已构建）。
- Claude 核对（2026-12-01），**没有改动**：
  - 逐行看过所有改动：
    - 三个现有沙箱工具的 `build_command` 参数逐项不变，有快照测试；
    - 包装程序只收第一层普通文件，不跟随符号链接；
    - 宿主再校验类型、文件头、大小和文件名；
    - 给模型的结果里没有 base64；
    - 归档的 `output` 种类只能经 `save_bytes` 写入，照旧原子发布，引用和会话绑定；
    - 下载接口要令牌，引用不能跨会话，SVG 带 `Content-Security-Policy: sandbox`；
    - 安全策略头没改；日志只记类型名。
  - 两处和说明不同，Gemini 已在实施记录里写明，Claude 同意：
    - 没有生成文件的轮不带 `outputs` 键，这样现有历史接口测试的断言不用改；
    - 是否开了沙箱，从启动时的沙箱服务参数里识别，没有改 `app/api/__main__.py`。
  - 已知的小限制：镜像是否存在只在第一次需要时检查一次，之后记住结果；后建的镜像要重启后端才会生效。任务被取消时，正在跑的那次分析可能在取消后才把文件写进归档；这些文件不会出现在任何一轮的结果里，因为归档只追加。
- 自己重跑 `init.ps1`：2598 passed、31 skipped（基线 2579，新增 19 个通过；新增跳过 3 个：2 个真实容器测试，1 个符号链接测试，原因是本机账户没有建符号链接的权限）。`tests/fixtures/`、`data/`、`output/`、你没提交的文件都没有变化。
- 内置浏览器检查（不需要 Docker，不调模型）：
  - 环境：本机临时后端，临时目录和令牌；往归档里直接放了一轮带 3 个生成文件的历史（PNG 柱状图、含 `<script>` 的 SVG、含中文和引号的 CSV），测完关闭并删除。
  - 结果：
    - 答案下面显示了 PNG 和 SVG 两张图，SVG 里的脚本没有执行；
    - CSV 显示成 4 行表格，引号解析正确；
    - 用命令行核对了下载接口：返回头（`attachment`、`nosniff`、SVG 的 `sandbox`）正确，换一个会话取同一个引用回 404，不带令牌回 401。
    - 没有点“下载”按钮，因为那会在浏览器里真的下载文件。
- 没验证：
  - 真实容器：镜像构建、pandas 和 matplotlib 出图、中文字体、60 秒和 1 GB 的限制；
  - 模型实际怎么用这个工具。
- 镜像构建和真实容器测试（2026-12-02，用户开了 Docker 并同意构建）：
  - 按 `Dockerfile.data` 里的版本（numpy 2.3.1、pandas 2.3.0、matplotlib 3.10.3、pytest 8.3.4、`fonts-noto-cjk`）构建了 `aletheia-sandbox:py313-data`，684 MB。
  - **发现并修了一处**：不设字体时，图里的中文显示成方块。原因是 matplotlib 默认用 DejaVu 字体，而中文字体在系统里登记的名字是“Noto Sans CJK JP”（同一个字体文件里也有简体中文字形）。原来的真实容器测试自己设了一个不存在的字体名“Noto Sans CJK SC”，并且只检查文件有没有生成，所以没发现。
    - 修法：镜像里加 `/etc/matplotlibrc`（`font.sans-serif: Noto Sans CJK JP, DejaVu Sans`），用 `MATPLOTLIBRC` 指过去。这一层放在最后，前面已下载的层都用缓存，没有重新下载。
    - 测试改为不设字体，并要求输出里没有“缺字形”的警告。
    - 重建后看过一张不设字体的图，中文标题和坐标轴文字都正常。
  - 顺手修了一项旧的真实容器测试 `test_mcp_sandbox_server_runs_tests_end_to_end`：它在任务之外直接调用工具，D-080 以后会被“没有安装钩子”拒绝。这项测试平时默认跳过，所以一直没发现。现在套上 `using_hooks(EMPTY)`，和 `tests/test_hooks.py` 的写法一样。只改测试。
  - 结果：`ALETHEIA_DOCKER_TESTS=1` 下 `tests/test_sandbox_docker.py` 和 `tests/test_data_analysis.py` 共 34 个通过，1 个跳过（符号链接，本机账户没权限），没有残留容器。
- 真实模型验证（2026-12-09，用户同意；临时目录 `D:\tries\aletheia-livetest`，测完已删除；服务商把请求的 `gpt-5.6-luna` 换成了 `gpt-6.2-sol`）：
  - 给一份 6 行的销售 CSV，让模型按月汇总、画柱状图、输出汇总表：模型先列目录、读文件，再调用一次 `run_analysis`，带回 `monthly_sales.png`（30 KB）和 `monthly_sales.csv`；合计 200、205、220 正确，图里中文标题和坐标轴正常，`--save-outputs` 写到了指定目录，没有残留容器。最终回答只剩 `{"oops":""}`（见回答格式问题）。
  - 复测（同日，D-115 之后）：回答为正常文字和表格；模型在回答里放了指向 `/tmp/out/...` 的链接，用户打不开，待处理（见 [外壳方案](answer_envelope_plan.md) 实施记录）。
- `/tmp/out` 链接（D-117）：方案 [analysis_output_link_plan.md](analysis_output_link_plan.md)，已在 `run_analysis` 的说明里加一句，禁止回答里链接或提到容器路径；模型是否真的不再写，待用户授权后用真实模型复测。
