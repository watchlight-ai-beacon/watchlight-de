from langchain_core.tools import StructuredTool
from langgraph.prebuilt import create_react_agent
from watchlight_langgraph import WatchlightCallbackHandler


def _weather(city: str) -> str:
    return city


weather = StructuredTool.from_function(func=_weather, name="get_weather")
graph = create_react_agent("model", [weather])
handler = WatchlightCallbackHandler()
graph.invoke({"messages": []}, config={"callbacks": [handler]})
