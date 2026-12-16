from mcp.server import MCPServer

server = MCPServer("lesson", instructions="echo 只回显文本，适合连接测试。")


@server.tool()
def echo(text: str) -> str:
    """返回输入文本。"""
    return text


if __name__ == "__main__":
    server.run()
