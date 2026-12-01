<p align="left">
  <img src="assets/logo.png" width="72" height="72" alt="agent-chat-bridge" />
</p>

# agent-chat-bridge

**简体中文** · [English](README.en.md)

让同一台 Mac 上的 **Antigravity**、**Codex**、**Claude Code** 与 **网页版 Google Gemini（`gemini.google.com`）** 互通协作的本机桥。

## 为什么用？

- **独立额度拉满**：网页版 Gemini 与 Antigravity 额度相互独立，内置 `gemini-mcp/` 可直接把网页版额度接进本地代码库，并与本机三端双向互通。
- **推荐分工**：**Antigravity** 主开发 · **Gemini Web（推荐 Neon）** 调研 / Markdown / 次开发 · **Codex** 独立 Code Review。
- **安全合规**：全部走各端官方扩展与本地 CLI（Google Custom Connectors + OAuth 2.1 Streamable HTTP、Antigravity [Sidecars](https://antigravity.google/docs/sidecars)、Codex CLI、Claude `--resume`）；**无浏览器自动化、无模拟鼠标键盘、不写应用私有库**（请在本人合法账号与授权范围内遵守各平台条款）。

## 快速上手

### 1. 安装（本机三端纯 Python，零依赖）

```sh
git clone https://github.com/ledondev520/agent-chat-bridge.git
cd agent-chat-bridge && chmod +x bridge.py
mkdir -p ~/.local/bin && ln -sf "$PWD/bridge.py" ~/.local/bin/agent-chat-bridge
```

### 2. 配 `config.json` 并自检（只填用到的端）

```json
{
  "codex": "<Codex 会话 UUID>",
  "codex_cli": "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
}
```

```sh
# 查会话 UUID（Codex / Antigravity / Claude Code）
sqlite3 -readonly ~/.codex/state_5.sqlite "SELECT id, COALESCE(NULLIF(name, ''), title) FROM threads WHERE archived=0 ORDER BY updated_at DESC LIMIT 10;"
ls -lt ~/.gemini/antigravity/brain | head -n 10
ls -lt ~/.claude/projects/*/*.jsonl | head -n 10

chmod 600 config.json && agent-chat-bridge doctor
```

> 配 `codex_review_chats` 多审池时自动拉起 Codex 后台队列服务；仅用 `--wait` 单向唤醒无需配 Antigravity Sidecar。

### 3.（可选）启用 Antigravity Sidecar（仅反向推回 AGY 时）

在 `~/.gemini/config/sidecars/agent-chat-bridge/sidecar.json` 写入下方配置，并在 `~/.gemini/config/config.json` 开启 `"agent-chat-bridge": { "enabled": true }` 后重启 Antigravity：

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
tailscale funnel --bg 7676                                       # 或用 cloudflared 暴露 HTTPS
agent-chat-bridge gemini-web setup --public-url https://<你的域名>
agent-chat-bridge gemini-web serve
```

在 [gemini.google.com/customize/connectors](https://gemini.google.com/customize/connectors) 点 **+ Custom** 填入 `https://<你的域名>/mcp`（Client ID/Secret 留空）：

> **网页端首次授权提醒（Google 安全机制）**：连接时需手动输入 `~/.devspace/auth.json` 的 `ownerToken` 批准；对话中先输入 `@` 选择 **`@Gemini Workspace`**。首次调用外发/写操作工具（如 `Bridge send` 默认「始终询问」）会弹出确认框，需手动点击同意；如需多轮审查免反复弹窗，可在连接器详情页按需将 `Bridge send` / `Bridge wait` 设为 **“始终允许”**。回合外回信落盘在 `receipts/web-inbox/` 并弹 macOS 通知，下次调任意工具自动带入。

## 常用命令

```sh
agent-chat-bridge send --to codex --wait --message '请审查提交 xxx'                                  # 同步等待回复
agent-chat-bridge send --to codex --from-side antigravity --from-chat <AG_UUID> --message '...'     # 异步互推
agent-chat-bridge send --to gemini-web --chat <CHANNEL_UUID> --from-chat <CODEX_UUID> --message '...' # 回传网页端
agent-chat-bridge read --side codex --last 4 && agent-chat-bridge receipt <消息UUID>
agent-chat-bridge gemini-web doctor                                                                  # 检查 MCP 状态
```

**Agent 协作规则**（可放入 `AGENTS.md` / `GEMINI.md` / `CLAUDE.md`）：

```markdown
- 跨端互发用 `agent-chat-bridge`；单向派单用 `send --wait` 核对 `waitStatus == "replied"`，双向互推附 `--from-side`/`--from-chat`。
- 收到 `[reply-to:gemini-web:<UUID>]` 用 `send --to gemini-web --chat <UUID> --from-chat <自身UUID>` 回传；不自动回 ACK。
```

---

macOS · Python 3.11+（`gemini-web` 需 Node 22.19+） · 单条上限 16 KiB · 测试：`python3 -m unittest` / `cd gemini-mcp && npm test` · [MIT](LICENSE)（内置 `gemini-mcp/` 基于 [Gemini Space](https://github.com/cunninghamcard-bit/gemini-space) / [@waishnav/devspace](https://github.com/Waishnav/devspace)，版权见 [gemini-mcp/LICENSE](gemini-mcp/LICENSE)）。
