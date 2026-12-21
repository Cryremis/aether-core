import type { TranscriptChatMessage } from "../../api/client";
import type { AssistantBlock, TranscriptMessage } from "./types";

export function fromTranscriptMessages(items: TranscriptChatMessage[]): TranscriptMessage[] {
  return items.map((item) => item.role !== "assistant" ? item : {
    ...item,
    blocks: item.blocks.filter((block) => block.kind !== "elapsed"),
    responseStartedAt: item.responseStartedAt ? Date.parse(item.responseStartedAt) : undefined,
  });
}

type Change = { stop: true } | {
  id: string;
  kind?: AssistantBlock["kind"];
  at?: string;
  set?: Partial<AssistantBlock>;
  append?: "content" | "liveOutputText";
  text?: string;
  limit?: number;
};

// Transport carries ordered mutations. Only a creation can allocate an item position.
export function applyTimeline(blocks: AssistantBlock[], changes: Change[]): AssistantBlock[] {
  const next = blocks.slice();
  for (const change of changes) {
    if ("stop" in change) {
      next.forEach((block, index) => {
        if ("status" in block && (block.status === "streaming" || block.status === "running")) {
          next[index] = { ...block, status: "aborted" } as AssistantBlock;
        }
      });
      continue;
    }
    const index = next.findIndex((block) => block.id === change.id);
    if (index < 0 && !change.kind) continue;
    const item: Record<string, unknown> = {
      ...(next[index] ?? { id: change.id, kind: change.kind,
        ...(change.kind === "reasoning" ? { started_at: change.at } : {}) }),
      ...change.set,
    };
    if (change.append) {
      const value = String(item[change.append] ?? "") + (change.text ?? "");
      item[change.append] = change.limit ? value.slice(-change.limit) : value;
    }
    next[index < 0 ? next.length : index] = item as AssistantBlock;
  }
  return next;
}
