import { PromptRail } from "./PromptRail";
import { useHistoryWindow } from "./useHistoryWindow";
import type { PromptMark, WorkbenchTranscriptPage } from "../../api/client";
import { createPortal } from "react-dom";
import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type CSSProperties, type PointerEvent as ReactPointerEvent, type ReactNode, type RefObject } from "react";
import { defaultRangeExtractor, useVirtualizer } from "@tanstack/react-virtual";
import { Terminal as XTerm } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import "@xterm/xterm/css/xterm.css";
import { FileReference } from "./ChatMedia";
import { NoticeMarkdown, copyTextToClipboard, MemoizedMarkdown, renderAssistantSegments, formatElapsedMs, formatTimestamp } from "../../pages/workbench/markdown";
import type { AssistantBlock, ChatMessage } from "../../pages/workbench/types";
import { useAppPreferences } from "../../i18n";
import { getNoticeText, getTranscriptToolDetail, type InferenceAttempt, type SubagentRunSummary } from "../../api/client";
import type { TranscriptStore } from "../../pages/workbench/transcriptStore";
import { WorkbenchIcons as Icons } from "./WorkbenchIcons";
import { InferenceMessageMetrics } from "./InferenceDiagnostics";

type ChatTimelineProps = {
  contentRef?: RefObject<HTMLDivElement | null>;
  scrollElement?: HTMLDivElement | null;
  scrollToLatestRef?: RefObject<(() => void) | null>;
  transcriptStore?: TranscriptStore;
  sessionId?: string;
  auditSessionId?: string;
  historyPage?: WorkbenchTranscriptPage["transcript_page"] | null;
  loading: boolean;
  messages: ChatMessage[];
  onForkMessage?: (messageId: string) => void;
  onRerunFromMessage?: (messageId: string) => void;
  onEditMessage?: (messageId: string, content: string) => Promise<boolean>;
  onOpenSubagent?: (childSessionId: string) => void;
  subagents?: SubagentRunSummary[];
  actionsDisabled?: boolean;
  showMessageTimestamps?: boolean;
  inferenceAttempts?: ReadonlyMap<string, InferenceAttempt[]>;
  onOpenInference?: () => void;
};

type SummaryResult = {
  primary: string;
  meta: Array<[string, string]>;
  raw: string;
};

type TerminalSpan = {
  text: string;
  style: CSSProperties;
  styleKey: string;
};

type TerminalLine = {
  spans: TerminalSpan[];
};

const ANSI_BASIC_COLORS = [
  "#6b7280",
  "#cd3131",
  "#0dbc79",
  "#e5e510",
  "#2472c8",
  "#bc3fbc",
  "#11a8cd",
  "#e5e5e5",
  "#9ca3af",
  "#f14c4c",
  "#23d18b",
  "#f5f543",
  "#3b8eea",
  "#d670d6",
  "#29b8db",
  "#ffffff",
];

const RESULT_TERMINAL_THEME = {
  background: "#f8fffb",
  foreground: "#166534",
};

function LiveElapsedBadge({ startTime }: { startTime: number }) {
  const [elapsed, setElapsed] = useState(0);

  useEffect(() => {
    const timer = window.setInterval(() => {
      setElapsed(Date.now() - startTime);
    }, 100);
    return () => window.clearInterval(timer);
  }, [startTime]);

  return <div className="elapsed-badge">{formatElapsedMs(elapsed)}</div>;
}

function TimestampBadge({ timestamp }: { timestamp: number | string }) {
  const parsedTimestamp = typeof timestamp === "number" ? timestamp : Date.parse(timestamp);
  const formatted = formatTimestamp(parsedTimestamp);
  if (!formatted) return null;
  return <time className="timestamp-badge" title={formatted.title}>{formatted.label}</time>;
}

function ReasoningSummary({ message, block }: { message: Extract<ChatMessage, { role: "assistant" }>; block: { content: string; started_at?: string | null; ended_at?: string | null } }) {
  const [liveElapsed, setLiveElapsed] = useState(0);

  const startedAt = block.started_at ? Date.parse(block.started_at) : null;
  const endedAt = block.ended_at ? Date.parse(block.ended_at) : null;
  const isStreaming = message.streaming && startedAt !== null && endedAt === null;

  useEffect(() => {
    if (!isStreaming || startedAt === null) return;
    const timer = window.setInterval(() => setLiveElapsed(Date.now() - startedAt), 100);
    return () => window.clearInterval(timer);
  }, [isStreaming, startedAt]);

  const elapsed = endedAt !== null && startedAt !== null ? endedAt - startedAt : isStreaming ? liveElapsed : null;
  const label = isStreaming ? "思考中" : "思考过程";
  return <span className="reasoning-summary-label">{label}{elapsed !== null ? ` ${formatElapsedMs(elapsed)}` : ""}</span>;
}

function ReasoningBlock({ block, message, hideReasoning }: { block: Extract<AssistantBlock, { kind: "reasoning" }>; message: Extract<ChatMessage, { role: "assistant" }>; hideReasoning: boolean }) {
  const [expanded, setExpanded] = useState(!hideReasoning);
  return (
    <details key={block.id} className="reasoning-block" open={expanded} onToggle={(e) => setExpanded(e.currentTarget.open)}>
      <summary><Icons.Sparkles /> <ReasoningSummary message={message} block={block} /></summary>
      {expanded && <div className="reasoning-content">
        <MemoizedMarkdown content={block.content} streaming={message.streaming && !block.ended_at} />
      </div>}
    </details>
  );
}

function getAssistantStreamingStatus(message: Extract<ChatMessage, { role: "assistant" }>) {
  if (!message.streaming) return null;
  if (!message.responseStartedAt) {
    return {
      label: "Waiting ...",
      detail: "等待模型开始响应",
    };
  }

  const hasRunningTool = message.blocks.some((block) => block.kind === "tool" && block.status === "running");
  if (hasRunningTool) {
    return {
      label: "Running tool ...",
      detail: "正在执行工具",
    };
  }

  const hasStreamingContent = message.blocks.some((block) => block.kind === "content" && block.status === "streaming");
  if (hasStreamingContent) {
    return {
      label: "Responding ...",
      detail: "正在输出回复",
    };
  }

  const hasReasoning = message.blocks.some((block) => block.kind === "reasoning" && block.content.trim().length > 0);
  if (hasReasoning) {
    return {
      label: "Thinking ...",
      detail: "正在思考",
    };
  }

  return {
    label: "Thinking ...",
    detail: "正在准备回复",
  };
}

function AssistantStatusBadge({ message }: { message: Extract<ChatMessage, { role: "assistant" }> }) {
  const status = getAssistantStreamingStatus(message);
  const lastContent = [...message.blocks].reverse().find((block) => block.kind === "content");
  if (!message.streaming && lastContent?.status === "incomplete") {
    return <div className="assistant-status-badge" title="已保留收到的内容，可继续追问"><span>回复未完整生成</span></div>;
  }
  if (!status) return null;

  return (
    <div className="assistant-status-badge" title={status.detail}>
      <span>{status.label}</span>
    </div>
  );
}

function parseJsonSafely(value: string): Record<string, unknown> | null {
  if (!value.trim()) return null;
  try {
    const parsed = JSON.parse(value);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? (parsed as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function formatDisplayValue(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "string") return value.trim();
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  if (Array.isArray(value)) {
    const formatted = value.map(formatDisplayValue).filter(Boolean);
    return formatted.join(", ");
  }
  if (isPlainObject(value)) {
    return Object.entries(value)
      .map(([key, entryValue]) => `${key}: ${formatDisplayValue(entryValue)}`)
      .filter(Boolean)
      .join(", ");
  }
  return String(value);
}

function formatMetaLabel(key: string): string {
  const normalized = key.replace(/[_-]+/g, " ").trim().toLowerCase();
  const dictionary: Record<string, string> = {
    timeout_seconds: "超时",
    duration_ms: "耗时",
    exit_code: "退出码",
    workdir: "目录",
    cwd: "目录",
    url: "链接",
    path: "路径",
    file_path: "文件",
    query: "查询",
    max_results: "结果数",
  };
  return dictionary[key] ?? dictionary[normalized] ?? normalized.replace(/\b\w/g, (char) => char.toUpperCase());
}

function formatMetaChip(key: string, value: unknown): string {
  if (value === null || value === undefined) return "";
  if (key === "timeout_seconds" && typeof value === "number") return `${value}s`;
  if (key === "duration_ms" && typeof value === "number") return formatElapsedMs(value) ?? `${value}ms`;
  if (key === "exit_code" && typeof value === "number") return String(value);
  const formatted = formatDisplayValue(value);
  if (!formatted) return "";
  return compactText(formatted, 96);
}

function compactText(value: string, maxLength = 160) {
  const normalized = value.replace(/\s+/g, " ").trim();
  if (normalized.length <= maxLength) return normalized;
  return `${normalized.slice(0, maxLength - 1)}…`;
}

function prettyJson(value: unknown): string {
  if (value === undefined) return "";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

function summarizeEntries(parsed: Record<string, unknown>, preferredKeys: string[]): Array<[string, string]> {
  const ordered = new Map<string, string>();
  for (const key of preferredKeys) {
    const value = parsed[key];
    const display = formatMetaChip(key, value);
    if (!display) continue;
    ordered.set(key, compactText(display, 120));
  }
  for (const [key, value] of Object.entries(parsed)) {
    if (ordered.has(key)) continue;
    const display = formatMetaChip(key, value);
    if (!display) continue;
    if (display.length > 140) continue;
    ordered.set(key, display);
  }
  return [...ordered.entries()];
}

function summarizeToolArguments(argumentsText: string, title: string): SummaryResult {
  const parsed = parseJsonSafely(argumentsText);
  if (!parsed) {
    const primary = compactText(argumentsText || title, 180);
    return {
      primary,
      meta: [],
      raw: argumentsText,
    };
  }

  const preferredKeys = ["command", "query", "url", "path", "file_path", "skill_name", "name", "title"];
  const primaryKey = preferredKeys.find((key) => typeof parsed[key] === "string" && String(parsed[key]).trim().length > 0);
  const primaryValue = primaryKey ? compactText(String(parsed[primaryKey] ?? ""), 180) : compactText(title, 180);
  const hiddenMetaKeys = new Set([primaryKey, "shell", "executor"].filter(Boolean));
  const metaPreferredKeys = ["timeout_seconds", "workdir", "cwd", "url", "path", "file_path", "query", "max_results"].filter((key) => !hiddenMetaKeys.has(key));

  return {
    primary: primaryValue,
    meta: summarizeEntries(parsed, metaPreferredKeys).filter(([key]) => !hiddenMetaKeys.has(key)),
    raw: prettyJson(parsed),
  };
}

function summarizeToolOutput(outputText: string, liveOutputText?: string): SummaryResult {
  const metadata: Record<string, unknown> = {};
  for (const line of outputText.split(/\r\n|\r|\n/)) {
    const match = /^([a-z][a-z0-9_]*): (.*)$/.exec(line);
    if (match) metadata[match[1]] = match[2];
  }
  const primary = outputText.trim() || liveOutputText?.trim() || "";

  if (liveOutputText && liveOutputText.trim()) {
    return {
      primary: liveOutputText,
      meta: summarizeEntries(metadata, ["exit_code", "duration_ms", "executor", "shell", "status"]),
      raw: outputText || liveOutputText,
    };
  }

  return {
    primary,
    meta: summarizeEntries(metadata, ["exit_code", "duration_ms", "executor", "shell", "status", "num_files", "num_lines"]),
    raw: outputText,
  };
}

function extractTerminalTextFromOutput(outputText: string): string | null {
  const stdout = extractPlainTextSection(outputText, "stdout");
  const stderr = extractPlainTextSection(outputText, "stderr");
  if (stdout === null && stderr === null) return null;
  const normalizedStdout = stdout ?? "";
  const normalizedStderr = stderr ?? "";
  if (!normalizedStdout) return normalizedStderr;
  if (!normalizedStderr) return normalizedStdout;
  return normalizedStdout.endsWith("\n")
    ? `${normalizedStdout}${normalizedStderr}`
    : `${normalizedStdout}\n${normalizedStderr}`;
}

function extractPlainTextSection(outputText: string, label: string): string | null {
  const lines = outputText.split(/\r\n|\r|\n/);
  const startIndex = lines.findIndex((line) => line === `${label}:`);
  if (startIndex === -1) return null;
  const section: string[] = [];
  for (const line of lines.slice(startIndex + 1)) {
    if (/^[a-z][a-z0-9_]*:$/.test(line)) break;
    section.push(line);
  }
  return section.join("\n");
}

function countTerminalLines(value: string): number {
  if (!value) return 0;
  return value.split(/\r\n|\r|\n/).length;
}

function toHexChannel(value: number) {
  return value.toString(16).padStart(2, "0");
}

function ansi256ToHex(index: number) {
  if (index < 0) return null;
  if (index < 16) return ANSI_BASIC_COLORS[index] ?? null;
  if (index <= 231) {
    const normalized = index - 16;
    const r = Math.floor(normalized / 36);
    const g = Math.floor((normalized % 36) / 6);
    const b = normalized % 6;
    const channels = [r, g, b].map((part) => (part === 0 ? 0 : 55 + part * 40));
    return `#${channels.map(toHexChannel).join("")}`;
  }
  if (index <= 255) {
    const c = 8 + (index - 232) * 10;
    return `#${toHexChannel(c)}${toHexChannel(c)}${toHexChannel(c)}`;
  }
  return null;
}

function rgbNumberToHex(value: number) {
  return `#${value.toString(16).padStart(6, "0")}`;
}

function serializeStyle(style: CSSProperties) {
  return JSON.stringify(style);
}

function buildCellStyle(cell: {
  isFgRGB(): boolean;
  isFgPalette(): boolean;
  isFgDefault(): boolean;
  isBgRGB(): boolean;
  isBgPalette(): boolean;
  isBgDefault(): boolean;
  getFgColor(): number;
  getBgColor(): number;
  isBold(): number;
  isItalic(): number;
  isUnderline(): number;
  isStrikethrough(): number;
  isInverse(): number;
  isInvisible(): number;
  isDim(): number;
}): CSSProperties {
  const style: CSSProperties = {};

  let foreground = RESULT_TERMINAL_THEME.foreground;
  if (cell.isFgRGB()) {
    foreground = rgbNumberToHex(cell.getFgColor());
  } else if (cell.isFgPalette()) {
    foreground = ansi256ToHex(cell.getFgColor()) ?? foreground;
  } else if (!cell.isFgDefault()) {
    foreground = RESULT_TERMINAL_THEME.foreground;
  }

  let background = "transparent";
  if (cell.isBgRGB()) {
    background = rgbNumberToHex(cell.getBgColor());
  } else if (cell.isBgPalette()) {
    background = ansi256ToHex(cell.getBgColor()) ?? background;
  } else if (!cell.isBgDefault()) {
    background = RESULT_TERMINAL_THEME.background;
  }

  if (cell.isInverse()) {
    const swappedForeground = background === "transparent" ? RESULT_TERMINAL_THEME.background : background;
    background = foreground;
    foreground = swappedForeground;
  }

  style.color = foreground;
  if (background !== "transparent") {
    style.backgroundColor = background;
  }
  if (cell.isBold()) style.fontWeight = 700;
  if (cell.isItalic()) style.fontStyle = "italic";
  if (cell.isDim()) style.opacity = 0.72;
  const decorations: string[] = [];
  if (cell.isUnderline()) decorations.push("underline");
  if (cell.isStrikethrough()) decorations.push("line-through");
  if (decorations.length > 0) style.textDecoration = decorations.join(" ");
  if (cell.isInvisible()) style.visibility = "hidden";

  return style;
}

function extractTerminalLines(terminal: XTerm): TerminalLine[] {
  const lines: TerminalLine[] = [];
  const buffer = terminal.buffer.active;

  for (let lineIndex = 0; lineIndex <= buffer.baseY + buffer.cursorY; lineIndex += 1) {
    const bufferLine = buffer.getLine(lineIndex);
    if (!bufferLine) continue;

    let maxCellIndex = -1;
    const scanLimit = Math.min(bufferLine.length, terminal.cols);
    for (let cellIndex = 0; cellIndex < scanLimit; cellIndex += 1) {
      const cell = bufferLine.getCell(cellIndex);
      if (!cell) continue;
      if (cell.getChars() || cell.getCode() !== 0 || !cell.isAttributeDefault()) {
        maxCellIndex = cellIndex;
      }
    }

    if (maxCellIndex < 0) {
      lines.push({ spans: [] });
      continue;
    }

    const spans: TerminalSpan[] = [];
    for (let cellIndex = 0; cellIndex <= maxCellIndex; cellIndex += 1) {
      const cell = bufferLine.getCell(cellIndex);
      if (!cell || cell.getWidth() === 0) continue;
      const text = cell.getChars() || " ";
      const style = buildCellStyle(cell);
      const styleKey = serializeStyle(style);
      const previous = spans[spans.length - 1];
      if (previous && previous.styleKey === styleKey) {
        previous.text += text;
      } else {
        spans.push({ text, style, styleKey });
      }
    }

    lines.push({ spans });
  }

  return lines;
}

function ParsedTerminalRenderer({ text }: { text: string }) {
  const [lines, setLines] = useState<TerminalLine[]>([]);

  useEffect(() => {
    let cancelled = false;
    const terminal = new XTerm({
      cols: 4096,
      rows: 1,
      scrollback: 5000,
      allowTransparency: true,
      convertEol: true,
      disableStdin: true,
    });

    terminal.write(text || " ", () => {
      if (cancelled) {
        terminal.dispose();
        return;
      }
      setLines(extractTerminalLines(terminal));
      terminal.dispose();
    });

    return () => {
      cancelled = true;
      terminal.dispose();
    };
  }, [text]);

  if (lines.length === 0) {
    return <span className="tool-panel__empty tool-panel__empty--result">等待执行结果...</span>;
  }

  return (
    <div className="tool-plain-terminal" role="textbox" aria-readonly="true">
      {lines.map((line, lineIndex) => (
        <span key={`line-${lineIndex}`} className="tool-terminal-line">
          {line.spans.length === 0
            ? "\u00a0"
            : line.spans.map((span, spanIndex) => (
                <span key={`span-${lineIndex}-${spanIndex}`} style={span.style}>
                  {span.text}
                </span>
              ))}
        </span>
      ))}
    </div>
  );
}

function XTermRenderer({ text, variant, active = true }: { text: string; variant: "terminal" | "result"; active?: boolean }) {
  const hostRef = useRef<HTMLDivElement | null>(null);
  const terminalRef = useRef<XTerm | null>(null);
  const fitAddonRef = useRef<FitAddon | null>(null);
  const contentLengthRef = useRef(0);
  const stickToBottomRef = useRef(true);

  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;

    const terminal = new XTerm({
      convertEol: false,
      cursorBlink: false,
      disableStdin: true,
      fontFamily: 'ui-monospace, SFMono-Regular, Consolas, "Liberation Mono", Menlo, monospace',
      fontSize: 12.5,
      lineHeight: 1.55,
      scrollback: 5000,
      theme:
        variant === "result"
          ? {
              background: "#f8fffb",
              foreground: "#166534",
              cursor: "#166534",
            }
          : {
              background: "#111827",
              foreground: "#dbeafe",
              cursor: "#93c5fd",
            },
    });

    const fitAddon = new FitAddon();
    terminal.loadAddon(fitAddon);
    terminal.open(host);
    fitAddon.fit();

    terminal.onScroll(() => {
      const buffer = terminal.buffer.active;
      stickToBottomRef.current = buffer.baseY <= buffer.viewportY + 1;
    });

    if (text) {
      terminal.write(text);
      contentLengthRef.current = text.length;
      if (active) terminal.scrollToBottom();
    } else {
      contentLengthRef.current = 0;
    }

    const observer = new ResizeObserver(() => {
      fitAddon.fit();
      if (active && stickToBottomRef.current) terminal.scrollToBottom();
    });
    observer.observe(host);

    terminalRef.current = terminal;
    fitAddonRef.current = fitAddon;

    return () => {
      observer.disconnect();
      terminal.dispose();
      terminalRef.current = null;
      fitAddonRef.current = null;
      contentLengthRef.current = 0;
    };
  }, [variant]);

  useEffect(() => {
    const terminal = terminalRef.current;
    if (!terminal) return;

    const previousLength = contentLengthRef.current;
    if (text.length < previousLength) {
      terminal.clear();
      if (text) terminal.write(text);
    } else if (text.length > previousLength) {
      terminal.write(text.slice(previousLength));
    }
    contentLengthRef.current = text.length;
    if (active && stickToBottomRef.current) terminal.scrollToBottom();
  }, [text, active]);

  useEffect(() => {
    if (!active) return;
    const terminal = terminalRef.current;
    const fitAddon = fitAddonRef.current;
    if (!terminal || !fitAddon) return;
    fitAddon.fit();
    if (stickToBottomRef.current) terminal.scrollToBottom();
  }, [active]);

  return <div ref={hostRef} className={`tool-xterm tool-xterm--${variant}`} />;
}

function IconPopover({ label, children, icon }: { label: string; children: ReactNode; icon: ReactNode }) {
  const [open, setOpen] = useState(false);
  const hostRef = useRef<HTMLDivElement | null>(null);
  const [position, setPosition] = useState({ top: 0, right: 0 });

  useEffect(() => {
    if (!open) return;
    const node = hostRef.current;
    if (node) {
      const rect = node.getBoundingClientRect();
      setPosition({
        top: rect.bottom + 8,
        right: window.innerWidth - rect.right,
      });
    }
    const handlePointerDown = (event: PointerEvent) => {
      if (hostRef.current && !hostRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    const handleEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    window.addEventListener("pointerdown", handlePointerDown);
    window.addEventListener("keydown", handleEscape);
    return () => {
      window.removeEventListener("pointerdown", handlePointerDown);
      window.removeEventListener("keydown", handleEscape);
    };
  }, [open]);

  return (
    <div ref={hostRef} className={`tool-json-popover ${open ? "is-open" : ""}`}>
      <button
        type="button"
        className="tool-icon-button"
        aria-label={label}
        title={label}
        aria-expanded={open}
        onClick={(event) => {
          event.preventDefault();
          event.stopPropagation();
          setOpen((value) => !value);
        }}
      >
        {icon}
      </button>
      {open
        ? createPortal(
            <div
              className="tool-json-popover__panel"
              style={{ top: position.top, right: position.right }}
              onClick={(event) => {
                event.stopPropagation();
              }}
              onMouseDown={(event) => {
                event.stopPropagation();
              }}
              onPointerDown={(event) => {
                event.stopPropagation();
              }}
            >
              {children}
            </div>,
            document.body,
          )
        : null}
    </div>
  );
}

function ToolLivePanel({ text }: { text: string }) {
  const [expanded, setExpanded] = useState(true);
  const [height, setHeight] = useState(180);
  const lineCount = useMemo(() => countTerminalLines(text), [text]);

  const handleResizeStart = (event: ReactPointerEvent<HTMLButtonElement>) => {
    const startY = event.clientY;
    const startHeight = height;
    event.currentTarget.setPointerCapture(event.pointerId);
    const onMove = (moveEvent: PointerEvent) => {
      const nextHeight = Math.max(128, Math.min(560, startHeight + (moveEvent.clientY - startY)));
      setHeight(nextHeight);
    };
    const onUp = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onUp);
  };

  return (
    <div className="tool-panel tool-panel--terminal">
      <button
        type="button"
        className="tool-panel__head"
        onClick={() => setExpanded((value) => !value)}
        aria-expanded={expanded}
      >
        <span className="tool-panel__head-left">
          <span className="tool-panel__title-icon"><Icons.Terminal /></span>
          <span className="tool-panel__title">RUN</span>
        </span>
        <span className="tool-panel__head-right">
          <span className="tool-status-chip">{lineCount}</span>
          <span className="tool-status-chip">{expanded ? <Icons.ChevronUp /> : <Icons.ChevronDown />}</span>
        </span>
      </button>
      {expanded ? (
        <div className="tool-panel__body" style={{ height }}>
          <div className="tool-panel__content tool-panel__content--terminal">
            {text
              ? <XTermRenderer text={text} variant="terminal" active={expanded} />
              : <span className="tool-panel__empty">等待工具输出...</span>}
          </div>
          <button
            type="button"
            className="tool-panel__resize-button"
            aria-label="调整日志高度"
            onPointerDown={handleResizeStart}
          >
            <Icons.Grip />
          </button>
        </div>
      ) : null}
    </div>
  );
}

function ToolResultPanel({ outputText, liveOutputText, status, rawPage = false }: {
  outputText: string; liveOutputText?: string; status: "running" | "done" | "aborted"; rawPage?: boolean;
}) {
  const [height, setHeight] = useState(180);
  const result = useMemo(() => rawPage ? { primary: outputText, raw: outputText, meta: [] }
    : summarizeToolOutput(outputText, liveOutputText), [outputText, liveOutputText, rawPage]);
  const primary = result.primary || (status === "running" ? "等待执行结果..." : "");
  const terminalText = useMemo(() => rawPage ? outputText : extractTerminalTextFromOutput(outputText), [outputText, rawPage]);
  const handleResizeStart = (event: ReactPointerEvent<HTMLButtonElement>) => {
    const startY = event.clientY;
    const startHeight = height;
    event.currentTarget.setPointerCapture(event.pointerId);
    const onMove = (moveEvent: PointerEvent) => {
      const nextHeight = Math.max(128, Math.min(560, startHeight + (moveEvent.clientY - startY)));
      setHeight(nextHeight);
    };
    const onUp = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onUp);
  };

  if (!outputText && !liveOutputText) {
    return null;
  }

  return (
    <div className="tool-panel tool-panel--result">
      <div className="tool-panel__head">
        <span className="tool-panel__head-left">
          <span className="tool-panel__title-icon"><Icons.Checklist /></span>
          <span className="tool-panel__title">OUT</span>
        </span>
        <span className="tool-panel__head-right">
          {result.meta.slice(0, 4).map(([key, value]) => (
            <span key={key} className="tool-status-chip tool-status-chip--meta">
              <span className="tool-status-chip__label">{formatMetaLabel(key)}</span>
              <span>{value}</span>
            </span>
          ))}
          <IconPopover label="查看完整输出" icon={<Icons.Braces />}>
            <pre className="code-block tool-json">{result.raw}</pre>
          </IconPopover>
        </span>
      </div>
      <div className="tool-panel__body" style={{ height }}>
        <div className="tool-panel__content tool-panel__content--result">
          {terminalText !== null ? <ParsedTerminalRenderer text={terminalText} /> : <ParsedTerminalRenderer text={primary || " "} />}
        </div>
        <button
          type="button"
          className="tool-panel__resize-button"
          aria-label="调整结果高度"
          onPointerDown={handleResizeStart}
        >
          <Icons.Grip />
        </button>
      </div>
    </div>
  );
}

type SubagentToolPayload = {
  subagent_id?: string;
  name?: string;
  task?: string;
  status?: string;
};

function parseSubagentToolPayload(...sources: Array<string | null | undefined>): SubagentToolPayload | null {
  for (const source of sources) {
    // 历史工具块可能没有 liveOutputText；该字段是可选数据，不能假设一定存在。
    if (typeof source !== "string" || !source.trim()) continue;
    const payload: SubagentToolPayload = {};
    try {
      const parsed = JSON.parse(source) as Record<string, unknown>;
      if (typeof parsed.subagent_id === "string") payload.subagent_id = parsed.subagent_id;
      if (typeof parsed.name === "string") payload.name = parsed.name;
      if (typeof parsed.task === "string") payload.task = parsed.task;
    } catch {
      // 普通 CLI 文本输出不是 JSON，继续按行解析。
    }
    for (const line of source.split(/\r\n|\r|\n/)) {
      const match = /^(subagent_id|name|task|status): (.*)$/.exec(line);
      if (match) payload[match[1] as keyof SubagentToolPayload] = match[2];
    }
    if (payload.subagent_id) return payload;
  }
  return null;
}

function SubagentToolCard({
  title,
  toolName,
  argumentsText,
  outputText,
  liveOutputText,
  status,
  subagent,
  onOpenSubagent,
}: {
  title: string;
  argumentsText: string;
  outputText: string;
  liveOutputText?: string;
  status: "running" | "done" | "aborted";
  subagent: SubagentRunSummary;
  toolName?: string;
  onOpenSubagent?: (childSessionId: string) => void;
}) {
  return (
    <button
      type="button"
      className={`subagent-tool-card ${status}`}
      onClick={() => onOpenSubagent?.(subagent.child_session_id)}
    >
      <span className="subagent-tool-card__icon"><Icons.User /></span>
      <span className="subagent-tool-card__body">
        <strong>{subagent.name}</strong>
        <span>{toolName && title !== toolName ? title : (toolName || title) === "subagent_send_message" ? "已发送跟进消息" : subagent.task || "已创建子代理"}</span>
      </span>
      <span className="subagent-tool-card__action">查看子代理</span>
    </button>
  );
}

type ToolDetailRef = { sessionId: string; messageId: string; blockId: string };

function ToolCard({ title, toolName, argumentsText, outputText, liveOutputText, status, subagents, onOpenSubagent, detail }: {
  title: string;
  toolName?: string;
  argumentsText: string;
  outputText: string;
  liveOutputText?: string;
  status: "running" | "done" | "aborted";
  subagents?: SubagentRunSummary[];
  onOpenSubagent?: (childSessionId: string) => void;
  detail?: ToolDetailRef;
}) {
  const [expanded, setExpanded] = useState(status === "running");
  const [offsets, setOffsets] = useState([0]);
  const [detailPage, setDetailPage] = useState<{ text: string; next_offset: number | null } | null>(null);
  const [detailError, setDetailError] = useState("");
  const [retry, setRetry] = useState(0);
  const offset = offsets[offsets.length - 1];
  const detailSession = detail?.sessionId;
  const detailMessage = detail?.messageId;
  const detailBlock = detail?.blockId;
  const inputSummary = useMemo(() => expanded || !title ? summarizeToolArguments(argumentsText, title) : null,
    [expanded, argumentsText, title]);
  const outputSummary = useMemo(() => title ? null : summarizeToolOutput(outputText, liveOutputText),
    [title, outputText, liveOutputText]);
  const runText = liveOutputText ?? "";

  useEffect(() => {
    // Tool cards follow runtime state by default: open while running, collapse once settled.
    setExpanded(status === "running");
  }, [status]);

  useEffect(() => {
    if (!expanded || !detailSession || !detailMessage || !detailBlock) return;
    const controller = new AbortController();
    setDetailPage(null);
    setDetailError("");
    void getTranscriptToolDetail(detailSession, detailMessage, detailBlock, offset, controller.signal)
      .then((page) => { if (!controller.signal.aborted) setDetailPage(page); })
      .catch((error: Error) => { if (!controller.signal.aborted) setDetailError(error.message); });
    return () => controller.abort();
  }, [expanded, detailSession, detailMessage, detailBlock, offset, retry]);

  if ((toolName || title) === "subagent_create" || (toolName || title) === "subagent_send_message") {
    const payload = parseSubagentToolPayload(outputText, liveOutputText, argumentsText);
    const subagent = payload?.subagent_id
      ? subagents?.find((item) => item.subagent_id === payload.subagent_id)
      : undefined;
    if (subagent) {
      return (
        <SubagentToolCard
          title={title}
          toolName={toolName}
          argumentsText={argumentsText}
          outputText={outputText}
          liveOutputText={liveOutputText}
          status={status}
          subagent={subagent}
          onOpenSubagent={onOpenSubagent}
        />
      );
    }
  }

  return (
    <details className={`tool-card ${status}`} open={expanded} onToggle={(event) => setExpanded(event.currentTarget.open)}>
      <summary className="tool-header">
        <div className="tool-header__summary">
          <div className="tool-header__line">
            <svg className="tool-arrow" viewBox="0 0 24 24" width="14" height="14" stroke="currentColor" strokeWidth="2" fill="none" strokeLinecap="round" strokeLinejoin="round"><polyline points="9 18 15 12 9 6"></polyline></svg>
            <span className="tool-title__summary">{title || inputSummary?.primary || outputSummary?.primary}</span>
          </div>
          {expanded ? (
            <div className="tool-summary-metrics">
              {inputSummary?.meta.slice(0, 2).map(([key, value]) => (
                <span key={key} className="tool-metric">{value}</span>
              ))}
            </div>
          ) : null}
        </div>
        <div className="tool-status">
          {expanded ? (
            <IconPopover label="查看输入 JSON" icon={<Icons.Braces />}>
              <pre className="code-block tool-json">{inputSummary?.raw}</pre>
            </IconPopover>
          ) : null}
          {status === "running" ? (
            <span className="status-run"><Icons.Loader /> 执行中</span>
          ) : status === "aborted" ? (
            <span className="status-done status-done--aborted"><Icons.Close /> 已停止</span>
          ) : (
            <span className="status-done"><Icons.Check /> 完成</span>
          )}
        </div>
      </summary>
      {expanded && <div className="tool-body-wrapper">
        <div className="tool-body-inner">
          <div className="tool-body">
            {status === "running" ? <ToolLivePanel text={runText} /> : null}
            {status !== "running" && !detail && <ToolResultPanel outputText={outputText} liveOutputText={liveOutputText} status={status} />}
            {status !== "running" && detail && (
              <div className="tool-history-output">
                {detailPage ? (
                  <>
                    <ToolResultPanel outputText={detailPage.text} status={status} rawPage />
                    <div className="tool-history-output__navigation">
                      {offsets.length > 1 && <button type="button" onClick={() => setOffsets(offsets.slice(0, -1))}>上一段</button>}
                      {detailPage.next_offset !== null && <button type="button"
                        onClick={() => setOffsets([...offsets, detailPage.next_offset!])}>下一段</button>}
                    </div>
                  </>
                ) : detailError ? (
                  <div role="status">{detailError} <button type="button" onClick={() => setRetry(retry + 1)}>重试</button></div>
                ) : <div role="status">正在加载工具输出</div>}
              </div>
            )}
          </div>
        </div>
      </div>}
    </details>
  );
}

type Notice = { id: string; title: string; detail?: string; eventType: string; summary?: string };

function useCopy(content: string) {
  const [copyLabel, setCopyLabel] = useState("复制");
  useEffect(() => {
    if (copyLabel === "复制") return;
    const timer = window.setTimeout(() => setCopyLabel("复制"), 1800);
    return () => window.clearTimeout(timer);
  }, [copyLabel]);
  const copy = async () => {
    try { await copyTextToClipboard(content); setCopyLabel("已复制"); }
    catch { setCopyLabel("复制失败"); }
  };
  return { copy, copyLabel };
}

function RuntimeNotice({ notice, sessionId, auditSessionId, timestamp }: {
  notice: Notice; sessionId?: string; auditSessionId?: string; timestamp?: string | null;
}) {
  const { inferenceTelemetry } = useAppPreferences();
  const [open, setOpen] = useState(false);
  const [text, setText] = useState<string>();
  const [failed, setFailed] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const [raw, setRaw] = useState(false);
  const body = notice.summary ?? text;
  const { copy, copyLabel } = useCopy(body ?? "");
  const compact = notice.eventType === "context_compacted";
  const target = auditSessionId || sessionId;
  const interactive = (notice.eventType === "context_compacted" || notice.eventType === "skill_injected")
    && !!(notice.summary || auditSessionId || (sessionId && inferenceTelemetry));
  useEffect(() => {
    if (!open || !interactive) return;
    dialog.current?.showModal();
    if (notice.summary || !target) return;
    let current = true;
    getNoticeText(target, notice.id, !!auditSessionId).then(
      body => { if (current) setText(body); },
      () => { if (current) setFailed(true); },
    );
    return () => { current = false; };
  }, [open, interactive, target, notice.id, notice.summary, auditSessionId]);
  const banner = <>
    <span className="runtime-notice__header">
      <span className="runtime-notice__line" />
      <span className="runtime-notice__title">{notice.title}</span>
      <span className="runtime-notice__line" />
    </span>
    {notice.detail && <span className="runtime-notice__detail">{notice.detail}</span>}
    {timestamp && <TimestampBadge timestamp={timestamp} />}
  </>;
  if (!interactive) return <div className="runtime-notice" role="status">{banner}</div>;
  return <>
    <button type="button" className="runtime-notice" aria-haspopup="dialog"
      onClick={() => { setFailed(false); setText(undefined); setRaw(false); setOpen(true); }}>{banner}</button>
    {open && createPortal(<dialog className="notice-dialog" ref={dialog} aria-label={notice.title}
      onClose={() => setOpen(false)} onClick={e => { if (e.target === e.currentTarget) dialog.current?.close(); }}>
      <section>
        <header>
          <div className="notice-dialog__symbol">{compact ? <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinejoin="round" strokeLinecap="round"><path d="m3 7 9-4 9 4-9 4zM3 12l9 4 9-4M3 17l9 4 9-4"/></svg> : <Icons.Sparkles />}</div>
          <div className="notice-dialog__heading">
            <h2>{compact ? "上下文压缩" : "Skill 注入"}</h2>
            <span>{notice.detail}</span>
          </div>
          <div className="notice-dialog__modes" role="group" aria-label="查看方式">
            <button type="button" aria-pressed={!raw} onClick={() => setRaw(false)}>预览</button>
            <button type="button" aria-pressed={raw} onClick={() => setRaw(true)}>原文</button>
          </div>
          <button type="button" className="icon-button" title={copyLabel} disabled={!body} onClick={copy}>
            {copyLabel === "已复制" ? <Icons.Check /> : <Icons.Copy />}
          </button>
          <button type="button" className="icon-button" aria-label="关闭" onClick={() => dialog.current?.close()}><Icons.Close /></button>
        </header>
        <div className="notice-dialog__body" key={String(raw)}>
          {body == null ? <span role="status">{failed ? "读取失败，请关闭后重试" : "加载中…"}</span>
            : raw ? <pre>{body}</pre> : <NoticeMarkdown content={body} />}
        </div>
      </section>
    </dialog>, document.body)}
  </>;
}

function MessageEditor({ content, save, cancel }: { content: string; save: (value: string) => Promise<boolean>; cancel: () => void }) {
  const [value, setValue] = useState(content);
  const [saving, setSaving] = useState(false);
  const input = useRef<HTMLTextAreaElement>(null);
  useLayoutEffect(() => {
    const el = input.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = Math.min(Math.max(el.scrollHeight, 120), window.innerHeight * 0.56) + "px";
  }, [value]);
  const submit = async () => {
    if (saving || !value.trim()) return;
    setSaving(true);
    try { if (value === content || await save(value)) cancel(); }
    finally { setSaving(false); }
  };
  return <div className="user-bubble__edit-panel">
    <textarea ref={input} autoFocus aria-label="编辑消息" className="user-bubble__edit-textarea" value={value} disabled={saving}
      onChange={e => setValue(e.target.value)} onKeyDown={e => {
        if (e.nativeEvent.isComposing) return;
        if (e.key === "Escape") cancel();
        if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); void submit(); }
      }} />
    <div className="user-bubble__edit-actions">
      <button type="button" className="user-bubble__edit-cancel user-bubble__edit-icon-btn" disabled={saving} title="取消" onClick={cancel}><Icons.Close /></button>
      <button type="button" className="user-bubble__edit-save user-bubble__edit-icon-btn" disabled={saving || !value.trim()} title="保存" onClick={submit}><Icons.Check /></button>
    </div>
  </div>;
}

function MessageActions({ edit, rerun, fork, content, timestamp, disabled }: {
  edit: () => void; rerun: () => void; fork: () => void; content: string; timestamp?: string | null; disabled: boolean;
}) {
  const { copy, copyLabel } = useCopy(content);
  return <div className="message-actions" role="group" aria-label="消息操作">
    <button type="button" title="编辑" disabled={disabled} onClick={edit}><Icons.Pencil /></button>
    <button type="button" title="从此重跑" disabled={disabled} onClick={rerun}><Icons.Rerun /></button>
    <button type="button" title="从此创建分支" disabled={disabled} onClick={fork}><Icons.Fork /></button>
    <button type="button" title={copyLabel} onClick={copy}>{copyLabel === "已复制" ? <Icons.Check /> : <Icons.Copy />}</button>
    {copyLabel === "复制失败" && <span role="alert">{copyLabel}</span>}
    {timestamp && <TimestampBadge timestamp={timestamp} />}
  </div>;
}

type RowProps = Pick<ChatTimelineProps, "auditSessionId" | "onForkMessage" | "onRerunFromMessage" | "onEditMessage" |
  "onOpenSubagent" | "subagents" | "sessionId" | "transcriptStore" | "inferenceAttempts" | "onOpenInference"> & {
  item: ChatMessage;
  editingMessageId: string | null;
  handleStartEdit: (messageId: string, content: string) => void;
  hideReasoning: boolean;
  actionsDisabled: boolean;
  showMessageTimestamps: boolean;
};

const TimelineRow = memo(function TimelineRow({
  item, transcriptStore, editingMessageId, handleStartEdit, hideReasoning,
  onForkMessage, onRerunFromMessage, onEditMessage, onOpenSubagent,
  subagents, sessionId, auditSessionId, actionsDisabled, showMessageTimestamps, inferenceAttempts, onOpenInference,
}: RowProps) {
  const subscribe = useCallback((listener: () => void) => transcriptStore?.subscribeRow(item.id, listener) ?? (() => {}), [transcriptStore, item.id]);
  const getSnapshot = useCallback(() => transcriptStore?.get(item.id) ?? item, [transcriptStore, item]);
  const message = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
  const attempts = message.role === "assistant" && message.runId ? inferenceAttempts?.get(message.runId) : undefined;
  const metrics = attempts?.length && onOpenInference ? <InferenceMessageMetrics attempts={attempts} onOpen={onOpenInference} /> : null;
  const [expanded, setExpanded] = useState(false);
  const blocks = message.role === "assistant" ? message.blocks : [];
  const last = blocks[blocks.length - 1];
  const fold = message.role === "assistant" && !message.streaming && blocks.length > 1 &&
    last?.kind === "content" && !!last.finalAnswerId && last.status === "done" && !!last.content.trim() &&
    !blocks.some(b => b.kind === "tool" && b.status !== "done" ||
      b.kind === "content" && (b.status === "aborted" || b.status === "incomplete"));
  const actions = fold ? blocks.filter(b => b.kind === "tool").length : 0;
  const answer = message.role === "assistant" && !message.streaming && last?.kind === "content" && last.status === "done" ? last : null;
  const content = message.role === "user" ? message.content : answer?.content;
  const target = answer?.finalAnswerId || message.id;
  const editing = editingMessageId === message.id;
  const editor = editing && content !== undefined ? <MessageEditor content={content}
    save={value => onEditMessage?.(target, value) ?? Promise.resolve(false)} cancel={() => handleStartEdit("", "")} /> : null;
  const toolbar = sessionId && !auditSessionId && content && !editing && (message.role === "user" || answer?.finalAnswerId)
    ? <MessageActions content={content} disabled={actionsDisabled} timestamp={"timestamp" in message ? message.timestamp : null}
        edit={() => handleStartEdit(message.id, content)} rerun={() => onRerunFromMessage?.(target)} fork={() => onForkMessage?.(target)} /> : null;
  return message.role === "user" ? (
    <div className="message-row user">
      <div className={`bubble user-bubble${editing ? " user-bubble--editing" : ""}`}>
        {!!message.attached_files?.length && <div className="message-files">{message.attached_files.map(path => <FileReference key={path} path={path} inline />)}</div>}
        {editor ?? <MemoizedMarkdown content={message.content} />}
        {showMessageTimestamps && message.timestamp && <TimestampBadge timestamp={message.timestamp} />}
        {toolbar}
      </div>
    </div>
  ) : message.role === "system_event" ? (
    <RuntimeNotice notice={message} sessionId={sessionId} auditSessionId={auditSessionId}
      timestamp={showMessageTimestamps ? message.timestamp : null} />
  ) : message.role === "elicitation_response" ? (
    <div key={message.id} className="message-row message-row--elicitation-response">
      <div className="elicitation-response-bubble">
        <div className="elicitation-response-bubble__eyebrow">
          <span className="elicitation-response-bubble__dot" />
          <span>问题已回复</span>
        </div>
        <div className="elicitation-response-bubble__title">{message.title}</div>
        <div className="elicitation-response-bubble__summary">{message.summary}</div>
        <div className="elicitation-response-bubble__answers">
          {message.answers.map((answer) => (
            <div key={answer.id} className="elicitation-response-bubble__answer">
              <span>{answer.header}</span>
              <strong>{answer.value}</strong>
            </div>
          ))}
        </div>
      </div>
    </div>
  ) : (
    <div key={message.id} className="message-row assistant">
      <div className="assistant-content">
        {fold && <button className="turn-activity" type="button" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
          <Icons.ChevronRight />
          {message.elapsedMs != null && `用时 ${formatElapsedMs(message.elapsedMs)} · `}
          {actions ? `执行 ${actions} 次动作` : "查看过程"}
        </button>}
        {renderAssistantSegments(fold && !expanded ? [last] : message.blocks).map((segment) =>
          segment.kind === "tool" ? (
            <ToolCard
              key={segment.id}
              title={segment.block.title}
              toolName={segment.block.toolName}
              argumentsText={segment.block.argumentsText}
              outputText={segment.block.outputText}
              liveOutputText={segment.block.liveOutputText}
              status={segment.block.status}
              subagents={subagents}
              onOpenSubagent={onOpenSubagent}
              detail={segment.block.detailAvailable && sessionId ? {
                sessionId, messageId: message.id, blockId: segment.block.id,
              } : undefined}
            />
          ) : (
            <div key={segment.id} className="text-bubble">
              {segment.blocks.map((block) =>
                block.kind === "reasoning" ? (
                  <ReasoningBlock key={block.id} block={block} message={message} hideReasoning={hideReasoning} />
                ) : block.kind === "runtime_notice" ? (
                  <RuntimeNotice key={block.id} notice={block} sessionId={sessionId} auditSessionId={auditSessionId} />
                ) : (
                  editor && block.id === answer?.id ? <div key={block.id}>{editor}</div> : <MemoizedMarkdown key={block.id} content={block.content} streaming={block.status === "streaming"} />
                ),
              )}
            </div>
          ),
        )}
      </div>
      <div className={`assistant-sidecar${metrics ? " assistant-sidecar--with-metrics" : ""}`}>
        {showMessageTimestamps && message.timestamp ? (
          <TimestampBadge timestamp={message.timestamp} />
        ) : null}
        <AssistantStatusBadge message={message} />
        {message.streaming && message.responseStartedAt ? (
          <LiveElapsedBadge startTime={message.responseStartedAt} />
        ) : !fold && message.elapsedMs !== null && message.elapsedMs >= 0 ? (
          <div className="elapsed-badge">{formatElapsedMs(message.elapsedMs)}</div>
        ) : null}
        {metrics}
        {toolbar}
      </div>
    </div>
  );
});

export function ChatTimeline(props: ChatTimelineProps) {
  const {
    contentRef, scrollElement, scrollToLatestRef, transcriptStore, loading, messages,
    subagents, sessionId, actionsDisabled = false, showMessageTimestamps = false,
    historyPage, inferenceAttempts,
  } = props;
  const { hideReasoning } = useAppPreferences();
  const [editingMessageId, setEditingMessageId] = useState<string | null>(null);
  const handlers = useRef(props);
  handlers.current = props;
  const actions = useMemo(() => ({
    handleStartEdit: (id: string) => setEditingMessageId(id || null),
    onForkMessage: (id: string) => handlers.current.onForkMessage?.(id),
    onRerunFromMessage: (id: string) => handlers.current.onRerunFromMessage?.(id),
    onEditMessage: (id: string, content: string) => handlers.current.onEditMessage?.(id, content) ?? Promise.resolve(false),
    onOpenSubagent: (id: string) => handlers.current.onOpenSubagent?.(id),
    onOpenInference: () => handlers.current.onOpenInference?.(),
  }), []);
  const virtual = scrollElement !== undefined;
  const history = useHistoryWindow(sessionId, historyPage, messages);
  const { count, offset, setRange } = history;
  const editIndex = editingMessageId ? history.findRow(editingMessageId) : -1;
  const getScrollElement = useCallback(() => scrollElement ?? null, [scrollElement]);
  const getItemKey = useCallback((index: number) => index < offset ? `history-${index}` : messages[index - offset].id, [messages, offset]);
  const estimateSize = useCallback(() => 120, []);
  const virtualizer = useVirtualizer({
    count,
    enabled: virtual,
    getScrollElement,
    getItemKey,
    estimateSize,
    gap: 10,
    paddingStart: 24,
    scrollPaddingStart: 16,
    paddingEnd: 40,
    overscan: 5,
    anchorTo: "end",
    followOnAppend: "auto",
    scrollEndThreshold: 80,
    rangeExtractor: (range) => {
      const indexes = defaultRangeExtractor(range);
      return editIndex >= 0 && !indexes.includes(editIndex) ? [...indexes, editIndex].sort((a, b) => a - b) : indexes;
    },
  });
  const initialized = useRef(false);
  useLayoutEffect(() => {
    if (!messages.length) initialized.current = false;
    if (scrollElement && !loading && !initialized.current && messages.length) {
      initialized.current = true;
      virtualizer.scrollToEnd();
    }
    if (!scrollToLatestRef) return;
    scrollToLatestRef.current = () => virtualizer.scrollToEnd();
    return () => { scrollToLatestRef.current = null; };
  }, [loading, messages.length, scrollToLatestRef, scrollElement, virtualizer]);

  const visibleItems = virtualizer.getVirtualItems();
  const viewportHeight = virtualizer.scrollRect?.height ?? 0;
  const start = virtualizer.range?.startIndex ?? 0;
  const end = virtualizer.range?.endIndex ?? -1;
  const [target, setTarget] = useState<PromptMark | null>(null);
  const [highlight, setHighlight] = useState<{ id: string } | null>(null);
  useEffect(() => {
    if (target) {
      setRange({ start: Math.max(0, target.index - 12), end: target.index + 15 });
    } else if (!loading && offset && initialized.current && end >= 0) {
      setRange({ start: Math.max(0, start - 6), end: end + 7 });
    }
  }, [start, end, loading, offset, setRange, target]);
  const scrollTop = virtualizer.scrollOffset ?? 0;
  const atBottom = scrollTop + viewportHeight >= virtualizer.getTotalSize() - 3;
  const topRow = visibleItems.find(row => row.end > scrollTop + 16)?.index ?? start;
  const visiblePrompts = visibleItems.filter(row => row.end > scrollTop &&
    row.start < scrollTop + viewportHeight && history.at(row.index)?.role === "user").map(row => row.index);
  const flash = (id: string) => {
    setHighlight({ id });
    // Repeat clicks on the same bubble should restart its pulse.
    scrollElement?.querySelector(".is-located .user-bubble")?.getAnimations?.()
      .filter(animation => animation instanceof CSSAnimation && animation.animationName === "prompt-locate")
      .forEach(animation => { animation.currentTime = 0; });
  };
  const jump = (mark: PromptMark) => {
    const item = history.at(mark.index);
    if (item && visiblePrompts.includes(mark.index)) {
      setTarget(null);
      flash(item.id);
      return;
    }
    setHighlight(null);
    setTarget({ ...mark });
  };
  const located = target && history.at(target.index);
  const ready = located?.role === "user" ? located.id : null;
  useEffect(() => {
    if (!target || !scrollElement) return;
    const cancel = () => setTarget(null);
    const interrupt = (e: Event) => { if (!e.defaultPrevented) cancel(); };
    scrollElement.addEventListener("wheel", interrupt, { passive: true });
    scrollElement.addEventListener("touchstart", interrupt, { passive: true });
    scrollElement.addEventListener("pointerdown", interrupt);
    return () => {
      scrollElement.removeEventListener("wheel", interrupt);
      scrollElement.removeEventListener("touchstart", interrupt);
      scrollElement.removeEventListener("pointerdown", interrupt);
    };
  }, [target, scrollElement]);
  useLayoutEffect(() => {
    if (!target || !ready || !scrollElement) return;
    const from = scrollElement.scrollTop;
    const destination = () => virtualizer.getOffsetForIndex(target.index, "start")?.[0] ?? from;
    const distance = destination() - from;
    const height = scrollElement.clientHeight;
    const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const duration = reduce ? 0 : Math.min(620, 230 + Math.sqrt(Math.abs(distance)) * 6);
    const far = Math.abs(distance) > height * 3;
    const list = scrollElement.querySelector<HTMLElement>(".chat-virtual-list");
    const began = performance.now();
    let frame = 0;
    let settled = 0;
    const move = (now: number) => {
      const t = duration ? Math.min(1, Math.max(0, now - began) / duration) : 1;
      const to = destination();
      // Skip unmounted pages at the midpoint of a long move, while the list is faded out.
      if (far && t < 1) {
        const span = Math.sign(distance) * height * .62;
        if (list) list.style.opacity = String(Math.min(1, Math.abs(2 * t - 1) * 1.6));
        scrollElement.scrollTop = t < .5 ? from + span * (2*t) ** 3 : to - span * (2 - 2*t) ** 3;
      } else {
        if (list) list.style.opacity = "";
        scrollElement.scrollTop = from + (to - from) * (t * t * (3 - 2 * t));
      }
      if (t === 1 && (Math.abs(scrollElement.scrollTop - to) < 2 || now - began > duration + 200)) {
        if (++settled >= 3) {
          setHighlight({ id: ready });
          setTarget(null);
          return;
        }
      }
      frame = requestAnimationFrame(move);
    };
    frame = requestAnimationFrame(move);
    return () => {
      cancelAnimationFrame(frame);
      if (list) list.style.opacity = "";
    };
  }, [target, ready, scrollElement, virtualizer]);
  useEffect(() => {
    if (!highlight) return;
    const timer = window.setTimeout(() => setHighlight(null), 1100);
    return () => clearTimeout(timer);
  }, [highlight]);

  const renderRow = (item: ChatMessage) => (
    <TimelineRow key={item.id} item={item} {...actions} transcriptStore={transcriptStore}
      sessionId={sessionId} auditSessionId={props.auditSessionId} subagents={subagents} hideReasoning={hideReasoning} inferenceAttempts={inferenceAttempts}
      editingMessageId={item.id === editingMessageId ? editingMessageId : null}
      actionsDisabled={actionsDisabled} showMessageTimestamps={showMessageTimestamps} />
  );

  return (
    <>
    {virtual && !loading && <PromptRail key={`${sessionId}:${historyPage?.revision ?? 0}`} sessionId={sessionId} revision={historyPage?.revision ?? 0} offset={offset} marks={history.prompts} visible={visiblePrompts} current={atBottom ? count - 1 : topRow} height={viewportHeight} jump={jump} />}
    {history.error && <div className="prompt-history-error" role="alert">{history.error} <button onClick={history.retry}>重试</button></div>}
    <div ref={contentRef} className={virtual ? "chat-container chat-container--virtual" : "chat-container"}>
      {loading ? (
        <div className="welcome-screen anim-enter">
          <div className="welcome-icon"><Icons.Sparkles /></div>
          <h2>AetherCore Workbench</h2>
          <p>正在加载会话内容...</p>
        </div>
      ) : null}

      {!loading && messages.length === 0 ? (
        <div className="welcome-screen anim-enter">
          <div className="welcome-icon"><Icons.Sparkles /></div>
          <h2>AetherCore Workbench</h2>
          <p>输入任务指令，或在左侧上传文件与技能定义。</p>
        </div>
      ) : null}

      {virtual ? (
        <div className="chat-virtual-list" style={{ height: virtualizer.getTotalSize() }}>
          {visibleItems.map(row => {
            const item = history.at(row.index);
            return <div key={row.key} ref={item ? virtualizer.measureElement : undefined} data-index={row.index}
              className={`chat-virtual-list__row${highlight && item?.id === highlight.id ? " is-located" : ""}`}
              style={{ transform: `translateY(${row.start}px)` }}>
              {item ? renderRow(item) : <div className="prompt-history-placeholder" aria-label="正在加载历史消息" />}
            </div>;
          })}
        </div>
      ) : messages.map(renderRow)}
    </div>
    </>
  );
}
