import { useEffect, useRef, useState } from "react";
import { readPromptBookmarks, setPromptBookmark, readTranscriptRange, type PromptMark } from "../../api/client";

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
  const available = height * .4;
  const ticks = Math.min(count, Math.max(2, Math.floor(available / 10)));
  const pitch = Math.min(14, available / Math.max(1, ticks));
  return { ticks, pitch, length: ticks * pitch };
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

// Preserve the overview while giving each on-screen prompt a distinct hit target.
export function overview(count: number, ticks: number, first: number, shown: number) {
  const last = count - 1;
  const width = Math.min(ticks, shown);
  const spare = ticks - width;
  const left = Math.min(spare - Number(spare > 1 && first + width < count),
    Math.max(Number(first > 0), Math.round(first * spare / Math.max(1, count - width))));
  return Array.from({ length: ticks }, (_, i) => {
    if (!width) return Math.round(i * last / Math.max(1, ticks - 1));
    if (i < left) return Math.round(i * first / left);
    if (i < left + width) return first + i - left;
    const right = left + width - 1;
    return last - Math.round((ticks - 1 - i) * (count - first - width) / (ticks - 1 - right));
  });
}

export function PromptRail({ sessionId, revision, offset, marks, current, visible, height, jump }: {
  sessionId?: string; revision: number; offset: number;
  marks: PromptMark[]; visible: number[]; current: number; height: number; jump: (mark: PromptMark) => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const [hover, setHover] = useState<number | null>(null);
  const [focused, setFocused] = useState(false);
  const last = marks.length - 1;
  const active = activePrompt(marks, current);
  const selected = Math.min(last, hover ?? active);
  const open = hover !== null || focused;
  const clamp = (n: number) => Math.max(0, Math.min(last, n));
  const { ticks, pitch, length } = railGeometry(marks.length, height);
  const preview = usePreview(sessionId, revision, offset, open ? marks[selected] : undefined);
  const first = visible.length ? activePrompt(marks, visible[0]) : 0;
  const [wheel, setWheel] = useState<{ value: number; anchor: number } | null>(null);
  const focus = wheel && hover !== null;
  const origin = wheel ? Math.max(0, Math.min(last + 1 - ticks, wheel.value - wheel.anchor)) : 0;
  const shift = focus ? origin - Math.floor(origin) : 0;
  const entries = focus
    ? Array.from({ length: ticks + Number(shift > 0) }, (_, i) => Math.floor(origin) + i)
    : overview(marks.length, ticks, first, visible.length);
  const slot = (n: number) => {
    if (focus) return n - Math.floor(origin);
    let low = 0, high = entries.length - 1;
    while (low < high) {
      const mid = (low + high) >>> 1;
      if (n > (entries[mid] + entries[mid + 1]) / 2) low = mid + 1;
      else high = mid;
    }
    return low;
  };
  const [saved, setSaved] = useState<Set<number>>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    if (!sessionId) return;
    const controller = new AbortController();
    readPromptBookmarks(sessionId, controller.signal).then(indices => {
      if (!controller.signal.aborted) setSaved(new Set(indices));
    }).catch(() => {
      if (!controller.signal.aborted) setError("书签加载失败，点击重试");
    });
    return () => controller.abort();
  }, [sessionId, revision, retry]);
  const index = marks[selected]?.index;
  const bookmarked = saved?.has(index);
  const label = bookmarked ? "移除书签" : "添加书签";
  const toggle = async () => {
    if (!sessionId || busy) return;
    setError("");
    if (!saved) { setRetry(n => n + 1); return; }
    setBusy(true);
    try {
      await setPromptBookmark(sessionId, index, revision, !bookmarked);
      const next = new Set(saved);
      if (bookmarked) next.delete(index);
      else next.add(index);
      setSaved(next);
    } catch {
      setError("书签保存失败，请重试");
    } finally { setBusy(false); }
  };
  const pins = new Map<number, number>();
  const bookmarks: number[] = [];
  saved?.forEach(row => {
    const n = activePrompt(marks, row);
    if (marks[n]?.index !== row) return;
    bookmarks.push(n);
    pins.set(slot(n), n);
  });

  const pick = (y: number) => {
    const position = (y - ref.current!.getBoundingClientRect().top) / pitch + shift;
    const nearest = Math.max(0, Math.min(entries.length - 1, Math.floor(position)));
    const n = entries[nearest];
    return visible.includes(marks[n]?.index) ? n : pins.get(nearest) ?? n;
  };
  const drag = useRef<{ x: number; y: number; value: number } | null>(null);
  const typed = useRef({ digits: "", time: 0 });
  const motion = useRef({ frame: 0, goal: 0, value: 0, anchor: 0 });
  const stopWheel = () => {
    cancelAnimationFrame(motion.current.frame);
    motion.current.frame = 0;
    motion.current.anchor = -1;
    setWheel(null);
  };
  const choose = (n: number) => { stopWheel(); jump(marks[n]); setHover(null); setFocused(false); };
  const selection = useRef({ selected, slot: slot(selected) });
  selection.current = { selected, slot: slot(selected) };
  useEffect(() => {
    const node = ref.current;
    if (!node) return;
    const m = motion.current;
    const step = (e: WheelEvent) => {
      if (!e.deltaY || e.ctrlKey || drag.current) return;
      e.preventDefault();
      e.stopPropagation();
      if (!m.frame && (Math.round(m.value) !== selection.current.selected || m.anchor !== selection.current.slot)) {
        m.value = m.goal = selection.current.selected;
        m.anchor = selection.current.slot;
      }
      const delta = e.deltaMode === 1 ? e.deltaY / 3 : e.deltaMode === 2 ? e.deltaY * ticks : e.deltaY / 100;
      m.goal = Math.min(last, Math.max(0, m.goal + delta));
      if (m.frame) return;
      let previous = performance.now();
      const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      const animate = (now: number) => {
        const fraction = reduce ? 1 : 1 - Math.exp(-Math.max(1, now - previous) / 65);
        previous = now;
        m.value += (m.goal - m.value) * fraction;
        const done = Math.abs(m.goal - m.value) < .01;
        if (done) m.value = m.goal;
        setWheel({ value: m.value, anchor: m.anchor });
        setHover(Math.round(m.value));
        m.frame = done ? 0 : requestAnimationFrame(animate);
      };
      m.frame = requestAnimationFrame(animate);
    };
    node.addEventListener("wheel", step, { passive: false });
    return () => {
      cancelAnimationFrame(m.frame);
      m.frame = 0;
      node.removeEventListener("wheel", step);
    };
  }, [last, ticks, height]);

  if (last < 1 || height < 110) return null;
  return <div className="prompt-rail-anchor">
    <div ref={ref} className="prompt-rail" style={{ top: (height - length) / 2, height: length }}
      onPointerLeave={() => { if (!drag.current) { stopWheel(); setHover(null); } }}
      onBlur={e => {
        if (!e.currentTarget.contains(e.relatedTarget)) { stopWheel(); setFocused(false); setHover(null); }
      }}>
    <div className="prompt-rail__track" role="slider" tabIndex={0} aria-label="定位我的消息"
      aria-keyshortcuts="Shift+ArrowUp Shift+ArrowDown" aria-orientation="vertical" aria-valuemin={1} aria-valuemax={marks.length}
      aria-valuenow={selected + 1} aria-valuetext={`第 ${selected + 1} 条，共 ${marks.length} 条 ${preview ?? ""}`}
      style={{ height: length }}
      onPointerDown={e => {
        if (e.button !== 0) return;
        cancelAnimationFrame(motion.current.frame);
        motion.current.frame = 0;
        e.currentTarget.setPointerCapture(e.pointerId);
        const value = e.pointerType === "touch" ? pick(e.clientY) : hover ?? pick(e.clientY);
        drag.current = { x: e.clientX, y: e.clientY, value };
        setHover(value);
      }}
      onPointerMove={e => {
        const previous = drag.current;
        if (!previous) {
          if (!motion.current.frame) setHover(pick(e.clientY));
          return;
        }
        // Slide right while dragging to zoom from an overview down to single prompts.
        const zoom = Math.pow(2, Math.max(0, e.clientX - previous.x - 12) / 18);
        const rate = focus ? 1 / pitch : Math.max(1 / pitch, last / (length - pitch) / zoom);
        previous.value = clamp(previous.value + (e.clientY - previous.y) * rate);
        previous.y = e.clientY;
        setHover(Math.round(previous.value));
      }}
      onPointerCancel={() => { drag.current = null; setHover(null); }}
      onPointerUp={e => {
        if (e.button === 0 && drag.current) choose(Math.round(drag.current.value));
        drag.current = null;
      }}
      onFocus={e => setFocused(e.currentTarget.matches(":focus-visible"))}
      onKeyDown={e => {
        const moves: Record<string, number> = { ArrowUp: -1, ArrowDown: 1, PageUp: -10, PageDown: 10, Home: -last, End: last };
        if (e.ctrlKey || e.altKey || e.metaKey) return;
        if (e.key === "Tab") return;
        stopWheel();
        if (e.shiftKey && bookmarks.length && (e.key === "ArrowUp" || e.key === "ArrowDown")) {
          const forward = e.key === "ArrowDown";
          const candidates = bookmarks.sort((a, b) => forward ? a - b : b - a);
          setHover(candidates.find(n => forward ? n > selected : n < selected) ?? candidates[0]);
        } else if (/^[0-9]$/.test(e.key)) {
          const digits = (e.timeStamp - typed.current.time < 1000 ? typed.current.digits : "") + e.key;
          typed.current = { digits, time: e.timeStamp };
          setHover(clamp(Number(digits) - 1));
        } else if (Object.prototype.hasOwnProperty.call(moves, e.key)) setHover(clamp(selected + moves[e.key]));
        else if (e.key === "Enter" || e.key === " ") choose(selected);
        else if (e.key === "Escape") { setHover(null); setFocused(false); }
        else return;
        e.preventDefault();
      }}>
      <div className="prompt-rail__ticks" style={{ gridAutoRows: pitch, transform: `translateY(${-shift * pitch}px)` }}>
      {entries.map((n, i) => {
        const lit = visible.includes(marks[n]?.index);
        const distance = Math.abs(i - slot(selected));
        const edge = Math.min(i, ticks - 1 - i);
        const strength = distance === 0 ? 1 : distance === 1 ? .52 : distance === 2 ? .2 : 0;
        const fade = ticks <= 5 ? 1 : Math.min(1, .36 + edge * .22);
        return <i key={focus ? n : i} className={lit || distance === 0 ? "is-current" : ""} style={{
          opacity: lit || distance === 0 ? 1 : Math.max(strength, fade * (open ? .72 : .52)),
          transform: `scaleX(${1 + Math.max(lit ? 1 : 0, strength * (open ? 2.5 : 1.4))})`,
        }} />;
      })}
      {Array.from(pins.keys()).filter(i => i >= 0 && i < entries.length).map(i => <b key={i} style={{ top: (i + .5) * pitch }} />)}
      </div>
    </div>
      {open && <div className="prompt-rail__preview" style={{ top: (slot(selected) + .5 - shift) * pitch }}>
        {sessionId && <button type="button" title={error || label} aria-label={error || label}
          aria-pressed={!!bookmarked} disabled={busy || (!saved && !error)} onClick={toggle}>
          <svg width="16" height="16" viewBox="0 0 24 24" fill={bookmarked ? "currentColor" : "none"}
            stroke="currentColor" strokeWidth="1.7" strokeLinejoin="round" aria-hidden="true">
            <path d="M5 20V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2v15a1 1 0 0 1-1.5.86L12 17.5l-5.5 3.36A1 1 0 0 1 5 20Z" />
          </svg>
        </button>}
        <div><span>{preview ?? "加载中…"}</span><small>{error || `${selected + 1} / ${marks.length}`}</small></div>
      </div>}
    </div>
  </div>;
}
