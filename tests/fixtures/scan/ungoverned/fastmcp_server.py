from mcp.server.fastmcp import FastMCP

mcp = FastMCP("files")


@mcp.tool()
def read_file(path: str) -> str:
    return path


@mcp.tool(name="write_file")
def write(path: str, data: str) -> str:
    return path
