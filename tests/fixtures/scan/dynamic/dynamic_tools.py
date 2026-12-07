from langchain_core.tools import tool
from watchlight import govern

INTENT = "computed_elsewhere"


def make_name():
    return "runtime_name"


@govern.tool(INTENT)
def by_variable():
    return None


@tool(make_name())
def computed():
    """A tool whose name is computed at run time."""
    return None
