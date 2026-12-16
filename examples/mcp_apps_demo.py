"""Turn a list of numbers into a chart, following FastMCP's custom HTML example."""

import asyncio
from pathlib import Path

from mcp.types import CallToolResult, TextContent

from chuk_mcp_runtime import AppResource, AppTool, MCPServer, mcp_resource, mcp_tool

APP_URI = "ui://chart/view.html"


@mcp_resource(uri=APP_URI, name="Chart", app=AppResource())
def chart_view() -> str:
    """Serve the chart's HTML."""
    return Path(__file__).with_suffix(".html").read_text(encoding="utf-8")


@mcp_tool(app=AppTool(resource_uri=APP_URI))
async def generate_chart(data: list[float]) -> CallToolResult:
    """Plot a list of numbers as a chart."""
    text = (
        "Chart values: " + ", ".join(f"{value:g}" for value in data)
        if data
        else "No values to plot."
    )
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content={"values": data},
    )


if __name__ == "__main__":
    config = {
        "host": {"name": "chart"},
        "server": {"type": "streamable-http"},
        "streamable-http": {"host": "127.0.0.1", "port": 3001},
        "artifacts": {"enabled": False},
    }
    asyncio.run(MCPServer(config, tools_registry={"generate_chart": generate_chart}).serve())
