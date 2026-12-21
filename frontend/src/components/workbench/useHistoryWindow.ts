import { useEffect, useMemo, useState } from "react";
import { readTranscriptRange, type PromptMark, type WorkbenchTranscriptPage } from "../../api/client";
import { fromTranscriptMessages } from "../../pages/workbench/transcript";
import type { ChatMessage } from "../../pages/workbench/types";

type Page = WorkbenchTranscriptPage["transcript_page"];
type WindowCache = { rows: Map<number, ChatMessage>; prompts: PromptMark[] };

// Older rows occupy real positions in the same virtual list as the live tail.
// A distant jump only fetches the pages intersecting the new viewport.
export function useHistoryWindow(session: string | undefined, page: Page | null | undefined, tail: ChatMessage[]) {
  const offset = page?.start ?? 0;
  const revision = page?.revision ?? 0;
  const cache = useMemo<WindowCache>(() => ({ rows: new Map(), prompts: [] }), [session, revision, offset]);
  const [, refresh] = useState(0);
  const [retry, setRetry] = useState(0);
  const [failure, setFailure] = useState<{ cache: WindowCache; message: string }>();
  const [range, setRange] = useState({ start: 0, end: 0 });
  const error = failure?.cache === cache ? failure.message : "";
  useEffect(() => {
    if (!session || !offset) return;
    const controller = new AbortController();
    readTranscriptRange(session, "prompts", offset, revision, controller.signal).then(items => {
      if (controller.signal.aborted) return;
      cache.prompts = items.map(index => ({ index }));
      refresh(n => n + 1);
    }).catch(reason => {
      if (!controller.signal.aborted) setFailure({ cache, message: reason.message });
    });
    return () => controller.abort();
  }, [session, offset, revision, cache, retry]);

  let missing = Math.min(range.end, offset) - 1;
  while (missing >= range.start && cache.rows.has(missing)) missing--;
  // Align lookahead to a page edge. If a large receipt limits the response,
  // the next request ends just before the rows we already have.
  let end = missing >= range.start ? missing + 1 : 0;
  if (end) {
    const boundary = Math.min(offset, end + 20, Math.ceil(end / 40) * 40);
    while (end < boundary && !cache.rows.has(end)) end++;
  }
  useEffect(() => {
    if (!session || !end || error) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      readTranscriptRange(session, "messages", end, revision, controller.signal).then(result => {
        if (controller.signal.aborted) return;
        const first = result.transcript_page.start;
        fromTranscriptMessages(result.transcript).forEach((row, i) => cache.rows.set(first + i, row));
        if (cache.rows.size > 400) {
          for (const i of cache.rows.keys()) if (Math.abs(i - end) > 160) cache.rows.delete(i);
        }
        refresh(n => n + 1);
      }).catch(reason => {
        if (!controller.signal.aborted) setFailure({ cache, message: reason.message });
      });
    }, 45);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [session, end, revision, error, cache]);

  const prompts = useMemo(() => [
    ...cache.prompts,
    ...tail.flatMap((row, i) => row.role === "user"
      ? [{ index: offset + i, preview: row.content.slice(0, 200) }] : []),
  ], [cache.prompts, offset, tail]);
  return {
    prompts, offset, error, setRange, count: offset + tail.length,
    findRow: (id: string) => {
      const i = tail.findIndex(row => row.id === id);
      if (i !== -1) return offset + i;
      for (const [index, row] of cache.rows) if (row.id === id) return index;
      return -1;
    },
    retry: () => { setFailure(undefined); setRetry(n => n + 1); },
    at: (index: number) => index < offset ? cache.rows.get(index) : tail[index - offset],
  };
}
