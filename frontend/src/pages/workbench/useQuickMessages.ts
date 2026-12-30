import { useEffect, useRef } from "react";

type Receive = (text: string, id: string, ack: (ok: boolean, detail: string) => void) => void;

// A host can enqueue text only for the displayed conversation, via the regular composer pipeline.
export function useQuickMessages(embedded: boolean, origin: string, session: string | null | undefined,
  loading: boolean, receive: Receive) {
  const seen = useRef(new Set<string>());
  const latest = useRef(receive);
  latest.current = receive;
  useEffect(() => {
    if (!embedded || window === window.parent) return;
    if (!origin) {
      // iframe load may precede React bootstrap. The handshake contains no user data.
      window.parent.postMessage({ source: "aethercore-workbench", type: "aethercore:handshake" }, "*");
      return;
    }
    if (!session || loading || origin === "null") return;
    const post = (type: string, payload: object) => window.parent.postMessage({
      source: "aethercore-workbench", type, payload: { ...payload, session_id: session },
    }, origin);
    const listener = (event: MessageEvent) => {
      if (event.source !== window.parent || event.origin !== origin ||
          event.data?.source !== "aethercore-host" || event.data.type !== "aethercore:quick-send") return;
      const { id, text, session_id } = event.data.payload || {};
      if (typeof id !== "string" || !id || id.length > 100 || seen.current.has(id)) return;
      let replied = false;
      const ack = (accepted: boolean, detail: string) => {
        if (replied) return;
        replied = true;
        post("aethercore:quick-ack", { id, accepted, detail });
      };
      if (session !== session_id || typeof text !== "string" || text.length > 8500 || !text.trim()) {
        ack(false, "会话或消息已变化，请确认后重试");
        return;
      }
      seen.current.add(id);
      if (seen.current.size > 256) seen.current.delete(seen.current.values().next().value!);
      latest.current(text, id, ack);
    };
    window.addEventListener("message", listener);
    post("aethercore:ready", {});
    return () => window.removeEventListener("message", listener);
  }, [embedded, origin, session, loading]);
}
