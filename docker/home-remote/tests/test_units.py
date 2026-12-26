import http.server
import os
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
from pathlib import Path

import pytest

from fakes import STATUS_OK, job_log  # noqa: F401  (fakes sets sys.path)
from app import clients as client_mod
from app.clients import demux_logs, parse_backup_status, parse_job_log, parse_status
from app.config import Config, load_config, parse_ssh_hosts
from app import links as link_mod
from app.db import Db
from app.links import LinkProbes, external_map, published_tcp_ports
from app.pin import LOCKED, NOT_CONFIGURED, OK, WRONG, PinGuard
from app.policy import allowed_container_actions

RUNNER = Path(__file__).resolve().parents[1] / "runner.sh"
SSH_HOSTS = "service-vm=op@192.168.1.13:22,dev-vm=op@192.168.1.14:22,album-vm=op@192.168.1.17:22,raspberrypi=op@192.168.1.15:22"


def test_parse_job_log_states():
    ok = parse_job_log(job_log(("2026-12-25 04:00:01", "2026-12-25 04:00:17", None)))
    assert ok["latest"] == "success" and ok["finished_at"] > 0 and ok["last_finished"] == "success"
    bad = parse_job_log(job_log(("2026-12-24 04:00:01", "2026-12-24 04:00:17", None),
                                ("2026-12-25 04:00:01", "2026-12-25 04:00:17", "rsync")))
    assert bad["latest"] == "failed" and bad["run_key"] == "2026-12-25 04:00:01"
    assert bad["last_finished"] == "failed"
    interrupted = parse_job_log(job_log(("2026-12-25 04:00:01", None, None)))
    assert interrupted["latest"] == "incomplete" and interrupted["finished_at"] is None
    assert parse_job_log([]) is None


def test_parse_status_requires_all_keys():
    v = parse_status(STATUS_OK)
    assert v["disk_pct"] == 21 and v["swap_used_mb"] == 383
    with pytest.raises(ValueError):
        parse_status("mem_total_mb=1\n")


def test_parse_backup_status_splits_jobs():
    text = "=== volume running=1\n" + "\n".join(job_log(("2026-12-25 04:00:01", None, None))) + \
           "\n=== s3-sync running=0\n"
    res = parse_backup_status(text)
    assert res["volume"]["running"] is True and res["volume"]["run"]["latest"] == "incomplete"
    assert res["s3-sync"]["run"] is None


def test_demux_logs_frames_and_plain():
    framed = b"\x01\x00\x00\x00\x00\x00\x00\x05hello" + b"\x02\x00\x00\x00\x00\x00\x00\x03err"
    assert demux_logs(framed) == "helloerr"
    assert demux_logs(b"plain text\n") == "plain text\n"


def test_config_pin_must_be_four_digits_and_hosts_known():
    base = {"SSH_HOSTS": SSH_HOSTS}
    assert load_config({**base, "ACTION_PIN": "12345"}).pin is None
    assert load_config({**base, "ACTION_PIN": "12a4"}).pin is None
    assert load_config({**base, "ACTION_PIN": "0420"}).pin == "0420"
    with pytest.raises(ValueError):
        parse_ssh_hosts("evil-host=u@1.2.3.4:22")


def test_protected_container_policy():
    assert allowed_container_actions("portainer") == ["container.restart", "container.start"]
    assert allowed_container_actions("tailscale") == ["container.restart", "container.start"]
    assert allowed_container_actions("home-remote") == ["container.restart"]
    assert "container.stop" in allowed_container_actions("immich_server")


def test_pin_not_configured_refuses_everything(tmp_path):
    db = Db(str(tmp_path / "a.db"))
    assert PinGuard(db, None).verify("1234") == NOT_CONFIGURED


def test_pin_five_failures_lock_even_correct_pin(tmp_path):
    db = Db(str(tmp_path / "a.db"))
    now = [1000.0]
    g = PinGuard(db, "4321", clock=lambda: now[0])
    assert [g.verify("0000") for _ in range(4)] == [WRONG] * 4
    assert [g.verify(p) for p in (None, "") * 5] == [WRONG] * 10  # no PIN: refused, not counted
    assert g.verify("0000") == WRONG
    assert g.verify("4321") == LOCKED
    now[0] += 60 * 30  # lock grows with repeated lockouts but ends
    assert PinGuard(db, "4321", clock=lambda: now[0]).verify("4321") == OK
    # counters survive a restart
    db2 = Db(str(tmp_path / "a.db"))
    for _ in range(5):
        PinGuard(db2, "4321", clock=lambda: now[0]).verify("0000")
    assert PinGuard(Db(str(tmp_path / "a.db")), "4321", clock=lambda: now[0]).verify("4321") == LOCKED


def _runner_env(home, original):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": home, "SSH_ORIGINAL_COMMAND": original}
    return env


def _run(script, home, original):
    return subprocess.run(["sh", str(script)], env=_runner_env(home, original),
                          capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("payload", [
    "status; touch MARKER",
    "status && touch MARKER",
    "$(touch MARKER)",
    "`touch MARKER`",
    "status\ntouch MARKER",
    "status ",
    " status",
    "STATUS",
    "",
    "backup-run; touch MARKER",
    "../status",
    "status|touch MARKER",
])
def test_runner_rejects_injected_or_unknown(tmp_path, payload):
    home = tmp_path / "home"
    home.mkdir()
    res = _run(RUNNER, str(home), payload)
    assert res.returncode != 0
    assert not (home / "MARKER").exists()
    assert not (Path.cwd() / "MARKER").exists()


def test_runner_status_outputs_metrics(tmp_path):
    res = _run(RUNNER, str(tmp_path), "status")
    assert res.returncode == 0, res.stderr
    for key in ("mem_total_mb=", "mem_avail_mb=", "swap_used_mb=", "disk_pct=", "uptime_s=", "load1="):
        assert key in res.stdout


def test_runner_backup_names_refused_without_script(tmp_path):
    if os.path.exists("/usr/local/bin/docker-volume-backup.sh"):
        pytest.skip("real backup script present on this host")
    for cmd in ("backup-status", "backup-run"):
        res = _run(RUNNER, str(tmp_path), cmd)
        assert res.returncode != 0


@pytest.fixture
def backup_runner(tmp_path):
    """Runner copy whose backup script and log dir point at temp stand-ins."""
    home = tmp_path / "home"
    (home / ".log").mkdir(parents=True)
    script = tmp_path / "fake-backup.sh"
    summary = home / ".log" / "docker-volume-backup-summary.log"

    def make(body):
        script.write_text("#!/bin/sh\n" + body + "\nexit 0\n")  # the real script exits 0 even on step failure
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        runner = tmp_path / "runner.sh"
        text = RUNNER.read_text().replace("BACKUP_SCRIPT=/usr/local/bin/docker-volume-backup.sh",
                                          f"BACKUP_SCRIPT={script}")
        runner.write_text(text)
        return runner
    return home, summary, make


def test_backup_run_reports_verdict_from_summary(backup_runner):
    home, summary, make = backup_runner
    ok_body = (f'echo "[2026-12-25 05:00:00] ===== Backup Start =====" >> "{summary}"\n'
               f'echo "[2026-12-25 05:00:09] ===== Backup End =====" >> "{summary}"')
    res = _run(make(ok_body), str(home), "backup-run")
    assert res.returncode == 0 and "result=success" in res.stdout, res.stdout + res.stderr

    err_body = (f'echo "[2026-12-25 06:00:00] ===== Backup Start =====" >> "{summary}"\n'
                f'echo "[2026-12-25 06:00:01] !! ERROR during backup of x (rsync exit 23)" >> "{summary}"\n'
                f'echo "[2026-12-25 06:00:09] ===== Backup End =====" >> "{summary}"')
    res = _run(make(err_body), str(home), "backup-run")
    assert res.returncode != 0 and "result=failed" in res.stdout

    st = _run(make("true"), str(home), "backup-status")
    assert st.returncode == 0
    assert "=== volume running=0" in st.stdout and "=== restic-immich running=0" in st.stdout
    assert "=== s3-sync running=0" in st.stdout


def test_published_tcp_ports_dedupes_and_skips_udp():
    rows = [{"IP": "0.0.0.0", "PrivatePort": 8080, "PublicPort": 8320, "Type": "tcp"},
            {"IP": "::", "PrivatePort": 8080, "PublicPort": 8320, "Type": "tcp"},
            {"IP": "0.0.0.0", "PrivatePort": 53, "PublicPort": 5353, "Type": "udp"},
            {"PrivatePort": 9000, "Type": "tcp"}]
    assert published_tcp_ports(rows) == [8320]
    assert published_tcp_ports(None) == []


def test_external_map_takes_exact_names_and_web_urls_only():
    got = external_map([("immich_server", "https://photos.example/"), ("auto-reserver-calendar", "http://calendar.example/"),
                        ("ntfy", "javascript:alert(1)"), ("broken", "http:///x"), ("bad", "http://[::1"),
                        ("immich_server", "http://other.example/")])
    assert got == {"immich_server": "https://photos.example/", "auto-reserver-calendar": "http://calendar.example/"}


class _Inline:
    def submit(self, fn, *args):
        fn(*args)


def test_link_probe_keeps_link_through_one_miss_and_drops_after_three(monkeypatch):
    answers = iter([True, False, True, False, False, False])
    monkeypatch.setattr(link_mod, "probe_address", lambda url: (url, 200) if next(answers) else None)
    now = [1000.0]
    lp = LinkProbes(10, lambda: now[0])
    lp.pool = _Inline()
    rows = [{"id": "c1", "name": "svc", "state": "running", "ports": [8080]}]

    def shown():
        lp.sync("service-vm", link_mod.container_wants("service-vm", "10.0.0.2", rows))
        return bool(lp.confirmed().get(("service-vm", "c1")))

    assert shown()
    now[0] += lp.recheck
    assert shown()
    now[0] += lp.quick
    assert shown()
    now[0] += lp.recheck
    assert shown()
    now[0] += lp.quick
    assert shown()
    now[0] += lp.quick
    assert not shown()


class _Codes(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(int(self.path.strip("/")))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def code_server():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Codes)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("code", [200, 302, 401, 403, 404, 500])
def test_any_http_status_is_an_address(code_server, code):
    url = f"http://127.0.0.1:{code_server}/{code}"
    assert client_mod.probe_address(url, timeout=3) == (url, code)


def test_refused_connection_is_no_address():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    closed = s.getsockname()[1]
    s.close()
    assert client_mod.probe_address(f"http://127.0.0.1:{closed}/", timeout=2) is None


def test_non_http_reply_and_silence_are_no_address():
    talk = socket.socket()
    talk.bind(("127.0.0.1", 0))
    talk.listen(1)
    quiet = socket.socket()
    quiet.bind(("127.0.0.1", 0))
    quiet.listen(1)

    def talker():
        conn, _ = talk.accept()
        conn.recv(1024)
        conn.sendall(b"+PONG\r\n")
        conn.close()

    threading.Thread(target=talker, daemon=True).start()
    try:
        assert client_mod.probe_address(f"http://127.0.0.1:{talk.getsockname()[1]}/", timeout=2) is None
        assert client_mod.probe_address(f"http://127.0.0.1:{quiet.getsockname()[1]}/", timeout=0.5) is None
    finally:
        talk.close()
        quiet.close()


def test_plain_400_from_a_tls_port_links_the_https_address(monkeypatch):
    def tls_only(opener, url, timeout):
        if url.startswith("http://"):
            return 400, False
        return (403, False) if url == "https://10.0.0.5:9001/" else (None, False)

    monkeypatch.setattr(client_mod, "_status", tls_only)
    assert client_mod.probe_address("http://10.0.0.5:9001/", timeout=1) == ("https://10.0.0.5:9001/", 403)
    monkeypatch.setattr(client_mod, "_status", lambda opener, url, timeout: (400, False) if url.startswith("http://") else (None, False))
    assert client_mod.probe_address("http://10.0.0.5:9001/", timeout=1) == ("http://10.0.0.5:9001/", 400)


def test_plain_close_or_reset_on_a_tls_port_links_the_https_address(monkeypatch):
    def tls_only(opener, url, timeout):
        if url.startswith("http://"):
            return None, True
        return (403, False) if url == "https://10.0.0.5:9001/" else (None, False)

    monkeypatch.setattr(client_mod, "_status", tls_only)
    assert client_mod.probe_address("http://10.0.0.5:9001/", timeout=1) == ("https://10.0.0.5:9001/", 403)


def test_closed_connection_is_reported_as_closed_and_a_dead_https_gives_no_link():
    talk = socket.socket()
    talk.bind(("127.0.0.1", 0))
    talk.listen(1)

    def closer():
        while True:
            try:
                conn, _ = talk.accept()
            except OSError:
                return
            conn.close()

    threading.Thread(target=closer, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{talk.getsockname()[1]}/"
        assert client_mod._status(client_mod._NO_REDIRECT, url, 2) == (None, True)
        assert client_mod.probe_address(url, timeout=2) is None
    finally:
        talk.close()


def test_timeout_or_refusal_never_tries_https(monkeypatch):
    calls = []

    def no_answer(opener, url, timeout):
        calls.append(url)
        return None, False

    monkeypatch.setattr(client_mod, "_status", no_answer)
    assert client_mod.probe_address("http://10.0.0.5:9001/", timeout=1) is None
    assert calls == ["http://10.0.0.5:9001/"]


def test_https_address_is_probed_without_certificate_checks(monkeypatch):
    seen = []

    def record(opener, url, timeout):
        seen.append(opener)
        return 200, False

    monkeypatch.setattr(client_mod, "_status", record)
    assert client_mod.probe_address("https://192.168.1.11:8006", timeout=1) == ("https://192.168.1.11:8006", 200)
    assert seen == [client_mod._TLS_NO_REDIRECT]


def test_container_targets_include_the_app_and_skip_stopped_ones():
    rows = [{"id": "a", "name": "home-remote", "state": "running", "ports": [8080]},
            {"id": "b", "name": "old", "state": "exited", "ports": [9000]}]
    assert link_mod.container_wants("service-vm", "192.168.1.13", rows) == {
        ("service-vm", "a", 8080): "http://192.168.1.13:8080/"}


def test_shortcuts_are_fixed_lan_addresses():
    from app.config import SHORTCUTS
    assert [u for _, u in SHORTCUTS] == ["https://192.168.1.11:8006", "http://192.168.1.12:81",
                                         "http://192.168.1.12:3000", "http://192.168.1.15:9001",
                                         "http://192.168.1.15:9000"]
