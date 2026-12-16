# 网页历史轮次也显示用量和提示（方案）

2026-12-15 写，**已实施**（D-124；用户 2026-12-15 定“按推荐定，开始实施”，第 9 节四条都按推荐）。来源：[网页实测](web_live_test_plan.md) 6.2 节第 1 条（E1）；用户 2026-12-15“写方案改”。决策编号预计 D-124。

## 1. 要解决什么

- 网页上，一轮任务刚跑完时，回答下面会显示：
  - 统计行：模型调用次数、令牌、秒数、缓存命中、“读过外部内容”；
  - 提示：未验证（D-087）、额度用完（D-123）、服务商换模型（D-107）。
- **刷新页面或者重新打开会话以后，这些都不见了**，只剩“复制回复”“执行记录”。网页实测 E1 里，B1 的“读过外部内容”和换模型提示、D1 的额度用完提示，刷新后都没有了。
- 后果：用户第二天回来翻历史，看不出哪一次是额度用完后被迫交的回答、哪一次读过外部内容。而这些提示的意义，恰恰就是让人事后能分辨。

## 2. 现状（已核实）

- **数据已经在归档里**：每一轮的结果记录（`outcomes/*.json` 的 `result`）存着完整的 `usage`。网页实测的四个会话都核对过：
  - D1 的 `usage` 里有 `cut_short: rounds`、`provider.notice`；
  - B1 的 `usage` 里有 `taint: {source: search_web, asked: 1, denied: 0}`。
- **接口没有带给网页**：`GET /api/sessions/{id}/turns`（`app/api/app.py:417-420`）调用 `RagAgentService.session_turns()`（`app/services/rag_agent_service.py:1520` 起）。它从结果记录里只取 `outputs`、`changes`、`memory_suggestions`，再交给 `_turn_view()`（第 112～133 行）组装。`_turn_view()` 的说明写的是“只给用户看的字段，不含工具输出和运行细节”。
- **网页只在实时完成时用到用量**：`agentPart(turn, extra)`（`app/api/static/app.js:1706` 起）从 `extra.usage` 读用量，`extra` 只有实时完成事件会传（第 2180 行）。历史轮次走 `renderTurns()`（第 1373 行起），调用的是 `agentPart(turn)`，没有 `extra`。
- 网页用到的用量字段（第 1779～1818 行）：`model_calls`、`total_tokens`、`seconds`、`calls_with_cache_report`、`prompt_tokens`、`cached_prompt_tokens`、`taint`、`unverified_changes`、`cut_short`、`provider.notice`。
- 顺带：秒数直接显示原值，比如“64.348 秒”（第 1784 行）。

## 3. 设计

### 3.1 接口：历史轮次带一份精简的用量（第 9 节第 1 问）

`session_turns()` 从结果记录里多读一个 `usage`，交给 `_turn_view()` 前先过一遍白名单，只留网页要用的字段：

| 字段 | 要求 |
|---|---|
| `model_calls`、`total_tokens`、`prompt_tokens`、`cached_prompt_tokens`、`calls_with_cache_report` | 非负整数 |
| `seconds` | 非负数 |
| `unverified_changes` | 只认 `true` |
| `cut_short` | 只认 `rounds`、`calls`、`stall` |
| `taint` | 只留 `source`（短字符串）、`asked`、`denied`（非负整数） |
| `provider` | 只留 `notice`（字符串，最多 300 字符） |

- 不合法的字段直接丢掉；一个都不剩，或者结果记录里本来就没有 `usage`（旧归档、失败时没写），就不带这个键。
- **不带**：每次调用的明细（`calls`）、按档案和用途的分账（`by_profile`、`by_purpose`）、`answer_envelope`、`permissions`、隐藏令牌列表等。网页不用，而且有的随调用次数变长。
- `_turn_view()` 加一个参数 `usage`，有内容时放进 `view['usage']`。说明改成：只给用户看的字段，用量只有经过白名单的数字和宿主写的提示，不含工具输出和模型原文。

### 3.2 网页：历史轮次把用量传进去

- `renderTurns()` 里改成 `agentPart(turn, turn.usage ? {usage: turn.usage} : {})`。`agentPart` 已经会按用量显示统计行和三种提示，不用再改。
- 实时完成时照旧用完成事件里的完整用量，行为不变。

### 3.3 顺带：秒数保留一位小数（第 9 节第 2 问）

- 统计行的秒数改成一位小数，比如“64.3 秒”，实时和历史都一样。只改显示，存的数不变。

### 3.4 要改的文件

| 文件 | 改动 |
|---|---|
| `app/services/rag_agent_service.py` | 用量白名单函数；`session_turns()` 读 `usage`；`_turn_view()` 加参数 |
| `app/api/static/app.js` | `renderTurns()` 传用量；秒数一位小数 |
| 测试 | 新文件 `tests/test_history_usage.py`（第 4 节） |
| `docs/DECISIONS.md` | D-124 |

接口本身（`app/api/app.py`）不用改，它原样返回 `session_turns()` 的结果。

## 4. 测试（离线，不调用模型）

1. **带上**：在临时归档里写一轮完成的结果，`usage` 里有 `cut_short`、`taint`、`provider.notice`、各项数字 → `session_turns()` 返回的这一轮有 `usage`，字段和值都对。
2. **白名单**：`usage` 里还有 `calls`、`by_profile`、`answer_envelope`、`provider.hidden` → 返回里都没有；`provider` 只剩 `notice`。
3. **不合法的丢掉**：`cut_short: "odd"`、`model_calls: -1`、`seconds: "x"`、`taint` 不是对象、`notice` 超过 300 字符 → 这些字段不出现，其他合法字段照常。
4. **没有用量**：旧结果没有 `usage`，或者整个结果读不出来 → 这一轮没有 `usage` 键，其他字段（`outputs`、`changes`）照旧。
5. **接口**：`GET /api/sessions/{id}/turns` 返回里带 `usage`（照 `tests/test_web_api.py` 的写法）。
6. **网页脚本**：`app.js` 里 `renderTurns()` 把 `turn.usage` 传给 `agentPart`；秒数按一位小数显示（静态检查脚本文字，照 D-123 测试的写法）。
7. 现有测试照常通过：`tests/test_progress_and_history.py`、`test_web_api.py`、`test_memory_suggestion.py`、`test_git_tools.py`、`test_data_analysis.py`、`test_commands.py`；跑 `init.ps1`。
8. **浏览器复查**：用网页实测留下的 `D:\tries\aletheia-webtest2` 归档，起一个**不带模型密钥**的后端（不会调用模型），打开 B1、D1 会话，看统计行和提示是否出现。可以用内置浏览器由 Claude 自己看。

## 5. 不做的

- **把完整用量都给网页**：网页用不上，还会随调用次数变长。
- **改归档格式**：数据已经在里面了。
- **命令行的历史**：命令行交互模式不显示历史轮次的统计，不在这次范围里。
- **执行过程里的英文步骤名**（网页实测 6.2 节第 4 条）：另一个问题，另做。

## 6. 以后可以接着做

- 会话列表里标出“有额度用完的回答”“读过外部内容”的会话，方便筛选。
- 执行过程里的步骤名改成中文。

## 7. 风险

- **旧归档**：较早的结果记录可能没有 `usage`，或者字段不全（没有逐一核对是从哪一版开始存的）；白名单会把缺的和不合法的都去掉，最坏只是不显示。
- **换模型提示会在历史里反复出现**：现在中转站几乎每次都换模型，翻历史时每一轮下面都会有这句。这和实时完成时看到的一样，是如实的；如果嫌吵，以后可以考虑只在会话里第一次出现时显示。
- 每轮多返回十几个数字，会话接口的返回略变大，影响可以忽略。

## 8. 依赖关系

不依赖其他未做的改动。用到的字段来自 D-034、D-087、D-107、D-118、D-123。

## 9. 要用户定的

1. **历史轮次带精简用量**（3.1 节的白名单）：推荐。另一个选择是只带三种提示（`cut_short`、`taint`、`provider.notice`），不带统计数字；这样刷新后统计行仍然不显示。
2. **秒数改成一位小数**（3.3 节）：推荐顺手改。
3. **第 4 节第 8 条的浏览器复查**：推荐做，不调用模型。
4. **谁来实施**：按 `CLAUDE.md` 默认由 Claude 实施；要交给 Gemini 或 Codex 请点名。

## 10. 实施记录（2026-12-15）

第 9 节四条按推荐定：历史轮次带白名单里的用量；秒数一位小数；做浏览器复查；由 Claude 实施。

### 10.1 改了什么

- `app/services/rag_agent_service.py`：新函数 `_history_usage()`（3.1 节的白名单）；`session_turns()` 读结果记录里的 `usage` 并过一遍白名单；`_turn_view()` 加参数 `usage`，说明改成用量只含统计数、宿主标记和宿主写的提示。
- `app/api/static/app.js`：`renderTurns()` 改成 `agentPart(turn, turn.usage ? {usage: turn.usage} : {})`；统计行的秒数改用现成的 `secondsText()`。
- `tests/test_history_usage.py`（新）：7 个测试，覆盖第 4 节 1～6 条。
- `tests/test_progress_and_history.py`：见 10.2。

### 10.2 和方案不一样的地方

- **一条现有测试要改**：第 4 节第 7 条写的是“现有测试照常通过”。但 `test_sessions_and_turns_are_listed_per_user_newest_first` 固定了历史轮次的全部字段，用来防止接口漏出不该给的东西。这次加 `usage` 是有意的，所以把 `usage` 加进允许的字段，同时加一句检查 `usage` 里只有白名单里的键，原来的防护作用不变。
- **秒数用现成的函数**：3.3 节写“一位小数”。网页里已经有 `secondsText()`（执行记录在用，小于 1 秒时两位小数），统一用它，两处显示一致。
- **超过 300 字符的提示直接丢掉**，不截断：截一半的提示读起来会误导。

### 10.3 验证

- 新测试 7 项通过。临时让 `_turn_view()` 不放用量，其中 2 项失败；恢复后全部通过。
- 相关测试 163 项通过、3 项跳过（`tests/test_history_usage.py`、`test_web_api.py`、`test_progress_and_history.py`、`test_memory_suggestion.py`、`test_git_tools.py`、`test_data_analysis.py`、`test_commands.py`、`test_cut_short.py`）。
- **浏览器复查**（第 4 节第 8 条）：用网页实测留下的归档，起了一个模型密钥是假值、没有联网搜索密钥的后端（端口 8772），没有发任何消息，所以没有调用模型。
  - 接口：四个会话的历史轮次都带着 `usage`，D1 有 `cut_short: rounds`，B1、B2 有 `taint`，都有换模型提示，没有白名单以外的字段。
  - 内置浏览器：登录后打开 D1，统计行（模型调用 21 次、令牌 246,836、64.3 秒、命中缓存 83%）、额度用完提示、换模型提示都在；打开 B2，“读过外部内容”的悬停文字是“来自 search_web；之后对外发送数据问了 1 次、拒绝 1 次”，和实时完成时一样。
  - 控制台只有登录前请求会话列表时的一条 401，属于正常现象。复查后后端已停，测试目录没有多出新的归档，工作区没有改动。
- `init.ps1`（Windows）第一次失败了 2 项：测试辅助函数用普通路径打开归档里的结果文件，`init.ps1` 的临时目录名带 32 位随机编号，再加上归档里两层 64 位哈希目录名，完整路径超过了 Windows 的 260 字符上限。改成用归档自己的 `ConversationArchive._filesystem_path()`（长路径形式）以后通过：2817 项通过、31 项跳过（上一次 2810，新增 7 项）。产品代码不受影响，归档本来就用长路径读写。
