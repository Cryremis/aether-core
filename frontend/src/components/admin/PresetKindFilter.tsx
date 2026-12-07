export type PresetKind = "all" | "skill" | "mcp";

export function PresetKindFilter({ value, onChange }: { value: PresetKind; onChange: (kind: PresetKind) => void }) {
  return <div className="preset-filters" role="group" aria-label="按类型筛选">
    {([["all", "全部"], ["skill", "技能"], ["mcp", "MCP"]] as const).map(([kind, label]) => (
      <button type="button" key={kind} aria-pressed={value === kind} onClick={() => onChange(kind)}>{label}</button>
    ))}
  </div>;
}
