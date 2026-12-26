"""Address links. An address is any HTTP endpoint that answers, whatever the status code; a refused connection,
a timeout or a reply that is not HTTP means no address. Internal: a published TCP port of a running container.
Shortcuts: the fixed LAN addresses in config. External: a URL_CHECKS entry named exactly like the container;
it is always linked, and its state comes from the URL check."""

import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from .clients import probe_address
from .config import SHORTCUTS

FAIL_LIMIT = 3
PROBE_WORKERS = 6
SHORTCUT_SCOPE = "shortcut"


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


def container_wants(host, address, containers):
    """Probe targets of one host's running containers: {(host, container id, port): url}."""
    want = {}
    if address:
        for c in containers:
            if c["state"] == "running":
                for port in c["ports"]:
                    want[(host, c["id"], port)] = f"http://{address}:{port}/"
    return want


def shortcut_wants():
    return {(SHORTCUT_SCOPE, name, 0): url for name, url in SHORTCUTS}


@dataclass
class _Probe:
    url: str
    link: str = ""
    code: int | None = None
    ok: bool = False
    misses: int = 0
    due: float = 0.0
    busy: bool = False


class LinkProbes:
    """Answer probes for address links, run on their own threads so the poll and the status API never wait for
    a service. A target is re-checked on the poll interval's schedule; a confirmed link is dropped only after
    FAIL_LIMIT misses in a row. Entries follow (scope, ident, port), so a recreated container or a changed port
    is probed afresh."""

    def __init__(self, poll_seconds, clock):
        self.clock = clock
        self.recheck = 4 * poll_seconds
        self.quick = poll_seconds
        self.retry = 2 * poll_seconds
        self.cap = 10 * poll_seconds
        self.lock = threading.Lock()
        self.probes = {}
        self.pool = ThreadPoolExecutor(max_workers=PROBE_WORKERS, thread_name_prefix="link-probe")

    def sync(self, scope, want):
        """want: {(scope, ident, port): url} for everything this scope should show; other keys of the scope are dropped."""
        now = self.clock()
        due = []
        with self.lock:
            for key in [k for k in self.probes if k[0] == scope and k not in want]:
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
            for (scope, ident, port), p in self.probes.items():
                if p.ok:
                    out.setdefault((scope, ident), []).append((port or 0, p.link, p.code))
        return {k: sorted(v) for k, v in out.items()}

    def _run(self, key, url):
        result = None
        try:
            result = probe_address(url)
        finally:
            with self.lock:
                self._record(key, result)

    def _record(self, key, result):
        p = self.probes.get(key)
        if p is None:
            return
        p.busy = False
        now = self.clock()
        if result is not None:
            p.link, p.code = result
            p.ok, p.misses, p.due = True, 0, now + self.recheck
            return
        p.misses += 1
        if p.ok and p.misses < FAIL_LIMIT:
            p.due = now + self.quick
        else:
            p.ok = False
            p.due = now + min(self.retry << min(p.misses - 1, 3), self.cap)
