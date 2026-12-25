import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from .clients import PortainerError
from .config import HOST_ENDPOINTS, PI_HOST, SELF_CONTAINER, SELF_STACK
from .db import iso
from .policy import CONTAINER_NAME, CONTAINER_VERBS, ENDPOINT_HOST, allowed_container_actions, can_redeploy

log = logging.getLogger("home-remote.actions")
DEPLOY_TIMEOUT_SECONDS = 900
DEPLOY_POLL_SECONDS = 3
BODY_FIELDS = {"action", "host", "container", "stack_id"}
DEV_VM = "dev-vm"
DEV_VM_EID = HOST_ENDPOINTS[DEV_VM]


SELF_TARGET = f"service-vm/{SELF_CONTAINER}"


def parse_docker_time(text):
    m = re.match(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?", text or "")
    if not m:
        return None
    base = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    return base + (float("0." + m.group(2)) if m.group(2) else 0.0)


def recover_interrupted(db, portainer):
    """Run once at startup. A self-restart cuts the app off before it can record its result, so its
    'running' row is settled from the container's StartedAt: success only when the container started
    after the action did. Every other running row was cut off and becomes 'interrupted'."""
    for row in db.all("SELECT id, started_at FROM actions WHERE status='running' AND action=? AND target=?",
                      ("container.restart", SELF_TARGET)):
        try:
            started = parse_docker_time(
                portainer.inspect(HOST_ENDPOINTS["service-vm"], SELF_CONTAINER)["State"]["StartedAt"])
        except (PortainerError, KeyError, TypeError):
            started = None
        if started is not None and started > row["started_at"]:
            db.finish_action(row["id"], "success", "재시작 후 앱 기동 확인 (컨테이너 StartedAt 기준)")
    db.interrupt_running()


class ApiError(Exception):
    def __init__(self, status, detail):
        super().__init__(detail)
        self.status = status
        self.detail = detail


@dataclass
class Spec:
    action: str
    target: str
    fn: Callable
    mute_keys: list = field(default_factory=list)
    effect: str = None

    @property
    def key(self):
        return f"{self.action}|{self.target}"


class Actions:
    def __init__(self, cfg, db, portainer, ssh, alerts, monitor, sleep=time.sleep, clock=time.time):
        self.cfg = cfg
        self.db = db
        self.portainer = portainer
        self.ssh = ssh
        self.alerts = alerts
        self.monitor = monitor
        self.sleep = sleep
        self.clock = clock
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.lock = threading.Lock()
        self.inflight = set()

    # ---- validation: read-only checks only; nothing is changed here ----
    def prepare(self, body):
        if not isinstance(body, dict) or set(body) - BODY_FIELDS:
            raise ApiError(422, "요청 항목이 올바르지 않습니다")
        action = body.get("action")
        host, name, sid = body.get("host"), body.get("container"), body.get("stack_id")
        if action in CONTAINER_VERBS:
            if sid is not None:
                raise ApiError(422, "stack_id는 이 작업에 쓸 수 없습니다")
            if host not in HOST_ENDPOINTS:
                raise ApiError(404, "알 수 없는 호스트")
            if not isinstance(name, str) or not CONTAINER_NAME.match(name):
                raise ApiError(422, "컨테이너 이름이 올바르지 않습니다")
            if action not in allowed_container_actions(name):
                raise ApiError(403, "이 컨테이너에는 허용되지 않는 작업입니다")
            eid = HOST_ENDPOINTS[host]
            if name not in self._live_names(eid):
                raise ApiError(404, "컨테이너를 찾을 수 없습니다")
            target = f"{host}/{name}"
            effect = "acknowledge" if CONTAINER_VERBS[action] == "stop" else "arm"
            return Spec(action, target, lambda: self._container(action, eid, name, target),
                        mute_keys=[f"container:{target}"], effect=effect)
        if action == "stack.redeploy":
            if host is not None or name is not None:
                raise ApiError(422, "host/container는 이 작업에 쓸 수 없습니다")
            if not isinstance(sid, int) or isinstance(sid, bool):
                raise ApiError(422, "stack_id가 올바르지 않습니다")
            try:
                stack = self.portainer.stack(sid)
            except PortainerError as e:
                raise ApiError(404 if e.status == 404 else 502, "스택 조회 실패") from None
            if stack.get("Name") == SELF_STACK:
                raise ApiError(403, "home-remote 스택은 이 앱에서 재배포할 수 없습니다")
            git_url = (stack.get("GitConfig") or {}).get("URL")
            eid = stack.get("EndpointId")
            if not can_redeploy(stack.get("Name"), git_url, stack.get("Status"), eid):
                raise ApiError(422, "재배포할 수 없는 스택입니다 (git 스택, 활성 상태만 가능)")
            shost = ENDPOINT_HOST[eid]
            target = f"{shost}/{stack['Name']}"
            mute = [f"container:{c['host']}/{c['name']}" for c in self._snapshot_containers()
                    if c["host"] == shost and c.get("project") == stack["Name"]]
            return Spec(action, target, lambda: self._redeploy(sid, eid, target), mute_keys=mute, effect="arm")
        if action == "devvm.prune":
            if host is not None or name is not None or sid is not None:
                raise ApiError(422, "추가 항목은 이 작업에 쓸 수 없습니다")
            return Spec(action, DEV_VM, lambda: self._prune(), mute_keys=[])
        if action == "pi.backup":
            if host is not None or name is not None or sid is not None:
                raise ApiError(422, "추가 항목은 이 작업에 쓸 수 없습니다")
            if PI_HOST not in self.cfg.hosts:
                raise ApiError(404, "백업 호스트가 설정되지 않았습니다")
            return Spec(action, PI_HOST, lambda: self._pi_backup())
        raise ApiError(400, "알 수 없는 작업")

    def _snapshot_containers(self):
        with self.monitor.lock:
            return [dict(c) for host in self.monitor.containers for c in self.monitor.containers[host]]

    def _live_names(self, eid):
        try:
            return {c["Names"][0].lstrip("/") for c in self.portainer.containers(eid)}
        except PortainerError:
            raise ApiError(502, "Portainer 조회 실패") from None

    def submit(self, spec: Spec) -> str:
        with self.lock:
            if spec.key in self.inflight:
                raise ApiError(409, "같은 작업이 이미 실행 중입니다")
            self.inflight.add(spec.key)
        aid = self.db.new_action(spec.action, spec.target, self.clock())
        self.alerts.begin(spec.mute_keys)
        self.pool.submit(self._run, aid, spec)
        return aid

    def _run(self, aid, spec):
        status, output = "failed", "작업 결과를 알 수 없음"
        try:
            status, output = spec.fn()
        except Exception as e:
            log.warning("action %s failed: %s", spec.action, type(e).__name__)
            status, output = "failed", f"{type(e).__name__}: {e}"
        finally:
            self.alerts.end(spec.mute_keys, spec.effect if status == "success" else None)
            with self.lock:
                self.inflight.discard(spec.key)
        self.db.finish_action(aid, status, output)

    # ---- executors ----
    def _container(self, action, eid, name, target):
        verb = CONTAINER_VERBS[action]
        self.portainer.container_action(eid, name, verb)
        return "success", f"{verb} {target}: 완료"

    def _redeploy(self, sid, eid, target):
        stack = self.portainer.stack(sid)
        gc = stack.get("GitConfig") or {}
        auth = gc.get("Authentication")
        body = {
            "prune": False,
            "pullImage": True,
            "repositoryReferenceName": gc.get("ReferenceName"),
            "repositoryAuthentication": bool(auth),
        }
        env = stack.get("Env") or []
        if env:  # an empty list would wipe the stored env; omitting it keeps it
            body["env"] = [{"name": e["name"], "value": e["value"]} for e in env]
        if auth:  # blank password makes Portainer keep the stored git credential
            body["repositoryUsername"] = auth.get("Username")
            body["repositoryPassword"] = ""
        self.portainer.redeploy(sid, eid, body)
        status, text = self._wait_deploy(sid)
        return status, f"{target}: {text}"

    def _wait_deploy(self, sid):
        """Portainer resets DeploymentStatus to [{3}] on redeploy and appends 1 (done) or 4 (error)."""
        deadline = self.clock() + DEPLOY_TIMEOUT_SECONDS
        while True:
            entries = self.portainer.stack(sid).get("DeploymentStatus") or []
            if entries and entries[0].get("Status") == 3:
                last = entries[-1]
                if last.get("Status") == 1:
                    return "success", "배포 완료"
                if last.get("Status") == 4:
                    return "failed", f"배포 오류: {last.get('Message') or '메시지 없음'}"
                if last.get("Status") == 2:
                    return "failed", "스택이 비활성 상태로 전환됨"
            if self.clock() >= deadline:
                return "failed", "배포 완료 확인 시간 초과"
            self.sleep(DEPLOY_POLL_SECONDS)

    def _prune(self):
        imgs = self.portainer.prune_images(DEV_VM_EID) or {}
        build = self.portainer.prune_build(DEV_VM_EID) or {}
        return "success", (f"dangling 이미지 정리 완료 (회수 {imgs.get('SpaceReclaimed', 0)} bytes); "
                           f"빌드 캐시 정리 완료 (회수 {build.get('SpaceReclaimed', 0)} bytes)")

    def _pi_backup(self):
        rc, out, err = self.ssh.run(self.cfg.hosts[PI_HOST], "backup-run", 3600)
        tail = (out or "")[-4000:]
        if rc != 0:
            detail = (err or out or "").strip()[-300:]
            return "failed", f"백업 실패 (rc={rc}): {detail}\n{tail}"
        return "success", tail or "백업 완료"

    # ---- history ----
    def list(self):
        rows = self.db.all("SELECT id, action, target, status, started_at, finished_at FROM actions "
                           "ORDER BY started_at DESC LIMIT 100")
        return [self._view(r) for r in rows]

    def get(self, aid, with_output):
        r = self.db.one("SELECT id, action, target, status, started_at, finished_at, output FROM actions WHERE id=?",
                        (aid,))
        if r is None:
            raise ApiError(404, "작업을 찾을 수 없습니다")
        view = self._view(r)
        if with_output:
            view["output"] = r["output"]
        return view

    @staticmethod
    def _view(r):
        return {"id": r["id"], "action": r["action"], "target": r["target"], "status": r["status"],
                "started_at": iso(r["started_at"]), "finished_at": iso(r["finished_at"])}
