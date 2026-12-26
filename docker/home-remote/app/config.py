import os
import re
from dataclasses import dataclass, field

HOST_ENDPOINTS = {"service-vm": 3, "dev-vm": 4, "album-vm": 5}
PI_HOST = "raspberrypi"
HOST_NAMES = ("service-vm", "dev-vm", "album-vm", PI_HOST)
SHORTCUTS = (
    ("Proxmox", "https://192.168.1.11:8006"),
    ("NPM", "http://192.168.1.12:81"),
    ("NPM API", "http://192.168.1.12:3000"),
    ("MinIO 콘솔", "http://192.168.1.15:9001"),
    ("MinIO API", "http://192.168.1.15:9000"),
)
SELF_CONTAINER = "home-remote"
SELF_STACK = "home-remote"
PROTECTED_CONTAINERS = frozenset({"portainer", "portainer_agent", "tailscale", SELF_CONTAINER})
ALERT_DISK_PCT = 85
ALERT_DISK_RECOVER_PCT = 80

_SSH_RE = re.compile(r"^([a-z0-9-]+)=([A-Za-z0-9._-]+)@([A-Za-z0-9.-]+)(?::(\d{1,5}))?$")


@dataclass(frozen=True)
class SshHost:
    name: str
    user: str
    address: str
    port: int


@dataclass
class Config:
    data_dir: str = "/data"
    ssh_key: str = "/ssh/id_ed25519"
    known_hosts: str = "/ssh/known_hosts"
    portainer_url: str = ""
    portainer_token: str = ""
    pin: str | None = None
    hosts: dict = field(default_factory=dict)
    url_checks: list = field(default_factory=list)
    minio_url: str = ""
    ntfy_url: str = ""
    ntfy_topic: str = ""
    poll_seconds: int = 30
    alert_grace_seconds: int = 120

    @property
    def alerts_enabled(self) -> bool:
        return bool(self.ntfy_url and self.ntfy_topic)

    @property
    def db_path(self) -> str:
        return os.path.join(self.data_dir, "home-remote.db")


def parse_ssh_hosts(raw: str) -> dict:
    hosts = {}
    for item in filter(None, (p.strip() for p in raw.split(","))):
        m = _SSH_RE.match(item)
        if not m or m.group(1) not in HOST_NAMES:
            raise ValueError(f"SSH_HOSTS entry rejected: {item.split('=')[0]}")
        hosts[m.group(1)] = SshHost(m.group(1), m.group(2), m.group(3), int(m.group(4) or 22))
    return hosts


def parse_url_checks(raw: str) -> list:
    out = []
    for item in filter(None, (p.strip() for p in raw.split(","))):
        name, sep, url = item.partition("=")
        if not sep or not name or not url:
            raise ValueError("URL_CHECKS entry must be name=url")
        out.append((name, url))
    return out


def load_config(env=None) -> Config:
    env = os.environ if env is None else env
    pin = (env.get("ACTION_PIN") or "").strip()
    return Config(
        portainer_url=(env.get("PORTAINER_URL") or "").rstrip("/"),
        portainer_token=env.get("PORTAINER_TOKEN") or "",
        pin=pin if re.fullmatch(r"\d{4}", pin) else None,
        hosts=parse_ssh_hosts(env.get("SSH_HOSTS") or ""),
        url_checks=parse_url_checks(env.get("URL_CHECKS") or ""),
        minio_url=(env.get("MINIO_URL") or "").rstrip("/"),
        ntfy_url=(env.get("NTFY_URL") or "").rstrip("/"),
        ntfy_topic=(env.get("NTFY_TOPIC") or "").strip("/"),
        poll_seconds=int(env.get("POLL_SECONDS") or 30),
        alert_grace_seconds=int(env.get("ALERT_GRACE_SECONDS") or 120),
    )
