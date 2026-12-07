"""Unit tests for CLI port-freeing helpers."""

import pytest

from app.cli import _parse_windows_listening_pids, free_port


@pytest.mark.unit
def test_parse_windows_listening_pids_matches_exact_port() -> None:
    """Extract only TCP LISTENING PIDs matching the exact target port."""
    sample_netstat = """
Active Connections

  Proto  Local Address          Foreign Address        State           PID
  TCP    127.0.0.1:8000         0.0.0.0:0              LISTENING       17020
  TCP    [::1]:8000             [::]:0                 LISTENING       21828
  TCP    127.0.0.1:80000        0.0.0.0:0              LISTENING       99999
  TCP    127.0.0.1:8000         127.0.0.1:54321        ESTABLISHED     33333
  TCP    127.0.0.1:5432         0.0.0.0:0              LISTENING       44444
"""
    assert _parse_windows_listening_pids(sample_netstat, 8000) == {17020, 21828}


@pytest.mark.unit
def test_free_port_kills_detected_pids(monkeypatch: pytest.MonkeyPatch) -> None:
    """Terminate all detected listening PIDs until port is reported free."""
    calls: list[int] = []
    states = iter([{1111, 2222}, set()])

    def _fake_find_pids(_port: int) -> set[int]:
        return next(states)

    def _fake_terminate(pid: int) -> None:
        calls.append(pid)

    monkeypatch.setattr("app.cli._find_listening_pids", _fake_find_pids)
    monkeypatch.setattr("app.cli._terminate_pid", _fake_terminate)

    killed = free_port(8000, timeout_s=0.2)
    assert killed == [1111, 2222]
    assert calls == [1111, 2222]
