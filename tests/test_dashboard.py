"""The dashboard server: STOP works in a live run, and a replay can't fire the real kill switch."""

from __future__ import annotations

from fastapi.testclient import TestClient

from countersign.control import ControlPlane
from countersign.dashboard.app import Hub, create_dashboard


def test_replay_mode_refuses_stop_and_leaves_the_switch_armed(tmp_path):
    control = ControlPlane(tmp_path)
    client = TestClient(create_dashboard(Hub(), control))  # no approve_fn: a replay
    assert client.get("/api/mode").json() == {"live": False, "inject": False}
    r = client.post("/api/stop")
    assert r.status_code == 409 and control.read().state == "armed"


def test_live_mode_stop_fires_the_kill_switch(tmp_path):
    control = ControlPlane(tmp_path)
    client = TestClient(create_dashboard(Hub(), control, approve_fn=lambda pid, code: None))
    assert client.get("/api/mode").json()["live"] is True
    assert client.post("/api/stop").json()["state"] == "killed" and control.read().state == "killed"


def test_the_page_is_served_and_wires_every_control(tmp_path):
    html = TestClient(create_dashboard(Hub(), ControlPlane(tmp_path))).get("/").text
    for hook in ('id="stop"', "/api/events", "/api/stop", "/api/approve", "/api/inject", "/api/mode",
                 'id="q-list"', 'id="i-rows"', 'id="strip"', 'id="dr-tabs"', 'id="pb-seek"', 'data-act="replay"'):
        assert hook in html
