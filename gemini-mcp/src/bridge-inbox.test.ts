import assert from "node:assert/strict";
import { appendFile, chmod, mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test, { type TestContext } from "node:test";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import { BridgeInbox, bridgeToolDefinitions, channelNameToUuid } from "./bridge-inbox.js";
import type { ServerConfig } from "./config.js";
import { SingleUserOAuthProvider } from "./oauth-provider.js";
import { createServer } from "./server.js";

test("channelNameToUuid is deterministic and bridge tool schemas are Gemini-clean", () => {
  const a = channelNameToUuid("arch0421bu");
  const b = channelNameToUuid("ARCH0421BU");
  assert.equal(a.uuid, b.uuid);
  assert.match(a.uuid, /^[a-f0-9]{8}-[a-f0-9]{4}-5[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/);
  assert.equal(a.label, "Gemini Web (arch0421bu)");

  const explicit = "11111111-2222-4333-8444-555555555555";
  assert.equal(channelNameToUuid(explicit).uuid, explicit);

  const defs = bridgeToolDefinitions(45_000);
  assert.deepEqual(defs.map((d) => d.name), ["bridge_send", "bridge_wait"]);
  for (const def of defs) {
    assert.equal("$schema" in def.inputSchema, false);
    assert.equal("additionalProperties" in def.inputSchema, false);
    assert.equal(def.inputSchema.type, "object");
  }
});

test("end-to-end bidirectional MCP bridge_send, bridge_wait, turn-reply fallback, cursor persistence, and idle piggyback", async (t: TestContext) => {
  const root = await mkdtemp(join(tmpdir(), "devspace-bridge-inbox-e2e-"));
  t.after(() => rm(root, { recursive: true, force: true }));

  const stateDir = join(root, "state");
  const inboxDir = join(root, "web-inbox");
  const workspace = join(root, "workspace");
  const agyHome = join(root, "agy-home");
  await mkdir(workspace, { recursive: true });
  await mkdir(inboxDir, { recursive: true });

  const sampleFile = join(workspace, "note.txt");
  await writeFile(sampleFile, "hello from workspace\n", "utf8");

  const capturedArgsPath = join(root, "bridge-calls.jsonl");
  const fakeBridgePath = join(root, "fake-agent-chat-bridge");
  await writeFile(
    fakeBridgePath,
    `#!/usr/bin/env node
const fs = require("node:fs");
const args = process.argv.slice(2);
fs.appendFileSync(${JSON.stringify(capturedArgsPath)}, JSON.stringify(args) + "\\n");

function argValue(flag) {
  const idx = args.indexOf(flag);
  return idx >= 0 && idx + 1 < args.length ? args[idx + 1] : undefined;
}

if (args[0] === "send") {
  const id = argValue("--id");
  const to = argValue("--to");
  const fromChat = argValue("--from-chat");
  console.log(JSON.stringify({
    id,
    to,
    chat: "22222222-2222-4222-8222-222222222222",
    chatName: "Codex Reviewer 1",
    status: "queued",
    replyTo: { side: argValue("--from-side"), chat: fromChat },
  }));
  process.exit(0);
}

if (args[0] === "wait") {
  const id = args[1];
  if (id === "33333333-3333-4333-8333-333333333333") {
    setTimeout(() => {
      console.log(JSON.stringify({
        id,
        to: "codex",
        chat: "22222222-2222-4222-8222-222222222222",
        chatName: "Codex Reviewer 1",
        waitStatus: "replied",
        reply: "Direct turn reply without web-inbox send",
      }));
      process.exit(0);
    }, 150);
  } else {
    setTimeout(() => {
      console.log(JSON.stringify({ id, waitStatus: "timeout" }));
      process.exit(0);
    }, 4000);
  }
}
`,
    "utf8",
  );
  await chmod(fakeBridgePath, 0o755);

  const probe = (await import("node:http")).createServer();
  await new Promise<void>((r) => probe.listen(0, "127.0.0.1", () => r()));
  const port = (probe.address() as AddressInfo).port;
  await new Promise<void>((r) => probe.close(() => r()));

  const baseUrl = `http://127.0.0.1:${port}`;
  const ownerToken = "test-owner-password-at-least-16-chars";
  const serverConfig: ServerConfig = {
    configDir: root,
    stateDir,
    host: "127.0.0.1",
    port,
    listenPort: port,
    publicBaseUrl: baseUrl,
    allowedHosts: ["127.0.0.1", "localhost"],
    oauth: {
      ownerToken,
      accessTokenTtlSeconds: 3600,
      refreshTokenTtlSeconds: 86400,
      refreshTokenGraceSeconds: 300,
      scopes: ["devspace"],
      allowedResourceUrls: [],
      allowedRedirectHosts: ["localhost", "127.0.0.1"],
    },
    agy: {
      bin: "/nonexistent/agy",
      workspace,
      agyHome,
      modelId: "gemini-3.1-pro-preview",
      wireProtocol: "genai",
      holdMs: 3_000,
      callTimeoutMs: 15_000,
      maxTurnsPerSession: 80,
      sessionIdleTtlMs: 600_000,
      exposedTools: ["read_file", "write_file", "edit_file", "run_command", "manage_task"],
    },
    skills: { enabled: false, paths: [] },
    codeMode: { enabled: false },
    ui: { enabled: false },
    activity: { enabled: true, maxCalls: 100 },
    logging: {
      level: "error",
      format: "json",
      requests: false,
      assets: false,
      toolCalls: false,
      shellCommands: false,
      trustProxy: false,
    },
  };

  const mcpUrl = new URL("/mcp", baseUrl);
  const seedProvider = new SingleUserOAuthProvider(serverConfig.oauth, mcpUrl, stateDir);
  const oauthClient = await seedProvider.clientsStore.registerClient!({
    redirect_uris: ["http://127.0.0.1/callback"],
    client_name: "Bridge Inbox E2E",
  });
  seedProvider["codes"].set("seed-code", {
    clientId: oauthClient.client_id,
    params: {
      redirectUri: "http://127.0.0.1/callback",
      codeChallenge: "c",
      scopes: ["devspace"],
      resource: mcpUrl,
    },
    expiresAtMs: Date.now() + 60_000,
  });
  const tokens = await seedProvider.exchangeAuthorizationCode(
    oauthClient,
    "seed-code",
    undefined,
    "http://127.0.0.1/callback",
    mcpUrl,
  );
  const accessToken = tokens.access_token;
  seedProvider.close();

  const inbox = new BridgeInbox({
    stateDir,
    holdMs: serverConfig.agy.holdMs,
    bridgeBin: fakeBridgePath,
    inboxDir,
    notifyEnabled: false,
  });
  inbox.start();

  const running = await createServer(serverConfig, { bridgeInbox: inbox });
  const httpServer = running.app.listen(port, "127.0.0.1");
  await new Promise<void>((r) => httpServer.once("listening", () => r()));
  t.after(async () => {
    inbox.close();
    await new Promise<void>((r) => httpServer.close(() => r()));
    await running.close();
  });

  const transport = new StreamableHTTPClientTransport(new URL("/mcp", baseUrl), {
    requestInit: { headers: { Authorization: `Bearer ${accessToken}` } },
  });
  const client = new Client({ name: "gemini-web-test", version: "1.0.0" });
  await client.connect(transport);
  t.after(() => client.close());

  // 1. Instructions and tool list advertise bridge_send & bridge_wait
  assert.match(client.getInstructions() ?? "", /bridge_send/);
  const { tools } = await client.listTools();
  assert.ok(tools.some((tool) => tool.name === "bridge_send"));
  assert.ok(tools.some((tool) => tool.name === "bridge_wait"));

  // 2. bridge_send(wait: true) wakes up immediately when peer writes to web-inbox during hold
  const chUuid = channelNameToUuid("arch0421bu").uuid;
  const sendPromise = client.callTool({
    name: "bridge_send",
    arguments: {
      to: "codex",
      channel: "arch0421bu",
      review: true,
      message: "IMMEDIATE_INBOX_REPLY please review",
    },
  });
  await new Promise((r) => setTimeout(r, 150));
  await appendFile(
    join(inboxDir, `${chUuid}.jsonl`),
    JSON.stringify({
      id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
      ts: Date.now() / 1000,
      role: "user",
      fromSide: "codex",
      fromChat: "22222222-2222-4222-8222-222222222222",
      fromName: "Codex Reviewer 1",
      text: "[agent-bridge:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa] [reply-to:codex:22222222-2222-4222-8222-222222222222]\nLGTM from web-inbox",
    }) + "\n",
    "utf8",
  );
  const sendRes = await sendPromise;
  assert.equal(sendRes.isError, undefined);
  const sendPayload = JSON.parse((sendRes.content as Array<{ text: string }>)[0]!.text) as Record<string, unknown>;
  assert.equal(sendPayload.status, "replied");
  assert.equal(sendPayload.source, "web-inbox");
  const msgs1 = sendPayload.messages as Array<{ text: string; fromName: string }>;
  assert.equal(msgs1.length, 1);
  assert.match(msgs1[0]!.text, /LGTM from web-inbox/);
  assert.equal(msgs1[0]!.fromName, "Codex Reviewer 1");

  // channels.json was registered with readable name
  const channelsMap = JSON.parse(await readFile(join(inboxDir, "channels.json"), "utf8")) as Record<string, string>;
  assert.equal(channelsMap[chUuid], "Gemini Web (arch0421bu)");

  // 3. Cursor persisted — immediate non-blocking bridge_wait sees no duplicates
  const emptyRes = await client.callTool({
    name: "bridge_wait",
    arguments: { channel: "arch0421bu", wait_ms: 0 },
  });
  const emptyPayload = JSON.parse((emptyRes.content as Array<{ text: string }>)[0]!.text) as Record<string, unknown>;
  assert.equal(emptyPayload.status, "empty");
  assert.deepEqual(emptyPayload.messages, []);

  // 4. Turn-reply fallback works when peer responds only in its own turn without sending to web-inbox
  const turnRes = await client.callTool({
    name: "bridge_wait",
    arguments: {
      channel: "arch0421bu",
      message_id: "33333333-3333-4333-8333-333333333333",
      wait_ms: 2_000,
    },
  });
  const turnPayload = JSON.parse((turnRes.content as Array<{ text: string }>)[0]!.text) as Record<string, unknown>;
  assert.equal(turnPayload.status, "replied");
  assert.equal(turnPayload.source, "turn-reply");
  assert.equal(turnPayload.reply, "Direct turn reply without web-inbox send");

  // 5. Active bridge_wait is NOT stolen by concurrent read_file; offline reply IS piggybacked on idle read_file
  const waitPromise = client.callTool({
    name: "bridge_wait",
    arguments: { channel: "arch0421bu", wait_ms: 2_000 },
  });
  await new Promise((r) => setTimeout(r, 80));
  const concurrentRead = await client.callTool({
    name: "read_file",
    arguments: { Path: sampleFile },
  });
  assert.doesNotMatch((concurrentRead.content as Array<{ text: string }>)[0]!.text, /Bridge Inbox/);

  await appendFile(
    join(inboxDir, `${chUuid}.jsonl`),
    JSON.stringify({
      id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
      ts: Date.now() / 1000,
      role: "user",
      fromSide: "codex",
      fromChat: "22222222-2222-4222-8222-222222222222",
      fromName: "Codex Reviewer 1",
      text: "[agent-bridge:bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb]\nRound 2 reply for active waiter",
    }) + "\n",
    "utf8",
  );
  const waitRes = await waitPromise;
  const waitPayload = JSON.parse((waitRes.content as Array<{ text: string }>)[0]!.text) as Record<string, unknown>;
  assert.equal(waitPayload.status, "replied");
  assert.match((waitPayload.messages as Array<{ text: string }>)[0]!.text, /Round 2 reply for active waiter/);

  // Now no waiter is active -> append offline reply -> next read_file automatically surfaces it once
  await appendFile(
    join(inboxDir, `${chUuid}.jsonl`),
    JSON.stringify({
      id: "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
      ts: Date.now() / 1000,
      role: "user",
      fromSide: "codex",
      fromChat: "22222222-2222-4222-8222-222222222222",
      fromName: "Codex Reviewer 1",
      text: "[agent-bridge:cccccccc-cccc-4ccc-8ccc-cccccccccccc]\nOffline reply after turn ended",
    }) + "\n",
    "utf8",
  );
  const piggybackRead = await client.callTool({
    name: "read_file",
    arguments: { Path: sampleFile },
  });
  const piggybackText = (piggybackRead.content as Array<{ text: string }>)[0]!.text;
  assert.match(piggybackText, /hello from workspace/);
  assert.match(piggybackText, /Bridge Inbox/);
  assert.match(piggybackText, /Offline reply after turn ended/);

  // Cursor survives reopening a brand-new BridgeInbox instance (no redelivery after restart)
  const reopened = new BridgeInbox({
    stateDir,
    holdMs: 3_000,
    bridgeBin: fakeBridgePath,
    inboxDir,
    notifyEnabled: false,
  });
  t.after(() => reopened.close());
  assert.equal(reopened.drainIdleUnreadNotices(), "");

  // 6. Multi-window isolation: an unrelated MCP client (Session B) must NOT steal or advance
  //    the cursor for Session A's channel; it only gets a one-time non-destructive hint.
  const transportB = new StreamableHTTPClientTransport(new URL("/mcp", baseUrl), {
    requestInit: { headers: { Authorization: `Bearer ${accessToken}` } },
  });
  const clientB = new Client({ name: "gemini-web-other-tab", version: "1.0.0" });
  await clientB.connect(transportB);
  t.after(() => clientB.close());

  await appendFile(
    join(inboxDir, `${chUuid}.jsonl`),
    JSON.stringify({
      id: "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
      ts: Date.now() / 1000,
      role: "user",
      fromSide: "codex",
      fromChat: "22222222-2222-4222-8222-222222222222",
      fromName: "Codex Reviewer 1",
      text: "[agent-bridge:dddddddd-dddd-4ddd-8ddd-dddddddddddd]\nReply meant only for Window A",
    }) + "\n",
    "utf8",
  );

  // First read_file on unrelated Client B sees a non-destructive hint, NOT the body.
  const otherRead1 = await clientB.callTool({
    name: "read_file",
    arguments: { Path: sampleFile },
  });
  const otherText1 = (otherRead1.content as Array<{ text: string }>)[0]!.text;
  assert.match(otherText1, /Unread reply waiting in channel "arch0421bu"/);
  assert.doesNotMatch(otherText1, /Reply meant only for Window A/);

  // Second read_file on Client B does not spam the same hint again.
  const otherRead2 = await clientB.callTool({
    name: "read_file",
    arguments: { Path: sampleFile },
  });
  const otherText2 = (otherRead2.content as Array<{ text: string }>)[0]!.text;
  assert.doesNotMatch(otherText2, /Unread reply waiting/);

  // Original owner Client A still receives the untouched message cleanly via bridge_wait!
  const ownerWait = await client.callTool({
    name: "bridge_wait",
    arguments: { channel: "arch0421bu", wait_ms: 0 },
  });
  const ownerPayload = JSON.parse((ownerWait.content as Array<{ text: string }>)[0]!.text) as Record<string, unknown>;
  assert.equal(ownerPayload.status, "replied");
  assert.equal(ownerPayload.source, "web-inbox");
  assert.match((ownerPayload.messages as Array<{ text: string }>)[0]!.text, /Reply meant only for Window A/);

  // 7. run_command injects AGENT_CHAT_BRIDGE_DEFAULT_FROM_SIDE=gemini-web for shell fallback safety
  const envCheck = await clientB.callTool({
    name: "run_command",
    arguments: {
      CommandLine: "printf '%s' \"$AGENT_CHAT_BRIDGE_DEFAULT_FROM_SIDE\"",
      WaitMsBeforeAsync: 5000,
      toolSummary: "Check default bridge sender side env",
    },
  });
  assert.match((envCheck.content as Array<{ text: string }>)[0]!.text, /gemini-web/);

  // 8. Backlog overflow on Client A's bound channel recommends channel="arch0421bu" (never "*")
  //    so Client B's unrelated channel stays untouched.
  const otherChUuid = channelNameToUuid("other-tab").uuid;
  await appendFile(
    join(inboxDir, `${otherChUuid}.jsonl`),
    JSON.stringify({
      id: "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
      ts: Date.now() / 1000,
      role: "user",
      fromSide: "codex",
      fromChat: "22222222-2222-4222-8222-222222222222",
      fromName: "Codex Reviewer 1",
      text: "[agent-bridge:eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee]\nPrivate reply for other-tab",
    }) + "\n",
    "utf8",
  );
  for (let i = 1; i <= 6; i += 1) {
    await appendFile(
      join(inboxDir, `${chUuid}.jsonl`),
      JSON.stringify({
        id: `ffffffff-ffff-4fff-8fff-fffffffffff${i}`,
        ts: Date.now() / 1000 + i * 0.001,
        role: "user",
        fromSide: "codex",
        fromChat: "22222222-2222-4222-8222-222222222222",
        fromName: "Codex Reviewer 1",
        text: `[agent-bridge:ffffffff-ffff-4fff-8fff-fffffffffff${i}]\nBacklog item ${i}`,
      }) + "\n",
      "utf8",
    );
  }
  const overflowRead = await client.callTool({
    name: "read_file",
    arguments: { Path: sampleFile },
  });
  const overflowText = (overflowRead.content as Array<{ text: string }>)[0]!.text;
  assert.match(overflowText, /Backlog item 5/);
  assert.match(overflowText, /bridge_wait\(channel="arch0421bu", wait_ms=0\)/);
  assert.doesNotMatch(overflowText, /channel="\*"/);
  assert.doesNotMatch(overflowText, /Private reply for other-tab/);

  // Drain item 6 on Client A and confirm Client B still receives its private message cleanly.
  const restA = await client.callTool({
    name: "bridge_wait",
    arguments: { channel: "arch0421bu", wait_ms: 0 },
  });
  assert.match((restA.content as Array<{ text: string }>)[0]!.text, /Backlog item 6/);
  const inboxB = await clientB.callTool({
    name: "bridge_wait",
    arguments: { channel: "other-tab", wait_ms: 0 },
  });
  assert.match((inboxB.content as Array<{ text: string }>)[0]!.text, /Private reply for other-tab/);

  // Stateless idle hint dedupes without advancing the SQLite cursor.
  await appendFile(
    join(inboxDir, `${otherChUuid}.jsonl`),
    JSON.stringify({
      id: "99999999-9999-4999-8999-999999999999",
      ts: Date.now() / 1000,
      role: "user",
      fromSide: "codex",
      fromChat: "22222222-2222-4222-8222-222222222222",
      fromName: "Codex Reviewer 1",
      text: "[agent-bridge:99999999-9999-4999-8999-999999999999]\nStateless hint check",
    }) + "\n",
    "utf8",
  );
  assert.match(inbox.drainIdleUnreadNotices(), /Unread reply waiting/);
  assert.equal(inbox.drainIdleUnreadNotices(), "");
  const stillUnread = await clientB.callTool({
    name: "bridge_wait",
    arguments: { channel: "other-tab", wait_ms: 0 },
  });
  assert.match((stillUnread.content as Array<{ text: string }>)[0]!.text, /Stateless hint check/);

  // 9. /healthz reports idleForReload=false while a background run_command is running or uncollected,
  //    and flips back to true only after manage_task retrieves its result.
  const bgRun = await client.callTool({
    name: "run_command",
    arguments: {
      CommandLine: "sleep 0.8 && echo BG_DONE_OK",
      WaitMsBeforeAsync: 500,
      toolSummary: "Background command reload gate check",
    },
  });
  const bgText = (bgRun.content as Array<{ text: string }>)[0]!.text;
  const taskIdMatch = /task id:\s*([^\s]+)/i.exec(bgText);
  assert.ok(taskIdMatch?.[1], `expected background task id in: ${bgText}`);
  const bgTaskId = taskIdMatch[1];

  const healthRunning = await (await fetch(`${baseUrl}/healthz`)).json() as Record<string, unknown>;
  assert.equal(healthRunning.pid, process.pid);
  assert.equal(healthRunning.idleForReload, false);
  assert.ok(Number(healthRunning.runningTasks) >= 1);

  // Even after the command finishes (and even if its last stdout was 6 minutes earlier),
  // uncollected background output is protected from completion time until collected.
  await new Promise((r) => setTimeout(r, 1_100));
  for (const session of (running.bridge as unknown as { mcpSessions: Map<string, { tasksByStep: Map<number, { lastProgressMs: number }> }> }).mcpSessions.values()) {
    for (const task of session.tasksByStep.values()) {
      task.lastProgressMs = Date.now() - 6 * 60_000;
    }
  }
  const healthUncollected = await (await fetch(`${baseUrl}/healthz`)).json() as Record<string, unknown>;
  assert.equal(healthUncollected.idleForReload, false);

  const collected = await client.callTool({
    name: "manage_task",
    arguments: { Action: "status", TaskId: bgTaskId },
  });
  assert.match((collected.content as Array<{ text: string }>)[0]!.text, /BG_DONE_OK/);

  const healthIdle = await (await fetch(`${baseUrl}/healthz`)).json() as Record<string, unknown>;
  assert.equal(healthIdle.runningTasks, 0);
  assert.equal(healthIdle.idleForReload, true);
});

test("healthz idleForReload stays false while a Code Mode execute script is running or uncollected", async (t: TestContext) => {
  const root = await mkdtemp(join(tmpdir(), "devspace-codemode-healthz-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const stateDir = join(root, "state");
  const workspace = join(root, "workspace");
  const agyHome = join(root, "agy-home");
  await mkdir(workspace, { recursive: true });

  const probe = (await import("node:http")).createServer();
  await new Promise<void>((r) => probe.listen(0, "127.0.0.1", () => r()));
  const port = (probe.address() as AddressInfo).port;
  await new Promise<void>((r) => probe.close(() => r()));

  const baseUrl = `http://127.0.0.1:${port}`;
  const serverConfig: ServerConfig = {
    configDir: root,
    stateDir,
    host: "127.0.0.1",
    port,
    listenPort: port,
    publicBaseUrl: baseUrl,
    allowedHosts: ["127.0.0.1", "localhost"],
    oauth: {
      ownerToken: "test-owner-password-at-least-16-chars",
      accessTokenTtlSeconds: 3600,
      refreshTokenTtlSeconds: 86400,
      refreshTokenGraceSeconds: 300,
      scopes: ["devspace"],
      allowedResourceUrls: [],
      allowedRedirectHosts: ["localhost", "127.0.0.1"],
    },
    agy: {
      bin: "/nonexistent/agy",
      workspace,
      agyHome,
      modelId: "gemini-3.1-pro-preview",
      wireProtocol: "genai",
      holdMs: 3_000,
      callTimeoutMs: 15_000,
      maxTurnsPerSession: 80,
      sessionIdleTtlMs: 600_000,
      exposedTools: ["read_file", "run_command", "manage_task"],
    },
    skills: { enabled: false, paths: [] },
    codeMode: { enabled: true },
    ui: { enabled: false },
    activity: { enabled: false, maxCalls: 10 },
    logging: {
      level: "error",
      format: "json",
      requests: false,
      assets: false,
      toolCalls: false,
      shellCommands: false,
      trustProxy: false,
    },
  };

  const mcpUrl = new URL("/mcp", baseUrl);
  const seedProvider = new SingleUserOAuthProvider(serverConfig.oauth, mcpUrl, stateDir);
  const oauthClient = await seedProvider.clientsStore.registerClient!({
    redirect_uris: ["http://127.0.0.1/callback"],
    client_name: "CodeMode Healthz Test",
  });
  seedProvider["codes"].set("cm-code", {
    clientId: oauthClient.client_id,
    params: {
      redirectUri: "http://127.0.0.1/callback",
      codeChallenge: "c",
      scopes: ["devspace"],
      resource: mcpUrl,
    },
    expiresAtMs: Date.now() + 60_000,
  });
  const tokens = await seedProvider.exchangeAuthorizationCode(
    oauthClient,
    "cm-code",
    undefined,
    "http://127.0.0.1/callback",
    mcpUrl,
  );
  seedProvider.close();

  const running = await createServer(serverConfig, { bridgeInbox: false });
  const httpServer = running.app.listen(port, "127.0.0.1");
  await new Promise<void>((r) => httpServer.once("listening", () => r()));
  t.after(async () => {
    await new Promise<void>((r) => httpServer.close(() => r()));
    await running.close();
  });

  const transport = new StreamableHTTPClientTransport(mcpUrl, {
    requestInit: { headers: { Authorization: `Bearer ${tokens.access_token}` } },
  });
  const client = new Client({ name: "codemode-healthz", version: "1.0.0" });
  await client.connect(transport);
  t.after(() => client.close());

  const execRes = await client.callTool({
    name: "execute",
    arguments: { code: "await sleep(900); return 'CM_DONE';", yield_time_ms: 500 },
  });
  const snap = JSON.parse((execRes.content as Array<{ text: string }>)[0]!.text) as Record<string, unknown>;
  assert.equal(snap.status, "running");
  const execId = String(snap.execution_id);

  const healthRunning = await (await fetch(`${baseUrl}/healthz`)).json() as Record<string, unknown>;
  assert.equal(healthRunning.idleForReload, false);
  assert.equal(healthRunning.runningExecutions, 1);

  // Even 6 minutes after completion (still within the 10-min COMPLETED_TTL_MS claimable window),
  // uncollected result keeps idleForReload=false until polled.
  await new Promise((r) => setTimeout(r, 700));
  const origNow = Date.now;
  Date.now = () => origNow() + 6 * 60_000;
  try {
    const healthAt6Min = await (await fetch(`${baseUrl}/healthz`)).json() as Record<string, unknown>;
    assert.equal(healthAt6Min.idleForReload, false);
    assert.equal(healthAt6Min.runningExecutions, 1);
  } finally {
    Date.now = origNow;
  }

  const polled = await client.callTool({
    name: "poll_execution",
    arguments: { execution_id: execId, yield_time_ms: 1000 },
  });
  const doneSnap = JSON.parse((polled.content as Array<{ text: string }>)[0]!.text) as Record<string, unknown>;
  assert.equal(doneSnap.status, "completed");
  assert.equal(doneSnap.result, "CM_DONE");

  const healthIdle = await (await fetch(`${baseUrl}/healthz`)).json() as Record<string, unknown>;
  assert.equal(healthIdle.runningExecutions, 0);
  assert.equal(healthIdle.idleForReload, true);
});
