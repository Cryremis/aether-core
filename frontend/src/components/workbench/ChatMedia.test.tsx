import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { getFileLink } from "../../api/client";
import { MemoizedMarkdown } from "../../pages/workbench/markdown";
import { ChatMediaProvider, workspacePath } from "./ChatMedia";

vi.mock("../../api/client", () => ({
  getFileLink: vi.fn(async (_session: string, id: string) => ({ url: "/download/" + id, expires: 1800 })),
}));

it("normalizes supported work paths without accepting traversal or executable URLs", () => {
  for (const path of ["work/a%20b.png", "/workspace/work/a b.png", "sandbox:/mnt/data/a b.png", "./a b.png"]) {
    expect(workspacePath(path)).toBe("work/a b.png");
  }
  for (const path of ["../photo.png", "/other/p.png", "work/%2e%2e/logs/a", "javascript:alert(1)", "//other.com/x", "%xx"]) {
    expect(workspacePath(path)).toBeNull();
  }
});

it("opens media, downloads files, and preserves the image while the response streams", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const host = document.createElement("div");
  document.body.appendChild(host);
  const root = createRoot(host);
  const files = ["photo.png", "data.csv", "movie.mp4"].map(name => ({
    file_id: name, name, size: 400, category: "work", relative_path: "work/" + name,
  }));
  const open = vi.fn();
  const render = (extra = "") => act(async () => root.render(
    <ChatMediaProvider files={files} sessionId="s" open={open}>
      <MemoizedMarkdown content={"![图片](work/photo.png) [表格](work/data.csv) [视频](work/movie.mp4)" + extra} />
    </ChatMediaProvider>,
  ));
  try {
    await render();
    const img = host.querySelector("img")!;
    expect(img.getAttribute("src")).toBe("/download/photo.png");
    img.click();
    expect(open).toHaveBeenCalledWith(files[0]);
    expect(host.querySelector("a[download='data.csv']")?.getAttribute("href")).toBe("/download/data.csv");
    host.querySelector<HTMLAnchorElement>("a[download='movie.mp4']")!.click();
    expect(open).toHaveBeenLastCalledWith(files[2]);
    await render("\n\n说明\n\n![远程](https://example.org/p.png)\n\n<img src=x onerror=alert(1)>\n\n[危险](javascript:alert(1))");
    expect(host.querySelector("img")).toBe(img);
    expect(host.querySelectorAll("img")).toHaveLength(1);
    expect(host.querySelector("a[href^='javascript:']")).toBeNull();
    expect(getFileLink).toHaveBeenCalledTimes(3);
  } finally {
    await act(async () => root.unmount());
    host.remove();
    vi.unstubAllGlobals();
  }
});
