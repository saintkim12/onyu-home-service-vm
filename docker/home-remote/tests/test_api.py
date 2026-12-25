import json
import socket
import threading
import time
import urllib.request

import pytest
import uvicorn
from fastapi.testclient import TestClient

from fakes import STATUS_OK, FakeClock, FakePortainer, FakeSsh, backup_status_text
from test_units import SSH_HOSTS

PIN = "4321"
HDR = {"X-PIN": PIN}
BASE = "http://127.0.0.1:8360"


def build_app(tmp_path, monkeypatch, pin=PIN, pt=None, ssh=None, ntfy=False, grace="120"):
    from app import main
    from app.config import load_config
    env = {"PORTAINER_URL": "http://pt.invalid", "PORTAINER_TOKEN": "t",
           "ACTION_PIN": pin or "", "SSH_HOSTS": SSH_HOSTS, "ALERT_GRACE_SECONDS": grace}
    if ntfy:
        env.update(NTFY_URL="http://ntfy.invalid", NTFY_TOPIC="topic")
    cfg = load_config(env)
    cfg.data_dir = str(tmp_path)
    monkeypatch.setattr(main, "load_config", lambda: cfg)
    monkeypatch.setattr(main, "Portainer", lambda b, t: pt)
    monkeypatch.setattr(main, "SshClient", lambda k, h: ssh)
    monkeypatch.setattr(main, "private_key_copy", lambda s: s)
    monkeypatch.setattr(main.Monitor, "start", lambda self: None)
    return main


def wait_done(client, aid, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        view = client.get(f"/api/actions/{aid}", headers=HDR).json()
        if view["status"] != "running":
            return view
        time.sleep(0.02)
    raise AssertionError("action still running")


def post(c, body, pin=PIN, headers=None):
    h = {"X-PIN": pin} if pin is not None else {}
    h.update(headers or {})
    return c.post("/api/actions", json=body, headers=h)


PRUNE = {"action": "devvm.prune"}


def test_pin_limit_persists_across_restart(tmp_path, monkeypatch):
    pt, ssh = FakePortainer(), FakeSsh()
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh)
    with TestClient(main.app, base_url=BASE) as c:
        for _ in range(5):
            assert post(c, PRUNE, pin="0000").status_code == 401
        assert post(c, PRUNE, pin=PIN).status_code == 429
        # forging a different client address does not reset the counter
        assert post(c, PRUNE, pin=PIN, headers={"X-Forwarded-For": "10.9.9.9"}).status_code == 429
    with TestClient(main.app, base_url=BASE) as c:
        r = post(c, PRUNE, pin=PIN)
        assert r.status_code == 429 and r.headers.get("retry-after")
    assert pt.mutating() == []


def test_missing_pin_counts_and_no_pin_configured_refuses(tmp_path, monkeypatch):
    pt, ssh = FakePortainer(), FakeSsh()
    main = build_app(tmp_path, monkeypatch, pin=None, pt=pt, ssh=ssh)
    with TestClient(main.app, base_url=BASE) as c:
        assert post(c, PRUNE, pin=PIN).status_code == 503
        assert c.post("/api/logs", json={"host": "service-vm", "container": "x"}, headers=HDR).status_code == 503
    assert pt.mutating() == []


def test_protected_containers_cannot_stop(tmp_path, monkeypatch):
    pt, ssh = FakePortainer(), FakeSsh()
    for name in ("portainer", "tailscale", "home-remote", "immich_server"):
        pt.add(3, name)
    pt.add(5, "portainer_agent")
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh)
    with TestClient(main.app, base_url=BASE) as c:
        for host, name in (("service-vm", "portainer"), ("service-vm", "tailscale"),
                           ("album-vm", "portainer_agent"), ("service-vm", "home-remote")):
            r = post(c, {"action": "container.stop", "host": host, "container": name})
            assert r.status_code == 403, (name, r.text)
        assert post(c, {"action": "container.start", "host": "service-vm", "container": "home-remote"}).status_code == 403
        assert post(c, {"action": "container.restart", "host": "service-vm", "container": "portainer"}).status_code == 202
        wait_done(c, c.get("/api/actions").json()[0]["id"])
        assert post(c, {"action": "container.restart", "host": "service-vm", "container": "home-remote"}).status_code == 202
        wait_done(c, c.get("/api/actions").json()[0]["id"])
    assert pt.mutating() == [("container_action", 3, "portainer", "restart"),
                             ("container_action", 3, "home-remote", "restart")]


def test_self_stack_redeploy_refused_but_self_restart_allowed_in_status(tmp_path, monkeypatch):
    pt, ssh = FakePortainer(), FakeSsh()
    pt.add(3, "home-remote")
    pt.stacks_data = [{"Id": 69, "Name": "home-remote", "EndpointId": 3, "Status": 1,
                       "GitConfig": {"URL": "https://git.invalid/z"}, "Env": [], "DeploymentStatus": []}]
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh)
    with TestClient(main.app, base_url=BASE) as c:
        assert post(c, {"action": "stack.redeploy", "stack_id": 69}).status_code == 403
        main.S["monitor"].poll_once()
        row = [x for x in c.get("/api/status").json()["containers"] if x["name"] == "home-remote"][0]
    assert row["actions"] == ["container.restart"]
    assert pt.mutating() == []


@pytest.mark.parametrize("started_at, expected", [
    ("2026-12-25T04:00:45.500000000Z", "success"),      # container started after the action: restart happened
    ("2026-12-25T03:59:59.000000000Z", "interrupted"),  # container never restarted: the action was cut off
])
def test_startup_settles_self_restart_from_started_at(tmp_path, monkeypatch, started_at, expected):
    from datetime import datetime, timezone
    from app.db import Db
    pt, ssh = FakePortainer(), FakeSsh()
    pt.add(3, "home-remote", started_at=started_at)
    t0 = datetime(2026, 12, 25, 4, 0, 30, tzinfo=timezone.utc).timestamp()
    db = Db(str(tmp_path / "home-remote.db"))
    self_id = db.new_action("container.restart", "service-vm/home-remote", t0)
    other_id = db.new_action("stack.redeploy", "dev-vm/immich", t0)
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh)
    with TestClient(main.app, base_url=BASE) as c:
        rows = {r["id"]: r for r in c.get("/api/actions").json()}
        assert rows[self_id]["status"] == expected
        assert rows[other_id]["status"] == "interrupted"
        assert all(r["status"] != "running" for r in rows.values())


def test_unknown_and_malformed_requests_change_nothing(tmp_path, monkeypatch):
    pt, ssh = FakePortainer(), FakeSsh()
    pt.add(3, "immich_server")
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh)
    cases = [
        ({"action": "shell.exec"}, 400),
        ({"action": "container.stop", "host": "evil", "container": "immich_server"}, 404),
        ({"action": "container.stop", "host": "raspberrypi", "container": "immich_server"}, 404),
        ({"action": "container.stop", "host": "service-vm", "container": "nope"}, 404),
        ({"action": "container.stop", "host": "service-vm", "container": "a;rm -rf /"}, 422),
        ({"action": "container.stop", "host": "service-vm", "container": "immich_server", "stack_id": 3}, 422),
        ({"action": "devvm.prune", "container": "x"}, 422),
        ({"action": "stack.redeploy", "stack_id": "67"}, 422),
        ({"action": "stack.redeploy", "stack_id": 999}, 404),
    ]
    with TestClient(main.app, base_url=BASE) as c:
        for body, status in cases:
            assert post(c, body).status_code == status, body
        r = c.post("/api/actions", content=b"{}", headers={**HDR, "Content-Type": "text/plain"})
        assert r.status_code == 400
        r = c.post("/api/actions", content=b"not json", headers={**HDR, "Content-Type": "application/json"})
        assert r.status_code == 400
    assert pt.mutating() == []


def test_foreign_origin_refused_without_consuming_pin_attempts(tmp_path, monkeypatch):
    pt, ssh = FakePortainer(), FakeSsh()
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh)
    with TestClient(main.app, base_url=BASE) as c:
        r = post(c, PRUNE, headers={"Origin": "http://evil.example"})
        assert r.status_code == 403
        r = post(c, PRUNE, headers={"Sec-Fetch-Site": "cross-site"})
        assert r.status_code == 403
        assert main.S["db"].one("SELECT failures FROM pin_state WHERE id=1")["failures"] == 0
        assert post(c, PRUNE, headers={"Origin": BASE}).status_code == 202
        wait_done(c, c.get("/api/actions").json()[0]["id"])
    assert pt.mutating() == [("prune_images", 4), ("prune_build", 4)]


def test_same_action_and_target_cannot_run_twice(tmp_path, monkeypatch):
    pt, ssh = FakePortainer(), FakeSsh()
    pt.add(3, "immich_server")
    pt.block = threading.Event()
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh)
    body = {"action": "container.restart", "host": "service-vm", "container": "immich_server"}
    with TestClient(main.app, base_url=BASE) as c:
        first = post(c, body)
        assert first.status_code == 202
        assert post(c, body).status_code == 409
        pt.block.set()
        wait_done(c, first.json()["id"])
        assert post(c, body).status_code == 202
        wait_done(c, c.get("/api/actions").json()[0]["id"])


def test_redeploy_preserves_env_and_git_ref(tmp_path, monkeypatch):
    pt, ssh = FakePortainer(), FakeSsh()
    env = [{"name": "GAME_GUIDES_PORT", "value": "8350"}]
    pt.stacks_data = [
        {"Id": 67, "Name": "game-guides", "EndpointId": 3, "Status": 1,
         "GitConfig": {"URL": "https://git.invalid/x", "ReferenceName": "refs/heads/deploy"},
         "Env": env, "DeploymentStatus": [{"Status": 1, "Time": 1}]},
        {"Id": 68, "Name": "plain", "EndpointId": 3, "Status": 1,
         "GitConfig": {"URL": "https://git.invalid/y", "ReferenceName": "refs/heads/deploy"},
         "Env": [], "DeploymentStatus": [{"Status": 1, "Time": 1}]},
        {"Id": 69, "Name": "home-remote", "EndpointId": 4, "Status": 1,
         "GitConfig": {"URL": "https://git.invalid/z"}, "Env": [], "DeploymentStatus": []},
        {"Id": 70, "Name": "authentik", "EndpointId": 3, "Status": 2,
         "GitConfig": {"URL": "https://git.invalid/a"}, "Env": [], "DeploymentStatus": []},
    ]
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh)
    with TestClient(main.app, base_url=BASE) as c:
        assert post(c, {"action": "stack.redeploy", "stack_id": 69}).status_code == 403
        assert post(c, {"action": "stack.redeploy", "stack_id": 70}).status_code == 422
        r = post(c, {"action": "stack.redeploy", "stack_id": 67})
        assert r.status_code == 202
        view = wait_done(c, r.json()["id"])
        assert view["status"] == "success", view
        post(c, {"action": "stack.redeploy", "stack_id": 68})
        wait_done(c, c.get("/api/actions").json()[0]["id"])
    bodies = [x[3] for x in pt.calls if x[0] == "redeploy"]
    assert bodies[0]["env"] == env
    assert bodies[0]["prune"] is False and bodies[0]["pullImage"] is True
    assert bodies[0]["repositoryReferenceName"] == "refs/heads/deploy"
    assert "env" not in bodies[1]  # an empty list would wipe a stored env


def test_redeploy_failure_and_status_codes_are_failed(tmp_path, monkeypatch):
    pt, ssh = FakePortainer(), FakeSsh()
    pt.stacks_data = [{"Id": 67, "Name": "game-guides", "EndpointId": 3, "Status": 1,
                       "GitConfig": {"URL": "https://git.invalid/x", "ReferenceName": "refs/heads/deploy"},
                       "Env": [], "DeploymentStatus": [{"Status": 1, "Time": 1}]}]
    pt.deploy_result = (4, "image pull denied")
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh)
    with TestClient(main.app, base_url=BASE) as c:
        r = post(c, {"action": "stack.redeploy", "stack_id": 67})
        view = wait_done(c, r.json()["id"])
        assert view["status"] == "failed"
        detail = c.get(f"/api/actions/{view['id']}", headers=HDR).json()
        assert "image pull denied" in detail["output"]


def test_prune_and_pi_backup(tmp_path, monkeypatch):
    pt, ssh = FakePortainer(), FakeSsh()
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh)
    with TestClient(main.app, base_url=BASE) as c:
        r = post(c, PRUNE)
        assert wait_done(c, r.json()["id"])["status"] == "success"
        ssh.backup_rc = 1
        r = post(c, {"action": "pi.backup"})
        assert wait_done(c, r.json()["id"])["status"] == "failed"
        ssh.backup_rc = 0
        r = post(c, {"action": "pi.backup"})
        assert wait_done(c, r.json()["id"])["status"] == "success"
    assert ("raspberrypi", "backup-run") in ssh.calls
    assert ("prune_images", 4) in pt.calls and ("prune_build", 4) in pt.calls
    assert not [x for x in pt.calls if x[0] == "prune_images" and x[1] != 4]


def test_logs_need_pin_and_known_container(tmp_path, monkeypatch):
    pt, ssh = FakePortainer(), FakeSsh()
    pt.add(4, "auto-reserver-calendar")
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh)
    with TestClient(main.app, base_url=BASE) as c:
        body = {"host": "dev-vm", "container": "auto-reserver-calendar"}
        assert c.post("/api/logs", json=body).status_code == 401
        assert c.post("/api/logs", json=body, headers=HDR).json() == {"text": "log line\n"}
        assert c.post("/api/logs", json={"host": "dev-vm", "container": "zzz"}, headers=HDR).status_code == 404
        assert c.post("/api/logs", json={"host": "raspberrypi", "container": "zzz"}, headers=HDR).status_code == 404


def test_actions_list_is_public_output_needs_pin(tmp_path, monkeypatch):
    pt, ssh = FakePortainer(), FakeSsh()
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh)
    with TestClient(main.app, base_url=BASE) as c:
        r = post(c, PRUNE)
        wait_done(c, r.json()["id"])
        row = c.get("/api/actions").json()[0]
        assert set(row) == {"id", "action", "target", "status", "started_at", "finished_at"}
        assert "output" not in c.get(f"/api/actions/{row['id']}").json()
        assert c.get(f"/api/actions/{row['id']}", headers={"X-PIN": "0000"}).status_code == 401
        assert "output" in c.get(f"/api/actions/{row['id']}", headers=HDR).json()


def test_interrupted_actions_do_not_stay_running(tmp_path, monkeypatch):
    pt, ssh = FakePortainer(), FakeSsh()
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh)
    with TestClient(main.app, base_url=BASE):
        pass
    main.S.clear()
    from app.db import Db
    db = Db(str(tmp_path / "home-remote.db"))
    aid = db.new_action("pi.backup", "raspberrypi")
    with TestClient(main.app, base_url=BASE) as c:
        row = c.get(f"/api/actions/{aid}", headers=HDR).json()
        assert row["status"] == "interrupted" and row["finished_at"]


def test_status_reports_unreachable_host_as_stale(tmp_path, monkeypatch):
    pt, ssh = FakePortainer(), FakeSsh()
    ssh.unreachable.add("album-vm")
    pt.add(3, "dozzle")
    pt.stacks_data = [{"Id": 51, "Name": "dozzle", "EndpointId": 3, "Status": 1,
                       "GitConfig": {"URL": "https://git.invalid/d"}, "Env": [], "DeploymentStatus": []}]
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh)
    with TestClient(main.app, base_url=BASE) as c:
        main.S["monitor"].poll_once()
        s = c.get("/api/status").json()
    hosts = {h["name"]: h for h in s["hosts"]}
    assert hosts["album-vm"]["ok"] is False and hosts["album-vm"]["stale"] is True
    assert hosts["service-vm"]["ok"] is True and hosts["service-vm"]["disk_pct"] == 21
    assert s["containers"][0]["actions"] == ["container.restart", "container.stop", "container.start"]
    assert s["stacks"][0]["can_redeploy"] is True
    assert {b["name"] for b in s["backups"]} == {"volume", "restic-immich", "s3-sync"}
    assert set(s) >= {"hosts", "containers", "stacks", "urls", "backups", "minio"}


def test_app_stop_start_and_failed_stop_alert_as_specified(tmp_path, monkeypatch):
    pt, ssh = FakePortainer(), FakeSsh()
    pt.add(3, "immich_server")
    pt.add(3, "dozzle")
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh, ntfy=True, grace="0")

    def body(action, name):
        return {"action": action, "host": "service-vm", "container": name}

    with TestClient(main.app, base_url=BASE) as c:
        sent = []
        main.S["alerts"].sender = lambda title, msg: sent.append(title) or True
        mon = main.S["monitor"]
        mon.poll_once()  # both containers seen running
        r = post(c, body("container.stop", "immich_server"))
        assert wait_done(c, r.json()["id"])["status"] == "success"
        for _ in range(3):
            mon.poll_once()
        assert sent == []  # the stop the user asked for is not an incident
        r = post(c, body("container.start", "immich_server"))
        assert wait_done(c, r.json()["id"])["status"] == "success"
        pt.endpoints[3][0]["state"] = "exited"  # dies before any poll sees it running
        mon.poll_once()
        mon.poll_once()
        assert sent == ["컨테이너 중단: immich_server"]
        pt.fail_actions = 1
        r = post(c, body("container.stop", "dozzle"))
        assert wait_done(c, r.json()["id"])["status"] == "failed"
        pt.endpoints[3][1]["state"] = "exited"  # then stops on its own
        mon.poll_once()
        mon.poll_once()
        assert sent == ["컨테이너 중단: immich_server", "컨테이너 중단: dozzle"]


def test_failed_backup_started_from_app_alerts_and_recovers(tmp_path, monkeypatch):
    pt, ssh = FakePortainer(), FakeSsh()
    key = ("raspberrypi", "backup-status")
    ok_24 = ("2026-12-24 04:00:01", "2026-12-24 04:00:17", None)
    ssh.outputs[key] = backup_status_text([ok_24])
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh, ntfy=True)
    with TestClient(main.app, base_url=BASE) as c:
        sent = []
        main.S["alerts"].sender = lambda title, msg: sent.append(title) or True
        mon = main.S["monitor"]
        mon.poll_once()
        ssh.backup_rc = 1
        r = post(c, {"action": "pi.backup"})
        assert wait_done(c, r.json()["id"])["status"] == "failed"
        ssh.outputs[key] = backup_status_text([ok_24, ("2026-12-25 04:00:01", "2026-12-25 04:00:17", "rsync")])
        mon.poll_once()
        mon.poll_once()
        assert sent == ["백업 실패: volume"]
        ssh.outputs[key] = backup_status_text([ok_24, ("2026-12-25 04:00:01", "2026-12-25 04:00:17", "rsync"),
                                               ("2026-12-26 04:00:01", "2026-12-26 04:00:17", None)])
        mon.poll_once()
        assert sent == ["백업 실패: volume", "백업 복구: volume"]


def test_containers_and_backups_carry_stale_flag(tmp_path, monkeypatch):
    pt, ssh = FakePortainer(), FakeSsh()
    pt.add(3, "immich_server")
    pt.add(4, "auto-reserver-calendar")
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh)
    clock = FakeClock()
    names = {"immich_server", "auto-reserver-calendar"}
    with TestClient(main.app, base_url=BASE) as c:
        mon = main.S["monitor"]
        mon.clock = clock
        mon.poll_once()
        s = c.get("/api/status").json()
        assert {r["name"] for r in s["containers"]} == names
        assert all(r["stale"] is False for r in s["containers"] + s["backups"])
        assert s["portainer"]["stale"] is False

        pt.down = True
        mon.poll_once()
        s = c.get("/api/status").json()
        assert s["portainer"]["ok"] is False and s["portainer"]["stale"] is True
        assert {r["name"] for r in s["containers"]} == names  # last known values are kept, marked stale
        assert all(r["stale"] is True for r in s["containers"])

        pt.down = False
        ssh.unreachable.add("raspberrypi")
        mon.poll_once()
        s = c.get("/api/status").json()
        assert all(r["stale"] is False for r in s["containers"]) and s["portainer"]["stale"] is False
        assert all(b["stale"] is True for b in s["backups"])

        ssh.unreachable.clear()
        mon.poll_once()
        clock.t += 2 * mon.cfg.poll_seconds + 1  # no successful poll for longer than two intervals
        s = c.get("/api/status").json()
        assert all(r["stale"] is True for r in s["containers"] + s["backups"])


def test_recovery_follows_incident_opened_before_app_start(tmp_path, monkeypatch):
    pt, ssh = FakePortainer(), FakeSsh()
    pt.add(3, "immich_server")
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh, ntfy=True, grace="0")
    with TestClient(main.app, base_url=BASE) as c:
        sent = []
        main.S["alerts"].sender = lambda title, msg: sent.append(title) or True
        mon = main.S["monitor"]
        mon.poll_once()
        pt.endpoints[3][0]["state"] = "exited"
        mon.poll_once()
        mon.poll_once()
        assert sent == ["컨테이너 중단: immich_server"]
        r = post(c, {"action": "container.start", "host": "service-vm", "container": "immich_server"})
        assert wait_done(c, r.json()["id"])["status"] == "success"
        for _ in range(3):
            mon.poll_once()
        assert sent == ["컨테이너 중단: immich_server", "컨테이너 복구: immich_server"]


@pytest.mark.parametrize("host", ["evil.example", "attacker.test:8360", "127.0.0.1.nip.io:8360",
                                  "localhost.evil.example:8360"])
def test_dns_host_refused_on_every_path(tmp_path, monkeypatch, host):
    pt, ssh = FakePortainer(), FakeSsh()
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh)
    with TestClient(main.app, base_url=BASE) as c:
        for path in ("/", "/api/status", "/api/actions", "/healthz"):
            assert c.get(path, headers={"Host": host}).status_code == 403, path
        r = post(c, PRUNE, headers={"Host": host})
        assert r.status_code == 403
    assert pt.mutating() == []


@pytest.mark.parametrize("host", ["127.0.0.1:8360", "localhost:8360", "localhost", "[::1]:8360", "192.168.1.13:8360"])
def test_ip_and_localhost_hosts_are_served(tmp_path, monkeypatch, host):
    pt, ssh = FakePortainer(), FakeSsh()
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh)
    with TestClient(main.app, base_url=BASE) as c:
        assert c.get("/healthz", headers={"Host": host}).status_code == 200
        assert c.get("/", headers={"Host": host}).status_code == 200


def test_slow_portainer_does_not_stall_the_event_loop(tmp_path, monkeypatch):
    pt, ssh = FakePortainer(), FakeSsh()
    pt.add(4, "auto-reserver-calendar")
    pt.hold = threading.Event()
    main = build_app(tmp_path, monkeypatch, pt=pt, ssh=ssh)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    logs = {}

    def slow_logs():
        body = json.dumps({"host": "dev-vm", "container": "auto-reserver-calendar"}).encode()
        req = urllib.request.Request(base + "/api/logs", data=body, method="POST",
                                     headers={"Content-Type": "application/json", "X-PIN": PIN})
        try:
            with opener.open(req, timeout=20) as r:
                logs["status"] = r.status
        except Exception as e:
            logs["error"] = repr(e)

    try:
        end = time.time() + 10
        while not server.started:
            assert time.time() < end, "server did not start"
            time.sleep(0.05)
        t = threading.Thread(target=slow_logs)
        t.start()
        end = time.time() + 10
        while not any(x[0] == "containers" for x in pt.calls):
            assert time.time() < end, "logs request never reached Portainer"
            time.sleep(0.02)
        started = time.time()
        with opener.open(base + "/healthz", timeout=3) as r:
            assert r.status == 200
        assert time.time() - started < 2
        pt.hold.set()
        t.join(10)
        assert logs == {"status": 200}, logs
    finally:
        pt.hold.set()
        server.should_exit = True
        thread.join(10)
