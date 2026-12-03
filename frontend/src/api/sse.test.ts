import { describe, expect, it, vi } from "vitest";
import { SseDecoder, consumeEventStream, consumeResumableRun, RunReplayExpiredError, RunStreamHttpError } from "./sse";

describe("SSE framing", () => {
  it("preserves multi-line JSON through every character boundary", () => {
    const input = ': heartbeat\r\ndata: {"type":"content_delta",\r\ndata: "text":"中文 192.0.2.10"}\r\n\r\n';
    for (let index = 0; index <= input.length; index++) {
      const decoder = new SseDecoder();
      expect([...decoder.feed(input.slice(0, index)), ...decoder.feed(input.slice(index), true)])
        .toEqual([{ type: "content_delta", text: "中文 192.0.2.10" }]);
    }
  });
  it("handles a final complete frame and rejects malformed data", () => {
    expect(new SseDecoder().feed('data: {"seq":1}', true)).toEqual([{ seq: 1 }]);
    expect(() => new SseDecoder().feed('data: {broken}\n\n')).toThrow();
  });
  it("accepts CR-only frame boundaries at every split", () => {
    const input = 'data: {"seq":1}\r\rdata: {"seq":2}\r\r';
    for (let index = 0; index <= input.length; index++) {
      const decoder = new SseDecoder();
      expect([...decoder.feed(input.slice(0, index)), ...decoder.feed(input.slice(index), true)]).toEqual([{ seq: 1 }, { seq: 2 }]);
    }
  });
});

const eventBody = (events: Record<string, unknown>[]) => new ReadableStream<Uint8Array>({ start(controller) {
  const text = events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join("");
  const bytes = new TextEncoder().encode(text);
  for (const byte of bytes) controller.enqueue(new Uint8Array([byte]));
  controller.close();
} });

describe("durable run replay", () => {
  it("starts a blocking response at the pause cursor and reconnects without stopping on a historical pause", async () => {
    const pause = { type: "completed", run_id: "run", seq: 807, payload: { subtype: "awaiting_user_input", historical_pause: true } };
    const resumed = { type: "run_status_changed", run_id: "run", seq: 808 };
    const resume = vi.fn(async (_runId: string, _cursor: number) => eventBody([
      pause, resumed, { type: "content_delta", run_id: "run", seq: 809 },
      { type: "completed", run_id: "run", seq: 810 },
    ]));
    const seen: number[] = [];
    await consumeResumableRun(eventBody([
      { type: "session_created", run_id: "run", payload: { resume_after_seq: 806 } }, pause, resumed,
    ]), resume, (event) => { if (typeof event.seq === "number") seen.push(event.seq); }, { retryDelayMs: 0 });
    expect(resume).toHaveBeenCalledTimes(1);
    expect(resume.mock.calls[0]).toEqual(["run", 808, expect.any(AbortSignal)]);
    expect(seen).toEqual([807, 808, 809, 810]);
  });

  it("accepts the first offset only on legacy answer POSTs and recognizes an old duplicate acknowledgment", async () => {
    const resume = vi.fn();
    const seen: number[] = [];
    await consumeResumableRun(eventBody([
      { type: "run_status_changed", run_id: "run", seq: 1502 },
      { type: "completed", run_id: "run", seq: 1503 },
    ]), resume, (event) => seen.push(event.seq as number), { allowInitialSequenceOffset: true });
    await consumeResumableRun(eventBody([{ type: "ask_resolved", payload: { resume_message: "" } }]),
      resume, () => {}, { allowInitialSequenceOffset: true });
    expect(seen).toEqual([1502, 1503]);
    expect(resume).not.toHaveBeenCalled();
  });

  it("does not start the reconnect window while an open run is quiet for more than two minutes", async () => {
    vi.useFakeTimers();
    try {
      const resume = vi.fn();
      const events = vi.fn();
      const body = new ReadableStream<Uint8Array>({ start(controller) {
        const encoder = new TextEncoder();
        controller.enqueue(encoder.encode('data: {"run_id":"r","seq":1,"type":"run_started"}\n\n'));
        setTimeout(() => controller.enqueue(encoder.encode(": heartbeat\n\n")), 60_000);
        setTimeout(() => {
          controller.enqueue(encoder.encode('data: {"run_id":"r","seq":2,"type":"completed"}\n\n'));
          controller.close();
        }, 130_000);
      } });
      const pending = consumeResumableRun(body, resume, events);
      await vi.advanceTimersByTimeAsync(130_000);
      await pending;
      expect(events).toHaveBeenCalledTimes(2);
      expect(resume).not.toHaveBeenCalled();
    } finally { vi.useRealTimers(); }
  });

  it("survives more than three unavailable subscriptions without duplicating events", async () => {
    let attempts = 0;
    const statuses: string[] = [];
    const seen: number[] = [];
    await consumeResumableRun(eventBody([{ run_id: "r", seq: 1 }]), async (runId, cursor) => {
      expect([runId, cursor]).toEqual(["r", 1]);
      if (++attempts <= 5) throw new RunStreamHttpError(503);
      return eventBody([{ run_id: "r", seq: 1 }, { run_id: "r", seq: 2, type: "completed" }]);
    }, (event) => { seen.push(event.seq as number); }, { retryDelayMs: 0, onTransportStatus: (state) => statuses.push(state) });
    expect(attempts).toBe(6);
    expect(seen).toEqual([1, 2]);
    expect(statuses).toEqual(["reconnecting", "connected"]);
  });
  it("retries the first subscription for a known run but stops on authorization errors", async () => {
    const resume = vi.fn().mockRejectedValueOnce(new RunStreamHttpError(503))
      .mockResolvedValueOnce(eventBody([{ run_id: "r", seq: 3, type: "completed" }]));
    await consumeResumableRun(undefined, resume, () => {}, { runId: "r", afterSeq: 2, retryDelayMs: 0 });
    expect(resume).toHaveBeenCalledTimes(2);
    const denied = vi.fn().mockRejectedValue(new RunStreamHttpError(401));
    await expect(consumeResumableRun(undefined, denied, () => {}, { runId: "r" })).rejects.toThrow("401");
    expect(denied).toHaveBeenCalledTimes(1);
  });
  it("bounds an outage by time and clears its reconnecting notice", async () => {
    vi.useFakeTimers();
    try {
      const statuses: string[] = [];
      const pending = consumeResumableRun(undefined, async () => { throw new Error("offline"); }, () => {},
        { runId: "r", retryWindowMs: 2000, retryDelayMs: 500, onTransportStatus: (state) => statuses.push(state) });
      const assertion = expect(pending).rejects.toThrow("offline");
      await vi.advanceTimersByTimeAsync(2500);
      await assertion;
      expect(statuses).toEqual(["reconnecting", "stopped"]);
    } finally { vi.useRealTimers(); }
  });
  it("keeps cancellation connected after a resumed response has opened", async () => {
    const abort = new AbortController();
    let opened!: () => void;
    const ready = new Promise<void>((resolve) => { opened = resolve; });
    const pending = consumeResumableRun(undefined, async (_id, _cursor, signal) => {
      return new ReadableStream<Uint8Array>({ start(controller) {
        signal?.addEventListener("abort", () => controller.error(new DOMException("Aborted", "AbortError")));
        opened();
      } });
    }, () => {}, { runId: "r", signal: abort.signal });
    await ready;
    abort.abort();
    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
  });
  it("stops at the durable terminal without waiting for HTTP EOF or replaying the tail", async () => {
    let cancelled = false;
    const body = new ReadableStream<Uint8Array>({ start(controller) {
      controller.enqueue(new TextEncoder().encode('data: {"run_id":"r","seq":1,"type":"completed"}\n\n'));
    }, cancel() { cancelled = true; } });
    const seen: unknown[] = [];
    await consumeResumableRun(body, async () => { throw new Error("terminal must not reconnect"); }, (event) => { seen.push(event.seq); });
    expect(seen).toEqual([1]);
    expect(cancelled).toBe(true);
  });
  it("decodes Chinese across every UTF-8 byte boundary", async () => {
    const events: Record<string, unknown>[] = [];
    await consumeEventStream(eventBody([{ text: "中文 192.0.2.10" }]), (event) => events.push(event));
    expect(events).toEqual([{ text: "中文 192.0.2.10" }]);
  });
  it("fills a sequence gap, deduplicates replay, and never resubmits a task", async () => {
    const events: number[] = [];
    const resumes: unknown[] = [];
    const event = (seq: number, type = "content_delta") => ({ run_id: "run", session_id: "session", seq, type });
    await consumeResumableRun(eventBody([event(1), event(3)]), async (id, cursor) => {
      resumes.push([id, cursor]);
      return eventBody([event(1), event(2), event(3, "completed")]);
    }, (item) => { events.push(item.seq as number); }, { sessionId: "session", retryDelayMs: 0 });
    expect(events).toEqual([1, 2, 3]);
    expect(resumes).toEqual([["run", 1]]);
  });
  it("resumes after the snapshot cursor without duplicating its text", async () => {
    const seen: number[] = [];
    await consumeResumableRun(eventBody([{ run_id: "run", seq: 10 }, { run_id: "run", seq: 11, type: "completed" }]),
      async () => { throw new Error("should not reconnect"); }, (item) => { seen.push(item.seq as number); },
      { runId: "run", afterSeq: 10 });
    expect(seen).toEqual([11]);
  });
  it("cancels retry wait and does not retry reducer errors", async () => {
    const abort = new AbortController();
    const pending = consumeResumableRun(eventBody([{ run_id: "run", seq: 1 }]), async () => { throw new Error("unexpected resume"); },
      () => { abort.abort(); }, { signal: abort.signal, retryDelayMs: 0 });
    await expect(pending).rejects.toBeDefined();
    await expect(consumeResumableRun(eventBody([{ run_id: "run", seq: 1 }]), async () => { throw new Error("unexpected resume"); },
      () => { throw new Error("reducer failed"); }, { retryDelayMs: 0 })).rejects.toThrow("reducer failed");
  });
});

it("stops resuming when the cursor expires through HTTP or SSE", async () => {
  const expiredHttp = vi.fn().mockRejectedValue(new RunReplayExpiredError());
  const onEvent = vi.fn();
  await expect(consumeResumableRun(undefined, expiredHttp, onEvent, { runId: "run" }))
    .rejects.toBeInstanceOf(RunReplayExpiredError);
  expect(expiredHttp).toHaveBeenCalledTimes(1);

  const resume = vi.fn();
  const body = eventBody([{ type: "replay_expired", run_id: "run", payload: { code: "RUN_REPLAY_EXPIRED" } }]);
  await expect(consumeResumableRun(body, resume, onEvent, { runId: "run" }))
    .rejects.toBeInstanceOf(RunReplayExpiredError);
  expect(resume).not.toHaveBeenCalled();
  expect(onEvent).not.toHaveBeenCalled();
});
