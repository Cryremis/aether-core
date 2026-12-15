import { useEffect, useRef, useState } from "react";
import { requestMemory, type MemoryData, type MemorySettings } from "../../api/client";
import "./memory.css";

const flags: [keyof MemorySettings, string, string][] = [
  ["use_memory", "使用个人记忆", "在对话中参考已启用的偏好。当前要求优先。"],
  ["auto_learn", "自动学习", "自动总结并保存长期偏好。"],
  ["search_history", "跨会话查找", "允许助手在需要时查找其他会话的消息、回执和工作区文件。"],
  ["temporary", "临时会话", "此会话不使用或贡献个人记忆，也不参与跨会话查找。"],
];

const icons = {
  编辑: "M4 20l5-1L20 8l-4-4L5 15z M13 7l4 4",
  删除: "M3 6h18M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7M14 10v7",
  启用: "M6 4l13 8-13 8z", 停用: "M8 5v14M16 5v14",
  添加记忆: "M12 4v16M4 12h16", 保存: "M4 12l5 5L20 6", 取消: "M5 5l14 14M19 5L5 19",
};

function Icon({ name, disabled, click }: { name: keyof typeof icons; disabled?: boolean; click?: () => void }) {
  return <button type={click ? "button" : "submit"} title={name} aria-label={name}
    disabled={disabled} onClick={click}>
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round"><path d={icons[name]} /></svg>
  </button>;
}

export function MemoryPanel({ sessionId }: { sessionId?: string }) {
  const [data, setData] = useState<MemoryData>();
  const [editing, setEditing] = useState("");
  const [text, setText] = useState("");
  const [query, setQuery] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const seq = useRef(0);
  const [expanded, setExpanded] = useState("");
  const list = useRef<HTMLDivElement>(null);
  const timer = useRef<number | undefined>(undefined);
  async function send(path = "", method = "GET", body?: object, page = data?.page ?? 1, term = query) {
    const id = ++seq.current;
    setBusy(true);
    setError("");
    try {
      const response = await requestMemory(sessionId, path, method, body, page, term);
      if (id !== seq.current) return;
      if (response.page !== data?.page || method === "GET") list.current?.scrollTo(0, 0);
      setExpanded("");
      setData(response);
      setEditing("");
    } catch (e) {
      if (id === seq.current) setError((e as Error).message);
    } finally {
      if (id === seq.current) setBusy(false);
    }
  }
  useEffect(() => { void send(); return () => { seq.current++; window.clearTimeout(timer.current); }; }, [sessionId]);
  const items = data?.entries ?? [];
  const pages = data ? Math.max(1, Math.ceil(data.matched / data.page_size)) : 1;
  function search(value: string) {
    setQuery(value);
    setBusy(true);
    seq.current++;
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => void send("", "GET", undefined, 1, value), 220);
  }
  const editor = <form className="memory-editor" onSubmit={e => {
    e.preventDefault();
    const isNew = editing === "new";
    if (isNew) setQuery("");
    void send(isNew ? "/entries" : "/entries/" + editing, isNew ? "POST" : "PATCH",
      { content: text.trim() }, isNew ? 1 : data?.page, isNew ? "" : query);
  }}>
    <textarea autoFocus rows={Math.min(8, Math.max(3, Math.ceil(text.length / 38)))} aria-label="记忆内容" placeholder="例如，实验报告里把目标值和实测值分开列出。" value={text}
      maxLength={4096} onChange={e => setText(e.target.value)} />
    <div className="memory-actions"><small>{text.length} / 4096</small>
      <Icon name="取消" click={() => setEditing("")} />
      <Icon name="保存" disabled={busy || !text.trim()} />
    </div>
  </form>;
  return <section className="memory-panel" aria-busy={busy}>
    {error && <div role="alert">{error} {!data && <button onClick={() => void send()}>重试</button>}</div>}
    {!data && !error && <p>正在加载记忆…</p>}
    {data && <>
      {flags.map(([key, title, hint]) => key === "temporary" && !sessionId ? null :
        <div className="memory-option" key={key}>
          <div>{title} <span title={hint} aria-label={hint} tabIndex={0} className="memory-help">?</span></div>
          <button role="switch" aria-checked={data.settings[key]} aria-label={title}
            disabled={busy || !!editing} className={"toggle-switch " + (data.settings[key] ? "on" : "")}
            onClick={() => void send("", "PATCH", { [key]: !data.settings[key] })}>
            <span className="toggle-switch__thumb" /></button>
        </div>)}
      <div className="memory-option">
        <div>个人指令 <span className="memory-help" title="Markdown · 应用于普通会话，独立于个人记忆开关">?</span></div>
        <div className="memory-actions">
          {editing === "md" ? <>
            <Icon name="取消" click={() => setEditing("")} />
            <Icon name="保存" disabled={busy} click={() => void send("", "PATCH", { instructions: text })} />
          </> : <Icon name="编辑" disabled={busy || !!editing} click={() => { setText(data.instructions); setEditing("md"); }} />}
        </div>
      </div>
      {editing === "md" && <textarea autoFocus rows={8} aria-label="个人指令" value={text}
        maxLength={16384} onChange={e => setText(e.target.value)} />}
      <div className="memory-head"><h4>个人记忆 <span>{query ? data.matched + " / " : ""}{data.total}</span></h4>
        <input type="search" aria-label="搜索记忆" placeholder="搜索记忆" maxLength={512} value={query}
          disabled={!!editing} onChange={e => search(e.target.value)} />
        <Icon name="添加记忆" disabled={busy || !!editing} click={() => { setEditing("new"); setText(""); }} />
      </div>
      <div className="memory-list" ref={list}>
      {editing === "new" && editor}
      {items.map(item => {
        const path = "/entries/" + item.id;
        const active = item.state === "active";
        const open = expanded === item.id;
        return <article key={item.id}>
          {editing === item.id ? editor : <>
            <div className="memory-line">
              <button type="button" className="memory-preview" data-active={active} aria-expanded={open}
                onClick={() => setExpanded(open ? "" : item.id)}>
                <span className="disclosure" aria-hidden="true">{open ? "⌄" : "›"}</span>
                <span className="memory-summary">{item.content}</span>
              </button>
            <div className="memory-actions">
              <Icon name="编辑" disabled={busy || !!editing} click={() => { setEditing(item.id); setText(item.content); }} />
              <Icon name={active ? "停用" : "启用"} disabled={busy || !!editing}
                click={() => void send(path, "PATCH", { state: active ? "paused" : "active" })} />
              <Icon name="删除" disabled={busy || !!editing} click={() => void send(path, "DELETE")} />
            </div>
            </div>
            {open && <div className="memory-detail"><p>{item.content}</p></div>}
          </>}
        </article>;
      })}
      {!items.length && !editing && <p>{query ? "没有匹配的记忆" : "暂无记忆"}</p>}
      </div>
      {pages > 1 && <div className="memory-pages">
        <button disabled={busy || !!editing || data.page === 1} onClick={() => void send("", "GET", undefined, data.page - 1)}>上一页</button>
        <span>{data.page} / {pages}</span>
        <button disabled={busy || !!editing || data.page === pages} onClick={() => void send("", "GET", undefined, data.page + 1)}>下一页</button>
      </div>}
    </>}
  </section>;
}
