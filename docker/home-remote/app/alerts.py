import json
import logging
import threading
import urllib.request

from .config import ALERT_DISK_PCT, ALERT_DISK_RECOVER_PCT

log = logging.getLogger("home-remote.alerts")


def ntfy_publish(url, topic, title, message):
    body = json.dumps({"topic": topic, "title": title, "message": message, "tags": ["warning"]}).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return 200 <= r.status < 300


class Alerts:
    """Incident state per target, kept in SQLite so restarts neither re-alert nor forget an open incident.

    Container and disk incidents open only after the condition has lasted ALERT_GRACE_SECONDS.
    A container opens incidents only after it has been seen running or unhealthy, or after a successful
    start/restart/redeploy from the app, so containers stopped at first sight never alert.
    A successful stop from the app acknowledges the stop the user asked for. Failed actions change nothing.
    Container data is only evaluated when no app action began or ended since the data was read
    (see `generation`), so a read that straddles an action can never overwrite that action's outcome.
    Backup failures always alert, once per failed run, and once on recovery.
    """

    def __init__(self, db, cfg, clock, sender=None):
        self.db = db
        self.cfg = cfg
        self.clock = clock
        self.sender = sender or (lambda title, msg: ntfy_publish(cfg.ntfy_url, cfg.ntfy_topic, title, msg))
        self.lock = threading.RLock()
        self.muted = {}
        self.gen = 0

    def generation(self):
        with self.lock:
            return self.gen

    def _row(self, key):
        return self.db.one("SELECT armed, bad_since, is_open, acked, ref FROM alert_state WHERE key=?", (key,))

    def _save(self, key, **fields):
        cur = self._row(key) or {"armed": 0, "bad_since": None, "is_open": 0, "acked": 0, "ref": None}
        cur.update(fields)
        self.db.run(
            "INSERT INTO alert_state (key, armed, bad_since, is_open, acked, ref) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET armed=excluded.armed, bad_since=excluded.bad_since, "
            "is_open=excluded.is_open, acked=excluded.acked, ref=excluded.ref",
            (key, cur["armed"], cur["bad_since"], cur["is_open"], cur["acked"], cur["ref"]),
        )

    def _send(self, title, message):
        try:
            return bool(self.sender(title, message))
        except Exception as e:  # keep state unchanged so the message is retried next poll
            log.warning("ntfy send failed: %s", type(e).__name__)
            return False

    def _step(self, key, bad, can_arm, now, open_msg, close_msg):
        if self.muted.get(key):
            return
        r = self._row(key) or {"armed": 0, "bad_since": None, "is_open": 0, "acked": 0}
        armed = 1 if (r["armed"] or can_arm) else 0
        if not bad:
            if r["is_open"] and not self._send(*close_msg):
                return
            self._save(key, armed=armed, bad_since=None, is_open=0, acked=0)
            return
        if r["is_open"] or r["acked"] or not armed:
            self._save(key, armed=armed, bad_since=None)
            return
        if r["bad_since"] is None:
            self._save(key, armed=armed, bad_since=now)
            return
        if now - r["bad_since"] < self.cfg.alert_grace_seconds:
            return
        if self._send(*open_msg):
            self._save(key, armed=armed, is_open=1)

    def _evaluate_containers(self, containers, now):
        grace = self.cfg.alert_grace_seconds
        for c in containers:
            ident = f"{c['host']}/{c['name']}"
            key = f"container:{ident}"
            if c["state"] != "running":
                bad, can_arm = True, False
                detail = f"상태: {c['state']}"
            elif c["health"] == "unhealthy":
                bad, can_arm = True, True
                detail = "health 상태: unhealthy"
            else:
                bad, can_arm, detail = False, True, ""
            self._step(
                key, bad, can_arm, now,
                (f"컨테이너 중단: {c['name']}" if c["state"] != "running" else f"컨테이너 비정상: {c['name']}",
                 f"{ident} 이(가) {grace}초 이상 정상 실행되지 않고 있습니다 ({detail})."),
                (f"컨테이너 복구: {c['name']}", f"{ident} 정상 상태로 돌아왔습니다."),
            )

    def evaluate(self, *, generation, containers, disks, backups, now=None):
        """generation: value of `generation()` taken before `containers` was read.
        containers: container dicts; disks: {host: pct} for hosts polled ok;
        backups: {job: {"running", "run"}} or None when the Pi was not polled."""
        if not self.cfg.alerts_enabled:
            return
        now = self.clock() if now is None else now
        with self.lock:
            if generation == self.gen:
                self._evaluate_containers(containers, now)
            elif containers:
                log.info("container data skipped: an app action began or ended during the poll")
            for host, pct in disks.items():
                key = f"disk:{host}"
                r = self._row(key)
                threshold = ALERT_DISK_RECOVER_PCT if (r and r["is_open"]) else ALERT_DISK_PCT
                self._step(
                    key, pct >= threshold, True, now,
                    (f"디스크 사용량 경고: {host}", f"{host} 루트 디스크 사용률 {pct}% (기준 {ALERT_DISK_PCT}%)."),
                    (f"디스크 사용량 회복: {host}", f"{host} 루트 디스크 사용률 {pct}% (회복 기준 {ALERT_DISK_RECOVER_PCT}%)."),
                )
            if backups is not None:
                self._evaluate_backups(backups)

    def attention(self, containers):
        """Problem flag per 'host/name'. A running container is a problem while unhealthy. A stopped one is a
        problem only when it was seen running (or started from the app) and no stop from the app acknowledged it:
        the same state that opens an alert. A one-shot (restart policy 'no' or unset) that exited with code 0 is
        not a problem; alerts are not affected by this."""
        out = {}
        for c in containers:
            ident = f"{c['host']}/{c['name']}"
            if c["state"] == "running":
                out[ident] = c["health"] == "unhealthy"
            else:
                r = self._row(f"container:{ident}")
                one_shot_ok = c.get("restart") in ("", "no") and c.get("exit_code") == 0
                out[ident] = bool(r and r["armed"] and not r["acked"]) and not one_shot_ok
        return out

    def _evaluate_backups(self, backups):
        for job, info in backups.items():
            run = info.get("run")
            if run is None or info.get("running"):
                continue
            key = f"backup:{job}"
            failed = run["latest"] in ("failed", "incomplete")
            r = self._row(key) or {"ref": None, "is_open": 0}
            if not failed:
                if r["is_open"] and self._send(f"백업 복구: {job}", f"{job} 최근 실행 성공."):
                    self._save(key, is_open=0)
                continue
            if r["ref"] == run["run_key"]:
                continue
            if self._send(f"백업 실패: {job}", f"{job} 최근 실행이 실패했거나 중단되었습니다 (시작 {run['run_key']})."):
                self._save(key, ref=run["run_key"], is_open=1)

    def begin(self, keys):
        with self.lock:
            self.gen += 1
            for k in keys:
                self.muted[k] = self.muted.get(k, 0) + 1

    def end(self, keys, effect=None):
        """Called when an app action on these targets finishes. `effect` is given only for a successful action:
        'acknowledge' (stop: the stop the user asked for is not an incident) or
        'arm' (start, restart, redeploy: the target is expected to run, so a later stop or crash alerts after the grace)."""
        with self.lock:
            self.gen += 1
            for k in keys:
                if effect == "acknowledge":
                    self._save(k, acked=1, bad_since=None)
                elif effect == "arm":
                    self._save(k, armed=1, acked=0, bad_since=None)
                left = self.muted.get(k, 0) - 1
                if left > 0:
                    self.muted[k] = left
                else:
                    self.muted.pop(k, None)
