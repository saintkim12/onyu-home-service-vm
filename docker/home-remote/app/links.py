"""Open-page links. Internal: a published TCP port of a running container that serves an HTML page.
External: a URL_CHECKS entry named exactly like the container."""

import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from .clients import probe_page
from .config import SELF_CONTAINER

FAIL_LIMIT = 3
PROBE_WORKERS = 6


def published_tcp_ports(ports):
    return sorted({p["PublicPort"] for p in ports or [] if p.get("Type") == "tcp" and p.get("PublicPort")})


def is_web_url(url):
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def external_map(url_checks):
    out = {}
    for name, url in url_checks:
        if is_web_url(url) and name not in out:
            out[name] = url
    return out


@dataclass
class _Probe:
    url: str
    ok: bool = False
    misses: int = 0
    due: float = 0.0
    busy: bool = False


class LinkProbes:
    """Page probes for internal links, run on their own threads so the poll and the status API never
    wait for a service. A port is re-checked on the poll interval's schedule; a confirmed link is
    dropped only after FAIL_LIMIT misses in a row. Entries follow (host, container id, port), so a
    recreated container or a changed port is probed afresh."""

    def __init__(self, poll_seconds, clock):
        self.clock = clock
        self.recheck = 4 * poll_seconds
        self.quick = poll_seconds
        self.retry = 2 * poll_seconds
        self.cap = 10 * poll_seconds
        self.lock = threading.Lock()
        self.probes = {}
        self.pool = ThreadPoolExecutor(max_workers=PROBE_WORKERS, thread_name_prefix="link-probe")

    def sync(self, host, address, containers):
        """containers: rows (id, name, state, ports) from one successful container read of host."""
        want = {}
        if address:
            for c in containers:
                if c["state"] == "running" and c["name"] != SELF_CONTAINER:
                    for port in c["ports"]:
                        want[(host, c["id"], port)] = f"http://{address}:{port}/"
        now = self.clock()
        due = []
        with self.lock:
            for key in [k for k in self.probes if k[0] == host and k not in want]:
                del self.probes[key]
            for key, url in want.items():
                p = self.probes.get(key)
                if p is None:
                    p = self.probes[key] = _Probe(url)
                if not p.busy and now >= p.due:
                    p.busy = True
                    due.append((key, url))
        for key, url in due:
            self.pool.submit(self._run, key, url)

    def confirmed(self):
        out = {}
        with self.lock:
            for (host, cid, port), p in self.probes.items():
                if p.ok:
                    out.setdefault((host, cid), []).append((port, p.url))
        return {k: sorted(v) for k, v in out.items()}

    def _run(self, key, url):
        ok = False
        try:
            ok = probe_page(url)
        finally:
            with self.lock:
                self._record(key, ok)

    def _record(self, key, ok):
        p = self.probes.get(key)
        if p is None:
            return
        p.busy = False
        now = self.clock()
        if ok:
            p.ok, p.misses, p.due = True, 0, now + self.recheck
            return
        p.misses += 1
        if p.ok and p.misses < FAIL_LIMIT:
            p.due = now + self.quick
        else:
            p.ok = False
            p.due = now + min(self.retry << min(p.misses - 1, 3), self.cap)
