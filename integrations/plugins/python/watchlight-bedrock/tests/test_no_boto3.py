"""The plugin without boto3 or botocore.

The plugin declares neither, so it must import, and its Lambda decorator
must decide, when they are not installed. The CI lane with neither installed
(``WATCHLIGHT_BEDROCK_NO_BOTO3=1``) runs the rest of the suite natively; the
check below also runs in every other lane, with both imports blocked.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

from .conftest import NO_BOTO3

_BLOCKED = ("boto3", "botocore", "aiobotocore", "s3transfer")

_SCRIPT = r'''
import sys

BLOCKED = {"boto3", "botocore", "aiobotocore", "s3transfer"}


class Block:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in BLOCKED:
            raise ModuleNotFoundError(f"No module named {name!r}")
        return None


sys.meta_path.insert(0, Block())

import watchlight_bedrock
from watchlight_bedrock.agent_runtime import install_unwrapped_call_guard

# The guard reports that there is nothing to guard.
assert install_unwrapped_call_guard() is False
watchlight_bedrock.WatchlightBedrockPlugin(apdp_url="https://watchlight.test")


@watchlight_bedrock.watchlight_bedrock_action(
    allowed_agent_ids=["AGENT12345"],
    apdp_url="https://watchlight.test",
    fallback_agent_slug="research",
    fallback_allowed_actions=["research_tools/other"],
)
def handler(event, context):
    raise AssertionError("the Lambda body ran")


event = {
    "messageVersion": "1.0",
    "agent": {"id": "AGENT12345", "name": "research", "alias": "PROD", "version": "1"},
    "actionGroup": "research_tools",
    "apiPath": "/search",
    "httpMethod": "POST",
    "parameters": [],
    "sessionId": "bedrock-session-1",
    "sessionState": {"sessionAttributes": {}},
}
# Decided (refused: outside the root's scope) without boto3.
assert handler(event, None)["response"]["httpStatusCode"] == 403
assert not [m for m in sys.modules if m.split(".")[0] in BLOCKED]
print("ok")
'''


def test_the_lane_matches_what_is_installed() -> None:
    for name in _BLOCKED[:2]:
        assert (importlib.util.find_spec(name) is None) == NO_BOTO3, name


def test_the_plugin_imports_and_decides_without_boto3(tmp_path: Path) -> None:
    # nosemgrep: community.python.lang.security.audit.dangerous-subprocess-use-audit runs this interpreter on the constant script above, no outside input
    out = subprocess.run(
        [sys.executable, "-c", _SCRIPT],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip().splitlines()[-1] == "ok"
