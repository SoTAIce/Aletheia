# 服务商状态：“内容被丢掉”的误报，以及记下隐藏令牌数（方案）

2026-12-13 写，**已实施**（D-121；用户 2026-12-13 定“按推荐定，开始实施”，第 8 节四条都按推荐）。来源：[端到端测试](agent_e2e_test_plan.md) 第 9 节的调查；用户 2026-12-13“写修误报的方案”。决策编号预计 D-121。

只改服务商状态的判断和记录，不改请求内容、系统提示、模型调用，也不改任务状态。

## 1. 要解决什么

- 2026-12-13 难版端到端测试的两次运行（`hard-single-1`、`hard-single-2`），命令行最后都提示“服务商报告的提示令牌少于本机发出的内容，部分请求可能被丢弃”。
- 实际上中转站没有删任何东西，只是那段时间**没有**往请求里加它平时加的约 6 千令牌隐藏内容。比值只在前两三次调用是 0.78～0.81，之后都是 0.94～1.0。
- 误报有两个害处：
  - 让人以为请求坏了，去查一个不存在的问题；
  - 把真正有用的信号盖住了。第 9 节查到，“这次中转站有没有加隐藏内容”和“最终回答会不会被包成 JSON”高度相关（5 次运行、8 份回答全部吻合），但现在的记录里看不出“有没有加”：比值会随着请求变长而被稀释，同一次运行里一直加了约 6 千令牌，后半段也会被分到 `plain` 档（`auto-1` 就是这样）。

## 2. 现状（已核实）

- `app/agent/provider_state.py`：
  - `ratio()`（第 23 行）：服务商报告的提示令牌 ÷ 本机估算，两位小数；
  - `band()`（第 30 行）按比值分档：`DROPPED_BELOW = 0.8`（第 14 行）以下是 `dropped`，1.5 以下是 `plain`，4.0 以下是 `padded`，再往上是 `heavy`；
  - `summary()`（第 79 行）：整次运行的状态取第一次调用的档，`states` 是出现过的各档，出现过 `dropped` 就算异常（`ANOMALIES`，第 18 行），`notice()`（第 103 行）给出那句提示。
- 比值的来源：`app/agent/run_meter.py:299` `provider_summary()` 用每次调用的报告值和 `host_estimates` 算比值；`app/agent/hooks.py:554-561` 在每次模型调用的 `after_model` 事件里记 `host_estimate`、`provider_ratio`、`provider_state`。
- 用到状态的地方：
  - 命令行的提示：`app/agent/__main__.py:400-405`；网页直接用 `usage.provider.notice`；
  - 轨迹查看：`app/agent/trace_view.py:238`（`dropped` 显示“内容可能被丢弃”）、`:308-309`；
  - 评测：`bench/run_bench.py:177-182` 每行记 `provider_state`、`provider_states`、`provider_ratios`；`bench/compare.py:240` 两边状态种类不同时警告。
- 本机估算按 4 个字符一个令牌计（`ContextBuilder.estimate_tokens`）。从数据看，请求小、工具定义和中文占比高的时候，估算比服务商的计数**高**约 25%；请求变大、代码和英文工具结果占多数以后，两者基本相等。

### 2.1 比值的实测数据

| 情况 | 第一次调用的比值 | 来源 |
|---|---|---|
| 没加隐藏内容（今天） | 0.78、0.78，之后升到 0.94～1.0 | `hard-single-1`、`hard-single-2` 的审计记录 |
| 没加隐藏内容（推断） | 约 0.78（约 2,200 ÷ 约 2,827） | [服务商状态方案](provider_state_plan.md) 1.2 节的“4b 重跑”。当时记作“内容被删”，按今天的数据看，更可能只是没加 |
| 真的被删了一部分 | 0.52～0.65（1,457～1,845 ÷ 约 2,827） | 同上，“4c 首次留出集” |
| 加了少量隐藏内容 | 2.38，之后降到约 1.6；每次多出约 6.1～6.3 千令牌 | `single-1`、`single-2` |
| 加了隐藏内容，后半段被稀释成 `plain` | 12.81 → 1.43；每次多出约 4.5～6.3 千令牌 | `auto-1` |

用这 5 次运行的审计记录回放（只读）：

| 运行 | 现在的档 | 门槛改成 0.7 以后 | 隐藏令牌（报告 − 估算）的中位数 |
|---|---|---|---|
| `hard-single-1` | `dropped`、`plain` | `plain` | −225 |
| `hard-single-2` | `dropped`、`plain` | `plain` | −281 |
| `auto-1` | `heavy`、`padded`、`plain` | 不变 | 5,725 |
| `single-1` | `padded` | 不变 | 6,262 |
| `single-2` | `padded` | 不变 | 6,297 |

## 3. 设计

### 3.1 门槛从 0.8 降到 0.7（第 8 节第 1 问）

- `DROPPED_BELOW = 0.7`。没加隐藏内容时的 0.78 归到 `plain`，真被删的 0.52～0.65 仍是 `dropped`。
- 更新模块开头和常量旁的注释，写明依据（2.1 节的表）。
- 其他档不动，`ANOMALIES` 不动，提示文字不动。

### 3.2 记下隐藏令牌数（第 8 节第 2 问）

- 每次调用的“隐藏令牌” = 服务商报告的提示令牌 − 本机估算，整数；缺任一个数时为 `None`。可以是负数（估算偏高时）。
- `summary()` 加一个可选参数 `hidden`（每次调用的隐藏令牌列表，默认 `None`），结果多两个键：
  - `hidden`：原样的列表；
  - `hidden_median`：去掉 `None` 以后的中位数，取整；一个都没有时为 `None`。
  - 不传 `hidden` 时两个键是 `[]` 和 `None`，现有调用和测试不受影响。
- `RunMeter.provider_summary()` 算出这个列表传进去。
- 只记录，**不参与**分档、异常判断和提示：直连服务商本来就不加隐藏内容，不能当成异常；它和回答质量的关系也只有这一次的 5 个样本。
- 评测每行加 `provider_hidden_median`（`bench/run_bench.py`，紧挨着 `provider_ratios`），以后评测和端到端测试可以直接按“有没有隐藏内容”分组。`bench/compare.py` 不改。
- 轨迹查看器（第 8 节第 3 问）：每次模型调用那一行在比值后面加上相差的令牌数，例如“本机估算 4,486，报告/估算 0.78（与发出的相当），相差 -974”。

### 3.3 记录

- `docs/DECISIONS.md` 加 D-121。
- 在 [服务商状态方案](provider_state_plan.md) 1.2 节的表下补一句：按 2026-12-13 的数据，“4b 重跑约 2,200”更可能是没加隐藏内容，不是被删。
- [端到端测试](agent_e2e_test_plan.md) 9.4、9.5 节注明“已写方案”。

### 3.4 要改的文件

| 文件 | 改动 |
|---|---|
| `app/agent/provider_state.py` | 门槛 0.7 和注释；`summary()` 的 `hidden` 参数和两个新键 |
| `app/agent/run_meter.py` | `provider_summary()` 算隐藏令牌并传入 |
| `app/agent/trace_view.py` | 每次模型调用那一行加“相差 N” |
| `bench/run_bench.py` | 每行加 `provider_hidden_median` |
| `tests/test_provider_state.py` | 改分档用例，加新用例（第 4 节） |
| `tests/test_trace.py`、`tests/test_bench_report.py` | 各加一个断言 |
| `docs/DECISIONS.md`、`docs/provider_state_plan.md`、`docs/agent_e2e_test_plan.md` | 见 3.3 |

`app/agent/hooks.py` 不改：`after_model` 事件里已经有 `prompt_tokens` 和 `host_estimate`，隐藏令牌可以从它们算出来；`provider_state` 字段跟着 `band()` 自动用上新门槛。

## 4. 测试（离线，不调用模型）

1. **分档**：`test_bands` 的 `(0.79, 'dropped')`、`(0.8, 'plain')` 改成 `(0.69, 'dropped')`、`(0.7, 'plain')`，另加 `(0.78, 'plain')`；`0.0`、`0.55`、`0.6` 仍是 `dropped`（现有用例不变）。
2. **今天的数据回放**：`summary([0.78, 0.78, 0.81, 0.94, 0.98, 1.0], ...)`，模型名相同 → 状态 `plain`、不算异常、没有提示。
3. **隐藏令牌**：`summary(..., hidden=[6293, 6100, None])` → `hidden_median == 6196`；`hidden=[None]` → `None`；不传 → `[]` 和 `None`。
4. **计量器端到端**：沿用 `test_the_meter_reports_the_provider_state_beside_the_old_fields` 的写法，报告 3,512、估算 4,486 → 比值 0.78、状态 `plain`、`hidden == [-974]`。
5. **评测行**：`usage_fields` 从结果里取出 `provider_hidden_median`；缺这个键的旧结果不报错，字段为 `None`。
6. **轨迹查看**：一次模型调用的行里有“相差 -974”。
7. 现有测试照常通过；跑 `init.ps1`。

## 5. 不做的

- **按“持续偏低”判断丢弃**（例如要求比值连续几次都低于 0.8）：真被删的那几次只有第一次调用的数据，不知道之后会怎样，规则无法验证。
- **校准本机估算**（2026-11-25 巡查报告第 2 题）：能从根上减少误差，但要改估算本身，牵涉折叠时机，范围大得多，另做。
- **“这次没加隐藏内容”的提示**：直连服务商本来就不加，提示会变成噪音；和回答质量的关系也还没确认。
- **按隐藏令牌重新定义各档**：会改变已有评测报告的含义，`bench/compare.py` 跨新旧报告比较时会全部报“状态不同”。
- **改写旧报告里的 `dropped`**：`output/` 下的旧报告不动。

## 6. 风险

- 真被删、但删得不多（比值在 0.7～0.8 之间）的情况会漏报。目前没有见过这样的数据。
- 门槛两边的数据只有 0.65 对 0.78，间隔不大。估算偏差更大的请求（例如目标和项目说明几乎全是中文）仍可能落到 0.7 以下，再出误报。
- 新旧报告的状态口径不同：门槛改了以后，新报告里 0.7～0.8 的调用记成 `plain`，旧报告记成 `dropped`。`bench/compare.py` 比较新旧报告时可能因为“状态种类不同”发警告，这个警告是对的，不改。

## 7. 依赖关系

不依赖其他未做的改动。和 D-115、D-119（回答外壳、回声）无关，那两项照旧。

## 8. 要用户定的

1. **门槛怎么改**：推荐把 `DROPPED_BELOW` 改成 0.7（3.1 节）。另一个选择是保持 0.8，但只有第一次调用之后还持续偏低才算丢弃（第 5 节第 1 条说了为什么不推荐）。
2. **要不要记隐藏令牌数**：推荐记（3.2 节），只记录，不参与判断和提示。
3. **轨迹查看器里显示“相差 N”**：推荐显示。
4. **谁来实施**：按 `CLAUDE.md` 默认由 Claude 实施；要交给 Gemini 或 Codex 请点名。

## 9. 实施记录（2026-12-13）

第 8 节四条按推荐定：门槛改成 0.7；记隐藏令牌数，只记录不参与判断；轨迹查看器显示“相差 N”；由 Claude 实施。

### 9.1 改了什么

- `app/agent/provider_state.py`：`DROPPED_BELOW = 0.7` 和依据注释；新函数 `hidden_tokens(reported, estimate)`；`summary()` 加可选参数 `hidden`，结果多 `hidden`、`hidden_median`。
- `app/agent/run_meter.py`：`provider_summary()` 按每次调用算隐藏令牌并传入。
- `app/agent/trace_view.py`：模型调用行在比值后面加“相差 ±N”。
- `bench/run_bench.py`：`usage_fields()` 每行加 `provider_hidden_median`。
- 测试都加在 `tests/test_provider_state.py`：分档用例改成 0.69 / 0.7 / 0.78；另加 5 个测试（今天数据回放不再报丢弃、真丢弃仍报；隐藏令牌和中位数；计量器端到端；轨迹查看的“相差”和重试时不显示；评测行字段和旧结果）。

### 9.2 和方案不一样的地方

- **测试放在一个文件里**：3.4 节写的是另在 `tests/test_trace.py`、`tests/test_bench_report.py` 各加一个断言。实际把轨迹查看和评测行的测试都放进了 `tests/test_provider_state.py`，那里已有同类测试（`_line`、`usage_fields`），另外两个文件没动。
- **重试时不显示“相差”**：方案没写。一次模型调用重试过时，事件里的 `prompt_tokens` 是几次请求的总和，减估算没有意义，所以只在 `provider_calls == 1` 时显示。
- **中位数取整方式**：偶数个时取中间两个的平均再截断（例如 2559.5 记为 2559）。

### 9.3 验证

- `tests/test_provider_state.py`、`tests/test_model_substitution.py`、`tests/test_trace.py`、`tests/test_bench_report.py`、`tests/test_bench_compare.py` 共 131 项通过。
- `init.ps1`（Windows）通过：2788 项通过、31 项跳过。
- 没有调用模型。2.1 节的回放用的是 2026-12-13 五次运行的审计记录（只读）。
