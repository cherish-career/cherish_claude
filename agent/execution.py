"""主会话和分支共用的 Agent 节点推进逻辑。"""
from pydantic_graph import End


async def drive_nodes(run, *, before=None, after=None):
    """before 可消费当前流，after 可显示或记录节点。保留取消、预算和重试异常。"""
    node = run.next_node
    while not isinstance(node, End):
        result = await before(node) if before else None
        next_node = await run.next(node)
        if after:
            await after(node, next_node, result)
        node = next_node
    return run.result
