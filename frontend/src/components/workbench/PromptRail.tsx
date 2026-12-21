import { useEffect, useRef, useState } from "react";
import { readTranscriptRange, type PromptMark } from "../../api/client";

export function activePrompt(marks: PromptMark[], row: number) {
  let low = 0, high = marks.length;
  while (low < high) {
    const mid = (low + high) >>> 1;
    if (marks[mid].index <= row) low = mid + 1;
    else high = mid;
  }
  return Math.max(0, low - 1);
}

export function railGeometry(count: number, height: number) {
  const ticks = Math.min(count, 17, Math.max(2, Math.floor(height * 0.44 / 11)));
  return { ticks, length: ticks * 11 };
}

function usePreview(session: string | undefined, revision: number, offset: number, mark?: PromptMark) {
  const [batch, setBatch] = useState<{ key: string; items: PromptMark[]; error?: string }>();
  const end = !mark || mark.preview !== undefined ? 0 : Math.min(offset, (Math.floor(mark.index / 64) + 1) * 64);
  const key = `${session}:${revision}:${end}`;
  const cached = batch?.key === key ? batch : undefined;
  useEffect(() => {
    if (!session || !end || cached) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      readTranscriptRange(session, "previews", end, revision, controller.signal).then(items => {
        if (!controller.signal.aborted) setBatch({ key, items });
      }).catch(() => {
        if (!controller.signal.aborted) setBatch({ key, items: [], error: "预览加载失败" });
      });
    }, 60);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [session, end, key, revision, cached]);
  return mark?.preview ?? cached?.items.find(item => item.index === mark?.index)?.preview ?? cached?.error;
}

export function PromptRail({ sessionId, revision, offset, marks, current, height, jump }: {
  sessionId?: string; revision: number; offset: number;
  marks: PromptMark[]; current: number; height: number; jump: (mark: PromptMark) => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const [hover, setHover] = useState<number | null>(null);
  const [focused, setFocused] = useState(false);
  const last = marks.length - 1;
  const active = activePrompt(marks, current);
  const selected = Math.min(last, hover ?? active);
  const open = hover !== null || focused;
  const clamp = (n: number) => Math.max(0, Math.min(last, n));
  const { ticks, length } = railGeometry(marks.length, height);
  const preview = usePreview(sessionId, revision, offset, open ? marks[selected] : undefined);
  const slot = (n: number) => Math.round(n * (ticks - 1) / Math.max(last, 1));
  const pick = (y: number) => clamp(Math.round((y - ref.current!.getBoundingClientRect().top - 5.5) / (length - 11) * last));
  const drag = useRef<{ x: number; y: number; value: number } | null>(null);
  const typed = useRef({ digits: "", time: 0 });
  const choose = (n: number) => { jump(marks[n]); setHover(null); setFocused(false); };

  useEffect(() => {
    const node = ref.current;
    if (!node || !open) return;
    const step = (e: WheelEvent) => {
      if (!e.deltaY || e.ctrlKey) return;
      e.preventDefault();
      setHover(n => Math.min(last, Math.max(0, (n ?? active) + Math.sign(e.deltaY))));
    };
    node.addEventListener("wheel", step, { passive: false });
    return () => node.removeEventListener("wheel", step);
  }, [open, active, last]);

  if (last < 1 || height < 110) return null;
  return <div className="prompt-rail-anchor">
    <div ref={ref} className="prompt-rail" role="slider" tabIndex={0} aria-label="定位我的消息"
      aria-orientation="vertical" aria-valuemin={1} aria-valuemax={marks.length}
      aria-valuenow={selected + 1} aria-valuetext={`第 ${selected + 1} 条，共 ${marks.length} 条 ${preview ?? ""}`}
      style={{ top: (height - length) / 2, height: length }}
      onPointerDown={e => {
        if (e.button !== 0) return;
        e.currentTarget.setPointerCapture(e.pointerId);
        const value = e.pointerType === "touch" ? pick(e.clientY) : hover ?? pick(e.clientY);
        drag.current = { x: e.clientX, y: e.clientY, value };
        setHover(value);
      }}
      onPointerMove={e => {
        const previous = drag.current;
        if (!previous) { setHover(pick(e.clientY)); return; }
        // Slide right while dragging to zoom from an overview down to single prompts.
        const zoom = Math.pow(2, Math.max(0, e.clientX - previous.x - 12) / 18);
        const rate = last <= ticks ? 1 / 11 : Math.max(1 / 9, last / (length - 11) / zoom);
        previous.value = clamp(previous.value + (e.clientY - previous.y) * rate);
        previous.y = e.clientY;
        setHover(Math.round(previous.value));
      }}
      onPointerLeave={e => { if (!e.currentTarget.hasPointerCapture(e.pointerId)) setHover(null); }}
      onPointerCancel={() => { drag.current = null; setHover(null); }}
      onPointerUp={e => {
        if (e.button === 0 && drag.current) choose(Math.round(drag.current.value));
        drag.current = null;
      }}
      onFocus={e => setFocused(e.currentTarget.matches(":focus-visible"))}
      onBlur={() => { setFocused(false); setHover(null); }}
      onKeyDown={e => {
        const moves: Record<string, number> = { ArrowUp: -1, ArrowDown: 1, PageUp: -10, PageDown: 10, Home: -last, End: last };
        if (e.ctrlKey || e.altKey || e.metaKey) return;
        if (/^[0-9]$/.test(e.key)) {
          const digits = (e.timeStamp - typed.current.time < 1000 ? typed.current.digits : "") + e.key;
          typed.current = { digits, time: e.timeStamp };
          setHover(clamp(Number(digits) - 1));
        } else if (Object.prototype.hasOwnProperty.call(moves, e.key)) setHover(clamp(selected + moves[e.key]));
        else if (e.key === "Enter" || e.key === " ") choose(selected);
        else if (e.key === "Escape") { setHover(null); setFocused(false); }
        else return;
        e.preventDefault();
      }}>
      {Array.from({ length: ticks }, (_, i) => {
        const distance = Math.abs(i - slot(selected));
        const edge = Math.min(i, ticks - 1 - i);
        const strength = distance === 0 ? 1 : distance === 1 ? .52 : distance === 2 ? .2 : 0;
        const fade = ticks <= 5 ? 1 : Math.min(1, .36 + edge * .22);
        return <i key={i} className={distance === 0 ? "is-current" : ""} style={{
          opacity: distance === 0 ? 1 : Math.max(strength, fade * (open ? .72 : .52)),
          transform: `scaleX(${1 + strength * (open ? 2.5 : 1.4)})`,
        }} />;
      })}
      {open && <div className="prompt-rail__preview" style={{ top: slot(selected) * 11 + 5.5 }} aria-hidden="true">
        <span>{preview ?? "加载中…"}</span><small>{selected + 1} / {marks.length}</small>
      </div>}
    </div>
  </div>;
}
