# `edit_file` 宽容匹配：空白和标点抄错时也能改，报错给出最像的行（方案）

状态：**已实施**（D-120；用户 2026-12-11 定“按推荐定”，第 9 节六条都按推荐）。来源：巡查报告 `D:\tries\aletheia-scout\2026-12-02.md` 第 2 节（仓库外），`feature_list.json` 待办 `edit-relaxed-match-001`；用户 2026-12-11 同意“先做第 2 项”。实施时记录新开 D-120。

## 1. 要解决什么

`edit_file` 要求 `old` 和文件里的原文逐字相同，而且只出现一次。模型从 `read_file` 抄原文时常见的小错都会直接失败：

- 行尾多了或少了空格；
- 缩进少一层、多一层；
- 把直引号写成弯引号、连字符写成长破折号、普通空格写成不换行空格或全角空格。

失败时只回一句“重读再逐字抄”，不说差在哪里。模型要多花一轮调用、再读一次文件。D-092 的数据显示小模型本来就容易在已读文件上打转，编辑失败会让它更严重。

## 2. 现状（已核实）

- `app/tools/filesystem/file_access.py:362` `edit_file`：
  - 用 `text.count(old)` 找原文；唯一的宽容是文件用 `\r\n`、`old` 用 `\n` 时转换后再找；
  - 找不到：`old text not found; read the lines again with read_file and copy them exactly`；
  - 多处：`old text appears N times; include more surrounding lines or set replace_all=true`；
  - 成功返回 `{replacements, line}`，`server.py:92` 拼成 `Edited <path>: replaced 1 occurrence(s) starting at line N.` 加一句建议怎么读回。
- 结果经 `MCPToolAdapter`（`app/tools/mcp_tool_adapter.py:47`）以纯文字交回宿主；出错文字原样交给模型（D-085）。
- 网页和终端的确认卡片在调用**之前**显示模型写的 `old` 和 `new`（`app/api/static/app.js:87`、`app/agent/terminal_input.py:112`）。
- 黄金对照文件（`tests/fixtures`）里没有 `edit_file`。
- **没有数据可以回放**：
  - 留下的评测轨迹（`output/traces-tune-loop-5`，2026-11-16）都早于 `edit_file`（2026-11-18，D-087）；
  - `data/` 下的会话轨迹里一次 `edit_file` 都没有；
  - 轨迹按 D-033 本来就不记参数和结果原文，就算有调用，也看不到 `old` 抄错在哪里。
  所以现在说不出失败率。巡查报告建议的“离线回放现有轨迹”做不了，改成第 3.4 节：先在工具里分类计数。

## 3. 设计

### 3.1 分档找原文（第 9 节第 1、2 问）

在 `file_access.py` 抽出 `_locate(text, old)`，依次试下面四档。**每一档内命中多于一处就停下报“出现 N 次”，不往更宽的档走**（防止改错地方）。前一档没有命中才试下一档。

| 档 | 名字 | 怎么比 | 替换什么 |
|---|---|---|---|
| 0 | `exact` | 逐字（现状，含 `\r\n` 转换） | 原样 |
| 1 | `trailing_space` | 按行比，忽略每行行尾空白 | 文件里命中的那几整行，换成 `new` |
| 2 | `indent` | 按行比，忽略行首和行尾空白；**要求缩进差一致**（见下） | 同上，`new` 的每行按缩进差整体平移 |
| 3 | `unicode` | 第 2 档基础上，再把弯引号、各种破折号、不换行空格、全角空格统一成普通字符（Codex 的字符表） | 同上 |

细节：

- **按行比**：`old` 和文件都按行切开；`old` 末尾的换行、开头和末尾的空行先去掉再比；命中范围是文件里连续的几整行，替换时保留文件原来的换行符（`\r\n` 或 `\n`）和最后一行是否带换行。
- **缩进差一致**：对 `old` 每个非空行，文件对应行的缩进必须是“同一个前缀 + `old` 这行的缩进”（文件缩进更深），或者反过来（文件缩进更浅，`old` 每行都多同一个前缀）。不一致（比如有的行差 4 个空格、有的差 2 个）就算这一档没命中。只做前缀加减，不在制表符和空格之间转换。
- **`new` 的平移**：文件缩进更深时，给 `new` 每个非空行加上那个前缀；更浅时，`new` 每个非空行如果以那个前缀开头就去掉，有任何一行去不掉就拒绝（报“缩进对不上”，提示重读）。
- **第 3 档只统一用来比较**，写进文件的是 `new` 原文，不改模型写的字符。
- `replace_all=true` 只用第 0 档（宽容匹配加批量替换风险太大）。
- 写入上限、只改 UTF-8、保留 BOM、原子写入都不变。

### 3.2 成功时告诉模型用了哪一档

第 0 档返回文字和现在一样。第 1～3 档在返回文字后面加一句固定的话，例如：

`Matched ignoring trailing whitespace; replaced lines 12-15.`
`Matched ignoring indentation (file is indented 4 more spaces; new was shifted to match); replaced lines 12-15.`
`Matched after normalizing quotes, dashes and special spaces; replaced lines 12-15.`

这样模型知道文件里实际是什么样，后面再改不会继续抄错。

### 3.3 失败时给出最像的行（第 9 节第 3 问）

找不到时，报错多给最多 5 行“文件里最像的行”，每行带行号：

- 拿 `old` 的第一个非空行，用 `difflib` 和文件每行比相似度（先去掉首尾空白），取相似度 0.6 以上的前 5 行；
- 每行截到 200 个字符，整段报错不超过 2000 个字符；
- 如果 `new` 已经原样出现在文件里，再加一句“这处改动可能已经做过，先读一下确认”（aider 的做法）。

报错只交给模型，不进日志和轨迹（D-033 不变）。

### 3.4 计数（第 9 节第 4 问）

- 宿主在 `after_tool` 事件里给 `edit_file` 加一个类别字段 `edit_match`：`exact` / `trailing_space` / `indent` / `unicode` / `not_found` / `multiple` / `other`。类别从工具返回的固定文字和固定报错前缀判断（都是本方案自己定的字），不带任何原文。
- 用量里加 `usage.edit = {exact, relaxed, not_found, multiple}`，只在任务里调用过 `edit_file` 时出现，所以平常的用量和黄金对照文件不变。
- 轨迹显示：`工具 edit_file 成功 … 宽容：行尾空白`；失败显示 `找不到原文` / `出现多处`。
- 评测报告每次运行的用量会自动带上；以后能回答“宽容匹配救回了多少、还剩多少失败”。

### 3.5 不改的

- 确认卡片照旧显示模型写的 `old` 和 `new`：确认发生在调用之前，那时还不知道会命中哪几行。用了宽容档时，实际替换的行号写在工具结果里。卡片上不加说明（第 6 节风险里说明）。
- 不做按相似度的模糊匹配（编辑距离、首尾锚定）：能救回更多，但会改到模型没想改的地方；aider 有意不做，opencode 有过误改的问题单。
- 不让模型重写整个文件，不再调一次模型去修 `old`。
- 系统提示不改；`edit_file` 的工具说明只加半句“行尾空白、缩进和引号的小差别会自动容忍，命中多处仍然拒绝”（第 9 节第 5 问）。

### 3.6 要改的文件

| 文件 | 改什么 |
|---|---|
| `app/tools/filesystem/file_access.py` | `_locate`、分档、缩进平移、最像的行；`edit_file` 返回多带 `match`、`first_line`、`last_line` |
| `app/tools/filesystem/server.py` | 成功文字加 3.2 的一句；工具说明加半句 |
| `app/agent/hooks.py` | `after_tool` 给 `edit_file` 加 `edit_match` 类别 |
| `app/agent/run_meter.py` | `usage.edit` |
| `app/agent/trace_view.py` | 显示宽容档和失败类别 |
| `tests/test_edit_relaxed_match.py`（新） | 第 4 节 |
| `docs/DECISIONS.md`、`docs/PROJECT_HANDOVER.md`、`docs/edit_file_plan.md` 末尾 | D-120 和指向本方案的一行 |
| `.handoff/`（handoff 分支） | `feature_list.json`（`edit-relaxed-match-001` 移出待办）、`progress.md`、`session-handoff.md` |

## 4. 测试（确定性，不调用模型）

1. 每一档能命中：行尾空白、缩进深一层、缩进浅一层、弯引号、长破折号、不换行空格、全角空格；`old` 带或不带末尾换行、开头多空行。
2. 每一档的多处命中都拒绝，并且不往下一档走（第 1 档命中 2 处时，即使第 2 档只命中 1 处也拒绝）。
3. 缩进差不一致时不命中；`new` 去不掉前缀时拒绝；制表符和空格不互转。
4. 替换结果：文件其余部分逐字节不变；`\r\n` 文件保持 `\r\n`；BOM 保留；最后一行有无换行保持原样；第 3 档写进去的是 `new` 原文。
5. `replace_all=true` 只认第 0 档。
6. 写入上限、非 UTF-8、文件不存在等原有报错不变；原有 `edit_file` 测试全部照过。
7. 找不到时报错带最像的行（行号、截断、总长上限）；`new` 已在文件里时多一句提示。
8. 成功文字：第 0 档和现在逐字相同；第 1～3 档多一句，带行号范围。
9. 计数：`after_tool` 的 `edit_match` 类别正确，事件不带 `old`、`new` 或文件内容；`usage.edit` 只在调用过时出现；轨迹显示正确。
10. 黄金对照文件不变。

## 5. 不做的

- 离线回放（没有数据，见第 2 节）。
- 模糊匹配、省略号（`...`）匹配、制表符和空格互转。
- 卡片显示实际命中的原文（要先在确认前试跑一次匹配，牵涉门控和工具进程的分工，收益小）。

## 6. 风险

- **改错地方**：靠“每档只认唯一命中”“缩进差必须一致”“不做模糊匹配”控制。最坏的情况是第 2、3 档在一个很短的 `old`（比如一行 `}`）上唯一命中了不是模型想改的那一行；这种情况第 0 档本来也会命中（只要逐字唯一），所以宽容档没有放大这个风险。
- **确认卡片和实际不一致**：用户在卡片上看到的是模型写的 `old`；宽容命中时文件里那几行的空白或引号和卡片上略有不同。只差空白和标点，不会差内容。
- **数字说不清效果**：现在没有失败率。上线后要靠 `usage.edit` 和评测积累；第 8 节建议跑一次带写文件的评测。

## 7. 依赖关系

- 建在 D-087（`edit_file`）之上；不依赖其他未完成项。

## 8. 验证

- `init.ps1` 通过；黄金对照文件不变；`data/`、`output/` 没有新文件；用户文件不变。
- 可选，要你另外同意：跑一次带写文件的评测（`bench-tune-loop-write` 那一组），看 `usage.edit` 里宽容档和失败各有多少。

## 9. 要用户定的

1. **放宽到哪一档**：推荐**三档都加**（行尾空白、缩进、引号和特殊空格），每档只认唯一命中。（另一个选择：只加前两档，不碰标点。）
2. **缩进档**：推荐**要求缩进差一致，`new` 按同样的差平移**；不在制表符和空格之间转换。
3. **失败报错**：推荐**给最多 5 行最像的行，`new` 已在文件里时多一句提示**。
4. **计数**：推荐**加 `usage.edit` 和轨迹显示**，只在调用过 `edit_file` 时出现。
5. **工具说明**：推荐**加半句**告诉模型小差别会被容忍；系统提示不改。（另一个选择：说明一字不改，靠成功文字让模型知道。）
6. **实施**：推荐 **Claude 自己实施**。记录新开 **D-120**。

## 10. 实施记录

2026-12-11 由 Claude 实施。

- `app/tools/filesystem/file_access.py`：逐字找不到时调 `_relaxed_edit`（三档、唯一命中、缩进差一致、`new` 平移、保留换行符和 BOM、整行删除时连行尾一起删）；找不到时 `_not_found_message` 附最像的行和“可能已经做过”；写文件抽成 `_write_edited`。
- `app/tools/filesystem/server.py`：宽容命中时结果多一句固定的话；工具说明加半句。
- `app/agent/hooks.py`：`edit_match_of()` 按固定文字分类；`after_tool` 给 `edit_file` 加 `edit_match`，并计入用量。
- `app/agent/run_meter.py`：`record_edit()`、`usage.edit`。`app/agent/trace_view.py`：显示宽容档和失败类别。
- 测试 `tests/test_edit_relaxed_match.py` 36 项。

### 10.1 和方案的出入

- **返回字段**：3.6 节写 `edit_file` 返回多带 `match`、`first_line`、`last_line`。实施时逐字命中的返回保持原样（现有测试按整个字典比较），只有宽容命中才多带 `match`、`last_line`，缩进档再带 `indent`；起始行仍是原来的 `line`。
- **只匹配整行**：方案没写明。`old` 是半行片段（比如 `= 1`）时逐字找不到就直接报找不到，不走宽容档。
- **事件里的类别由宿主统一记**：不在工具进程里计数，宿主从工具返回的固定文字和报错前缀判断（`edit_match_of`）。

### 10.2 验证

- `tests/test_edit_relaxed_match.py` 36 项通过；`init.ps1` 通过，全部 2782 项通过、31 项跳过（Windows，本机）。黄金对照文件、`data/`、`output/` 和用户文件不变。真实模型没有测过。
