"""Shared fixtures and the AC_STATUS summary used by the autoloop.

Every test must carry ``@pytest.mark.ac("AC-n")``. At the end of the run one
machine-readable line is printed::

    AC_STATUS: AC-0=pass AC-1=pass AC-2=pending ...

An AC is ``pass`` only if it has at least one test and all of its tests passed;
``fail`` if any of its tests failed, errored or was skipped; ``pending`` if it
has no tests. Untagged tests make AC-0 fail.
"""

from __future__ import annotations

from typing import Any

import pytest

AC_IDS = [f"AC-{i}" for i in range(9)]

_item_ac: dict[str, str] = {}
_untagged: list[str] = []
_ac_outcomes: dict[str, list[bool]] = {ac: [] for ac in AC_IDS}
_failed_nodes: set[str] = set()


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        marker = item.get_closest_marker("ac")
        if marker is None or not marker.args or marker.args[0] not in AC_IDS:
            _untagged.append(item.nodeid)
        else:
            _item_ac[item.nodeid] = str(marker.args[0])


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    ac = _item_ac.get(report.nodeid)
    if ac is None:
        return
    if report.failed or report.skipped:
        if report.nodeid not in _failed_nodes:
            _failed_nodes.add(report.nodeid)
            _ac_outcomes[ac].append(False)
    elif report.when == "call" and report.passed:
        _ac_outcomes[ac].append(True)


def ac_status() -> dict[str, str]:
    status: dict[str, str] = {}
    for ac in AC_IDS:
        outcomes = _ac_outcomes[ac]
        if not outcomes:
            status[ac] = "pending"
        elif all(outcomes):
            status[ac] = "pass"
        else:
            status[ac] = "fail"
    if _untagged:
        status["AC-0"] = "fail"
    return status


def pytest_terminal_summary(terminalreporter: Any) -> None:
    status = ac_status()
    line = " ".join(f"{ac}={state}" for ac, state in status.items())
    terminalreporter.write_line(f"AC_STATUS: {line}")
    if _untagged:
        terminalreporter.write_line(f"AC_UNTAGGED: {len(_untagged)} -> {_untagged[:5]}")
