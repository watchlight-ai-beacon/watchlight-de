from langchain_core.tools import StructuredTool
from langgraph.prebuilt import create_react_agent
from watchlight.langgraph import governed_plugin


def _weather(city: str) -> str:
    return city


weather = StructuredTool.from_function(func=_weather, name="get_weather")
graph = create_react_agent("model", [weather])
plugin = governed_plugin("watchlight.policy.json")


async def run(question: str) -> dict:
    # The governed run gates every ToolNode tool call while it is open.
    async with await plugin.start_run("weather-agent"):
        return await graph.ainvoke({"messages": [question]})
