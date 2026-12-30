import { useCallback, useEffect, useState } from "react";

type HeaderAction = "connect" | "disconnect" | "quick" | "settings" | "close" | "dismiss";
type Header = { unread: boolean; expanded: boolean; page: string };

// 两端都支持一体化标题栏时才接管。旧适配器不会应答，工作台仍可独立使用。
export function useCompanionHeader(origin: string) {
  const [state, setState] = useState<Header | null>(null);
  const send = useCallback((action: HeaderAction) => {
    if (!origin || origin === "null" || window.parent === window) return;
    window.parent.postMessage({
      source: "aethercore-workbench", type: "aethercore:header-action", payload: { action },
    }, origin);
  }, [origin]);

  useEffect(() => {
    setState(null);
    if (!origin || origin === "null" || window.parent === window) return;
    const receive = (event: MessageEvent) => {
      if (event.source !== window.parent || event.origin !== origin ||
          event.data?.source !== "aethercore-host") return;
      if (event.data.type === "aethercore:host-origin") send("connect");
      if (event.data.type !== "aethercore:header-state") return;
      const { unread, expanded, page } = event.data.payload || {};
      setState({ unread: !!unread, expanded: !!expanded, page: String(page || "") });
    };
    window.addEventListener("message", receive);
    send("connect");
    return () => {
      window.removeEventListener("message", receive);
      send("disconnect");
    };
  }, [origin, send]);

  useEffect(() => {
    if (!state?.expanded) return;
    const dismiss = (event: PointerEvent | KeyboardEvent) => {
      if (event instanceof KeyboardEvent && event.key !== "Escape") return;
      if (event instanceof PointerEvent && event.target instanceof Element && event.target.closest("[data-companion-action]")) return;
      send("dismiss");
    };
    document.addEventListener("pointerdown", dismiss);
    document.addEventListener("keydown", dismiss);
    return () => {
      document.removeEventListener("pointerdown", dismiss);
      document.removeEventListener("keydown", dismiss);
    };
  }, [state?.expanded, send]);
  return { state, send };
}
