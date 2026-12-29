import { memo, useDeferredValue, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { FileReference, workspacePath } from "../../components/workbench/ChatMedia";
import { marked, Marked } from "marked";
import hljs from "highlight.js/lib/core";
import bash from "highlight.js/lib/languages/bash";
import css from "highlight.js/lib/languages/css";
import diff from "highlight.js/lib/languages/diff";
import javascript from "highlight.js/lib/languages/javascript";
import json from "highlight.js/lib/languages/json";
import markdown from "highlight.js/lib/languages/markdown";
import plaintext from "highlight.js/lib/languages/plaintext";
import powershell from "highlight.js/lib/languages/powershell";
import python from "highlight.js/lib/languages/python";
import sql from "highlight.js/lib/languages/sql";
import typescript from "highlight.js/lib/languages/typescript";
import xml from "highlight.js/lib/languages/xml";
import yaml from "highlight.js/lib/languages/yaml";
import "highlight.js/styles/github-dark-dimmed.css";

import type { AssistantBlock, AssistantSegment } from "./types";

hljs.registerLanguage("bash", bash);
hljs.registerLanguage("sh", bash);
hljs.registerLanguage("shell", bash);
hljs.registerLanguage("css", css);
hljs.registerLanguage("diff", diff);
hljs.registerLanguage("javascript", javascript);
hljs.registerLanguage("js", javascript);
hljs.registerLanguage("json", json);
hljs.registerLanguage("markdown", markdown);
hljs.registerLanguage("md", markdown);
hljs.registerLanguage("plaintext", plaintext);
hljs.registerLanguage("text", plaintext);
hljs.registerLanguage("txt", plaintext);
hljs.registerLanguage("powershell", powershell);
hljs.registerLanguage("ps1", powershell);
hljs.registerLanguage("python", python);
hljs.registerLanguage("py", python);
hljs.registerLanguage("sql", sql);
hljs.registerLanguage("typescript", typescript);
hljs.registerLanguage("ts", typescript);
hljs.registerLanguage("tsx", typescript);
hljs.registerLanguage("html", xml);
hljs.registerLanguage("xml", xml);
hljs.registerLanguage("yaml", yaml);
hljs.registerLanguage("yml", yaml);

marked.setOptions({ breaks: true, gfm: true });

type MarkdownPart = { type: "html"; content: string } | { type: "code"; code: string; language: string; lineCount: number; key: string; streaming?: boolean };

// 注入正文只读展示，禁止加载远端图片或执行内嵌 HTML。
const literal = (text: string) => text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
// 模型文本不可信，只让解析器插入占位符。文件权限和地址由工作台解析。
function renderLink(href: string, label: string, inline: boolean) {
    const escape = (text: string) => literal(text).replace(/"/g, "&quot;");
    if (/^https?:\/\//i.test(href) || /^mailto:/i.test(href)) {
        return `<a href="${escape(href)}" target="_blank" rel="noopener noreferrer">${literal(label || href)}</a>`;
    }
    const path = workspacePath(href);
    if (!path) return literal(label || href);
    return `<span data-media-path="${escape(path)}" data-label="${escape(label)}" data-inline="${inline}"></span>`;
}

const chatMarkdown = new Marked({ gfm: true, breaks: true, renderer: {
    html: token => literal(token.text),
    image: token => renderLink(token.href, token.text, true),
    link: token => renderLink(token.href, token.text, false),
} });

function MarkdownHtml({ content }: { content: string }) {
    const root = useRef<HTMLDivElement>(null);
    const html = useMemo(() => ({ __html: content }), [content]);
    const [slots, setSlots] = useState<HTMLElement[]>([]);
    useLayoutEffect(() => {
        if (!root.current || (!slots.length && !content.includes("data-media-path="))) return;
        // 流式正文追加时复用已挂载的媒体节点，避免每个 token 都重新签发链接和加载图片。
        const next = Array.from(root.current.querySelectorAll<HTMLElement>("[data-media-path]"), (slot, i) => {
            const old = slots[i];
            if (old && old !== slot && old.dataset.mediaPath === slot.dataset.mediaPath
                && old.dataset.label === slot.dataset.label && old.dataset.inline === slot.dataset.inline) {
                slot.replaceWith(old);
                return old;
            }
            return slot;
        });
        if (next.length !== slots.length || next.some((slot, i) => slots[i] !== slot)) setSlots(next);
    }, [content, slots]);
    return <>
        <div ref={root} dangerouslySetInnerHTML={html} />
        {slots.map((slot, i) => createPortal(
            <FileReference path={slot.dataset.mediaPath!} label={slot.dataset.label} inline={slot.dataset.inline === "true"} />, slot, String(i),
        ))}
    </>;
}

const noticeMarkdown = new Marked({ gfm: true, breaks: true, renderer: {
    html: token => literal(token.text),
    image: token => literal(token.raw),
    link: token => literal(token.raw),
} });

export const NoticeMarkdown = memo(function NoticeMarkdown({ content }: { content: string }) {
    const html = noticeMarkdown.parse(content, { async: false });
    return <div className="notice-document" dangerouslySetInnerHTML={{ __html: html }} />;
});

export async function copyTextToClipboard(value: string) {
    if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(value);
        return;
    }

    const textarea = document.createElement("textarea");
    textarea.value = value;
    textarea.setAttribute("readonly", "true");
    textarea.style.position = "fixed";
    textarea.style.top = "-9999px";
    textarea.style.left = "-9999px";
    document.body.appendChild(textarea);
    textarea.select();

    try {
        const copied = document.execCommand("copy");
        if (!copied) {
            throw new Error("copy command rejected");
        }
    } finally {
        document.body.removeChild(textarea);
    }
}

function parseMarkdownWithCodeBlocks(text: string): MarkdownPart[] {
  const safeText = text || "";
    const parts: MarkdownPart[] = [];
    const codeBlockRegex = /```(\w*)?\s*\n?([\s\S]*?)```/g;
    let lastIndex = 0;
    let match;
    let codeBlockIndex = 0;

    while ((match = codeBlockRegex.exec(safeText)) !== null) {
        if (match.index > lastIndex) {
            const htmlPart = safeText.slice(lastIndex, match.index);
            parts.push({ type: "html", content: chatMarkdown.parse(htmlPart) as string });
        }
        const language = (match[1] || "plaintext").trim();
        const code = match[2] || "";
        const lineCount = code.split("\n").length;
        parts.push({ type: "code", code, language, lineCount, key: `code-block-${codeBlockIndex}`, streaming: false });
        codeBlockIndex++;
        lastIndex = match.index + match[0].length;
    }

    if (lastIndex < safeText.length) {
        const remaining = safeText.slice(lastIndex);
        const unclosedMatch = remaining.match(/```(\w*)?\s*\n?([\s\S]*)$/);
        if (unclosedMatch) {
            const language = (unclosedMatch[1] || "plaintext").trim();
            const code = unclosedMatch[2] || "";
            const lineCount = code.split("\n").length;
            parts.push({ type: "code", code, language, lineCount, key: `code-block-${codeBlockIndex}`, streaming: true });
        } else {
            parts.push({ type: "html", content: chatMarkdown.parse(remaining) as string });
        }
    }

    if (parts.length === 0 && safeText.trim()) {
        parts.push({ type: "html", content: chatMarkdown.parse(safeText) as string });
    }

    return parts;
}

function CodeBlock({ code, language, lineCount, streaming = false }: { code: string; language: string; lineCount: number; streaming?: boolean }) {
    const validLang = hljs.getLanguage(language) ? language : "plaintext";
    const [expanded, setExpanded] = useState<boolean | null>(null);
    const isOpen = expanded ?? (streaming || lineCount <= 15);
    const highlighted = useMemo(() => isOpen && !streaming ? hljs.highlight(code, { language: validLang }).value : null,
        [code, validLang, isOpen, streaming]);
    const shouldCollapse = !streaming && lineCount > 15;
    const [copyLabel, setCopyLabel] = useState("复制");
    const resetTimerRef = useRef<number | null>(null);

    useEffect(() => {
        return () => {
            if (resetTimerRef.current !== null) {
                window.clearTimeout(resetTimerRef.current);
            }
        };
    }, []);

    const handleCopy = async (event: React.MouseEvent<HTMLButtonElement>) => {
        event.preventDefault();
        event.stopPropagation();

        if (resetTimerRef.current !== null) {
            window.clearTimeout(resetTimerRef.current);
        }

        try {
            await copyTextToClipboard(code);
            setCopyLabel("已复制!");
        } catch (err) {
            console.error("复制失败", err);
            setCopyLabel("复制失败");
        }

        resetTimerRef.current = window.setTimeout(() => {
            setCopyLabel("复制");
            resetTimerRef.current = null;
        }, 1800);
    };

    return (
        <details
            className={`code-block-wrapper ${shouldCollapse ? "collapsible" : ""} ${streaming ? "streaming" : ""}`}
            open={isOpen}
            onToggle={(event) => {
                if (event.currentTarget.open !== isOpen) setExpanded(event.currentTarget.open);
            }}
        >
            <summary className="code-header">
                <div className="code-header-left">
                    <svg className="code-toggle-icon" viewBox="0 0 24 24" width="14" height="14" stroke="currentColor" strokeWidth="2" fill="none" strokeLinecap="round" strokeLinejoin="round"><polyline points="9 18 15 12 9 6"></polyline></svg>
                    <span className="code-lang">{validLang}</span>
                </div>
                <div className="code-header-right">
                    {shouldCollapse ? <span className="code-expand-label">{lineCount} 行</span> : ""}
                    <button className={`copy-button${copyLabel === "已复制!" ? " copied" : ""}`} type="button" onClick={(event) => void handleCopy(event)}>
                        <svg viewBox="0 0 24 24" width="14" height="14" stroke="currentColor" strokeWidth="2" fill="none" strokeLinecap="round" strokeLinejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>
                        <span>{copyLabel}</span>
                    </button>
                </div>
            </summary>
            {isOpen && <div className="code-content-wrapper">
                <div className="code-content-inner">
                    {highlighted !== null
                        ? <pre><code className={`hljs language-${validLang}`} dangerouslySetInnerHTML={{ __html: highlighted }} /></pre>
                        : <pre><code className={`hljs language-${validLang}`}>{code}</code></pre>}
                </div>
            </div>}
        </details>
    );
}

const STREAM_SEGMENT_CHARS = 4_096;
const STREAM_TAIL_CHARS = 16_384;

const MarkdownParts = memo(function MarkdownParts({ content }: { content: string }) {
    const parts = useMemo(() => parseMarkdownWithCodeBlocks(content), [content]);
    return parts.map((part, index) => part.type === "code"
        ? <CodeBlock key={part.key} code={part.code} language={part.language} lineCount={part.lineCount} streaming={part.streaming} />
        : <MarkdownHtml key={`html-${index}`} content={part.content} />);
});

export const MemoizedMarkdown = memo(function MemoizedMarkdown({ content = "", streaming = false }: { content?: string; streaming?: boolean }) {
    const deferred = useDeferredValue(content);
    const text = streaming ? deferred : content;
    const segmentsRef = useRef({ prefix: "", parts: [] as string[] });
    if (!streaming || !text.startsWith(segmentsRef.current.prefix)) {
        segmentsRef.current = { prefix: "", parts: [] };
    }
    const { prefix, parts } = segmentsRef.current;
    let tail = text.slice(prefix.length);
    let stableParts = parts;
    if (streaming && tail.length >= STREAM_SEGMENT_CHARS && /\n\s*\n/.test(tail)) {
        // 留下最后两个 Markdown token，等后续分片补齐未闭合的段落、列表或代码。
        const tokens = marked.lexer(tail.slice(0, STREAM_TAIL_CHARS));
        const boundary = tokens.slice(0, -2).reduce((length, token) => length + token.raw.length, 0);
        if (boundary >= STREAM_SEGMENT_CHARS) {
            const section = tail.slice(0, boundary);
            stableParts = [...parts, section];
            segmentsRef.current = { prefix: prefix + section, parts: stableParts };
            tail = tail.slice(boundary);
        }
    }
    if (!text) return null;

    return (
        <div className="markdown-body">
            {stableParts.map((part, index) => <MarkdownParts key={index} content={part} />)}
            {streaming && tail.length > STREAM_TAIL_CHARS
                ? <div className="markdown-stream-tail">{tail}</div>
                : <MarkdownParts content={tail} />}
        </div>
    );
});

export function renderAssistantSegments(blocks: AssistantBlock[]): AssistantSegment[] {
    const segments: AssistantSegment[] = [];
    let currentBubble: Array<Extract<AssistantBlock, { kind: "reasoning" | "content" | "runtime_notice" }>> = [];

    for (const block of blocks) {
        if (block.kind === "tool") {
            if (currentBubble.length > 0) {
                segments.push({ id: `bubble-${currentBubble[0].id}`, kind: "bubble", blocks: currentBubble });
                currentBubble = [];
            }
            segments.push({ id: `tool-${block.id}`, kind: "tool", block });
            continue;
        }
        if (block.kind === "elapsed") {
            continue;
        }
        currentBubble.push(block as Extract<AssistantBlock, { kind: "reasoning" | "content" | "runtime_notice" }>);
    }

    if (currentBubble.length > 0) {
        segments.push({ id: `bubble-${currentBubble[0].id}`, kind: "bubble", blocks: currentBubble });
    }

    return segments;
}

export function formatTokenCount(value: number) {
    if (!Number.isFinite(value) || value <= 0) return "0";
    if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(2).replace(/\.00$/, "")}M`;
    if (value >= 1_000) return `${(value / 1_000).toFixed(1).replace(/\.0$/, "")}k`;
    return String(Math.round(value));
}

export function formatElapsedMs(ms: number | null) {
    if (ms === null) return null;
    if (ms < 1000) return `${ms}ms`;
    if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`;
    const minutes = Math.floor(ms / 60000);
    const seconds = Math.round((ms % 60000) / 1000);
    return `${minutes}m ${seconds}s`;
}

export function formatTimestamp(ms: number): { label: string; title: string } | null {
    if (!Number.isFinite(ms) || ms <= 0) return null;
    const date = new Date(ms);
    if (Number.isNaN(date.getTime())) return null;

    const pad = (n: number) => String(n).padStart(2, "0");
    const label = `${pad(date.getHours())}:${pad(date.getMinutes())}`;
    const title = `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;

    return { label, title };
}
