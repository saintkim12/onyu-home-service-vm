import copy
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.clients import PortainerError  # noqa: E402


class FakeClock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakePortainer:
    def __init__(self):
        self.endpoints = {3: [], 4: [], 5: []}
        self.stacks_data = []
        self.calls = []
        self.block = None
        self.deploy_result = (1, None)
        self.pending = {}
        self.logs_text = "log line\n"
        self.on_inspect = None  # runs once after an inspect has produced its (possibly stale) result
        self.fail_actions = 0
        self.down = False  # every read fails, as when Portainer is unreachable
        self.hold = None  # a threading.Event that makes container listing block until set

    def add(self, eid, name, state="running", health=None, restarts=0, project=None,
            started_at="2026-01-01T00:00:00.000000000Z"):
        self.endpoints[eid].append({"name": name, "state": state, "health": health,
                                    "restarts": restarts, "project": project, "started_at": started_at})

    def _find(self, eid, name):
        for c in self.endpoints.get(eid, []):
            if c["name"] == name:
                return c
        raise PortainerError("Portainer HTTP 404", 404)

    def containers(self, eid):
        self.calls.append(("containers", eid))
        self._check_up()
        if self.hold is not None:
            self.hold.wait(10)
        labels = lambda c: {"com.docker.compose.project": c["project"]} if c["project"] else {}
        return [{"Names": ["/" + c["name"]], "State": c["state"], "Labels": labels(c)}
                for c in self.endpoints[eid]]

    def _check_up(self):
        if self.down:
            raise PortainerError("Portainer unreachable")

    def inspect(self, eid, name):
        self._check_up()
        c = self._find(eid, name)
        health = {"Status": c["health"]} if c["health"] else {}
        result = {"State": {"Status": c["state"], "Health": health, "StartedAt": c["started_at"]},
                  "RestartCount": c["restarts"]}
        if self.on_inspect is not None:
            hook, self.on_inspect = self.on_inspect, None
            hook()
        return result

    def container_action(self, eid, name, verb):
        self.calls.append(("container_action", eid, name, verb))
        if self.block is not None:
            self.block.wait(5)
        if self.fail_actions:
            self.fail_actions -= 1
            raise PortainerError(f"Portainer HTTP 500 POST /containers/{name}/{verb}", 500)
        c = self._find(eid, name)
        c["state"] = {"start": "running", "restart": "running", "stop": "exited"}[verb]
        if verb in ("start", "restart"):
            c["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + ".500000000Z"

    def logs(self, eid, name, tail=200):
        self._find(eid, name)
        self.calls.append(("logs", eid, name))
        return self.logs_text

    def stacks(self):
        self._check_up()
        return copy.deepcopy(self.stacks_data)

    def stack(self, sid):
        for s in self.stacks_data:
            if s["Id"] == sid:
                if sid in self.pending:
                    status, msg = self.pending.pop(sid)
                    entry = {"Status": status, "Time": int(time.time())}
                    if msg:
                        entry["Message"] = msg
                    s["DeploymentStatus"].append(entry)
                return copy.deepcopy(s)
        raise PortainerError("Portainer HTTP 404", 404)

    def redeploy(self, sid, eid, body):
        self.calls.append(("redeploy", sid, eid, copy.deepcopy(body)))
        for s in self.stacks_data:
            if s["Id"] == sid:
                s["DeploymentStatus"] = [{"Status": 3, "Time": int(time.time())}]
                self.pending[sid] = self.deploy_result
                return {}
        raise PortainerError("Portainer HTTP 404", 404)

    def prune_images(self, eid):
        self.calls.append(("prune_images", eid))
        return {"ImagesDeleted": [], "SpaceReclaimed": 10}

    def prune_build(self, eid):
        self.calls.append(("prune_build", eid))
        return {"SpaceReclaimed": 20}

    def mutating(self):
        return [c for c in self.calls if c[0] in ("container_action", "redeploy", "prune_images", "prune_build")]


class FakeSsh:
    def __init__(self):
        self.calls = []
        self.outputs = {}
        self.unreachable = set()
        self.backup_rc = 0
        self.lock = threading.Lock()

    def run(self, host, command, timeout):
        with self.lock:
            self.calls.append((host.name, command))
        if host.name in self.unreachable:
            raise OSError("unreachable")
        if command == "backup-run":
            return self.backup_rc, "result=" + ("success" if self.backup_rc == 0 else "failed") + "\n", ""
        return 0, self.outputs.get((host.name, command), STATUS_OK), ""


STATUS_OK = """mem_total_mb=1972
mem_avail_mb=1066
swap_total_mb=3945
swap_used_mb=383
disk_total_mb=28000
disk_used_mb=5600
disk_pct=21
uptime_s=4600000
load1=0.10
load5=0.05
load15=0.01
"""


def backup_status_text(volume_blocks, running=False):
    head = "=== volume running=" + ("1" if running else "0") + "\n"
    return head + "\n".join(job_log(*volume_blocks)) + "\n=== restic-immich running=0\n=== s3-sync running=0\n"


def job_log(*blocks):
    """blocks: (start_ts, end_ts or None, error_text or None) rendered like the storage scripts."""
    out = []
    for start, end, err in blocks:
        out.append(f"[{start}] ===== Backup Start =====")
        out.append(f"[{start}] --> Starting")
        if err:
            out.append(f"[{start}] !! ERROR during backup of x (rsync exit 23)")
        if end:
            out.append(f"[{end}] ===== Backup End =====")
            out.append(f"[{end}] --> Total duration: 0m 16s")
            out.append("")
    return out
