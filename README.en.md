<p align="left">
  <img src="assets/logo.png" width="64" height="64" alt="agent-chat-bridge" />
</p>

# agent-chat-bridge

[简体中文](README.md) · **English**

A local macOS bridge connecting **Antigravity**, **Codex**, **Claude Code**, and **Google Gemini Web (`gemini.google.com`)** in the background.

- **Use separate quotas together**: Gemini Web and Antigravity have independent quotas; the bundled `gemini-mcp/` brings Gemini Web into your local repo and connects all four sides bidirectionally.
- **Recommended split**: **Antigravity** for primary coding · **Gemini Web (Neon recommended)** for research, Markdown, and secondary coding · **Codex** for independent code review.
- **Safe & compliant**: Uses only official extension points & CLIs (Google Custom Connectors OAuth 2.1, Antigravity [Sidecars](https://antigravity.google/docs/sidecars), Codex/Claude CLIs). **No browser automation, no UI/mouse scripting, no private DB writes** (follow each platform's ToS).

## Quick Start

```sh
# 1. Install (pure Python stdlib for local 3-way bridge)
git clone https://github.com/ledondev520/agent-chat-bridge.git
cd agent-chat-bridge && chmod +x bridge.py
mkdir -p ~/.local/bin && ln -sf "$PWD/bridge.py" ~/.local/bin/agent-chat-bridge

# 2. Create config.json with your session UUIDs and verify
cp config.example.json config.json && chmod 600 config.json && agent-chat-bridge doctor
```

<details>
<summary>Find session UUIDs & optional Antigravity Sidecar (only needed to push replies back to AGY)</summary>

```sh
sqlite3 -readonly ~/.codex/state_5.sqlite "SELECT id, COALESCE(NULLIF(name, ''), title) FROM threads WHERE archived=0 ORDER BY updated_at DESC LIMIT 10;"
ls -lt ~/.gemini/antigravity/brain | head -n 10          # Antigravity
ls -lt ~/.claude/projects/*/*.jsonl | head -n 10         # Claude Code
```

Create `~/.gemini/config/sidecars/agent-chat-bridge/sidecar.json`, enable `"agent-chat-bridge": { "enabled": true }` in `~/.gemini/config/config.json`, and restart Antigravity:

```json
{"display_name":"Agent Chat Bridge","command":"/usr/bin/python3","args":["-B","/path/to/agent-chat-bridge/ag_sidecar.py"],"restart_policy":"on-failure"}
```

</details>

### Connect Google Gemini Web (optional, Node.js >= 22.19)

```sh
tailscale funnel --bg 7676                                       # or expose via cloudflared
agent-chat-bridge gemini-web setup --public-url https://<your-host>
agent-chat-bridge gemini-web serve
```

Open [gemini.google.com/customize/connectors](https://gemini.google.com/customize/connectors) → **+ Custom** → `https://<your-host>/mcp` (leave Client ID/Secret empty).
> **Web approval reminder**: Approve OAuth with `ownerToken` from `~/.devspace/auth.json`; mention **`@Gemini Workspace`** in chat. First-time send/write calls (e.g., `Bridge send`) require manual Allow clicks (you can switch `Bridge send` / `Bridge wait` to **"Always allow"** in connector settings for smooth multi-round reviews). Offline replies persist in `receipts/web-inbox/` with a macOS notification and auto-attach on the next tool call.

## Common Commands

```sh
agent-chat-bridge send --to codex --wait --message 'Please review commit xxx'                         # Wait for reply
agent-chat-bridge send --to codex --from-side antigravity --from-chat <AG_UUID> --message '...'       # Async push
agent-chat-bridge send --to gemini-web --chat <CHANNEL_UUID> --from-chat <CODEX_UUID> --message '...' # Reply to web
agent-chat-bridge read --side codex --last 4 && agent-chat-bridge receipt <MESSAGE_UUID>              # Read / receipt
```

> **Agent rule snippet** (`AGENTS.md` / `GEMINI.md` / `CLAUDE.md`): Use `agent-chat-bridge` for handoffs (`--wait` for sync `waitStatus == "replied"`, or `--from-side`/`--from-chat` for async push); reply to `[reply-to:gemini-web:<UUID>]` via `send --to gemini-web --chat <UUID>`; no auto-ACKs.

## Companion Tool

- **[MiTok](https://github.com/ledondev520/hajimi_tok)**: Local, read-only AntiGravity token & quota dashboard (zero proxy, zero upload, multi-account aggregation) — pairs naturally with this bridge to track your quota.

---

macOS · Python 3.11+ (Node 22.19+ for `gemini-web`) · 16 KiB limit · Tests `python3 -m unittest` / `cd gemini-mcp && npm test` · [MIT](LICENSE) (`gemini-mcp/` builds on [Gemini Space](https://github.com/cunninghamcard-bit/gemini-space) / [@waishnav/devspace](https://github.com/Waishnav/devspace), see [gemini-mcp/LICENSE](gemini-mcp/LICENSE)).
