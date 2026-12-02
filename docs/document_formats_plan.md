# 更多文档格式：PDF、Word、网页（方案）

日期：2026-12-01。状态：**已实施**（D-111）。第 8 节七条按推荐定（用户 2026-12-01），包括在 `pyproject.toml` 加 `pypdf==6.18.0`。三阶段收尾计划第三阶段排序第 9 项（想法清单 2.2）。拟记为 D-111。

下面的现状按当前代码（`39ad522`）核实过。本文件没有加进 `docs/DOCUMENT_INDEX.md`，因为那个文件里有你自己没提交的改动。

## 1. 要解决什么

个人资料里最常见的是 PDF 和 Word。现在有两处限制：

- **知识库**只收 `.md`、`.txt`、`.py`、`.json`（`app/config.py` 的 `rag_supported_extensions`）。
- **网页附件**只收 UTF-8 文本：浏览器里用 `file.text()` 读，读出来有乱码就拒收（`app.js` 的 `addFiles`）。

要做到：

- PDF、Word（`.docx`）、网页（`.html`/`.htm`）能建进知识库；
- 引用能指到 PDF 的页码、Word 和网页的标题；
- 网页对话里也能附带这几种文件。

## 2. 现状

- **读文件**：`VectorIndexService._split` 一律 `read_text(encoding="utf-8-sig")`，再交给切块服务。
- **切块**：`DocumentSplitterService.split_document` 按后缀分派。
  - `.md` 按标题切，标题记进元数据 `h1`/`h2`/`h3`；
  - `.py`、`.json` 各有切法；
  - 其余按纯文本切。
- **引用位置**：上下文构建（`rag_context_builder.py:53-56`）把 `h1 > h2 > h3` 拼成 `heading`，引用核对（D-098）带着它走。现在没有页码字段。
- **依赖**：
  - **`pypdf` 6.18.0 已经装在 `.venv` 里**（BSD-3-Clause 许可），但 `pyproject.toml` 没有列它，也没有任何包依赖它，应该是以前手动装的。
  - Word 和网页**不需要新依赖**：`.docx` 是 zip 包里的 XML，用标准库 `zipfile` 和 `xml.etree` 就能读出段落和标题样式；网页用标准库 `html.parser`。
- **附件**：
  - 接口 `POST /api/sessions/{id}/attachments` 收 `{name, content}`，`content` 是文本，上限 100 万字（`MAX_ATTACHMENT_CHARS`）；
  - 存进对话归档的 `upload` 种类，模型用 `read_context_artifact` 读；
  - 请求体现在没有总大小限制。

## 3. 设计

### 3.1 文字提取层（第 8 节第 1、2 问）

新建 `app/services/document_text.py`，建库和附件共用。

- 统一出口：`extract(path_or_bytes, suffix) -> ExtractedText`。
- 返回内容：
  - 纯文字；
  - 一组“段落位置”（PDF 是每页的起止位置和页码，Word 和网页是标题层级）；
  - 提示（例如“第 3 页没有可提取的文字”）。

| 格式 | 怎么读 | 位置信息 |
|---|---|---|
| `.pdf` | `pypdf`，逐页 `extract_text()` | 页码 |
| `.docx` | 标准库读 `word/document.xml`：段落、表格按行拼成文字；样式 `Heading 1`～`3`（以及中文版的“标题 1”～“3”）转成 `#`～`###` | 标题，转成 Markdown 后走现有的 Markdown 切法 |
| `.html`/`.htm` | 标准库 `html.parser`：去掉 `script`、`style`、`noscript`；`h1`～`h3` 转成 `#`～`###`；段落和换行保留；编码先看 `<meta charset>`，没有就按 UTF-8 | 同上 |

切块：

- PDF 按页切，每页内部再按现有纯文本切法切小；每块元数据加 `page`（从 1 开始）。
- Word 和网页提取成 Markdown 文本后，直接用现有的 Markdown 切法，标题自然进 `h1`～`h3`。
- `_source`、`_extension`、`_file_name` 照旧。

引用：

- 上下文构建在有 `page` 时，在 `heading` 后面加“第 N 页”（没有标题时就只写“第 N 页”）。
- `[ref:n]` 块的行格式不变，D-098 的引用解析不用改。

### 3.2 安全界限

这些文件可能来自别人，要防“打开就把内存撑爆”的文件。

- 单个文件不超过 **20 MB**；PDF 不超过 **1000 页**；
- `.docx` 里 `word/document.xml` 解压后不超过 **50 MB**（防压缩包炸弹），XML 不解析外部实体；
- 提取出的文字超过 **200 万字**就截断，并在提示里说明；
- 超限、加密的 PDF、损坏的文件，都按“读取或切块失败”处理：建库时这一个文件失败，其他照常；
- 日志只写类型名（D-033）。

### 3.3 没有文字的 PDF（第 8 节第 3 问）

扫描版 PDF 只有图片，没有文字层。第一版**不做文字识别**。

- 整份 PDF 一个字都提不出来时，建库报失败：“这个 PDF 没有可提取的文字（可能是扫描件），目前不支持文字识别。”
- 只是部分页没有文字时照常建库，预演里列出提示。

### 3.4 知识库

- `rag_supported_extensions` 默认值加上 `.pdf`、`.docx`、`.html`、`.htm`。这个值用户可以在 `.env` 里覆盖，覆盖了就以用户的为准。
- `VectorIndexService._split` 按后缀选择用提取层还是照旧读文本。
- 网页知识库面板（D-110）和命令行的预演、块数、字数都自然覆盖新格式，不用另改。
- 已建过库的旧来源不受影响。

### 3.5 网页附件（第 8 节第 4 问）

- 前端遇到 `.pdf`、`.docx`、`.html`、`.htm` 时，不在浏览器里读文字，而是把文件内容按 base64 发给新接口 `POST /api/sessions/{id}/attachments/file`，请求体是 `{name, data}`。
- 服务端：
  - 解码后检查不超过 20 MB；
  - 在后台线程里提取文字，套用同样的界限；
  - 提取结果作为文本附件存进归档。附件名保持原名，元数据里记 `format: pdf`。
  - 提取结果超过 100 万字时拒收，说明原因。
- 存进去的是**提取出的文字**，不保存原文件。
- 别的格式照旧：前端按 UTF-8 文本读。
- 提示文字：“PDF 里没有可提取的文字（可能是扫描件）”等，和建库共用。

### 3.6 依赖（第 8 节第 1 问）

- `pyproject.toml` 加一行 `"pypdf==6.18.0"`，和本机已装的版本相同，**不需要下载或安装**。
- 不加别的依赖。

### 3.7 要改的文件

- 新增 `app/services/document_text.py`；
- `app/services/document_splitter_service.py`：PDF 按页切、带 `page`；
- `app/services/vector_index_service.py`：按后缀选择读法；
- `app/services/rag_context_builder.py`：有 `page` 时写进 `heading`；
- `app/config.py`：扩展名默认值；
- `.env.example`：说明新的默认值；
- `app/api/app.py`：附件文件接口和大小检查；
- `app/services/rag_agent_service.py`：附件文件的保存，复用 `save_attachment` 的路径；
- `app/api/static/app.js`：附件分流；
- `pyproject.toml`：`pypdf==6.18.0`；
- 新增 `tests/test_document_formats.py`。

## 4. 测试（全部确定性，不连 Milvus、不调模型）

- **样本文件都由测试在运行时生成**，不往仓库里放二进制文件：
  - PDF 由测试手写一个两三页、带文字的最小文件（直接拼 PDF 对象和内容流，`pypdf` 没有画文字的接口），再用 `pypdf` 读回来；
  - `.docx` 用标准库 `zipfile` 拼一个最小的合法包，含标题样式、段落和表格；
  - HTML 直接写字符串。
- **PDF**：
  - 逐页文字和页码正确；
  - 某页没有文字时给出提示；
  - 全文没有文字时报对应失败；
  - 超过页数、加密、损坏时各自报失败，不崩溃。
- **Word**：标题转成 `#`～`###`；中文样式名也认；表格按行拼接；解压超限时报失败；外部实体不被解析。
- **网页**：去掉脚本和样式；标题转换；`<meta charset>` 起作用。
- **切块**：PDF 块带 `page`；Word 和网页块带 `h1`～`h3`；块大小上限照旧生效。
- **上下文构建**：有页码时 `heading` 带“第 N 页”；引用解析（D-098）照旧通过。
- **建库**：预演对新格式给出块数；一个坏文件不影响其他文件。
- **附件接口**：超过 20 MB 拒收；提取后超过 100 万字拒收；提取结果存成文本附件；不支持的后缀拒收；令牌照旧生效。
- **前端**：静态检查和 `node --check`。
- 现有测试全部照旧通过，断言不改。

## 5. 不做的

- 扫描件的文字识别（OCR）。
- `.doc`（旧版 Word）、`.pptx`、`.xlsx`、`.epub`。
- 抓取网址；这里的“网页”只指本地保存的 `.html` 文件。
- 让智能体用文件系统工具直接读 PDF（文件系统服务照旧只读文本）。
- 保存附件原文件、在页面上预览 PDF。

## 6. 风险

- PDF 的文字提取质量取决于文件本身：多栏排版、表格、公式可能顺序错乱。这一点只能如实接受，第一版不做版面分析。
- `pypdf` 解析恶意文件时可能很慢。界限能挡住大部分情况，但挡不住所有情况，单个文件慢只影响那一个文件。
- 改了扩展名默认值以后，以前建库时被跳过的 PDF 和 Word 会出现在预演里。只预演不写入；带 `--prune` 时也不会删它们，因为它们不算过时来源。

## 7. 验证

- 离线：新测试加上 `init.ps1`；黄金对照文件不变；`data/`、`output/` 没有新文件。
- 内置浏览器：本机临时后端，附带一个测试生成的小 PDF 和 `.docx`，看附件被接收；知识库面板对含 PDF 的临时目录预演（Milvus 不开，只切块，不花钱）。不发消息，不调用模型。
- 真实建库和问答：要开 Milvus，调用嵌入接口和主模型，需要你另外同意；也可以留给你平时用时顺便看。

## 8. 要用户定的

1. **依赖**：推荐**在 `pyproject.toml` 里加 `pypdf==6.18.0`**。它已经装在本机，不用下载；Word 和网页用标准库，不加别的依赖。
2. **格式**：推荐**这次做 `.pdf`、`.docx`、`.html`/`.htm`**。
3. **扫描件**：推荐**不做文字识别**，没有文字的 PDF 如实提示。
4. **附件**：推荐**网页附件也支持这几种格式**，服务端提取后按文字附件保存，不保存原文件。
5. **界限**：推荐按 3.2 节：20 MB、1000 页、解压 50 MB、200 万字。
6. **验证**：推荐离线测试，加内置浏览器（只看附件接收和预演）；真实建库问答留给你，或者等你另外同意后我试一次。
7. **实施**：推荐照旧由 Gemini（Antigravity 命令行，`gemini-4-neon-medium`）实施，Claude 写说明并核对，结束前清理无关文件并前台跑 `init.ps1`。记录新开 **D-111**。

## 9. 实施记录

日期：2026-12-01。已按方案与实施说明完成离线实现与测试：

- **提取层**：新增 `app/services/document_text.py`，实现 `.pdf`（`pypdf==6.18.0`）、`.docx`（标准库 `zipfile` + `xml.etree.ElementTree`，禁止 `<!DOCTYPE`/`<!ENTITY`，校验解压上限）、`.html`/`.htm`（标准库 `html.parser`，支持 `<meta charset>` 与 BOM）统一提取，并落实 20 MB、1000 页、50 MB XML、200 万字截断（含 PDF 页同步截断）与 D-033 异常类型日志。
- **切块、建库与引用**：
  - `app/services/document_splitter_service.py` 新增 `split_extracted` 并抽取 `_apply_chunk_byte_limit` 共用；PDF 块带 1 起始 `page`，Word/HTML 复用 Markdown 标题切块，现有格式行为不变。
  - `app/services/vector_index_service.py` 按后缀分派提取层，并新增 `count_chunks_with_notes`。
  - `app/services/knowledge_builder.py` 的 `_count_file` 与 `preview` 支持新格式字数统计与每文件 `notes` 提示。
  - `app/services/rag_context_builder.py` 在存在 `page` 时将 `第 N 页` 拼入 `heading_path`，`[ref:n]` 四行格式不变。
  - `app/config.py` 默认 `rag_supported_extensions` 加入 `.pdf`、`.docx`、`.html`、`.htm`；`.env.example` 补充 JSON 数组覆盖说明；`pyproject.toml` 按字母顺序加入 `pypdf==6.18.0`。
- **网页附件与前端**：
  - `app/services/rag_agent_service.py` 新增 `save_attachment_file`，后台线程提取文本并写入归档（带 `format` 和 `notes`）。
  - `app/api/app.py` 新增 `POST /api/sessions/{session_id}/attachments/file`，校验 20 MB（413）、base64、后缀、提取失败与 100 万字上限，复用鉴权与归档开关检查。
  - `app/api/static/app.js` 的 `addFiles` 按后缀分流（`arrayBuffer` 分块转 base64 调新接口，并在有提示时 `toast` 首条），`renderKnowledgePreview` 在文件清单中展示 `notes`。
- **测试**：新增 `tests/test_document_formats.py`（16 项离线测试，运行时在内存/`tmp_path` 生成样本，不向仓库新增二进制文件），并通过全量 `init.ps1` 验证。
- Claude 核对（2026-12-01），**改了一处**：建库和预演遇到提取失败时，原本只显示“读取或切块失败，DocumentTextError”，方案 3.3 说的“可能是扫描件”之类的原因看不到。现在 `knowledge_builder._failure` 在异常链里找到 `DocumentTextError` 时，显示“读取或切块失败：”加它的固定中文说明（只是提取层写死的文字，不含文档内容）。旧格式不会产生这种错误，命令行原有输出不变。`tests/test_document_formats.py` 补了预演和命令行预演各一条断言。
- 其余逐行看过，没有改动：`pypdf` 在提取时才导入；`.docx` 先看压缩包里登记的大小，再限量读取，含 `<!DOCTYPE`/`<!ENTITY` 的直接拒绝；网页去掉脚本和样式；PDF 块带 `page`，引用的 `heading` 末尾加“第 N 页”，`[ref:n]` 块格式不变；附件接口先查 base64 长度再解码；`pyproject.toml` 只加了 `pypdf==6.18.0`，没有安装任何东西。
- 自己重跑 `init.ps1`：2579 passed、28 skipped（基线 2563，新增 16 个）；`tests/fixtures/`、`data/`、`output/`、你没提交的文件都没有变化；仓库里没有新增二进制文件。
- 内置浏览器检查（本机临时后端，临时目录和令牌，Milvus 没开，没有确认写入，没有调用嵌入或模型，测完关闭并删除临时目录；样本文件由测试里的生成函数现做）：对话框附带 PDF、Word 都被接收，PDF 的空白页给出提示，没有文字的 PDF 被拒并说明“可能是扫描件”；知识库面板对含这三个文件的目录预演，得到 3 个文件、3 块，文件清单带页提示和失败原因。
- 没验证：真实建库后检索和引用里的页码（要开 Milvus、调用嵌入和主模型），以及真实世界里排版复杂的 PDF。
- 浏览器测试（2026-12-01，Antigravity 桌面端按 `docs/web_browser_test_plan.md` 在独立工作树 `bf1e1e0` 上测，本机临时后端和临时数据，没发消息、没调用模型，测完已清理）：
  - D1～D8 全部通过：PDF、Word、网页都被接收并显示字符数，PDF 空白页有提示；扫描件、超过 20 MB 的 PDF、二进制文件被拒并说明原因；附满 5 个后“附件”按钮变灰，第 6 个被拒；移除后按钮恢复。C4 文件清单里扫描件 PDF 的失败原因和页提示也正确。
  - 附件里的网页正文开头会带上 `<title>` 文字（测试页标题是“t”），`<script>` 内容没有带进来，符合方案。
