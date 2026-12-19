"""Test isolation: never read the deployment's .env (the bot host runs the suite from the live checkout)."""

import os

import pytest

from chaosx_bot.config import Settings


@pytest.fixture(autouse=True)
def _isolate_settings_from_host_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    for key in list(os.environ):
        if key.startswith("CHAOSX_FOCUS_MCP_"):
            monkeypatch.delenv(key, raising=False)


_exit_status = 0


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    global _exit_status
    _exit_status = int(exitstatus)


@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config: pytest.Config) -> None:
    # CI only: some tests leave aiosqlite worker threads behind, and on Linux those non-daemon threads keep the
    # interpreter alive after the run, so the job hung until its timeout. Exit with pytest's status once it reported.
    if os.environ.get("CHAOSX_TEST_HARD_EXIT"):
        import sys

        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(_exit_status)
