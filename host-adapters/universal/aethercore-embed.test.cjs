const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");

test("preview cursor rejects replay but permits non-content sequence gaps and incomplete terminal", () => {
  const fixture = createFixture();
  const instance = new fixture.AetherCoreEmbed({ assistantPreview: { enabled: true, autoHideMs: 0 } });
  instance.isWorkbenchMessage = () => true;
  const received = [];
  instance.queueAssistantPreview = (preview) => received.push(preview);
  const send = (seq, status) => instance.handleWorkbenchMessage({ data: { source: "aethercore-workbench", type: "aethercore:assistant-preview",
    payload: { session_id: "s", message_id: "m", content_id: "p", run_id: "r", attempt_id: "a", seq, content: "192.0.2.10", status } } });
  send(2, "streaming");
  send(2, "streaming");
  send(1, "streaming");
  send(9, "incomplete");
  assert.deepEqual(received.map((preview) => preview.seq), [2, 9]);
  assert.equal(received[1].status, "incomplete");
  assert.equal(received[1].content, "192.0.2.10");
  instance.destroy();
});

function createStorage() {
  const values = new Map();
  return {
    getItem(key) {
      return values.has(key) ? values.get(key) : null;
    },
    setItem(key, value) {
      values.set(key, String(value));
    },
    removeItem(key) {
      values.delete(key);
    },
  };
}

function createFixture() {
  const visibleClasses = new Set();
  const preview = {
    classList: {
      add(value) {
        visibleClasses.add(value);
      },
      remove(value) {
        visibleClasses.delete(value);
      },
    },
  };
  const textElement = { textContent: "" };
  const frameWindow = {};
  const frame = { src: "https://agent.example/workbench", contentWindow: frameWindow };
  const createClassElement = () => ({
    classList: { add() {}, remove() {} },
  });
  const elements = {
    ".ac-embed-preview": preview,
    ".ac-embed-preview__text": textElement,
    ".ac-embed-frame": frame,
    ".ac-embed-drawer": createClassElement(),
    ".ac-embed-modal": createClassElement(),
    ".ac-embed-bubble": createClassElement(),
  };
  const root = { querySelector: (selector) => elements[selector] || null, remove() {} };

  global.window = {
    crypto: global.crypto,
    localStorage: createStorage(),
    sessionStorage: createStorage(),
    location: { href: "https://host.example/page" },
    setTimeout,
    clearTimeout,
  };
  global.document = {
    activeElement: null,
    getElementById: () => root,
  };

  const adapterPath = path.join(__dirname, "aethercore-embed.js");
  delete require.cache[require.resolve(adapterPath)];
  require(adapterPath);
  return {
    AetherCoreEmbed: window.AetherCoreEmbed,
    frameWindow,
    textElement,
    visibleClasses,
  };
}

test("normalizes markdown and displays at most one current preview", () => {
  const fixture = createFixture();
  const instance = new fixture.AetherCoreEmbed({
    assistantPreview: { enabled: true, autoHideMs: 0 },
  });

  assert.equal(instance.showAssistantPreview("## 开始\n[查看](https://example.com) **任务**"), true);
  assert.equal(fixture.textElement.textContent, "开始 查看 任务");
  assert.equal(fixture.visibleClasses.has("is-visible"), true);

  instance.showAssistantPreview("最新正文");
  assert.equal(fixture.textElement.textContent, "最新正文");
  instance.destroy();
});

test("accepts preview events only from the mounted workbench frame", () => {
  const fixture = createFixture();
  const instance = new fixture.AetherCoreEmbed({ assistantPreview: { enabled: true } });

  assert.equal(
    instance.isWorkbenchMessage({ source: fixture.frameWindow, origin: "https://agent.example" }),
    true,
  );
  assert.equal(instance.isWorkbenchMessage({ source: {}, origin: "https://agent.example" }), false);
  assert.equal(
    instance.isWorkbenchMessage({ source: fixture.frameWindow, origin: "https://other.example" }),
    false,
  );
  instance.destroy();
});

test("tool refresh binds the original IDs and requires a version receipt", async () => {
  const fixture = createFixture();
  const instance = new fixture.AetherCoreEmbed({ refreshTools: true });
  instance.setLastSessionId("session-original");
  instance.setLastConversationId("conversation-original");
  const replies = [];
  instance._postToFrame = (message) => replies.push(message.payload);
  instance.fetchBind = async (request) => {
    assert.equal(request.body.session_id, "session-original");
    assert.equal(request.body.conversation_id, "conversation-original");
    assert.equal(request.body.tool_refresh_revision, 5);
    return { data: {
      session_id: "session-original",
      conversation_id: "conversation-original",
      tool_catalog_refresh: { revision: 6, added: 2, removed: 0, updated: 1 },
    } };
  };
  const request = { request_id: "refresh-one", session_id: "session-original", revision: 5 };
  await instance.refreshWorkbenchTools(request);
  assert.deepEqual(replies.pop(), { ...request, revision: 6, added: 2, removed: 0, updated: 1 });
  instance.fetchBind = async () => ({ data: { session_id: "other", conversation_id: "other" } });
  await instance.refreshWorkbenchTools(request);
  assert.match(replies.pop().error, /未确认/);
  assert.equal(instance.getLastSessionId(), "session-original");
  instance.destroy();
});

test("ignores reasoning and tool events and accepts assistant正文 events", () => {
  const fixture = createFixture();
  const instance = new fixture.AetherCoreEmbed({ assistantPreview: { enabled: true } });
  const received = [];
  instance.isWorkbenchMessage = () => true;
  instance.queueAssistantPreview = (payload) => received.push(payload);

  instance.handleWorkbenchMessage({ data: { source: "aethercore-workbench", type: "reasoning_delta" } });
  instance.handleWorkbenchMessage({ data: { source: "aethercore-workbench", type: "tool_started" } });
  assert.deepEqual(received, []);

  instance.handleWorkbenchMessage({
    data: {
      source: "aethercore-workbench",
      type: "aethercore:assistant-preview",
      payload: {
        session_id: "session-1",
        message_id: "message-1",
        content_id: "content-1",
        content: "正在处理",
        status: "streaming",
      },
    },
  });
  assert.equal(received.length, 1);
  assert.equal(received[0].content, "正在处理");
  assert.equal(received[0].status, "streaming");
  instance.destroy();
});

test("forwards run and tool lifecycle events to host hooks", () => {
  const fixture = createFixture();
  const runEvents = [];
  const toolEvents = [];
  const instance = new fixture.AetherCoreEmbed({
    autoBind: false,
    onRunStatus: (payload) => runEvents.push(payload),
    onToolStatus: (payload) => toolEvents.push(payload),
  });
  instance.isWorkbenchMessage = () => true;

  instance.handleWorkbenchMessage({
    data: {
      source: "aethercore-workbench",
      type: "aethercore:run-status",
      payload: { session_id: "session-1", run_id: "run-1", active: true },
    },
  });
  instance.handleWorkbenchMessage({
    data: {
      source: "aethercore-workbench",
      type: "aethercore:tool-status",
      payload: { session_id: "session-1", run_id: "run-1", status: "started" },
    },
  });

  assert.deepEqual(runEvents, [{ session_id: "session-1", run_id: "run-1", active: true }]);
  assert.deepEqual(toolEvents, [{ session_id: "session-1", run_id: "run-1", status: "started" }]);
  instance.destroy();
});

test("uses the configured first-delay range and defers while editing", () => {
  const fixture = createFixture();
  const instance = new fixture.AetherCoreEmbed({
    assistantPreview: { enabled: true, proactive: { enabled: true } },
  });
  const delays = [];
  instance.scheduleProactivePreview = (delay) => delays.push(delay);

  const originalRandom = Math.random;
  Math.random = () => 0;
  try {
    instance.scheduleInitialProactivePreview();
    assert.equal(delays.shift(), 30000);

    document.activeElement = { tagName: "INPUT", isContentEditable: false };
    instance.tryShowProactivePreview();
    assert.equal(delays.shift(), 15000);
    assert.equal(instance.isProactiveSuppressed(), false);
  } finally {
    Math.random = originalRandom;
    instance.destroy();
  }
});

test("records one-to-four-hour cooldown after a proactive prompt", () => {
  const fixture = createFixture();
  const instance = new fixture.AetherCoreEmbed({
    assistantPreview: {
      enabled: true,
      autoHideMs: 0,
      proactive: { enabled: true, messages: ["来问我"] },
    },
  });
  const before = Date.now();
  const originalRandom = Math.random;
  Math.random = () => 0;
  try {
    instance.tryShowProactivePreview();
    assert.equal(instance.isProactiveSuppressed(), true);
    const nextAt = instance.getNextProactiveAt();
    assert.ok(nextAt >= before + 60 * 60 * 1000);
    assert.ok(nextAt <= Date.now() + 60 * 60 * 1000);
  } finally {
    Math.random = originalRandom;
    instance.destroy();
  }
});

test("retains assistant正文 received while open and presents it after close", () => {
  const fixture = createFixture();
  const instance = new fixture.AetherCoreEmbed({
    autoBind: false,
    assistantPreview: { enabled: true, autoHideMs: 0, showLatestOnClose: true },
  });

  instance.open();
  assert.equal(
    instance.showAssistantPreview("窗口内收到的最新正文", { kind: "assistant" }),
    false,
  );
  assert.equal(fixture.visibleClasses.has("is-visible"), false);

  instance.close();
  assert.equal(fixture.textElement.textContent, "窗口内收到的最新正文");
  assert.equal(fixture.visibleClasses.has("is-visible"), true);
  instance.destroy();
});

test("opening the workbench defers but does not consume a proactive prompt", () => {
  const fixture = createFixture();
  const instance = new fixture.AetherCoreEmbed({
    autoBind: false,
    assistantPreview: { enabled: true, proactive: { enabled: true } },
  });
  const delays = [];
  instance.scheduleProactivePreview = (delay) => delays.push(delay);

  const originalRandom = Math.random;
  Math.random = () => 0;
  try {
    instance.open();
    assert.equal(instance.isProactiveSuppressed(), false);
    instance.tryShowProactivePreview();
    assert.equal(delays.shift(), 15000);
    assert.equal(instance.isProactiveSuppressed(), false);
  } finally {
    Math.random = originalRandom;
    instance.destroy();
  }
});

test("only the active workbench frame at the configured origin can signal readiness", () => {
  const fixture = createFixture();
  const instance = new fixture.AetherCoreEmbed({});
  const received = [];
  instance.companion = { message: (...args) => received.push(args) };
  const event = {
    source: fixture.frameWindow,
    origin: "https://agent.example",
    data: { source: "aethercore-workbench", type: "aethercore:ready", payload: { session_id: "s" } },
  };
  instance.handleWorkbenchMessage({ ...event, origin: "https://other.example" });
  instance.handleWorkbenchMessage({ ...event, origin: "" });
  instance.handleWorkbenchMessage({ ...event, source: {} });
  instance.handleWorkbenchMessage(event);
  assert.deepEqual(received, [["aethercore:ready", { session_id: "s" }]]);
  instance.destroy();
});
