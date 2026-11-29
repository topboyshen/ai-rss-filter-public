"""Fail the full release gate when xdist loses a worker without a test report."""

import sys

import pytest


_LOST_WORKERS = pytest.StashKey[set[str]]()


def pytest_testnodedown(node, error):
    if error is not None:
        node.config.stash.setdefault(_LOST_WORKERS, set()).add(node.gateway.id)


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session):
    lost_workers = session.config.stash.get(_LOST_WORKERS, set())
    if lost_workers and session.exitstatus == pytest.ExitCode.OK:
        workers = ", ".join(sorted(lost_workers))
        print(
            f"Release gate failed after losing xdist workers: {workers}",
            file=sys.stderr,
        )
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
