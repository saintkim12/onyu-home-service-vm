"""Outbound clients: Portainer API, SSH runner, plain HTTP probes, ntfy."""

import http.client
import json
import re
import ssl
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from .config import SshHost

SSH_COMMANDS = ("status", "backup-status", "backup-run")


class PortainerError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class Portainer:
    def __init__(self, base, token, timeout=15):
        self.base = base
        self.token = token
        self.timeout = timeout

    def _req(self, method, path, body=None, timeout=None):
        headers = {"X-API-Key": self.token}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, method=method, headers=headers, data=data)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 304:  # already in the requested state
                return b""
            raise PortainerError(f"Portainer HTTP {e.code} {method} {path.split('?')[0]}", e.code) from None
        except OSError as e:
            raise PortainerError(f"Portainer 연결 실패 {method} {path.split('?')[0]}: {type(e).__name__}") from None

    def _json(self, method, path, body=None, timeout=None):
        raw = self._req(method, path, body, timeout)
        return json.loads(raw) if raw else None

    def containers(self, eid):
        return self._json("GET", f"/api/endpoints/{eid}/docker/containers/json?all=1")

    def inspect(self, eid, name):
        return self._json("GET", f"/api/endpoints/{eid}/docker/containers/{urllib.parse.quote(name)}/json")

    def container_action(self, eid, name, verb):
        self._req("POST", f"/api/endpoints/{eid}/docker/containers/{urllib.parse.quote(name)}/{verb}")

    def logs(self, eid, name, tail=200):
        raw = self._req("GET", f"/api/endpoints/{eid}/docker/containers/{urllib.parse.quote(name)}/logs"
                               f"?stdout=1&stderr=1&tail={tail}")
        return demux_logs(raw)

    def stacks(self):
        return self._json("GET", "/api/stacks")

    def stack(self, sid):
        return self._json("GET", f"/api/stacks/{int(sid)}")

    def redeploy(self, sid, eid, body):
        return self._json("PUT", f"/api/stacks/{int(sid)}/git/redeploy?endpointId={int(eid)}", body, timeout=120)

    def prune_images(self, eid):
        flt = urllib.parse.quote('{"dangling":["true"]}')
        return self._json("POST", f"/api/endpoints/{eid}/docker/images/prune?filters={flt}")

    def prune_build(self, eid):
        return self._json("POST", f"/api/endpoints/{eid}/docker/build/prune", timeout=300)


def demux_logs(raw: bytes) -> str:
    """Docker multiplexed stream: 8-byte frame header (stream, 0,0,0, big-endian size)."""
    if len(raw) >= 8 and raw[0] in (0, 1, 2) and raw[1:4] == b"\0\0\0":
        out, i = [], 0
        while i + 8 <= len(raw):
            size = int.from_bytes(raw[i + 4:i + 8], "big")
            out.append(raw[i + 8:i + 8 + size])
            i += 8 + size
        raw = b"".join(out)
    return raw.decode("utf-8", "replace")


class SshClient:
    def __init__(self, key, known_hosts):
        self.key = key
        self.known_hosts = known_hosts

    def run(self, host: SshHost, command: str, timeout: float):
        if command not in SSH_COMMANDS:
            raise ValueError("unknown runner command")
        args = [
            "ssh", "-i", self.key, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={self.known_hosts}",
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "ConnectTimeout=5",
            "-o", "ServerAliveInterval=15", "-o", "LogLevel=ERROR",
            "-p", str(host.port), f"{host.user}@{host.address}", command,
        ]
        p = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout)
        return p.returncode, p.stdout, p.stderr


STATUS_KEYS = ("mem_total_mb", "mem_avail_mb", "swap_total_mb", "swap_used_mb", "disk_pct", "uptime_s", "load1")


def parse_status(text: str) -> dict:
    kv = {}
    for line in text.splitlines():
        k, sep, v = line.partition("=")
        if sep:
            kv[k.strip()] = v.strip()
    missing = [k for k in STATUS_KEYS if k not in kv]
    if missing:
        raise ValueError("status output incomplete: " + ",".join(missing))
    return {
        "mem_total_mb": int(kv["mem_total_mb"]),
        "mem_avail_mb": int(kv["mem_avail_mb"]),
        "swap_total_mb": int(kv["swap_total_mb"]),
        "swap_used_mb": int(kv["swap_used_mb"]),
        "disk_pct": int(kv["disk_pct"]),
        "uptime_s": int(kv["uptime_s"]),
        "load1": float(kv["load1"]),
    }


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_TLS_CTX = ssl.create_default_context()
_TLS_CTX.check_hostname = False
_TLS_CTX.verify_mode = ssl.CERT_NONE  # LAN services use self-signed certificates
_NO_REDIRECT = urllib.request.build_opener(_NoRedirect)
_TLS_NO_REDIRECT = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=_TLS_CTX))


def _status(opener, url: str, timeout: float):
    """(code, closed): the status of the first reply whatever it is, else (None, closed). closed is True only when
    the peer closed or reset the connection before replying; refused, timeout and non-HTTP replies give False."""
    try:
        with opener.open(url, timeout=timeout) as r:
            return r.status, False
    except urllib.error.HTTPError as e:
        return e.code, False
    except (OSError, ValueError, http.client.HTTPException) as e:
        reason = getattr(e, "reason", e)
        return None, isinstance(reason, (ConnectionResetError, BrokenPipeError))


def probe_http(url: str, timeout: float = 5.0):
    """Status code without following redirects (a 302 is an answer), or None."""
    return _status(_NO_REDIRECT, url, timeout)[0]


def probe_address(url: str, timeout: float = 5.0):
    """(link, code) when the address answers, else None. A TLS port spoken to in plain HTTP answers 400
    (portainer_agent does) or closes the connection; either way the same address is tried over https and that
    URL becomes the link. Refused and timed-out connections are not retried."""
    code, closed = _status(_TLS_NO_REDIRECT if url.startswith("https://") else _NO_REDIRECT, url, timeout)
    if url.startswith("http://") and (code == 400 or closed):
        tls = "https://" + url[len("http://"):]
        tls_code, _ = _status(_TLS_NO_REDIRECT, tls, timeout)
        if tls_code is not None:
            return tls, tls_code
    if code is None:
        return None
    return url, code


BLOCK_RE = re.compile(r"^\[([^\]]+)\] =+ .*? (Start|End) =+\s*$")
BACKUP_JOBS = {"volume": "docker-volume-backup-summary.log",
               "restic-immich": "restic-backup-immich-summary.log",
               "s3-sync": "restic-sync-to-s3-summary.log"}


def _ts(text):
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").timestamp()


def parse_job_log(lines):
    """Latest run of one summary log.

    Returns None when no run is present, else dict with:
    latest: success|failed|incomplete, run_key (start line), finished_at (ts or None),
    last_finished: success|failed|None (most recent completed run), last_finished_at.
    """
    blocks = []
    cur = None
    for raw in lines:
        line = raw.rstrip("\n")
        m = BLOCK_RE.match(line.strip())
        if m:
            if m.group(2) == "Start":
                cur = {"start": m.group(1), "end": None, "error": False}
                blocks.append(cur)
            elif cur is not None:
                cur["end"] = m.group(1)
                cur = None
            continue
        if cur is not None and "!! ERROR" in line:
            cur["error"] = True
    if not blocks:
        return None
    last_done = None
    for b in blocks:
        if b["end"]:
            last_done = b
    b = blocks[-1]
    if b["end"] is None:
        latest = "incomplete"
    else:
        latest = "failed" if b["error"] else "success"
    out = {
        "latest": latest,
        "run_key": b["start"],
        "finished_at": _ts(b["end"]) if b["end"] else None,
        "last_finished": None,
        "last_finished_at": None,
    }
    if last_done is not None:
        out["last_finished"] = "failed" if last_done["error"] else "success"
        out["last_finished_at"] = _ts(last_done["end"])
    return out


def parse_backup_status(text: str) -> dict:
    """Splits the runner's backup-status output into {job: {running, lines}}."""
    jobs, cur = {}, None
    for line in text.splitlines():
        m = re.match(r"^=== (\S+) running=([01])$", line)
        if m:
            cur = {"running": m.group(2) == "1", "lines": []}
            jobs[m.group(1)] = cur
        elif cur is not None:
            cur["lines"].append(line)
    result = {}
    for job in BACKUP_JOBS:
        if job not in jobs:
            continue
        info = parse_job_log(jobs[job]["lines"])
        result[job] = {"running": jobs[job]["running"], "run": info}
    return result
