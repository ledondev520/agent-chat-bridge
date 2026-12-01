<p align="left">
  <img src="assets/logo.png" width="64" height="64" alt="agent-chat-bridge" />
</p>

# agent-chat-bridge

**简体中文** · [English](README.en.md)

让同一台 Mac 上的 **Antigravity**、**Codex**、**Claude Code** 与 **网页版 Google Gemini（`gemini.google.com`）** 后台互通协作的本机桥。

- **独立额度拉满**：网页版 Gemini 与 Antigravity 额度独立，内置 `gemini-mcp/` 把网页额度直接拉进本地仓库并打通四端。
- **推荐分工**：**Antigravity** 主开发 · **Gemini Web（推荐 Neon）** 调研 / Markdown / 次开发 · **Codex** 独立 Code Review。
- **自动升级与安全合规**：Git 克隆安装后默认每 6 小时后台静默检查并 `git pull --ff-only`（有本地改动或分叉自动跳过，绝不覆盖配置与未提交修改），`gemini-mcp/` 变更时自动重编并在空闲时优雅热重启 `gemini-web serve`；也支持手动 `agent-chat-bridge update [--check]` 或 `"auto_update": false` 关闭。全程仅走各端官方扩展与 CLI（Google Custom Connectors OAuth 2.1、Antigravity [Sidecars](https://antigravity.google/docs/sidecars)、Codex/Claude CLI）；**无网页自动化、无模拟键鼠、不写应用私有库**（请在合法账号与授权范围内遵守各平台条款）。

## 快速上手（直接让你的 Agent 帮你配）

复制下面这段话，直接发给你正在用的 **Codex / Antigravity / Claude Code**：

```text
请克隆 https://github.com/ledondev520/agent-chat-bridge 并阅读 README.md 中的「Agent 自动配置指引」，帮我在本机安装并配好 agent-chat-bridge（只接入我已安装的端，先跑通 doctor；如我需要连网页版 Gemini，也一并帮我配好 HTTPS 隧道与 gemini-web，并把需要我手动在网页端点击授权的步骤列出来）。
```

> **需你本人手动点一次的步骤**：仅在接入网页版 Gemini 时，需在浏览器输入 `ownerToken` 批准 OAuth，以及对话中 `@Gemini Workspace` 首次调用工具时点同意（可在连接器详情页按需将 `Bridge send` / `Bridge wait` 设为「始终允许」）。

<details>
<summary>展开：Agent 自动配置指引 · 手动步骤 · 常用命令</summary>

### Agent 自动配置指引（按顺序执行，保留用户既有配置）

1. **安装 CLI（本机三端纯 Python 零依赖）**
   ```sh
   git clone https://github.com/ledondev520/agent-chat-bridge.git ~/.local/share/agent-chat-bridge
   cd ~/.local/share/agent-chat-bridge && chmod +x bridge.py
   mkdir -p ~/.local/bin && ln -sf "$PWD/bridge.py" ~/.local/bin/agent-chat-bridge
   ```
2. **只读发现已有会话 UUID，写入 `config.json`（`chmod 600`）并自检**
   ```sh
   sqlite3 -readonly ~/.codex/state_5.sqlite "SELECT id, COALESCE(NULLIF(name, ''), title) FROM threads WHERE archived=0 ORDER BY updated_at DESC LIMIT 10;"
   ls -lt ~/.gemini/antigravity/brain | head -n 10          # Antigravity
   ls -lt ~/.claude/projects/*/*.jsonl | head -n 10         # Claude Code
   ```
   只填用户实际使用的端（多个活跃会话时先向用户确认）；单向 `--wait` 模式无需填 `antigravity`；多审池可配 `codex_review_chats`（桥自动拉起 Codex 后台队列）。写完后运行 `agent-chat-bridge doctor` 验证。
3. **（可选）启用 Antigravity 反向推送 Sidecar**
   新建 `~/.gemini/config/sidecars/agent-chat-bridge/sidecar.json`，并在 `~/.gemini/config/config.json` 保留既有字段、合并开启 `"sidecars": { "agent-chat-bridge": { "enabled": true } }`，提示用户重启 Antigravity：
   ```json
   {"display_name":"Agent Chat Bridge","command":"/usr/bin/python3","args":["-B","/Users/<YOU>/.local/share/agent-chat-bridge/ag_sidecar.py"],"restart_policy":"on-failure"}
   ```
4. **（可选）接入网页版 Google Gemini（需 Node.js >= 22.19）**
   帮用户确认公网 HTTPS 隧道（`tailscale funnel --bg 7676` 或 `cloudflared`），然后执行：
   ```sh
   agent-chat-bridge gemini-web setup --public-url https://<隧道域名>
   agent-chat-bridge gemini-web doctor
   agent-chat-bridge gemini-web serve
   ```
   完成后向用户交付手动步骤：打开 [gemini.google.com/customize/connectors](https://gemini.google.com/customize/connectors) → **+ Custom** → 填 `https://<隧道域名>/mcp`（Client ID/Secret 留空）→ 用 `~/.devspace/auth.json` 的 `ownerToken` 批准 → 对话中 `@Gemini Workspace`，首次调用 `Bridge send` 点击同意（可按需设为「始终允许」）。多窗口并行时按任务名区分 `channel`（如 `repo-taskA`），未绑定窗口仅收到非破坏性未读提醒，绝不截胡其他窗口回信；回合外回信落盘 `receipts/web-inbox/` 并弹 macOS 通知。
5. **（征得同意后）向 `AGENTS.md` / `GEMINI.md` / `CLAUDE.md` 追加两行协作规则**
   ```markdown
   - 跨端互发用 `agent-chat-bridge`（单向 `--wait` 核对 `waitStatus == "replied"`，双向附 `--from-side`/`--from-chat`；Gemini Web 优先用 MCP `bridge_send` / `bridge_wait` 并按任务设置独立 `channel`）。
   - 收到 `[reply-to:gemini-web:<UUID>]` 用 `send --to gemini-web --chat <UUID> --from-chat <自身UUID>` 回传；不自动回 ACK。
   ```

### 常用命令

连通性测试、探活和普通消息照常投递，不占新单的 CR 轮转位置。新首审用 `--review` 且省略 `--chat`，按各席「队列条数＋在审轮数」选人，同负载从上次业务分单的下一席开始。定向复审带原主审 `--chat`；新消息若点名已退役席、明确要求回原主审且没有同席接班映射，桥提示使用该席现地址，保留原送审内容。池内业务分单回执的 `reviewLoadAtDispatch` 可回查分单当时三席的队列与在审状态。

```sh
agent-chat-bridge send --to codex --wait --message '请审查提交 xxx'
agent-chat-bridge send --to codex --from-side antigravity --from-chat <AG_UUID> --message '...'
agent-chat-bridge send --to gemini-web --chat <CHANNEL_UUID> --from-chat <CODEX_UUID> --message '...'
agent-chat-bridge read --side codex --last 4 && agent-chat-bridge receipt <消息UUID>
agent-chat-bridge update --check   # 手动检查更新；去掉 --check 立即升级（默认每 6 小时后台自动升级）
```

</details>

## 同系列工具

- **[MiTok](https://github.com/ledondev520/hajimi_tok)**：纯本地只读 AntiGravity Token 消耗与配额监控看板（零上传、多账号归并），搭配本桥掌控额度更省心。

---

macOS · Python 3.11+（`gemini-web` 需 Node 22.19+） · 单条 16 KiB 上限 · 测试 `python3 -m unittest` / `cd gemini-mcp && npm test` · [MIT](LICENSE)（内置 `gemini-mcp/` 基于 [Gemini Space](https://github.com/cunninghamcard-bit/gemini-space) / [@waishnav/devspace](https://github.com/Waishnav/devspace)，见 [gemini-mcp/LICENSE](gemini-mcp/LICENSE)）。
