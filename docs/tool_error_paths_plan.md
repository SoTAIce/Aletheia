# 工具报错不带本机路径方案（D-130）

状态：用户 2026-12-22 “按推荐定”，已实施，记录见第 9 节。

## 1. 起因和目标

真实录制的团队任务里，模型读一个不存在的文件，收到的是 `[WinError 2] 系统找不到指定的文件。: '<工作目录的完整路径>\\parse_duration.py'`。完整的本机路径（工作目录在用户目录下时还带 Windows 用户名）因此进入对话，并发给模型服务商。

D-033 已经定过“异常文字可能带本机路径，只给类型名”，但只管住了循环自己接到的异常。文件和沙箱工具是单独的进程，FastMCP 把 `str(异常)` 原样写进工具结果，绕过了这条规则。

目标：工具报错只含模型传入的路径和一句说明，不含本机绝对路径。

## 2. 实测（2026-12-21，Windows、Python 3.13，没有调用模型）

在临时目录里建工作区，用真实的 `create_server` 逐个调用工具，造出各种失败，看返回的文字。

### 2.1 文件工具和 git 工具

| 情况 | 会带出绝对路径的工具 | 不会的 |
|---|---|---|
| 文件或目录不存在 | `read_file`、`list_directory`、`search_files`、`git_log`、`git_diff`、`git_blame` | `write_file`、`edit_file`（自己写的说明） |
| 没有权限 | `read_file`、`list_directory`、`search_files`、`write_file`（目录没有权限） | |
| 文件被别的程序占用 | `read_file`、`edit_file`、`write_file`（覆盖） | `search_files`（跳过） |
| 目标是只读文件 | `write_file`（覆盖）、`edit_file`。**还带出临时文件名** | |
| 新建时文件已存在 | `write_file` | |
| 文件名过长 | 上面读取、列目录、搜索、git 各工具，以及 `write_file` | `edit_file` |
| 文件名不合法（`a?b`、`NUL`） | `read_file`（两种都试了）、`list_directory`（只试了 `a?b`） | `write_file`（自己写的说明） |
| 目录当文件读、文件当目录列、`..`、读取时传绝对路径 | | 都是自己写的说明 |

没有移动文件的工具。

另外，git 工具失败时把 git 错误输出的第一行转给模型。用户的 git 配置指向一个没有权限读的文件时，`git_status` 返回了 `warning: unable to access 'C:/Users/<用户名>/…'`。这种情况少见，但会直接带出用户名。

### 2.2 沙箱工具

- 路径检查的说明都是自己写的，不带路径。
- 有两处同样的问题，都用假的 `docker` 验证：
  - `docker` 自己启动失败时（退出码 125），它的报错原样进入结果，例如 `mounts denied: the path <工作目录的完整路径> is not shared`。从代码看，`run_analysis` 找不到结果封包时也会原样转出，这一条没有实测。
  - 建临时目录失败时，系统异常没有被接住，带出系统临时目录的路径，里面有用户名。
- 容器里的程序只看得到 `/work`，它自己的报错不带本机路径。

### 2.3 其他

- 五份录制里只有 `team_delivery.json` 出现本机路径，两处都是这条报错。
- 宿主只在一处按报错文字判断类型：`hooks.edit_match_of` 找 `old text not found` 和 `old text appears`。这两句不改。
- `app/` 里没有代码读 `errno` 或 `winerror`。

## 3. 做法

### 3.1 文件工具和 git 工具：在服务端出口统一改写

`app/tools/filesystem/server.py` 加一个包装，所有工具都经过它：

- 系统错误（`OSError` 且带 `errno`）改写成固定的英文说明，加上模型传入的 `path`：

| 异常 | 新的说明 |
|---|---|
| `FileNotFoundError` | `file or directory not found: 'missing.py'` |
| `PermissionError` | `access denied, or the file is in use: 'a.txt'` |
| `FileExistsError` | `file already exists (overwrite is false): 'a.txt'` |
| `NotADirectoryError`、`IsADirectoryError` | `not a directory: …`、`is a directory: …` |
| 磁盘已满 | `no space left on the disk` |
| 其他 | `the file system refused this path: 'a?b'` |

- 自己写的说明（没有 `errno` 的 `OSError`、`ValueError`、`TypeError`）原样通过，一字不改。
- 其他异常只给类型名，和 D-033 一致。例如 Python 3.11、3.12 遇到循环链接时抛的 `RuntimeError` 也带绝对路径。
- 回显的路径最多 200 字符；模型传的是绝对路径时不回显，写成 `the given path`。

为什么放在出口，不逐处改 `file_access.py`：

- 会抛系统异常的不止 `resolve(strict=True)` 那三处，还有打开、列目录、`lstat`、建临时文件、替换，逐处改容易漏；
- 以后新增的工具自动受保护；
- `FileAccess` 抛出的异常类型和内容都不变，现有测试不用改，进程内调用时仍能看到完整原因；
- `file_access.py` 完全不用动，开头的 UTF-8 BOM 自然保留。`server.py` 开头也有 BOM，同样保留。

附带的好处：说明不再随 Windows 的语言变化。

### 3.2 git 的错误输出

`git_access.py` 的 `_run`：跳过 `warning:` 和 `hint:` 开头的行，取第一条真正的错误；这一行含绝对路径时不转出，改成 `git <子命令> failed`。`bad revision 'x'` 这类说明照旧。

### 3.3 沙箱

- `sandbox/server.py`：三个工具函数接住 `OSError`，改成 `the sandbox could not start: PermissionError`（只给类型名）。
- `sandbox/executor.py`：返回输出前，把工作目录、用户目录和系统临时目录的路径换成 `<host path>`，反斜杠、正斜杠和 Docker Desktop 的写法（`/host_mnt/c/…`、`/run/desktop/mnt/host/c/…`）都算。其余文字保留，“找不到镜像”这类原因仍然看得到。改在这里，`run_analysis` 也一起覆盖。

## 4. 要改的文件

| 文件 | 改什么 |
|---|---|
| `app/tools/filesystem/server.py` | 报错包装，用到每个工具上 |
| `app/tools/git_access.py` | 错误行的选取 |
| `app/tools/sandbox/server.py`、`app/tools/sandbox/executor.py` | 3.3 两处 |
| `tests/tools/test_tool_error_paths.py`（新） | 见第 5 节 |
| `tests/fixtures/replay/team_delivery.json` | 离线更新两处报错，见第 7 节 |

## 5. 测试

- 第 2.1 节表里每个“会带出”的格子一条：结果是失败，文字里没有工作目录、没有临时文件名、有模型传入的路径。没有权限、被占用、磁盘已满用替换函数的办法造，不改系统权限，结果不依赖机器。
- 自己写的说明逐字不变；`edit_match_of` 的判断不变。
- 出错后的状态不变：覆盖失败时原文件还在、临时文件已清掉。
- 工具名、说明和参数结构与改动前逐字相同（包装不能影响 FastMCP 读函数签名）。
- 经真实的文件工具进程走一遍“读不存在的文件”。
- git：警告在前时取后面的错误行；含绝对路径的行换成固定说明；`bad revision` 照旧。
- 沙箱：假 `docker` 返回退出码 125 和各种写法的路径；建临时目录失败；普通输出一字不变。
- 现有测试不改；`init.ps1` 通过。

## 6. 约束

- 失败仍是失败：成功与否、异常类型的划分、副作用判断和重试都不变，只换文字。
- 工具说明和系统提示一字不改。
- 不处理用户自己接的 MCP 服务的报错（D-095），那是第三方的文字。
- 不读不改 `.env`，不装依赖，不调用真实模型，不启动真实容器。提交和推送另外等用户同意。

## 7. 记录和录制回放

- `DECISIONS.md` 新增 D-130，D-033 加一行“后续：见 D-130”；`PROJECT_HANDOVER.md` 和 `DOCUMENT_INDEX.md` 各加一行；交接文件按 `AGENTS.md` 更新。
- D-129 在 `ci-setup` 分支上，还没有合并到 `main`；`tests/fixtures/replay/` 在主检出里，还没有提交。本分支从 `main` 开出，两样都没有。
- 改动后 `team_delivery.json` 的对照会失败，这是有意的变化：按 `bench/README.md` 用 `REPLAY_UPDATE=1` 离线更新，差异应该只有那两处报错。

## 8. 需要用户定的事（括号里是推荐）

1. **沙箱和 git 的几处一起改吗？**（推荐一起改：同一个问题，改动小。只改文件工具的话，去掉 3.2 和 3.3。）
2. **以哪个分支为基础？**（推荐先把本分支快进到 `ci-setup` 再实施，这样有回放测试，决策编号也接得上。录制文件只复制到本工作树里更新和核对，不动主检出里那份；等你提交录制后再把差异并进去。）
3. **`list_directory` 和 `search_files` 能探测工作目录外面有没有某个路径，要管吗？** 它们没有像 `read_file` 那样先拒绝绝对路径和 `..`：外面的路径不存在时说“找不到”，存在时说“在允许范围之外”，读不到内容。（推荐这次不改，另外处理：这是访问检查的问题，不是报错文字的问题；直接拒绝绝对路径还会影响现在能用的“工作目录内的绝对路径”。）

## 9. 实施记录（2026-12-22，Claude）

第 8 节三项都按推荐：git 和沙箱一起改；以 `ci-setup` 为基础；第 3 项另外处理。

和方案不同的地方：

- 沙箱出系统错误时的说明是 `the sandbox run failed on the host: <类型名>`，不是 `could not start`：清理临时目录也可能失败，那时程序已经跑过了，不能说没启动。
- “文件系统拒绝这个路径”只用于文件名不合法或过长；其他系统错误说 `the file system reported an error`。
- `DOCUMENT_INDEX.md` 没有加这份方案：用户在主检出里有这个文件的未提交改动，现在改会妨碍合并。
- 交接文件没有直接改：另一个会话正在改 `.handoff/`，要写的内容放在共享笔记文件夹。

验证（没有调用模型，没有启动真实容器）：

- `init.ps1` 分四份同时跑，每份跑不同的测试文件：2996 通过、32 跳过，合计等于收集到的 3028 条。
- 新测试 52 条；放到改动前的代码上有 38 条失败，其余 14 条是“不该变的”。
- 工具名、说明和参数结构与改动前逐字相同（文件、git、沙箱共 13 个工具）。
- 录制对照只有 `team_delivery.json` 变了一条工具结果，里面的两段报错都换成了新说明；其他四份不变，回放全部通过。
- 没有验证：Python 3.11、3.12 和 Linux；真实 `docker` 失败时的原文（用假的 `docker` 测）；真实模型看到新说明后的表现。
