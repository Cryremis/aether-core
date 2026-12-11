import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { getInferenceDiagnostics, setInferenceMode, type InferenceAttempt, type InferenceDiagnostics } from "../../api/client";

export function useInferenceDiagnostics(sessionId: string, enabled: boolean, withSummary: boolean) {
  const [revision, setRevision] = useState(0);
  const [state, setState] = useState<{ sessionId: string; data: InferenceDiagnostics } | null>(null);
  const [failure, setFailure] = useState<{ sessionId: string; message: string } | null>(null);
  const [pendingFor, setPendingFor] = useState("");
  const loadedOlder = useRef("");
  const operations = useRef(new Set<string>());
  const refresh = useCallback(() => setRevision((value) => value + 1), []);

  useEffect(() => {
    if (!enabled || !sessionId) return;
    const controller = new AbortController();
    const timeout = window.setTimeout(() => {
      void getInferenceDiagnostics(sessionId, undefined, controller.signal, withSummary).then((data) => {
        if (controller.signal.aborted) return;
        setState((previous) => {
          if (previous?.sessionId !== sessionId || loadedOlder.current !== sessionId) return { sessionId, data };
          const floor = data.items[data.items.length - 1]?.cursor;
          return { sessionId, data: { ...data, items: [...data.items, ...previous.data.items.filter((row) => floor != null && row.cursor < floor)], next_before: previous.data.next_before } };
        });
        setFailure(null);
      }).catch((error: Error) => {
        if (!controller.signal.aborted) setFailure({ sessionId, message: error.message });
      });
    }, 140);
    return () => { window.clearTimeout(timeout); controller.abort(); };
  }, [enabled, sessionId, revision, withSummary]);

  const data = enabled && state?.sessionId === sessionId ? state.data : null;
  const attemptsByRun = useMemo(() => {
    if (!data) return undefined;
    const result = new Map<string, InferenceAttempt[]>();
    for (const row of [...data.items].reverse()) {
      if (!row.run_id) continue;
      const attempts = result.get(row.run_id) ?? [];
      attempts.push(row);
      result.set(row.run_id, attempts);
    }
    return result;
  }, [data]);

  async function request(change: () => Promise<void>) {
    if (!sessionId || operations.current.has(sessionId)) return;
    operations.current.add(sessionId);
    setPendingFor(sessionId);
    setFailure(null);
    try {
      await change();
    } catch (error) {
      setFailure({ sessionId, message: error instanceof Error ? error.message : String(error) });
    } finally {
      operations.current.delete(sessionId);
      setPendingFor((current) => current === sessionId ? "" : current);
    }
  }

  const changeMode = (enabled: boolean) => request(async () => {
    const effective = await setInferenceMode(sessionId, enabled);
    setState((previous) => previous?.sessionId === sessionId
      ? { sessionId, data: { ...previous.data, cache_friendly_prompt_mode: effective } } : previous);
    refresh();
  });

  const loadOlder = () => request(async () => {
    const cursor = data?.next_before;
    if (!cursor) return;
    const page = await getInferenceDiagnostics(sessionId, cursor);
    loadedOlder.current = sessionId;
    setState((previous) => {
      if (previous?.sessionId !== sessionId) return previous;
      const existing = new Set(previous.data.items.map((row) => row.cursor));
      return { sessionId, data: { ...previous.data, next_before: page.next_before,
        items: [...previous.data.items, ...page.items.filter((row) => !existing.has(row.cursor))] } };
    });
  });

  return { data, attemptsByRun, pending: pendingFor === sessionId, error: failure?.sessionId === sessionId ? failure.message : "",
    refresh, changeMode, loadOlder };
}
