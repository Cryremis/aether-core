import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { getExtensionPreview, getPlatformPresetSkills, installExtension, listExtensions, removePlatformPresetSkill, setExtensionStatus } from "../../api/client";
import { PlatformPresetSkills } from "./PlatformPresetSkills";

vi.mock("../../api/client", () => ({
  getExtensionPreview: vi.fn(), getPlatformPresetSkills: vi.fn(), installExtension: vi.fn(),
  listExtensions: vi.fn(), removePlatformPresetSkill: vi.fn(), setExtensionStatus: vi.fn(),
}));

it("pins the selected version and shows paused presets in platform management", async () => {
  const env = globalThis as unknown as Record<string, unknown>;
  env.IS_REACT_ACT_ENVIRONMENT = true;
  const host = document.createElement("div");
  const root = createRoot(host);
  const onSize = vi.fn();
  const item = { entry_id: "report", name: "报告", kind: "skill", current_version: "2.0.0", status: "active",
    revision: 2, submitter_name: "上传者", submitter_user_id: 1, description: "", usage_count: 1, updated_at: "" } as const;
  vi.mocked(getPlatformPresetSkills).mockResolvedValue({ data: {
    total_size: 1048576, entries: [{ ...item, version: "1.0.0", paused: 1, size: 1048576 }],
  } });
  vi.mocked(listExtensions).mockResolvedValue({ data: [item] });
  vi.mocked(getExtensionPreview).mockResolvedValue({ data: { versions: [
    { version: "2.0.0", created_at: "" }, { version: "1.0.0", created_at: "" },
  ] } });
  const select = async (label: string, value: string) => {
    const input = host.querySelector<HTMLSelectElement>(`[aria-label="${label}"]`)!;
    await act(async () => { input.value = value; input.dispatchEvent(new Event("change", { bubbles: true })); });
  };
  const click = async (label: string) => {
    const button = [...host.querySelectorAll("button")].find((entry) => entry.textContent === label)!;
    await act(async () => button.click());
  };
  try {
    await act(async () => root.render(<PlatformPresetSkills platformId={7} onSize={onSize} />));
    expect(host.textContent).toContain("已暂停");
    expect(onSize).toHaveBeenCalledWith(1048576);
    await select("选择市场技能", "report");
    await select("技能版本", "1.0.0");
    await click("设为预置");
    expect(installExtension).toHaveBeenCalledWith("report", "platform", { platformId: 7, version: "1.0.0" });
    await click("市场管理");
    await click("下架");
    expect(setExtensionStatus).toHaveBeenCalledWith(item, { platformId: 7 });
    await click("移除预置");
    expect(removePlatformPresetSkill).toHaveBeenCalledWith(7, "report");
  } finally {
    await act(async () => root.unmount());
    delete env.IS_REACT_ACT_ENVIRONMENT;
  }
});
