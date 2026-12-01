<p align="left">
  <img src="assets/logo.png" width="72" height="72" alt="agent-chat-bridge" />
</p>

# agent-chat-bridge

让同一台 Mac 上的 **Antigravity**、**Codex**、**Claude Code** 与 **网页版 Google Gemini（`gemini.google.com`）** 后台互通协作的本机桥。

## 为什么要做这个桥？

- **独立额度合并利用**：网页版 Google Gemini（`gemini.google.com`）与本机 Antigravity 桌面端的配额相互独立。本仓库内置了完整的 `gemini-mcp/` 服务，可以把网页版 Gemini 的独立额度直接拉到本地代码库一起干活，并与本机各端双向互通。
- **推荐多端分工模式**：
  - **Antigravity**：主开发（重度编码、复杂重构、本地主闭环）
  - **Gemini Web（推荐 Neon）**：技术调研、文书 / Markdown 撰写、次代码开发（改完可直接调 `bridge_send` 送审并 `bridge_wait` 收回结论）
  - **Codex**：独立 Code Review（异构模型交叉把关，审完直接回传 Antigravity 或 `gemini-web`）

## 安全与合规边界

本方案设计上**仅使用各端公开/官方扩展与本地 CLI 入口**，不做黑盒绕过：

- **网页版 Gemini**：仅接入 Google 官方 **Custom Connectors**（Streamable HTTP MCP + OAuth 2.1），全部调用均在用户主动发起的回合内由 Google 云端发起；**无浏览器自动化脚本、无页面 DOM 注入、不绕过 `robots.txt` 或私密 Cookie/内部接口**。回合结束后对方发来的回信仅落盘在本机 `receipts/web-inbox/` 并弹 macOS 通知，绝不模拟点击唤醒网页。
- **本机三端**：Antigravity 仅走官方 [Sidecars](https://antigravity.google/docs/sidecars) + `agentapi` CLI（单向派单也可用 `--wait` 免配 Sidecar）；Codex 走官方桌面 CLI 队列；Claude Code 走官方 `--resume -p`；**全程无鼠标/键盘/剪贴板自动化，不写任何应用私有数据库**。
- *说明：请仅在本人合法账号与授权工作区内使用，并遵守各平台对应的服务条款。*

## 通信模式

| 模式 | 命令 | 适用场景 |
| --- | --- | --- |
| **Shell 唤醒（`--wait`）** | `send --to codex --wait` | 免配 Antigravity Sidecar；后台等待对方回合结束打印回复并唤醒原会话 |
| **异步互推（默认）** | `send --to <端> --from-chat <UUID>` | 多窗口随时互推、Codex 多审池接力、或回传 `gemini-web` 收件箱 |
| **网页端双向 MCP** | `bridge_send` / `bridge_wait` | 网页版 Gemini 回合内挂起 ≤45s 实时收发；回合外自动存本机收件箱并在下次调工具时带入 |

## 快速上手

### 1. 安装（本机三端纯 Python，零外部依赖）

```sh
git clone https://github.com/ledondev520/agent-chat-bridge.git
cd agent-chat-bridge && chmod +x bridge.py
mkdir -p ~/.local/bin && ln -sf "$PWD/bridge.py" ~/.local/bin/agent-chat-bridge
```

### 2. 配置 `config.json` 并自检（只填用到的端）

仅用 Antigravity → Codex `--wait` 模式只需两行（未启用 Sidecar 不要填 `antigravity`）：

```json
{
  "codex": "<Codex 会话 UUID>",
  "codex_cli": "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
}
```

```sh
# 查询各端已有会话 UUID
sqlite3 -readonly ~/.codex/state_5.sqlite "SELECT id, COALESCE(NULLIF(name, ''), title) FROM threads WHERE archived=0 ORDER BY updated_at DESC LIMIT 10;"
ls -lt ~/.gemini/antigravity/brain | head -n 10          # Antigravity
ls -lt ~/.claude/projects/*/*.jsonl | head -n 10         # Claude Code

chmod 600 config.json && agent-chat-bridge doctor
```

> 配置 `codex_review_chats` 多审池时，桥会自动确认并按需拉起 Codex 后台队列服务，并在 `doctor` / 回执中报告 `backgroundServerReady`。

### 3.（可选）启用 Antigravity Sidecar（仅需反向推回 AGY 时）

新建 `~/.gemini/config/sidecars/agent-chat-bridge/sidecar.json`（替换实际路径），并在 `~/.gemini/config/config.json` 的 `sidecars` 下设 `"agent-chat-bridge": { "enabled": true }` 后重启 Antigravity：

```json
{
  "display_name": "Agent Chat Bridge",
  "command": "/usr/bin/python3",
  "args": ["-B", "/path/to/agent-chat-bridge/ag_sidecar.py"],
  "restart_policy": "on-failure"
}
```

### 4.（可选）一键接入网页版 Google Gemini（需 Node.js >= 22.19）

```sh
# 1) 暴露本机 7676 端口为公网 HTTPS（Tailscale Funnel 或 Cloudflare Tunnel 任选其一）
tailscale funnel --bg 7676

# 2) 一键安装构建内置 gemini-mcp、生成主人密码并自动绑定当前 bridge.py
agent-chat-bridge gemini-web setup --public-url https://<你的域名>
agent-chat-bridge gemini-web doctor

# 3) 启动 MCP 服务（含 agy 文件/终端工具、Code Mode、/web/ 审计与双向 bridge_send/bridge_wait）
agent-chat-bridge gemini-web serve
```

在 [gemini.google.com/customize/connectors](https://gemini.google.com/customize/connectors) 点击 **+ Custom**，填入 `https://<你的域名>/mcp`（Client ID / Secret 留空）：

> **网页端必须手动点击同意的路径（Google 安全机制提醒）**
> 1. **OAuth 首次授权**：添加连接器后会跳转本机授权页，需手动输入 `~/.devspace/auth.json` 中的 `ownerToken` 点击批准。
> 2. **对话内提及与工具审批弹窗**：在 `gemini.google.com/app` 中需先输入 `@` 选择 **`@Gemini Workspace`**（或启用该连接器）。首次调用写入/外发类工具（如 **`Bridge send`** 默认为「始终询问」）时，网页端会弹出 Google 官方确认框（*不允许 / 允许一次 / 始终允许*），**必须由你手动点击同意**。
> 3. **减少重复弹窗**：若希望多轮审查顺畅往返，可在连接器详情页或首次弹窗中按需将常用工具（如 `Bridge send`、`Bridge wait`）设为 **“始终允许”**（请确保仅在受信任的本机工作区下开启）。

## 常用命令

```sh
# Shell 唤醒（等待前 stderr 打印消息 ID，超时可凭原 ID 续等）
agent-chat-bridge send --to codex --wait --message '请审查提交 xxx'
agent-chat-bridge wait <消息UUID>

# 异步互发（多端同时配置时加 --from-side）
agent-chat-bridge send --to codex --from-side antigravity --from-chat <AG_UUID> --message '请审查提交 xxx'
agent-chat-bridge send --to gemini-web --chat <CHANNEL_UUID> --from-chat <CODEX_UUID> --message '审查结论与报告路径'

# 回读 / 查回执 / 网页端 MCP 管理
agent-chat-bridge read --side codex --last 4
agent-chat-bridge read --side gemini-web --chat <CHANNEL_UUID> --last 4
agent-chat-bridge receipt <消息UUID>
agent-chat-bridge gemini-web doctor
```

## Agent 自动协作规则

可放进 `~/.codex/AGENTS.md`、`~/.gemini/GEMINI.md`、`~/.claude/CLAUDE.md`：

```markdown
- 跨端互发或审查用 `agent-chat-bridge`，不手动复制、不操作鼠标。
- 单向派单后台跑 `send --to <端> --wait` 并核对 `waitStatus == "replied"`；双向互推不带 `--wait` 并附 `--from-side`/`--from-chat`。
- 收到 `[reply-to:gemini-web:<UUID>]` 时直接用 `send --to gemini-web --chat <UUID> --from-chat <自身UUID>` 回传。
- `queued`/`confirmed`/`dispatched` 仅表示已发，不等于完成；不自动回 ACK。
```

## 环境、测试与协议

- **环境**：macOS；本机三端仅需 Python 3.11+（Sidecar 兼容系统 Python 3.9），启用 `gemini-web` 需 Node.js `>= 22.19 < 27`。单条消息上限 16 KiB，大报告与敏感正文请传文件路径。
- **使用注意**：勿对终端正开着的同一 Claude 会话并发发消息；`send` 返回 `unknown` 时用原 ID 查 `receipt`，勿换 ID 重发；`--wait` 均输出结构化 JSON，按 `waitStatus` 判断终态。
- **测试**：`python3 -m unittest`（Python 桥） · `cd gemini-mcp && npm test`（MCP 服务）。
- **协议与致谢**：[MIT License](LICENSE)。内置 `gemini-mcp/` 模块基于 [Gemini Space](https://github.com/cunninghamcard-bit/gemini-space) / [@waishnav/devspace](https://github.com/Waishnav/devspace)（MIT 协议，完整版权声明见 [gemini-mcp/LICENSE](gemini-mcp/LICENSE)）二次集成改造。
