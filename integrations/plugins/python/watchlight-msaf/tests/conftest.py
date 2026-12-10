"""Shared test configuration."""

# Every action a decision is sent for must be a known governance or tool
# action (see watchlight_core.greenfield); an unknown one fails the session.
from watchlight_core_testing.action_census import (  # noqa: F401
    pytest_sessionfinish,
    pytest_sessionstart,
)
