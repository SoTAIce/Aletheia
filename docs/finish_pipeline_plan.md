# 收尾管道和统一提示：方案（拟 D-127）

2026-12-20，Claude 起草，等用户确认。来源：2026-12-20 设计审查第 1、3 条。

## 1. 要解决什么

**问题一：主循环收尾逻辑越堆越乱。** `app/agent/agent_loop.py` 的 `AgentLoopRunner.run`（448–854 行）里，模型交出不带工具调用的回答之后，要依次经过八种检查：
- 回声（D-119）
- 空回答
- 像工具参数（D-107）
- JSON 外壳（D-115、D-125）
- 完成门控
- 提醒运行（D-087）
- 引用核对（D-098）
- 输出契约（D-093）

这些检查由 10 个局部变量串起来：`finish_rejected`、`reminded`、`tool_args_reminded`、`envelope_reminded`、`citation_repaired`、`citation_pending`、`previous_citation_answer`、`contract_repaired`、`empty_replies`、`arg_repairs`。“交出上一次带问题引用的回答，再过契约检查”这一段完全相同地写了三遍：
- 538–547 行：修引用时模型发来格式错误的工具调用；
- 576–592 行：修引用时模型回了空回答；
- 719–735 行：修引用时模型又去调工具。

后果是每加一种检查，都要和已有标志逐个比对互相影响；顺序只能靠测试钉住，新人不敢改。

**问题二：加一个回答提示要改 8～10 个文件。** 以“改了文件但没验证”“额度用完”“回答是 JSON”为例，一个提示的完整路径是：

```
agent_loop 的实例属性（unverified / cut_short / json_answer）
 → loop_run._log_step 逐个 getattr 写进 step 日志
 → loop_run._result 逐个 if 写进 usage
 → runtime.py 的中文常量
 → __main__.report 逐个 if 打印
 → rag_agent_service._history_usage 白名单逐个放行
 → app.js 抄一份中文、逐个 if 渲染
 → client/frontend/src/lib/notices.ts 再抄一份
 → trace_view._STEP_ATTRS 加白名单
 → bench/run_bench.py 逐个取字段
```

中文正文有三份拷贝（`runtime.py`、`app.js`、`notices.ts`），靠测试比对保持一致。

**顺带发现一个真缺陷**：完成门控第二次拒绝时，`agent_loop.py:642`、`:803` 抛的是 `TeamError`。它是 `StepModelError` 的子类，被 `loop_run.py:318` 归成 `model` 类失败，所以用户看到的是“调用模型失败（服务出错或请求超时）”。实际原因是“没通过完成检查”，`FAILURE_MESSAGES` 里本来就有 `rejected` 这一类。单循环挂了用户自己的完成门控时，也会抛这个团队专用的错误。

## 2. 目标和不做的事

目标：
- **甲（收尾管道）**：纯重构，行为逐字节不变。现有测试、67 个黄金对照文件、事件顺序、计数都不变。
- **乙（统一提示）**：后端负责生成提示的中文文字，前端只负责显示。以后加一种提示只需改两处：产生它的收尾检查，加上提示表里的一行。
- **丙（顺带修复）**：完成门控拒绝归到 `rejected` 类。这是唯一有意改变行为的地方，单独提交。

不做的事：
- 不改任何检查本身的判定规则和提醒文字。
- 不碰服务商适配层，那是审查里的第 2 件事，另写方案。
- 不改团队委派逻辑。
- 不删 `usage` 里的旧标志字段，兼容旧归档和评测（见 5.4）。

## 3. 甲：收尾管道

### 3.1 结构

新文件 `app/agent/loop_finish.py`，放三样东西。

**`FinishState`**：一个数据类，收起上面 10 个局部变量。每次 `run()` 新建一个，恢复阻塞任务时也新建，这和现在的行为一致：现在这些变量也是每次 `run()` 重置。

**`Verdict`**：每道检查的返回值，有四种：

| 结果 | 含义 | 对应现在的写法 |
|---|---|---|
| `Next(text)` | 通过，把（可能改过的）回答交给下一道 | 往下走 |
| `Retry(messages)` | 给模型发提醒再试一次 | `messages.append(...)` 后 `continue` |
| `Accept(text, output, citations, problems)` | 收下回答 | `return self._output(...)` |
| 抛异常 | 失败 | `raise StepFormatError / StepContractError ...` |

`Retry` 带一个 `keep_reply` 布尔值，表示要不要先把模型这次的回复放回消息里。现在有的提醒先 `turn.to_assistant_message()` 再加提醒，有的不加，管道必须原样保留这个区别。

**有序的检查列表**，每道是一个小函数，签名统一为 `(answer, state, ctx) -> Verdict`：

```
1 echo         回声算空回答（D-119）
2 empty        空回答：修引用中就交上一次的回答；否则最多提醒 2 次
3 tool_args    像工具参数，提醒一次（D-107）
4 envelope     空 JSON / 单字段拆壳 / 多字段提醒一次，再交就照收并标记（D-115、D-125）
5 finish_gate  完成门控，第二次拒绝即失败（团队验收、用户钩子）
6 remind_run   改了文件没跑通，提醒一次，再交就标记 unverified（D-087）
7 citations    引用核对：修一次，不行就标记交出（D-098）
8 contract     输出契约：修一次，不行就失败（D-093）
```

现在的代码就是这个顺序，第 4 步只在没有契约、也不要求 JSON 时才走，条件原样搬过去。

**`deliver_flagged_citation_answer()`**：把重复三遍的那一段收成一个函数。它从“修引用中断”的任一入口取出上一次的回答，标记为 flagged，然后只走第 8 步。现在这三处都不再走 1–7 步，所以照旧只走第 8 步。

### 3.2 主循环剩下什么

`run()` 只保留这几件事：
- 准备请求；
- 调模型；
- 分支：无工具调用就把回答交给管道，有工具调用就执行工具（工具执行部分这次不动）；
- 修引用、修契约期间调工具的处理，改成调用上面那个共用函数。

预计 `run()` 从约 400 行降到 200 行左右。

### 3.3 回答标记

每道检查想给回答加的标记，统一写进 `FinishState.flags`，是一个有序字典，例如 `{'unverified': True}`、`{'json_answer': True}`。`cut_short` 在请求前就算好了，也放进去。现在的实例属性 `self.unverified`、`self.cut_short`、`self.json_answer` 保留为只读属性，从 `flags` 取值，`loop_run` 和测试暂时照旧能读，乙阶段再换掉。

### 3.4 完成门控错误（丙，单独提交）

在 `step_runner.py` 加 `StepFinishRejectedError(StepRunError)`，`loop_run` 把它归为 `rejected`。`TeamError` 不再从 `agent_loop` 抛出，`tests/test_agent_loop.py:359`、`:390` 两处断言改成新类型。

## 4. 甲的验证：先录后改

重构前先补一组差分测试 `tests/test_finish_pipeline.py`：
- 用脚本化的假模型，对收尾路径做组合覆盖：上面八种情况两两组合，再加三个修引用中断入口，大约 40 个场景。
- 每个场景记录四样东西：最终结果（内容、outcome、output、citations、problems）、`format_repair_count`、计量里的 envelope、contract、stall 计数，以及完整的事件序列（类型和字段）。
- **重构前**先跑一遍，把结果存成 `tests/fixtures/finish_golden/*.json`，单独提交；**重构后**必须逐项一致。

另外：
- 现有的 `test_answer_envelope`、`test_json_answer_flag`、`test_context_echo`、`test_citations`、`test_output_contract`、`test_remind_to_run`、`test_cut_short`、`test_agent_loop`、`test_delegation`、`test_loop_run_equivalence`（67 个黄金对照文件）全部不改、全部通过；
- `init.ps1` 通过。

## 5. 乙：统一提示

### 5.1 一张表

新文件 `app/agent/notices.py`：

```python
NOTICES = {                       # 代码 → 中文；顺序就是显示顺序
    'unverified_changes': '注意：这次改了文件，但最后一次修改之后没有通过的运行，结果未经验证。',
    'cut_short.rounds':   '注意：这次任务用完了工具调用额度，…',
    'cut_short.calls':    '（同上）',
    'cut_short.stall':    '注意：这次任务反复读同样的内容，…',
    'json_answer':        '注意：回答是一段 JSON，不是纯文字，可能没有回答你的问题。',
}
def answer_notices(usage) -> list[dict]:   # [{'code': ..., 'text': ...}, ...]
```

- `runtime.py` 里现有的 `UNVERIFIED_NOTICE` 等常量改为从这张表取值，名字保留，免得外部引用断掉。
- 服务商提示（`provider.notice`）本来就是后端写好的文字，作为最后一条加入，代码为 `provider`。
- 引用问题的提示带编号参数，这次**不**并进来，原因是网页把它和引用列表放在一起显示。以后要并，加一行就行。

### 5.2 后端怎么带出去

`AgentRunResult` 加字段 `notices: tuple[dict, ...]`，由 `LoopRun._result` 调用 `answer_notices(usage)` 生成。只有已完成的任务才有回答类提示，规则和现在相同。然后：
- `runs.terminal_event` 的 `completed` 事件加 `notices`；
- `_history_usage` 读旧归档时，从旧标志现场算出 `notices`，所以重新加载后的历史回答也带文字（D-124 的行为不变）；
- `__main__.report` 改成遍历 `result.notices` 打印，替换现在的四个 if。

### 5.3 前端只显示

- **`app.js`**：删掉三段中文拷贝和对应的 if，改为显示 `event.notices` 或 `turn.usage.notices` 里每条的 `text`，用 `textContent`，不用 `innerHTML`。
- **`client/frontend/src/lib/notices.ts`**：同样删掉拷贝，`answerNotices` 只取后端给的文字。`tests/notices.test.ts` 改成检查“有提示就显示、没有就不显示”。
- **`trace_view.py`、`bench/run_bench.py`**：轨迹和评测记录的是代码，不是中文。这次保持读 step 日志里的旧字段不变，免得旧轨迹文件读不出来。

### 5.4 兼容

`usage` 里的 `unverified_changes`、`cut_short`、`json_answer` 和 step 日志里的同名字段**都保留**：
- 旧归档要靠它们重新算出提示；
- 评测表和轨迹查看靠它们统计；
- 外部脚本可能也在用。

以后真要删，另开决策。

### 5.5 以后加一种提示要改哪里

1. 新增或修改一道收尾检查，往 `FinishState.flags` 写标记；
2. `notices.py` 加一行代码和中文；
3. `loop_run` 把标记写进 step 日志和 `usage`：用 `flags` 的通用拷贝代替逐个 if；
4. 写测试。

命令行、网页、桌面端都不用改。评测要统计的话，在 `run_bench` 加一个字段。

## 6. 范围和文件

| 阶段 | 改动文件 | 测试 |
|---|---|---|
| 录制 | 新 `tests/test_finish_pipeline.py`，新 `tests/fixtures/finish_golden/` | 约 40 个场景 |
| 甲 | 新 `app/agent/loop_finish.py`；改 `agent_loop.py` | 全部现有测试不改 |
| 丙 | `step_runner.py`、`agent_loop.py`、`loop_run.py`、`tests/test_agent_loop.py` | 加 2 个：单循环和团队的第二次拒绝都归 `rejected` |
| 乙 | 新 `app/agent/notices.py`；改 `runtime.py`、`loop_run.py`、`runs.py`、`rag_agent_service.py`、`__main__.py`、`app.js`、`client/frontend/src/lib/notices.ts`、`AgentAnswer.svelte` | 新 `tests/test_notices.py`；调整 `test_history_usage`、`test_web_api`、前端 `notices.test.ts` |

记录：`DECISIONS.md` 加 D-127，`PROJECT_HANDOVER.md` 加一行；handoff 分支加特性 `finish-pipeline-001`。

约束照旧：
- `app.js` 里不出现 `innerHTML` 等禁用写法；
- 不调用真实模型；
- 不动用户的未提交文件；
- 统一用 LF 行尾。

## 7. 顺序和提交

一共四个提交，每个提交后都跑 `init.ps1` 并核对基线：

1. 录制差分黄金对照文件；
2. 甲：收尾管道；
3. 丙：完成门控归类；
4. 乙：统一提示。

客户端 M1 现在还没提交，乙要改 `client/` 里的文件。建议先提交 M1，再开始这里的第 1 步，免得两件事的改动混在一起。

## 8. 风险

| 风险 | 对策 |
|---|---|
| 重构悄悄改变检查顺序或计数 | 先录后改的差分测试，覆盖事件序列和计数 |
| `Retry` 漏放或多放了模型回复，导致发给模型的消息不同 | 差分测试同时记录每次请求的消息条数和最后一条的类型 |
| 团队负责人和成员也用 `AgentLoopRunner`，可能受影响 | `test_delegation`（53 个）加上团队黄金对照文件 |
| 旧归档的历史回答丢了提示 | `_history_usage` 从旧标志现场算出，`test_history_usage` 覆盖 |
| 网页改动多 | 只删拷贝，改成读文字，不碰其余渲染；浏览器里手动看一次已完成、重载后的历史、带服务商提示这三种情况 |

## 9. 要用户定的问题

1. **丙要不要一起做？** 推荐做。它会改变用户看到的失败说明：从“调用模型失败”改成“任务结果没有通过完成检查”。
2. **乙要不要在这次做？** 推荐做。甲只是整理代码，乙才让“加提示只改两处”真正成立。
3. **客户端 M1 是否先提交？** 推荐先提交，第 7 节说了原因。

## 10. 实现记录（2026-12-20，用户“按推荐定”，Claude 实施）

三件都做，客户端 M1 先提交（`934bae8`）。`main` 上四个提交，都没有推送：

| 提交 | 内容 |
|---|---|
| `f08efef` | 录制：`tests/test_finish_pipeline.py`，57 个场景，存在 `tests/fixtures/finish_golden/` |
| `a1d7302` | 甲：新文件 `app/agent/loop_finish.py`（`FinishState`、`Retry`、`Accept`、`FinishPipeline`）。`agent_loop.py` 从 889 行减到 732 行，三份重复合成 `deliver_flagged`。57 个对照、67 个 `loop_run` 黄金对照文件和现有测试都没改就通过了 |
| `51aaac4` | 丙：新错误 `StepFinishRejectedError`，`loop_run` 归为 `rejected`。有意改动的对照只有三个：`loop_run_golden/test_model_scenarios_team-gate-reject.json`、`finish_golden/gate_deny_twice.json`、`finish_golden/host_answer_denied_twice.json` |
| `59f91d2` | 乙：新文件 `app/agent/notices.py`，见下面 |

和方案不同的地方：
- **提示放在 `usage['notices']`，没有放在 `AgentRunResult` 的新字段里。** `usage` 本来就同时传给命令行、网页实时事件、归档和桌面端，放在这里一处生成就够了。网页历史从归档里校验过的标志重新算一遍，归档里存的 `notices` 不采用。
- **标志表没有放进 `FinishState.flags`，而是 `notices.py` 里的 `ANSWER_FLAGS`。** 每一行是“执行器属性、step 日志键、usage 键”。`loop_run` 的 step 日志和 `usage` 按这张表通用拷贝。执行器上的 `unverified`、`cut_short`、`json_answer` 属性保持原样。
- 服务商提示超过 300 字不显示，这个上限原来只在网页历史里有，现在命令行也一样。服务商提示的文字本来就很短，实际不会碰到。
- 服务商摘要里没有现成文字时，`answer_notices` 当场调用 `provider_state.notice` 算出来，和原来命令行的做法一致。

以后加一种回答提示，要改这几处：
1. 收尾检查里设执行器属性；
2. `notices.py` 的 `NOTICES` 加一行文字；
3. `ANSWER_FLAGS` 加一行；
4. 写测试。

前端都不用改。

验证：
- `init.ps1` 通过（2896 个通过，31 个跳过）。
- `client/check.ps1` 通过（前端测试 22 个）。
- 桌面端自检：用 `-Probe` 构建，假后端在 `usage.notices` 里发一段前端没有的文字，窗口里原样显示出来了。
- 网页 `app.js` 只用测试检查了：不再含提示原文，改为读 `usage.notices`。**没有在浏览器里看过。**
- 你的文件、`data/`、`output/` 都没变。
