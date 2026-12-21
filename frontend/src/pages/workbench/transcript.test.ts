import { expect, it } from "vitest";
import { applyTimeline } from "./transcript";

it("replays by id across a reconnect without moving a completed tool", () => {
  const first = applyTimeline([], [
    { id: "t", kind: "tool", set: { status: "running" } },
    { id: "c", kind: "runtime_notice", set: { title: "上下文已压缩" } },
  ]);
  const second = applyTimeline(first, [
    { id: "t", set: { outputText: "done", status: "done" } },
    { id: "a", kind: "content", append: "content", text: "a" },
    { id: "a", kind: "content", append: "content", text: "b" },
    { id: "a", set: { finalAnswerId: "answer", status: "done" } },
  ]);
  expect(second.map(item => item.id)).toEqual(["t", "c", "a"]);
  expect(first[0]).toMatchObject({ status: "running" });
  expect(second[2]).toMatchObject({ content: "ab", finalAnswerId: "answer" });
});
