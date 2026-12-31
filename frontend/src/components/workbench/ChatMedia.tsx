import { createContext, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";

import { getFileLink } from "../../api/client";
import type { DraftAttachment, FileItem } from "../../pages/workbench/types";
import { WorkbenchIcons as Icons } from "./WorkbenchIcons";

export function mediaKind(name: string) {
  if (/\.(png|jpe?g|webp|gif|avif|bmp|svg)$/i.test(name)) return "image";
  if (/\.(mp4|webm|m4v|mov|ogv|ogg)$/i.test(name)) return "video";
  return "file";
}

export function workspacePath(href: string) {
  let path: string;
  try { path = decodeURIComponent(href.trim()).replace(/\\/g, "/"); }
  catch { return null; }
  path = path.replace(/^sandbox:/i, "").replace(/^\/(?:workspace\/work|mnt\/data|work)\//, "work/").replace(/^\.\//, "");
  if (!path || /[:\x00-\x1f]/.test(path) || path.split("/").some(part => !part || part === ".." || part === ".")) return null;
  return path.startsWith("work/") ? path : "work/" + path;
}

function sizeLabel(size: number) {
  if (size < 1024) return size + " B";
  if (size < 1048576) return Math.ceil(size / 1024) + " KB";
  return (size / 1048576).toFixed(1) + " MB";
}

type MediaContext = { sessionId: string; files: Map<string, FileItem>; open: (file: FileItem) => void };
const Media = createContext<MediaContext | null>(null);

export function ChatMediaProvider({ sessionId, files, open, children }: {
  sessionId: string; files: FileItem[]; open: MediaContext["open"]; children: ReactNode;
}) {
  const value = useMemo(() => ({
    sessionId, open, files: new Map(files.map(file => [file.relative_path || "work/" + file.name, file])),
  }), [sessionId, files, open]);
  return <Media.Provider value={value}>{children}</Media.Provider>;
}

// 原生右键另存、拖动和视频 Range 请求都使用文件级短期链接。
function useFileLink(sessionId: string, file: FileItem) {
  const [url, setUrl] = useState("");
  const [failed, setFailed] = useState(false);
  const [revision, setRevision] = useState(0);
  const retry = () => setRevision(value => value + 1);
  useEffect(() => {
    const controller = new AbortController();
    let timer: number;
    setUrl("");
    setFailed(false);
    getFileLink(sessionId, file.file_id, controller.signal).then(link => {
      if (controller.signal.aborted) return;
      setUrl(link.url);
      timer = window.setTimeout(retry, Math.max(60, link.expires - 60) * 1000);
    }).catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [sessionId, file.file_id, file.modified_at, revision]);
  return { url, failed, retry };
}

export function FileReference({ path, label, inline = false }: { path: string; label?: string; inline?: boolean }) {
  const context = useContext(Media);
  const file = context?.files.get(path);
  if (!context || !file) return <span className="media-missing" title={path}>{label || path.split("/").pop()} · 文件不可用</span>;
  return <LinkedFile key={context.sessionId + file.file_id} file={file} context={context} label={label} inline={inline} />;
}

function LinkedFile({ file, context, label, inline }: { file: FileItem; context: MediaContext; label?: string; inline: boolean }) {
  const { url, failed, retry } = useFileLink(context.sessionId, file);
  const kind = mediaKind(file.name);
  const [broken, setBroken] = useState(false);
  const preview = kind !== "file" && (inline || !/^(下载|download\b)/i.test(label ?? ""));
  const title = preview ? "查看 " + file.name : "下载 " + file.name;
  const action = {
    href: url || undefined, download: file.name, title,
    onClick: (event: React.MouseEvent) => {
      if (preview && !event.ctrlKey && !event.metaKey && !event.altKey) {
        event.preventDefault();
        context.open(file);
      }
    },
  };
  if (failed) return <button className="media-retry" onClick={retry} type="button">{file.name} · 重新加载</button>;
  if (inline && preview && !broken) return (
    <span className="media-frame">
      <a {...action} className="media-open" aria-label={title}>
        {!url ? <span className="media-loading"><Icons.Loader /></span> : kind === "image"
          ? <img src={url} alt={label || file.name} loading="lazy" onError={() => setBroken(true)} />
          : <><video src={url} muted playsInline preload="metadata" onError={() => setBroken(true)} /><span className="media-play">▶</span></>}
      </a>
      {url && <a className="media-save" href={url} download={file.name} aria-label={"下载 " + file.name} title="下载原文件"><Icons.Download /></a>}
    </span>
  );
  return (
    <a {...action} className="media-file" aria-label={title}>
      <span className="media-format">{kind === "video" ? "▶" : file.name.split(".").pop()?.slice(0, 4).toUpperCase()}</span>
      <span className="media-name">{label || file.name}</span>
      <span className="media-size">{sizeLabel(file.size)}</span>
      {preview ? <Icons.Eye /> : <Icons.Download />}
    </a>
  );
}

export function MediaViewer({ sessionId, files, file, onChange, onClose, onAttach }: {
  onAttach?: (file: FileItem) => void;
  sessionId: string; files: FileItem[]; file: FileItem; onChange: (file: FileItem) => void; onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const gallery = files.filter(item => mediaKind(item.name) !== "file");
  const index = gallery.findIndex(item => item.file_id === file.file_id);
  const canStep = index >= 0 && gallery.length > 1;
  const step = (by: number) => onChange(gallery[(index + by + gallery.length) % gallery.length]);
  useEffect(() => {
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, []);
  return createPortal(
    <dialog ref={dialog} className="media-viewer" aria-label={file.name} onCancel={onClose}
      onKeyDown={event => {
        if (!canStep || event.target instanceof HTMLVideoElement) return;
        if (event.key === "ArrowLeft") step(-1);
        if (event.key === "ArrowRight") step(1);
      }}>
      <ViewerContent key={file.file_id} sessionId={sessionId} file={file} onClose={onClose} onAttach={onAttach} />
      {canStep && <>
        <button className="media-prev" type="button" title="上一个（←）" onClick={() => step(-1)}><Icons.ChevronLeft /></button>
        <button className="media-next" type="button" title="下一个（→）" onClick={() => step(1)}><Icons.ChevronRight /></button>
      </>}
    </dialog>, document.body);
}

function ViewerContent({ sessionId, file, onClose, onAttach }: {
  sessionId: string; file: FileItem; onClose: () => void; onAttach?: (file: FileItem) => void;
}) {
  const { url, failed, retry } = useFileLink(sessionId, file);
  const [broken, setBroken] = useState(false);
  const [zoom, setZoom] = useState(1);
  const [size, setSize] = useState<{ width: number; height: number }>();
  const dimensions = size && size.width + " × " + size.height;
  const isImage = mediaKind(file.name) === "image";
  return <>
    <div className="media-top">
      <strong>{file.name}</strong><span>{[dimensions, sizeLabel(file.size)].filter(Boolean).join(" · ")}</span>
      {onAttach && file.file_id.startsWith("work:") && <button type="button" className="media-attach" title="添加到消息" aria-label="添加到消息" onClick={() => onAttach(file)}><Icons.Plus /><span>添加到消息</span></button>}
      {url && <a href={url} download={file.name}><Icons.Download />下载</a>}
      <button type="button" title="关闭（Esc）" onClick={onClose}><Icons.Close /></button>
    </div>
    <div className="media-stage" onClick={event => { if (event.target === event.currentTarget) onClose(); }}>
      {failed || broken ? <button type="button" onClick={() => { setBroken(false); retry(); }}>无法预览，点击重试或下载原文件</button>
        : !url ? <Icons.Loader /> : isImage
          ? <img src={url} alt={file.name} onError={() => setBroken(true)}
              onLoad={({ currentTarget: img }) => setSize({ width: img.naturalWidth, height: img.naturalHeight })}
              style={size ? {
                width: `min(${zoom * 100}cqw, ${zoom * 100 * size.width / size.height}cqh, ${zoom * size.width}px)`,
                maxWidth: "none", maxHeight: "none", cursor: zoom > 1 ? "zoom-out" : "zoom-in",
              } : undefined}
              onClick={() => setZoom(zoom === 1 ? 2 : 1)} />
          : <video controls playsInline autoPlay src={url} onError={() => setBroken(true)} />}
    </div>
    {isImage && !broken && url && <div className="media-zoom">
      <button type="button" title="缩小" disabled={zoom <= 0.5} onClick={() => setZoom(zoom - 0.5)}>−</button>
      <button type="button" title="适应窗口" onClick={() => setZoom(1)}>{zoom * 100}%</button>
      <button type="button" title="放大" disabled={zoom >= 4} onClick={() => setZoom(zoom + 0.5)}><Icons.Plus /></button>
    </div>}
  </>;
}

function DraftThumbnail({ sessionId, file }: { sessionId: string; file: FileItem }) {
  const { url } = useFileLink(sessionId, file);
  return url ? <img src={url} alt={file.name} /> : <Icons.File />;
}

export function DraftFile({ sessionId, file, onRemove, disabled }: {
  sessionId: string; file: DraftAttachment; onRemove: () => void; disabled: boolean;
}) {
  const [src, setSrc] = useState("");
  useEffect(() => {
    if ("file_id" in file || mediaKind(file.name) !== "image") return;
    const url = URL.createObjectURL(file);
    setSrc(url);
    return () => URL.revokeObjectURL(url);
  }, [file]);
  return <span className="draft-file" title={file.name}>
    {"file_id" in file && mediaKind(file.name) === "image" ? <DraftThumbnail sessionId={sessionId} file={file} />
      : src ? <img src={src} alt={file.name} /> : <Icons.File />}
    <span><strong>{file.name}</strong><small>{sizeLabel(file.size)}</small></span>
    <button type="button" title={"移除 " + file.name} onClick={onRemove} disabled={disabled}><Icons.Close /></button>
  </span>;
}
