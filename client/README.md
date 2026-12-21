# Aletheia 桌面客户端

Go + Wails v3 外壳，Svelte + TypeScript 界面。方案见 [docs/desktop_client_plan.md](../docs/desktop_client_plan.md)，决策见 `docs/DECISIONS.md` 的 D-126。

现在完成了第二阶段（M1）：会话列表和搜索、对话、逐步显示运行过程、确认卡片、阻塞提问、停止、Markdown 回答、改动框、输出文件、执行记录、工作目录和项目说明、附件。人设、个人命令、长期记忆、知识库、定时任务和设置在 M2。

## 怎么工作

- **启动后端**：客户端用仓库的 `.venv/Scripts/python.exe` 运行 `python -m app.api --no-knowledge`，地址固定为 `127.0.0.1`，端口随机。
  - 能不能写文件由后端决定：`.env` 里设了 `MCP_FILESYSTEM_WRITE_ROOT` 就可以写。客户端每次启动时“写文件”开关都是关的，要在输入框下面手动打开，打开后有副作用的操作仍然会先弹确认卡片。
  - 每次启动随机生成访问令牌，用环境变量 `WEB_ACCESS_TOKEN` 传给后端，只存在内存里；`.env` 不用改。
  - 后端和它启动的子进程（文件系统 MCP 等）都放在一个 Windows 作业对象里。客户端不管怎么退出，包括被强行结束，后端都会跟着退出。
  - 后端输出写在 `%LOCALAPPDATA%\Aletheia\logs\backend.log`，超过 5 MB 时，旧日志改名为 `backend.log.1`。
- **普通请求**：页面请求相对路径 `/api/...`，Go 转发给后端，并加上令牌（`proxy.go`）。页面拿不到令牌，页面自己带的 `Authorization`、`Cookie` 都会被去掉。
- **事件流**：Windows 上，Wails 的资源服务会把回应攒齐了才交给页面，所以 `/api/runs/{id}/events` 不走转发（转发会返回 400）。事件流由 Go 读取（`stream.go`），再经 Wails 事件 `run:event`、`run:end` 逐条推给页面。页面用 `src/lib/api.ts` 的 `followRun` 订阅。

## 构建和运行

需要 Go 1.26 以上、Node.js、Wails 命令行（`go install github.com/wailsapp/wails/v3/cmd/wails3@v3.1.0`）。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File client/build.ps1
```

产出 `client/bin/Aletheia.exe`，双击即可。程序会从自己所在目录往上找仓库根目录（有 `app/api/__main__.py` 的那一级）。

可用的环境变量（都可以不设）：

| 变量 | 作用 |
|---|---|
| `ALETHEIA_REPO` | 仓库根目录 |
| `ALETHEIA_PYTHON` | 解释器路径 |
| `ALETHEIA_BACKEND_ARGS` | 替换后端参数（默认 `--no-knowledge`），例如 `--no-knowledge --write-root D:\work` |
| `ALETHEIA_CLIENT_LOG_DIR` | 日志目录 |

## 检查

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File client/check.ps1
```

内容：
- `go vet`；
- Go 单元测试：后端启动和关闭、代理、事件流；
- `svelte-check`；
- 前端单元测试（`vitest`）：Markdown 清洗、运行事件、提示文字是否和后端一致、格式化；
- 安全规则检查。

还有两个按需运行的检查：
- **真实后端**：会真的启动 `python -m app.api`，只请求 `/api/health` 和 `/api/sessions`，不调用模型。
  ```powershell
  $env:ALETHEIA_CLIENT_LIVE='1'; go test -count=1 -run TestLivePythonBackend ./...
  ```
- **自检**：用 `-tags probe` 构建一个带假后端的版本，打开窗口，在真实的 WebView2 里检查转发和逐条推送，再走一遍事先写好的对话（发消息、点确认卡片的“允许”、检查渲染出来的回答），然后打印结果，自动退出。
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File client/build.ps1 -Probe
  ```
- **只读自检**：加上 `-Live` 就改用真实后端，只读取会话列表，打开最新的一个会话，检查历史能不能渲染出来；不发消息，不调用模型。
  另外设了 `$env:ALETHEIA_CLIENT_PROBE_SEND`（要发的消息）时，会在新会话里真的发出去，这一步会调用模型，要用户同意才跑；`$env:ALETHEIA_CLIENT_PROBE_DIR` 是发之前先选的工作目录。确认卡片一律点“拒绝”。
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File client/build.ps1 -Probe -Live
  ```

## 安全规则（方案第 6 节）

- 只有 `src/lib/markdown.ts` 可以产生 HTML（`markdown-it` 关掉原始 HTML，再用 `DOMPurify` 按白名单清洗；链接只留 http 和 https，由 Go 用系统浏览器打开），而且必须先清洗；其他地方只插入文本。
- 不用 `localStorage`、`sessionStorage`、`eval`、`new Function`、`document.write`。
- 不加载任何外部资源，内容安全策略写在 `frontend/index.html`。
- 令牌不进页面。

`check.ps1` 会检查前三条，违反就失败。
