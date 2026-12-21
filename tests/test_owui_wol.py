"""PC presence/WOL test: owui_client checks the OpenWebUI PC before sending, like llm_client (no network)."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

import common.owui_client as owui_module
from common.conf_manager import Utils
from common.owui_client import owui

BAR_OPTIONS = {"title": "wol"}


@pytest.fixture(autouse=True)
def wol_env(monkeypatch):
    """Fast wake loop, WOL/keep-alive/threshold/shutdown recorders and a clean _wol_sent state."""
    monkeypatch.setattr(owui_module, "OWUI_WAKEUP_TIMEOUT", 0.1)
    monkeypatch.setattr(owui_module, "OWUI_WAKEUP_POLL_INTERVAL", 0.01)
    calls = {"wol": 0, "keep_alive": 0, "threshold": [], "shutdown": 0}
    monkeypatch.setattr(Utils, "send_wol", staticmethod(lambda: calls.__setitem__("wol", calls["wol"] + 1) or True))
    monkeypatch.setattr(Utils, "keep_alive", staticmethod(lambda: calls.__setitem__("keep_alive", calls["keep_alive"] + 1) or True))
    monkeypatch.setattr(Utils, "set_idle_threshold", staticmethod(lambda seconds: calls["threshold"].append(seconds) or True))
    monkeypatch.setattr(Utils, "shutdown_pc", staticmethod(lambda: calls.__setitem__("shutdown", calls["shutdown"] + 1) or True))
    owui._wol_sent = False
    yield calls


def _set_tcp(monkeypatch, results):
    """TCP probe answers: consume the list, the last value repeats."""
    queue = list(results)
    monkeypatch.setattr(owui, "_tcp_check", lambda: queue.pop(0) if len(queue) > 1 else queue[0])


def test_online_pc_sends_without_wol(wol_env, monkeypatch):
    _set_tcp(monkeypatch, [True])
    assert asyncio.run(owui._ensure_online()) is True
    assert wol_env == {"wol": 0, "keep_alive": 0, "threshold": [], "shutdown": 0}


def test_offline_without_wol_does_not_send(wol_env, monkeypatch):
    _set_tcp(monkeypatch, [False])
    monkeypatch.setattr(Utils, "send_wol", staticmethod(lambda: False))
    with pytest.raises(ConnectionError):
        asyncio.run(owui._request("GET", "/api/v1/chats/"))
    assert wol_env == {"wol": 0, "keep_alive": 0, "threshold": [], "shutdown": 0}


def test_offline_pc_wakes_keeps_alive_and_rearms_suspend(wol_env, monkeypatch):
    _set_tcp(monkeypatch, [False, True])  # offline, then online after the wake
    assert asyncio.run(owui._ensure_online()) is True
    assert wol_env == {"wol": 1, "keep_alive": 1, "threshold": [owui_module.OWUI_IDLE_THRESHOLD_S], "shutdown": 1}
    assert owui._wol_sent is False


def test_wol_not_resent_while_booting(wol_env, monkeypatch):
    _set_tcp(monkeypatch, [False])  # never comes online
    assert asyncio.run(owui._ensure_online()) is False  # wake timeout
    assert asyncio.run(owui._ensure_online()) is False  # no WOL resend
    assert wol_env == {"wol": 1, "keep_alive": 2, "threshold": [], "shutdown": 0}