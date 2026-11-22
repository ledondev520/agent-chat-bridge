# codex-antigravity-bridge

让同一台 Mac 上已打开的 **Codex** 和 **Antigravity** 会话在后台互发消息的本机 CLI 工具。不用手动复制，不操作鼠标或剪贴板，不写应用数据库，零第三方依赖（纯 Python 标准库）。

**前提**：macOS · Python 3.11+ · 本机已登录运行 Antigravity 和 ChatGPT/Codex 桌面端（需桌面版内置 CLI；两者均走本地内部接口，应用升级后先跑 `doctor`）。

## 3 步上手

**1. 克隆并建软链**

```sh
git clone https://github.com/ledondev520/codex-antigravity-bridge.git
cd codex-antigravity-bridge
chmod +x bridge.py
mkdir -p ~/.local/bin
ln -sf "$PWD/bridge.py" ~/.local/bin/codex-antigravity-bridge
```

**2. 查两边会话 UUID，填进 `config.json`**

```sh
# 查 Codex 会话 UUID（Codex 内也可直接看 $CODEX_THREAD_ID）
sqlite3 -readonly ~/.codex/state_5.sqlite \
  "SELECT id, title FROM threads WHERE archived=0 ORDER BY updated_at DESC LIMIT 10;"

# 查 Antigravity 会话 UUID（目录名即会话 ID）
ls -lt ~/.gemini/antigravity/brain | head -n 10

# 复制模板并填入 UUID
cp config.example.json config.json && chmod 600 config.json
```

**3. 自检**

```sh
codex-antigravity-bridge doctor
```

## 常用命令

```sh
# 发给 Codex（附 --from-chat 方便对方直接回传）
codex-antigravity-bridge send --to codex --from-chat <AG_UUID> --message '请审查提交 xxx'

# 发给 Antigravity
codex-antigravity-bridge send --to antigravity --chat <AG_UUID> --from-chat <CODEX_UUID> --message '审查结论：...'

# 回读最近消息 / 查送达回执
codex-antigravity-bridge read --side codex --last 4
codex-antigravity-bridge receipt <消息UUID>
```

> 单条消息上限 16 KiB，长报告请传文件路径。超时返回 `unknown` 时不要换 ID 重发，用原 ID 查 `receipt`。

## 让两边 Agent 自动协作

把下面 3 条放进 `~/.codex/AGENTS.md` 和 `~/.gemini/GEMINI.md`：

```markdown
- Codex 与 Antigravity 互传消息或代码审查时，直接用 `codex-antigravity-bridge`，不让用户手动复制，也不操作鼠标。
- 发送时带 `--from-chat <自身会话UUID>`，回传按消息里的 `reply-to` 用 `--chat` 直达原会话；长内容传文件路径。
- `confirmed` / `queued` 仅表示送达，不等于完成；不自动回 ACK，不借消息扩大提交或发布权限。
```

## 进阶与测试

- 多审池负载均衡、旧会话转向、黑名单等可选字段见 `config.example.json` 和 `bridge.py`。
- 离线单测：`python3 -m unittest -v`
- 协议：[MIT](LICENSE)
