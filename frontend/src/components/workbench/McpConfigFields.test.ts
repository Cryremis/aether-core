import { expect, it } from "vitest";
import { buildMcpConfig, emptyMcpForm } from "./McpConfigFields";

it("preserves custom headers when importing a standard HTTP configuration", () => {
  const headers = { Authorization: "Bearer demo", "X-Team": "工程" };
  const config = buildMcpConfig({
    ...emptyMcpForm,
    json: JSON.stringify({ mcpServers: { 团队工具: { type: "http", url: "http://example.test/mcp", headers } } }),
  });

  expect(config).toMatchObject({ name: "团队工具", transport: "streamable_http", url: "http://example.test/mcp", headers });
});

it("keeps STDIO executable paths and arguments with spaces intact", () => {
  const config = buildMcpConfig({
    ...emptyMcpForm,
    transport: "stdio",
    command: "/opt/tool service/node",
    args: '["--config", "/opt/tool service/server.js"]',
  });

  expect(config).toMatchObject({
    command: ["/opt/tool service/node"], args: ["--config", "/opt/tool service/server.js"],
  });
});
