# 数据分析回答里的 `/tmp/out` 链接（方案）

2026-12-11 写，同日实施（D-117）；用户对第 7 节三条“按推荐定”。来源：[答案外壳方案](answer_envelope_plan.md) 实施记录里 2026-12-09 真实模型复测的“新发现的小问题”，以及 [数据分析方案](data_analysis_plan.md) 末尾同一条。交接“可以接着做的事”第 1 项。

只改一句工具说明和一项测试，不改代码逻辑，不调用模型，不加依赖。

## 1. 要解决什么

- `run_analysis` 让模型把产物写到容器内的 `/tmp/out`，宿主再把文件收进归档，显示在回答下方（网页）或用 `--save-outputs` 存盘（命令行）。
- 2026-12-09 真实测试里，模型在回答正文里用 Markdown 链到 `/tmp/out/monthly_sales.png` 之类的路径。这些路径只在已销毁的容器里存在，用户点不开；文件本身是由宿主显示的，链接纯属多余，还会让人以为文件丢了。

## 2. 现状（已核实）

- `app/tools/analysis_tool.py:200-208`：`AnalysisTool.definition` 的说明文字里有“write files to /tmp/out to hand them back”，没有任何一句告诉模型“回答里别写这个路径”。
- 仓库里 `/tmp/out` 只出现在 `app/tools/sandbox/analysis_wrapper.py`（容器内取文件）、上面这处说明、和 `tests/test_data_analysis.py:635,640`（测试里的示例代码）。
- 工具说明属于请求里发给模型的工具定义；没有黄金对照文件覆盖 `run_analysis` 的说明（待实施时用 `grep` 再核对 `tests/fixtures`，若有则一并说明）。

## 3. 改动

### 3.1 `app/tools/analysis_tool.py`

在 `definition` 说明里“`write files to /tmp/out to hand them back (...)`”之后加一句（英文，和现有说明风格一致）：

> `The host attaches saved files below your answer, so do not link to or mention /tmp/out paths in the answer; refer to files by name only.`

其余文字、参数、`effect='read'` 都不动。

### 3.2 `tests/test_data_analysis.py`

新增一项确定性测试：取 `AnalysisTool(...).definition.description`，断言同时含 `/tmp/out`（写入说明还在）和“不要链接”这句的关键片段（例如 `do not link`）。这样以后有人改说明时不会无意把这句删掉。构造 `AnalysisTool` 的方式照该文件已有的写法（假沙箱、假归档）。

### 3.3 记录

- `docs/data_analysis_plan.md` 末尾“真实模型验证”一条后补一行：本项方案是 `docs/analysis_output_link_plan.md`，实施后的复测结果待用户授权。
- `docs/DECISIONS.md` 新增 D-117（一句话：说明里禁止链接容器路径，宿主负责附文件）。
- `docs/PROJECT_HANDOVER.md` 加一行。
- 不动 `docs/DOCUMENT_INDEX.md`（用户 2026-12-10 说先不加）。

## 4. 不做的

- **不在宿主侧改写回答**（比如自动删掉或替换 `/tmp/out` 链接）：会改动最终输出契约，容易误伤正常文字，也违背“宿主不改模型回答内容”的现有做法。先靠说明，看复测效果。
- 不改 `analysis_wrapper.py`、系统提示或其它工具说明。

## 5. 风险

- 只靠说明，模型仍可能偶尔写出链接；说明不是硬保证。缓解：复测时看回答里还有没有 `/tmp/out`，仍有再考虑宿主侧处理（另写方案）。
- 工具说明变长约一句话，请求多约 30 个令牌，可以忽略。

## 6. 验证

- 云端：`PYTHONDONTWRITEBYTECODE=1 python -B -m pytest -q -p no:cacheprovider --basetemp /tmp/aletheia-pytest`，预期除 4 项 Windows 专用失败外全过，新增 1 项。
- 未验证（需要本机 Docker 和用户授权的真实模型）：模型是否真的不再写链接。实施后明确标成未验证。

## 7. 要用户定的

1. 说明那句的措辞是否按上面的写（英文，“按文件名称呼”）？推荐：按上面写。
2. 要不要现在就备一个宿主侧兜底（改写或删除 `/tmp/out` 链接）？推荐：不要，先看说明的效果。
3. D-117 和总交接的记录是否随本项一起改？推荐：是。

## 8. 实施记录（2026-12-11）

- 改动：`app/tools/analysis_tool.py`（说明加一句）、`tests/test_data_analysis.py`（新增 `test_definition_tells_model_not_to_link_container_paths`）、`docs/data_analysis_plan.md`、`docs/DECISIONS.md`（D-117）、`docs/PROJECT_HANDOVER.md`。
- 由云端 Claude 实施，提交在 `claude/tmp-out-link-plan` 分支（`1e56891`），云端缺依赖没跑全部测试。
- 本机核对（2026-12-11，Claude）：改动只有这 6 个文件，都是 LF；`tests/fixtures` 里没有这段说明；在临时工作树里跑全部测试 2695 项通过、32 项跳过（比 `main` 多跳过的是 `tests/test_env_isolation.py`，临时工作树没有 `.env`），新测试通过。随后快进合进 `main`。
- 没有真实模型验证：模型是否真的不再写 `/tmp/out` 链接，要用户同意后用真实模型复测；仍出现再另写宿主侧方案。
