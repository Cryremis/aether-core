"""Local MCP transport for the disposable host."""
import json
import sys
import urllib.request

from mcp.server.fastmcp import FastMCP

server = FastMCP("bench")


@server.tool()
def operate(op: str, value: str = "") -> str:
    """read 查询业务，write 提交。op 为 read 或 write，value 为任务指定的提交值。"""
    payload = json.dumps(dict(op=op, value=value)).encode()
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            sys.argv[1] + "/operate", data=payload, timeout=80) as res:
        return json.load(res)


if __name__ == "__main__":
    server.run()
