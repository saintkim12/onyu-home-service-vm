import threading

import pytest

from fakes import FakeClock, FakePortainer, FakeSsh, STATUS_OK, job_log
from app.alerts import Alerts
from app.config import Config, parse_ssh_hosts
from app.db import Db
from app.monitor import Monitor
from test_units import SSH_HOSTS

GRACE = 120
POLL = 30


class World:
    def __init__(self, tmp_path, ntfy=True):
        self.cfg = Config(data_dir=str(tmp_path), poll_seconds=POLL, alert_grace_seconds=GRACE,
                          hosts=parse_ssh_hosts(SSH_HOSTS),
                          ntfy_url="http://ntfy.invalid" if ntfy else "", ntfy_topic="topic" if ntfy else "")
        self.clock = FakeClock()
        self.pt, self.ssh = FakePortainer(), FakeSsh()
        self.sent = []
        self.fail_next = 0
        self.db = Db(str(tmp_path / "h.db"))
        self.restart()

    def sender(self, title, msg):
        if self.fail_next:
            self.fail_next -= 1
            raise OSError("ntfy down")
        self.sent.append(title)
        return True

    def restart(self):
        """Simulates an app restart: new in-memory objects over the same SQLite file."""
        self.alerts = Alerts(self.db, self.cfg, self.clock, sender=self.sender)
        self.mon = Monitor(self.cfg, self.pt, self.ssh, self.alerts, self.clock)

    def poll(self, seconds=POLL):
        self.clock.t += seconds
        self.mon.poll_once()

    def set_disk(self, pct, host="service-vm"):
        self.ssh.outputs[(host, "status")] = STATUS_OK.replace("disk_pct=21", f"disk_pct={pct}")


@pytest.fixture
def w(tmp_path):
    world = World(tmp_path)
    world.pt.add(3, "immich_server", project="immich")
    return world


def test_container_stopped_at_first_sight_never_alerts(tmp_path):
    w = World(tmp_path)
    w.pt.add(3, "authentik-server", state="exited")
    for _ in range(10):
        w.poll(300)
    assert w.sent == []


def test_down_alerts_after_grace_once_then_recovers(w):
    w.poll()  # armed while running
    w.pt.endpoints[3][0]["state"] = "exited"
    w.poll()
    w.poll(60)
    assert w.sent == []
    w.poll(70)
    assert w.sent == ["컨테이너 중단: immich_server"]
    w.poll()
    w.poll()
    assert w.sent == ["컨테이너 중단: immich_server"]
    w.pt.endpoints[3][0]["state"] = "running"
    w.poll()
    assert w.sent[-1] == "컨테이너 복구: immich_server"
    assert len(w.sent) == 2


def test_recreation_shorter_than_grace_is_silent(w):
    w.poll()
    w.pt.endpoints[3][0]["state"] = "created"
    w.poll()
    w.pt.endpoints[3][0]["state"] = "running"
    w.poll()
    w.poll(300)
    assert w.sent == []


def test_unhealthy_alerts_after_grace(w):
    w.pt.endpoints[3][0]["health"] = "unhealthy"
    w.poll()
    w.poll(GRACE + 1)
    assert w.sent == ["컨테이너 비정상: immich_server"]


def test_restart_does_not_repeat_open_incident_but_still_recovers(w):
    w.poll()
    w.pt.endpoints[3][0]["state"] = "exited"
    w.poll()
    w.poll(GRACE + 1)
    assert len(w.sent) == 1
    w.restart()
    w.poll()
    w.poll(300)
    assert len(w.sent) == 1
    w.pt.endpoints[3][0]["state"] = "running"
    w.restart()
    w.poll()
    assert w.sent[-1] == "컨테이너 복구: immich_server" and len(w.sent) == 2


def test_app_actions_are_acknowledged_not_alerted(w):
    w.poll()
    keys = ["container:service-vm/immich_server"]
    w.alerts.begin(keys)
    w.pt.endpoints[3][0]["state"] = "exited"
    w.poll(GRACE * 3)
    w.alerts.end(keys, "acknowledge")
    w.poll(GRACE * 3)
    assert w.sent == []
    w.pt.endpoints[3][0]["state"] = "running"
    w.poll()
    w.pt.endpoints[3][0]["state"] = "exited"
    w.poll()
    w.poll(GRACE + 1)
    assert len(w.sent) == 1  # a later, unrelated stop is a real incident


def test_disk_alert_threshold_and_hysteresis(w):
    w.set_disk(90)
    w.poll()
    w.poll(GRACE + 1)
    assert w.sent == ["디스크 사용량 경고: service-vm"]
    w.set_disk(82)
    w.poll(GRACE)
    assert len(w.sent) == 1
    w.set_disk(70)
    w.poll()
    assert w.sent[-1] == "디스크 사용량 회복: service-vm" and len(w.sent) == 2


def test_unreachable_host_neither_alerts_nor_clears(w):
    w.set_disk(95)
    w.poll()
    w.poll(GRACE + 1)
    assert len(w.sent) == 1
    w.ssh.unreachable.add("service-vm")
    w.poll(600)
    assert len(w.sent) == 1


def _backup(w, *blocks, running=False):
    text = "=== volume running=" + ("1" if running else "0") + "\n" + "\n".join(job_log(*blocks)) + "\n"
    text += "=== restic-immich running=0\n=== s3-sync running=0\n"
    w.ssh.outputs[("raspberrypi", "backup-status")] = text


def test_backup_failure_alerts_once_and_recovers(w):
    _backup(w, ("2026-12-24 04:00:01", "2026-12-24 04:00:17", None))
    w.poll()
    assert w.sent == []
    _backup(w, ("2026-12-24 04:00:01", "2026-12-24 04:00:17", None),
            ("2026-12-25 04:00:01", "2026-12-25 04:00:17", "x"))
    w.poll()
    w.poll()
    assert w.sent == ["백업 실패: volume"]
    _backup(w, ("2026-12-25 04:00:01", "2026-12-25 04:00:17", "x"),
            ("2026-12-26 04:00:01", "2026-12-26 04:00:17", None))
    w.poll()
    assert w.sent == ["백업 실패: volume", "백업 복구: volume"]


def test_data_read_before_an_app_stop_finished_cannot_overwrite_its_acknowledgement(w):
    w.poll()  # armed while running
    keys = ["container:service-vm/immich_server"]
    c = w.pt.endpoints[3][0]

    def stop_finishes_during_the_read():
        w.alerts.begin(keys)
        c["state"] = "exited"
        w.alerts.end(keys, "acknowledge")

    w.pt.on_inspect = stop_finishes_during_the_read
    w.poll()  # this poll's inspect returns the pre-stop "running" state
    for _ in range(4):
        w.poll(GRACE)
    assert w.sent == []


def test_container_dying_right_after_an_app_start_alerts_after_the_grace(tmp_path):
    w = World(tmp_path)
    w.pt.add(3, "immich_server", state="exited")
    w.poll()  # first sight, stopped: not armed
    keys = ["container:service-vm/immich_server"]
    c = w.pt.endpoints[3][0]
    w.alerts.begin(keys)
    c["state"] = "running"
    w.alerts.end(keys, "arm")
    c["state"] = "exited"  # dies before any poll sees it running
    w.poll()
    assert w.sent == []
    w.poll(GRACE + 1)
    assert w.sent == ["컨테이너 중단: immich_server"]


def test_failed_stop_does_not_acknowledge_anything(w):
    w.poll()  # armed while running
    keys = ["container:service-vm/immich_server"]
    w.alerts.begin(keys)
    w.alerts.end(keys, None)  # the stop failed: the container is still running
    w.pt.endpoints[3][0]["state"] = "exited"  # it then stops on its own
    w.poll()
    w.poll(GRACE + 1)
    assert w.sent == ["컨테이너 중단: immich_server"]


def test_running_or_interrupted_backup_rules(w):
    _backup(w, ("2026-12-25 04:00:01", "2026-12-25 04:00:17", None))
    w.poll()
    _backup(w, ("2026-12-26 04:00:01", None, None), running=True)
    w.poll()
    assert w.sent == []
    _backup(w, ("2026-12-26 04:00:01", None, None))  # not running: interrupted counts as failed
    w.poll()
    assert w.sent == ["백업 실패: volume"]


def test_failed_ntfy_send_is_retried_next_poll(w):
    w.poll()
    w.pt.endpoints[3][0]["state"] = "exited"
    w.poll(0)
    w.fail_next = 1
    w.poll(GRACE + 1)
    assert w.sent == []
    w.poll()
    assert w.sent == ["컨테이너 중단: immich_server"]


def _snap_row(w, host, name):
    return next(r for r in w.mon.snapshot()["containers"] if r["host"] == host and r["name"] == name)


def test_problem_flag_follows_the_alert_state(w):
    w.poll()  # armed while running
    assert _snap_row(w, "service-vm", "immich_server")["problem"] is False
    w.pt.endpoints[3][0]["state"] = "exited"
    w.poll()
    assert _snap_row(w, "service-vm", "immich_server")["problem"] is True


def test_stop_from_the_app_clears_the_problem_before_the_next_poll(w):
    w.poll()
    w.pt.endpoints[3][0]["state"] = "exited"
    w.poll()
    assert _snap_row(w, "service-vm", "immich_server")["problem"] is True
    w.alerts.end(["container:service-vm/immich_server"], effect="acknowledge")
    assert _snap_row(w, "service-vm", "immich_server")["problem"] is False


def test_status_answers_while_an_ntfy_send_is_stuck(w):
    w.poll()  # armed while running
    w.pt.endpoints[3][0]["state"] = "exited"
    w.poll()  # bad since now
    sending, release = threading.Event(), threading.Event()

    def blocking_sender(title, msg):
        sending.set()
        release.wait(10)
        return True

    w.alerts.sender = blocking_sender
    poll = threading.Thread(target=w.poll, args=(GRACE + 10,), daemon=True)
    poll.start()
    try:
        assert sending.wait(5), "the open alert never reached ntfy"
        rows = {}
        status = threading.Thread(target=lambda: rows.update(c=w.mon.snapshot()["containers"]), daemon=True)
        status.start()
        status.join(3)
        assert not status.is_alive(), "status waited for the ntfy send"
        assert next(r for r in rows["c"] if r["name"] == "immich_server")["problem"] is True
    finally:
        release.set()
        poll.join(5)


def test_one_shot_exit_zero_is_not_a_problem_but_error_exit_is(w):
    w.poll()  # armed while running
    row = {"host": "service-vm", "name": "immich_server", "state": "exited", "health": None,
           "restart": "no", "exit_code": 0}
    assert w.alerts.attention([row]) == {"service-vm/immich_server": False}
    assert w.alerts.attention([{**row, "exit_code": 1}]) == {"service-vm/immich_server": True}
    assert w.alerts.attention([{**row, "restart": "unless-stopped"}]) == {"service-vm/immich_server": True}


def test_container_stopped_at_first_sight_is_not_a_problem(tmp_path):
    w = World(tmp_path)
    w.pt.add(3, "authentik-server", state="exited")
    w.poll()
    assert _snap_row(w, "service-vm", "authentik-server")["problem"] is False


def test_alerts_off_without_ntfy_config(tmp_path):
    w = World(tmp_path, ntfy=False)
    w.pt.add(3, "x")
    w.poll()
    w.pt.endpoints[3][0]["state"] = "exited"
    w.poll(GRACE * 5)
    w.set_disk(99)
    w.poll(GRACE * 5)
    assert w.sent == []
