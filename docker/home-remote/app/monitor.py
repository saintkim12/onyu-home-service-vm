import logging
import threading
from concurrent.futures import ThreadPoolExecutor

from .clients import BACKUP_JOBS, PortainerError, parse_backup_status, parse_status, probe_http
from .config import HOST_ENDPOINTS, HOST_NAMES, PI_HOST, SHORTCUTS
from .db import iso
from .links import SHORTCUT_SCOPE, LinkProbes, container_wants, external_map, published_tcp_ports, shortcut_wants
from .policy import ENDPOINT_HOST, allowed_container_actions, can_redeploy

log = logging.getLogger("home-remote.monitor")


def _backup_view(info):
    run, running = info["run"], info["running"]
    view = {"ok": None, "finished_at": None, "running": running, "run": run}
    if run is None:
        return view
    if not running:
        view["ok"] = run["latest"] == "success"
        view["finished_at"] = run["finished_at"]
    elif run["last_finished"]:
        view["ok"] = run["last_finished"] == "success"
        view["finished_at"] = run["last_finished_at"]
    return view


class Monitor:
    """Last-known values are kept after a failed poll, but every source carries its own
    ok/updated_at state, so a value is reported stale instead of looking current."""

    def __init__(self, cfg, portainer, ssh, alerts, clock):
        self.cfg = cfg
        self.portainer = portainer
        self.ssh = ssh
        self.alerts = alerts
        self.clock = clock
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=8)
        self.hosts = {h: {"ok": False, "updated_at": None, "values": None} for h in cfg.hosts}
        self.endpoint_state = {h: {"ok": False, "updated_at": None} for h in HOST_ENDPOINTS}
        self.containers = {h: [] for h in HOST_ENDPOINTS}
        self.stacks_state = {"ok": False, "updated_at": None}
        self.stacks = []
        self.urls = []
        self.minio = {"ok": None}
        self.backups_state = {"ok": False, "updated_at": None}
        self.backups = {j: {"ok": None, "finished_at": None, "running": False, "run": None} for j in BACKUP_JOBS}
        self.links = LinkProbes(cfg.poll_seconds, clock)
        self.external = external_map(cfg.url_checks)
        self.external_codes = {}
        self.thread = None

    def start(self):
        self.thread = threading.Thread(target=self._loop, name="monitor", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()

    def _loop(self):
        while not self.stop_event.is_set():
            started = self.clock()
            try:
                self.poll_once()
            except Exception:
                log.exception("poll failed")
            self.stop_event.wait(max(1.0, self.cfg.poll_seconds - (self.clock() - started)))

    def _stale(self, state, now):
        return (not state["ok"]) or state["updated_at"] is None or now - state["updated_at"] > 2 * self.cfg.poll_seconds

    def _poll_host(self, name):
        host = self.cfg.hosts[name]
        try:
            rc, out, _ = self.ssh.run(host, "status", 20)
            if rc != 0:
                raise RuntimeError(f"status rc={rc}")
            return name, parse_status(out), None
        except Exception as e:
            return name, None, type(e).__name__

    def _poll_backups(self):
        host = self.cfg.hosts[PI_HOST]
        rc, out, _ = self.ssh.run(host, "backup-status", 30)
        if rc != 0:
            raise RuntimeError(f"backup-status rc={rc}")
        return parse_backup_status(out)

    def _poll_containers(self, host, eid):
        items = self.portainer.containers(eid)
        out = []
        for it in items:
            name = it["Names"][0].lstrip("/")
            try:
                info = self.portainer.inspect(eid, name)
            except PortainerError:
                continue  # removed between list and inspect
            st = info.get("State") or {}
            out.append({
                "host": host,
                "id": it.get("Id"),
                "name": name,
                "state": st.get("Status"),
                "health": (st.get("Health") or {}).get("Status"),
                "restarts": info.get("RestartCount", 0),
                "project": (it.get("Labels") or {}).get("com.docker.compose.project"),
                "actions": allowed_container_actions(name),
                "ports": published_tcp_ports(it.get("Ports")),
                "restart": ((info.get("HostConfig") or {}).get("RestartPolicy") or {}).get("Name"),
                "exit_code": st.get("ExitCode"),
            })
        return out

    def _poll_stacks(self):
        out = []
        for s in self.portainer.stacks():
            host = ENDPOINT_HOST.get(s.get("EndpointId"))
            if host is None:
                continue
            git_url = (s.get("GitConfig") or {}).get("URL")
            out.append({
                "id": s["Id"],
                "name": s["Name"],
                "host": host,
                "can_redeploy": can_redeploy(s["Name"], git_url, s.get("Status"), s.get("EndpointId")),
                "project": s["Name"],
            })
        return out

    def poll_once(self):
        now = self.clock()
        futures = {self.pool.submit(self._poll_host, h): ("host", h) for h in self.cfg.hosts}
        futures[self.pool.submit(self._poll_backups)] = ("backups", PI_HOST)
        url_futures = [self.pool.submit(probe_http, url) for _, url in self.cfg.url_checks]
        minio_future = self.pool.submit(probe_http, self.cfg.minio_url + "/minio/health/live") if self.cfg.minio_url else None
        pf = self.pool.submit(self._portainer_collect)
        self.links.sync(SHORTCUT_SCOPE, shortcut_wants())

        fresh_disks = {}
        backups_fresh = None
        for f, (kind, name) in futures.items():
            if kind == "host":
                _, values, err = f.result()
                with self.lock:
                    h = self.hosts[name]
                    h["ok"] = values is not None
                    if values is not None:
                        h["values"] = values
                        h["updated_at"] = now
                        fresh_disks[name] = values["disk_pct"]
                    if err:
                        log.warning("host %s unreachable (%s)", name, err)
            else:
                try:
                    res = f.result()
                    with self.lock:
                        for job, info in res.items():
                            self.backups[job] = _backup_view(info)
                        self.backups_state = {"ok": True, "updated_at": now}
                    backups_fresh = res
                except Exception as e:
                    with self.lock:
                        self.backups_state = {"ok": False, "updated_at": self.backups_state["updated_at"]}
                    log.warning("backup status failed (%s)", type(e).__name__)

        containers_fresh, generation = self._collect_portainer(pf)
        codes = [f.result() for f in url_futures]
        with self.lock:
            self.urls = [{"name": n, "ok": code is not None and code < 500, "code": code}
                         for (n, _), code in zip(self.cfg.url_checks, codes)]
            self.external_codes = {}
            for (n, url), code in zip(self.cfg.url_checks, codes):
                if self.external.get(n) == url:
                    self.external_codes.setdefault(n, code)
            if minio_future is not None:
                code = minio_future.result()
                self.minio = {"ok": code is not None and 200 <= code < 400}
        self.alerts.evaluate(generation=generation, containers=containers_fresh, disks=fresh_disks,
                             backups=backups_fresh, now=now)

    def _portainer_collect(self):
        generation = self.alerts.generation()  # taken before any Portainer read
        try:
            stacks = self._poll_stacks()
        except Exception as e:
            log.warning("stack poll failed (%s)", type(e).__name__)
            stacks = None
        results = {}
        for host, eid in HOST_ENDPOINTS.items():
            try:
                results[host] = self._poll_containers(host, eid)
            except Exception as e:
                log.warning("container poll failed for %s (%s)", host, type(e).__name__)
                results[host] = None
        return stacks, results, generation

    def _collect_portainer(self, future):
        now = self.clock()
        try:
            stacks, results, generation = future.result()
        except Exception as e:
            log.warning("portainer poll failed (%s)", type(e).__name__)
            with self.lock:
                self.stacks_state = {"ok": False, "updated_at": self.stacks_state["updated_at"]}
                for h in HOST_ENDPOINTS:
                    self.endpoint_state[h] = {"ok": False, "updated_at": self.endpoint_state[h]["updated_at"]}
            return [], None
        with self.lock:
            if stacks is None:
                self.stacks_state = {"ok": False, "updated_at": self.stacks_state["updated_at"]}
            else:
                self.stacks = stacks
                self.stacks_state = {"ok": True, "updated_at": now}
            for host, items in results.items():
                if items is None:
                    self.endpoint_state[host] = {"ok": False, "updated_at": self.endpoint_state[host]["updated_at"]}
                else:
                    self.containers[host] = items
                    self.endpoint_state[host] = {"ok": True, "updated_at": now}
        for host, items in results.items():
            if items is not None:
                self.links.sync(host, container_wants(host, self._address(host), items))
        fresh = [c for items in results.values() if items is not None for c in items]
        return fresh, generation

    def _address(self, host):
        h = self.cfg.hosts.get(host)
        return h.address if h else None

    def _links(self, host, c, confirmed):
        if c["state"] != "running":
            return []
        out = [{"kind": "port", "port": port, "url": url, "code": code}
               for port, url, code in confirmed.get((host, c["id"]), [])]
        if c["name"] in self.external:
            out.append({"kind": "external", "port": None, "url": self.external[c["name"]],
                        "code": self.external_codes.get(c["name"])})
        return out

    def snapshot(self):
        now = self.clock()
        with self.lock:
            rows = [c for items in self.containers.values() for c in items]
        attention = self.alerts.attention(rows)
        with self.lock:
            hosts = []
            for name in HOST_NAMES:
                if name not in self.hosts:
                    continue
                h = self.hosts[name]
                v = h["values"] or {}
                upd = h["updated_at"]
                hosts.append({
                    "name": name,
                    "ok": bool(h["ok"]),
                    "stale": (not h["ok"]) or upd is None or now - upd > 2 * self.cfg.poll_seconds,
                    "updated_at": iso(upd),
                    "mem_total_mb": v.get("mem_total_mb"),
                    "mem_avail_mb": v.get("mem_avail_mb"),
                    "swap_used_mb": v.get("swap_used_mb"),
                    "disk_pct": v.get("disk_pct"),
                    "uptime_s": v.get("uptime_s"),
                    "load1": v.get("load1"),
                })
            confirmed = self.links.confirmed()
            shortcuts = [{"name": name, "url": url, "code": code}
                         for name, _ in SHORTCUTS for _, url, code in confirmed.get((SHORTCUT_SCOPE, name), [])]
            containers = []
            for host in HOST_ENDPOINTS:
                stale = self._stale(self.endpoint_state[host], now)
                for c in self.containers.get(host, []):
                    row = {k: c[k] for k in ("host", "name", "state", "health", "restarts", "actions")}
                    row["stale"] = stale
                    row["problem"] = attention.get(f"{host}/{c['name']}", False)
                    row["links"] = self._links(host, c, confirmed)
                    containers.append(row)
            stacks_stale = self._stale(self.stacks_state, now)
            stacks = [{"id": s["id"], "name": s["name"], "host": s["host"], "can_redeploy": s["can_redeploy"],
                       "stale": stacks_stale} for s in self.stacks]
            backups_stale = self._stale(self.backups_state, now)
            backups = [{"name": j, "ok": b["ok"], "finished_at": iso(b["finished_at"]), "stale": backups_stale}
                       for j, b in self.backups.items()]
            ps_ok = self.stacks_state["ok"] and all(self.endpoint_state[h]["ok"] for h in HOST_ENDPOINTS)
            ps_updated = self.stacks_state["updated_at"]
            return {
                "hosts": hosts,
                "containers": containers,
                "stacks": stacks,
                "urls": list(self.urls),
                "shortcuts": shortcuts,
                "backups": backups,
                "minio": dict(self.minio),
                "portainer": {"ok": ps_ok, "updated_at": iso(ps_updated),
                              "stale": (not ps_ok) or stacks_stale or any(c["stale"] for c in containers)},
                "poll_seconds": self.cfg.poll_seconds,
                "generated_at": iso(now),
            }
