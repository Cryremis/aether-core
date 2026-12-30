import { afterEach, beforeEach, expect, test, vi } from "vitest";

const { readFileSync } = await vi.importActual<{ readFileSync(path: string, encoding: string): string }>("node:fs");
const adapter = readFileSync("../host-adapters/universal/aethercore-embed.js", "utf8");

let embed: ReturnType<typeof mount>;
function mount() {
  const setup = new Function("window", adapter + "\nreturn window.mountAetherCore");
  return setup(window)({
    platformKey: "sample",
    autoBind: false,
    getUserId: () => "tester",
    companion: { dockTarget: "#target" },
  });
}

beforeEach(() => {
  document.body.innerHTML = '<main id="target" style="width:96%"><p>sample evidence</p></main>';
  vi.spyOn(document.documentElement, "clientWidth", "get").mockReturnValue(1500);
  embed = mount();
});

afterEach(() => {
  embed?.destroy();
  document.getSelection()?.removeAllRanges();
  vi.restoreAllMocks();
});

test("dock reserves space, falls back on narrow screens and restores the original layout", () => {
  const target = document.querySelector("main")!;
  embed.open();
  expect(target.style.width).toContain("calc");
  vi.spyOn(document.documentElement, "clientWidth", "get").mockReturnValue(820);
  embed.handleWindowResize();
  expect(target.style.width).toBe("96%");
  embed.close();
  expect(target.style.width).toBe("96%");
});

test("private text is excluded and normal selections stay local until requested", () => {
  const paragraph = document.querySelector("p")!;
  document.getSelection()!.selectAllChildren(paragraph);
  const panel = embed.companion;
  panel.select();
  expect(panel.$(".pick").hidden).toBe(false);
  expect(panel.input.value).toBe("");
  expect(panel.quote).toBeFalsy();
  paragraph.dataset.acPrivate = "";
  panel.select();
  expect(panel.$(".pick").hidden).toBe(true);
});

test("a pending input stays with its session and is never reused by another session", () => {
  const panel = embed.companion;
  const switchTo = (session_id: string) => panel.message("aethercore:session-changed", { session_id });
  switchTo("first");
  embed.compose("check the logs", { label: "trace", text: "sample" });
  switchTo("second");
  expect(panel.input.value).toBe("");
  expect(panel.quote).toBeFalsy();
  switchTo("first");
  expect(panel.input.value).toBe("check the logs");
  expect(panel.quote.text).toBe("sample");
});

test("background results never take focus or replace an active message or confirmation", () => {
  const panel = embed.companion;
  embed.presentResult({ id: "first", title: "First", text: "Review before saving" });
  embed.compose("still writing");
  embed.presentResult({ id: "next", title: "Next", text: "Another result", quiet: true });
  expect(panel.input.value).toBe("still writing");
  expect(panel.host.shadowRoot.activeElement).toBe(panel.input);
  expect(panel.output).toBe("Review before saving");
  expect(panel.unread).toBe(true);
  panel.$(".report").lastElementChild.click();
  expect(panel.output).toBe("Another result");
  expect(panel.input.value).toBe("still writing");
});

test("the workbench takes over the header only after connecting and releases it on unmount", () => {
  const panel = embed.companion;
  const drawer = embed.root.querySelector(".ac-embed-drawer");
  const action = (action: string) => panel.message("aethercore:header-action", { action });
  embed.open();
  expect(drawer.style.paddingTop).toBe("56px");
  action("connect");
  expect(drawer.style.paddingTop).toBe("0px");
  action("settings");
  expect(panel.expanded).toBe(true);
  expect(panel.$(".prefs").hidden).toBe(false);
  action("quick");
  expect(panel.$(".prefs").hidden).toBe(true);
  action("dismiss");
  expect(panel.expanded).toBe(false);
  action("disconnect");
  expect(drawer.style.paddingTop).toBe("56px");
});

test("quoting a matching line displays it once while preserving the evidence", () => {
  const panel = embed.companion;
  embed.presentResult({ id: "a", title: "Result", text: "Explanation", evidence: "line 7" });
  embed.compose("", { label: "Page", text: "line 7" });
  expect(panel.$(".evidence").hidden).toBe(true);
  expect(panel.$(".quote span").textContent).toContain("line 7");
  panel.$(".quote button").click();
  expect(panel.$(".evidence").hidden).toBe(false);
  expect(panel.$(".evidence").textContent).toBe("line 7");
});


test("suggestions can refresh and prefill text without sending or reusing stale actions", () => {
  const panel = embed.companion;
  const refresh = vi.fn();
  const send = vi.spyOn(panel, "send");
  embed.setSurface({ title: "Page", message: "Loading" });
  expect(panel.$(".suggestions .meta span").textContent).toBe("Loading");
  embed.setSurface({ title: "Page", refresh, actions: [{ id: "one", label: "Review", prompt: "Check the data" }] });
  const previous = panel.$(".actions button");
  panel.$(".more").click();
  expect(refresh).toHaveBeenCalledOnce();
  embed.setSurface({ title: "Other", actions: [{ id: "two", label: "Compare", prompt: "Compare these rows" }] });
  previous.click();
  expect(panel.input.value).toBe("");
  panel.$(".actions button").click();
  expect(panel.input.value).toBe("Compare these rows");
  expect(send).not.toHaveBeenCalled();
});
