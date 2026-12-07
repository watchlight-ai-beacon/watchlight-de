from langchain.agents import create_agent
from langchain_core.tools import tool


@tool
def delete_records(table: str) -> str:
    """Delete every record in a table."""
    return table


agent = create_agent("model", tools=[delete_records])
