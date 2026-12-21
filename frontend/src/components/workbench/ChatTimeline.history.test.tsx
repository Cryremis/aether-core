import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { AppPreferencesProvider } from "../../i18n";
import type { ChatMessage } from "../../pages/workbench/types";
import { readTranscriptRange, setPromptBookmark } from "../../api/client";
import { activePrompt, overview, railGeometry } from "./PromptRail";
import { ChatTimeline } from "./ChatTimeline";

vi.mock("../../api/client", async importOriginal => ({
  ...await importOriginal<typeof import("../../api/client")>(), readTranscriptRange: vi.fn(), readPromptBookmarks: vi.fn().mockResolvedValue([]),
  setPromptBookmark: vi.fn().mockResolvedValue(undefined),
}));

it("bounds the rail independently of conversation length", () => {
  for (const height of [200, 480, 900, 1440, 2160]) {
    const { ticks, length, pitch } = railGeometry(100000, height);
    expect(length).toBeLessThanOrEqual(height * .4 + .001);
    expect(pitch).toBeGreaterThanOrEqual(10);
    expect(ticks).toBeGreaterThan(railGeometry(100000, height / 2).ticks);
  }
  expect(railGeometry(100000, 300).length).toBeLessThanOrEqual(132);
  expect(railGeometry(3, 900).ticks).toBe(3);
});

it("keeps neighboring visible prompts distinct even in a dense history", () => {
  for (const first of [0, 1, 1500, 2996, 2997]) {
    const entries = overview(3000, 24, first, 3);
    expect(entries).toHaveLength(24);
    expect(entries[0]).toBe(0);
    expect(entries[entries.length - 1]).toBe(2999);
    expect(entries).toEqual(expect.arrayContaining([first, first + 1, first + 2]));
  }
});

it("tracks the last prompt above an assistant row", () => {
  const marks = [1, 9, 87].map(index => ({ index, id: String(index), preview: "" }));
  expect([0, 1, 8, 9, 86, 87, 99].map(i => activePrompt(marks, i))).toEqual([0, 0, 0, 1, 1, 2, 2]);
});

it("requests an older page when 40 messages do not fill a tall viewport", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const viewport = document.createElement("div");
  Object.defineProperties(viewport, {
    offsetWidth: { value: 1600 }, offsetHeight: { value: 8000 },
    clientWidth: { value: 1600 },
    clientHeight: { value: 8000 },
  });
  document.body.append(viewport);
  const root = createRoot(viewport);
  const read = vi.mocked(readTranscriptRange);
  read.mockImplementation(async (_session, kind) => kind === "prompts"
    ? [0]
    : { transcript: [{ role: "user" as const, id: "first", content: "首条提问" }],
        transcript_page: { start: 0, end: 1, total: 41, revision: 1, next_cursor: null } });
  const messages: ChatMessage[] = Array.from({ length: 40 }, (_, index) => ({
    id: `message-${index}`, role: "user", content: "短消息",
  }));
  const render = () => root.render(
    <AppPreferencesProvider>
      <ChatTimeline loading={false} messages={messages} scrollElement={viewport}
        sessionId="test" historyPage={{ start: 1, end: 41, total: 41, revision: 1, next_cursor: "older" }} />
    </AppPreferencesProvider>,
  );
  try {
    await act(async () => render());
    await act(async () => {
      await new Promise(resolve => setTimeout(resolve, 100));
    });
    expect(read).toHaveBeenCalledWith("test", "messages", 1, 1, expect.any(AbortSignal));
    expect(viewport.querySelector('[data-index="0"]')?.textContent).toContain("首条提问");
    const slider = viewport.querySelector('[role="slider"]')!;
    expect(slider.getAttribute("aria-valuemax")).toBe("41");
    await act(async () => { slider.dispatchEvent(new KeyboardEvent("keydown", { key: "Home", bubbles: true })); });
    const button = viewport.querySelector<HTMLButtonElement>(".prompt-rail__preview button")!;
    await act(async () => button.click());
    expect(setPromptBookmark).toHaveBeenCalledWith("test", 0, 1, true);
    expect(button.getAttribute("aria-pressed")).toBe("true");
    await act(async () => button.click());
    expect(setPromptBookmark).toHaveBeenCalledWith("test", 0, 1, false);
    expect(button.getAttribute("aria-pressed")).toBe("false");
  } finally {
    await act(async () => root.unmount());
    viewport.remove();
    vi.unstubAllGlobals();
  }
});
