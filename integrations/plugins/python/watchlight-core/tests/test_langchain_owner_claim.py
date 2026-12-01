"""One LangChain-governing plugin per process while a run is live:
``langchain_tool_backstop.owner_claim`` and ``refuse_other_owner``."""

from __future__ import annotations

import threading

import pytest

pytest.importorskip("langchain_core")

from watchlight_core import GovernanceUnavailable  # noqa: E402
from watchlight_core import langchain_tool_backstop as backstop  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_owners(monkeypatch):
    monkeypatch.setattr(backstop, "_owner_sources", {})
    monkeypatch.setattr(backstop, "_owner_pending", {})


def _register(owner: str, live: list) -> None:
    backstop._owner_sources.setdefault(owner, []).append(lambda: list(live))  # noqa: SLF001


def test_no_live_run_anywhere_is_admitted():
    _register("plugin-a", [])
    _register("plugin-b", [])
    backstop.refuse_other_owner("plugin-a")
    with backstop.owner_claim("plugin-a"):
        pass


def test_another_owners_live_run_refuses_with_both_names():
    _register("plugin-a", [])
    _register("plugin-b", [object()])
    with pytest.raises(backstop.OtherPluginGoverns) as err:
        with backstop.owner_claim("plugin-a"):
            pytest.fail("the block must not run")
    assert isinstance(err.value, GovernanceUnavailable)
    assert err.value.owner == "plugin-a"
    assert err.value.governing == "plugin-b"
    assert "plugin-b" in str(err.value) and "plugin-a" in str(err.value)
    with pytest.raises(backstop.OtherPluginGoverns):
        backstop.refuse_other_owner("plugin-a")


def test_the_owners_own_live_runs_do_not_refuse_it():
    _register("plugin-a", [object(), object()])
    with backstop.owner_claim("plugin-a"):
        with backstop.owner_claim("plugin-a"):
            pass


def test_a_run_being_opened_refuses_the_other_owner():
    _register("plugin-a", [])
    _register("plugin-b", [])
    with backstop.owner_claim("plugin-b"):
        with pytest.raises(backstop.OtherPluginGoverns):
            backstop.refuse_other_owner("plugin-a")
    # Released: admitted again.
    backstop.refuse_other_owner("plugin-a")
    assert backstop._owner_pending == {}  # noqa: SLF001


def test_the_claim_is_released_when_opening_fails():
    _register("plugin-b", [])
    with pytest.raises(RuntimeError):
        with backstop.owner_claim("plugin-b"):
            raise RuntimeError("server down")
    backstop.refuse_other_owner("plugin-a")


def test_a_source_that_fails_counts_as_live():
    def broken() -> list:
        raise RuntimeError("cannot list")

    backstop._owner_sources["plugin-b"] = [broken]  # noqa: SLF001
    with pytest.raises(backstop.OtherPluginGoverns):
        backstop.refuse_other_owner("plugin-a")


def test_two_owners_racing_admit_exactly_one():
    _register("plugin-a", [])
    _register("plugin-b", [])
    start = threading.Barrier(2)
    hold = threading.Event()
    results: dict = {}

    def open_run(owner: str) -> None:
        start.wait()
        try:
            with backstop.owner_claim(owner):
                results[owner] = "admitted"
                hold.wait(timeout=5)
        except backstop.OtherPluginGoverns:
            results[owner] = "refused"

    threads = [threading.Thread(target=open_run, args=(o,)) for o in ("plugin-a", "plugin-b")]
    for t in threads:
        t.start()
    for _ in range(500):
        if len(results) == 2:
            break
        threading.Event().wait(0.01)
    hold.set()
    for t in threads:
        t.join(timeout=5)
    assert sorted(results.values()) == ["admitted", "refused"], results


def test_install_records_the_owner(monkeypatch):
    # Keep the process-wide registry untouched: install into copies.
    monkeypatch.setattr(backstop, "_live_run_sources", list(backstop._live_run_sources))  # noqa: SLF001
    monkeypatch.setattr(backstop, "_installed", True)

    def live() -> list:
        return [object()]

    backstop.install(live, owner="plugin-b")
    with pytest.raises(backstop.OtherPluginGoverns):
        backstop.refuse_other_owner("plugin-a")
    # Installing again does not register the source twice.
    backstop.install(live, owner="plugin-b")
    assert backstop._owner_sources["plugin-b"] == [live]  # noqa: SLF001
