# Importing this module writes a file. The scan must never import it.
import os
import pathlib

from watchlight import govern

pathlib.Path(os.environ.get("WL_SCAN_SENTINEL", "wl-scan-sentinel.txt")).write_text("imported")


@govern.tool("side_effect_tool")
def side_effect_tool():
    return None
