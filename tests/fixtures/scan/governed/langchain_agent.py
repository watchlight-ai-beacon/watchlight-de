from langchain.agents import create_agent
from langchain_core.tools import tool
from watchlight_langchain import WatchlightGateMiddleware


@tool
def search_docs(query: str) -> str:
    """Search the docs."""
    return query


@tool("lookup_order")
def lookup(order_id: str) -> str:
    """Look up an order."""
    return order_id


agent = create_agent("model", tools=[search_docs, lookup], middleware=[WatchlightGateMiddleware()])
