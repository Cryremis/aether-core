import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import {
  getExtensionPreview, getPlatformPresetSkills, installExtension, listExtensions, listPlatformCapabilities,
  removePlatformPresetSkill, setExtensionStatus,
} from "../../api/client";
import PlatformPresetsPage from "../../pages/platform/PlatformPresetsPage";

vi.mock("react-router-dom", () => ({ useParams: () => ({ platformId: "7" }) }));
vi.mock("../../pages/platform/TabPageShell", () => ({
  usePlatformDetail: () => ({ platform: { display_name: "团队工作台" } }),
}));
vi.mock("../../api/client", () => ({
  deleteMcp: vi.fn(), deletePlatformBaselineSkill: vi.fn(), getSkillPreview: vi.fn(),
  getExtensionPreview: vi.fn(), getPlatformPresetSkills: vi.fn(), installExtension: vi.fn(),
  listExtensions: vi.fn(), listPlatformCapabilities: vi.fn(), removePlatformPresetSkill: vi.fn(),
  saveMcp: vi.fn(), setExtensionStatus: vi.fn(), uploadPlatformBaselineSkill: vi.fn(),
}));

const skill = {
  entry_id: "report", name: "报告生成", kind: "skill", current_version: "2.0.0", status: "active",
  revision: 2, submitter_name: "上传者", submitter_user_id: 1, description: "", usage_count: 1, updated_at: "",
} as const;
const mcp = { ...skill, entry_id: "docs", name: "文档服务", kind: "mcp", market_scope: "global" } as const;

it("uses one market to select and install both types and manages only the local catalog", async () => {
  const env = globalThis as unknown as Record<string, unknown>;
  env.IS_REACT_ACT_ENVIRONMENT = true;
  const host = document.body.appendChild(document.createElement("div"));
  const root = createRoot(host);
  vi.mocked(getPlatformPresetSkills).mockResolvedValue({ data: {
    total_size: 1048576, entries: [{ ...skill, version: "1.0.0", paused: 1, size: 1048576 }],
  } });
  vi.mocked(listPlatformCapabilities).mockResolvedValue({ data: { skills: [], mcp: [{
    id: "internal", name: "内部知识库", description: "", transport: "streamable_http", scope: "platform",
    url: "http://example.test/mcp", enabled: true, status: "configured",
  }] } });
  vi.mocked(listExtensions).mockImplementation(async ({ managed } = {}) => ({ data: managed ? [skill] : [skill, mcp] }));
  vi.mocked(getExtensionPreview).mockImplementation(async (id, { version }) => ({
    data: {
      version,
      versions: [{ version: "2.0.0", created_at: "" }, { version: "1.0.0", created_at: "" }],
      ...(id === mcp.entry_id ? { mcp: { hostname: "example.test", transport: "streamable_http", auth: "none", header_names: ["X-Workspace"] } } : {}),
    },
  }));

  const click = async (label: string, scope: ParentNode = document) => {
    const button = [...scope.querySelectorAll("button")].find((element) => (element.getAttribute("aria-label") || element.textContent?.trim()) === label);
    expect(button, label).toBeDefined();
    await act(async () => button!.click());
  };
  const selectVersion = async () => {
    const select = document.querySelector<HTMLSelectElement>(".skill-preview select")!;
    await act(async () => { select.value = "1.0.0"; select.dispatchEvent(new Event("change", { bubbles: true })); });
  };

  try {
    await act(async () => root.render(<PlatformPresetsPage />));
    expect(host.textContent).toContain("已暂停");
    expect(listExtensions).not.toHaveBeenCalled();
    expect(host.querySelector('button[aria-label="编辑 内部知识库"]')?.textContent).toBe("");
    expect(host.querySelector('button[aria-label="移除预置 报告生成"]')?.textContent).toBe("");
    await click("编辑 内部知识库");
    const editDialog = document.querySelector('[aria-label="编辑 MCP 服务"]')!;
    expect(editDialog).not.toBeNull();
    await click("关闭", editDialog);
    await click("从扩展市场添加");
    const market = document.querySelector<HTMLDialogElement>(".preset-market-dialog")!;
    expect(market.textContent).toContain(skill.name);
    expect(market.textContent).toContain(mcp.name);

    await click("报告生成，查看与安装", market);
    await selectVersion();
    await click("设为预置");
    expect(installExtension).toHaveBeenCalledWith(skill.entry_id, "platform", { platformId: 7, version: "1.0.0", sessionId: undefined });
    await click("关闭详情");

    await click("MCP", market);
    expect(market.textContent).not.toContain(skill.name);
    await click("文档服务，查看与安装", market);
    await selectVersion();
    const header = document.querySelector<HTMLInputElement>(".skill-preview input[type=password]")!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(header, "team");
      header.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await click("设为预置");
    expect(installExtension).toHaveBeenCalledWith(mcp.entry_id, "platform", {
      platformId: 7, version: "1.0.0", sessionId: undefined, headers: { "X-Workspace": "team" },
    });
    await click("关闭详情");
    await click("管理本平台发布", market);
    expect(market.textContent).not.toContain(mcp.name);
    await click("下架", market);
    expect(setExtensionStatus).toHaveBeenCalledWith(skill, { platformId: 7 });
    await click("关闭扩展市场", market);

    await click("移除预置 报告生成");
    expect(removePlatformPresetSkill).toHaveBeenCalledWith(7, skill.entry_id);
  } finally {
    await act(async () => root.unmount());
    host.remove();
    delete env.IS_REACT_ACT_ENVIRONMENT;
  }
});
