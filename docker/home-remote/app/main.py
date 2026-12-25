import ipaddress
import json
import logging
import os
import shutil
import tempfile
import time
import urllib.parse
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from .actions import ApiError, Actions, recover_interrupted
from .alerts import Alerts
from .clients import PortainerError, Portainer, SshClient
from .config import HOST_ENDPOINTS, load_config
from .db import Db
from .monitor import Monitor
from .pin import LOCKED, NOT_CONFIGURED, OK, PinGuard
from .policy import CONTAINER_NAME

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
INDEX = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
S = {}


@asynccontextmanager
async def lifespan(app):
    cfg = load_config()
    db = Db(cfg.db_path)
    portainer = Portainer(cfg.portainer_url, cfg.portainer_token)
    recover_interrupted(db, portainer)
    ssh = SshClient(private_key_copy(cfg.ssh_key), cfg.known_hosts)
    alerts = Alerts(db, cfg, time.time)
    monitor = Monitor(cfg, portainer, ssh, alerts, time.time)
    S.update(cfg=cfg, db=db, pin=PinGuard(db, cfg.pin), portainer=portainer, alerts=alerts,
             monitor=monitor, actions=Actions(cfg, db, portainer, ssh, alerts, monitor))
    monitor.start()
    yield
    monitor.stop()
    S.clear()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def private_key_copy(src):
    """ssh refuses keys not owned by root or the running user; the mounted key is owned by the host user."""
    if not os.path.exists(src):
        return src
    dst = os.path.join(tempfile.gettempdir(), "home-remote-ssh-key")
    shutil.copyfile(src, dst)
    os.chmod(dst, 0o600)
    return dst


def _err(status, detail, headers=None):
    return JSONResponse({"detail": detail}, status_code=status, headers=headers)


def host_allowed(value: str) -> bool:
    """Only IP literals and localhost, any port: a DNS name (rebinding) never reaches the app."""
    if not value:
        return False
    if value.startswith("["):
        host = value[1:value.find("]")] if "]" in value else ""
    else:
        host = value.rsplit(":", 1)[0] if value.count(":") == 1 else value
    if host.lower() == "localhost":
        return True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


@app.middleware("http")
async def guard_host(request: Request, call_next):
    if not host_allowed(request.headers.get("host", "")):
        return JSONResponse({"detail": "허용되지 않은 호스트"}, status_code=403)
    return await call_next(request)


def check_origin(request: Request):
    origin = request.headers.get("origin")
    if origin and urllib.parse.urlsplit(origin).netloc != request.headers.get("host", ""):
        raise ApiError(403, "허용되지 않은 출처")
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise ApiError(403, "허용되지 않은 출처")


def verify_pin(request: Request):
    res = S["pin"].verify(request.headers.get("x-pin"))
    if res == NOT_CONFIGURED:
        raise ApiError(503, "ACTION_PIN이 설정되지 않았습니다")
    if res == LOCKED:
        raise ApiError(429, "PIN 입력 횟수 초과, 잠시 후 다시 시도하세요")
    if res != OK:
        raise ApiError(401, "PIN이 올바르지 않습니다")


async def read_json(request: Request):
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype != "application/json":
        raise ApiError(400, "Content-Type은 application/json이어야 합니다")
    raw = await request.body()
    if len(raw) > 4096:
        raise ApiError(400, "요청이 너무 큽니다")
    try:
        body = json.loads(raw or b"null")
    except ValueError:
        raise ApiError(400, "JSON 형식이 아닙니다") from None
    if not isinstance(body, dict):
        raise ApiError(400, "JSON 객체여야 합니다")
    return body


@app.exception_handler(ApiError)
async def api_error(request: Request, exc: ApiError):
    headers = {"Retry-After": str(S["pin"].locked_for())} if exc.status == 429 else None
    return _err(exc.status, exc.detail, headers)


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse(INDEX, headers={"Cache-Control": "no-store"})


@app.get("/api/status")
async def status():
    return await run_in_threadpool(S["monitor"].snapshot)


@app.get("/api/actions")
async def list_actions():
    return await run_in_threadpool(S["actions"].list)


@app.get("/api/actions/{aid}")
async def get_action(aid: str, request: Request):
    if "x-pin" in request.headers:
        check_origin(request)
        await run_in_threadpool(verify_pin, request)
        return await run_in_threadpool(S["actions"].get, aid, True)
    return await run_in_threadpool(S["actions"].get, aid, False)


@app.post("/api/actions", status_code=202)
async def post_action(request: Request):
    check_origin(request)
    body = await read_json(request)
    await run_in_threadpool(verify_pin, request)
    spec = await run_in_threadpool(S["actions"].prepare, body)
    return {"id": await run_in_threadpool(S["actions"].submit, spec)}


@app.post("/api/logs")
async def post_logs(request: Request):
    check_origin(request)
    body = await read_json(request)
    await run_in_threadpool(verify_pin, request)
    return await run_in_threadpool(fetch_logs, body)


def fetch_logs(body):
    if set(body) != {"host", "container"}:
        raise ApiError(422, "host와 container가 필요합니다")
    host, name = body["host"], body["container"]
    if host not in HOST_ENDPOINTS:
        raise ApiError(404, "알 수 없는 호스트")
    if not isinstance(name, str) or not CONTAINER_NAME.match(name):
        raise ApiError(422, "컨테이너 이름이 올바르지 않습니다")
    eid = HOST_ENDPOINTS[host]
    try:
        names = {c["Names"][0].lstrip("/") for c in S["portainer"].containers(eid)}
        if name not in names:
            raise ApiError(404, "컨테이너를 찾을 수 없습니다")
        return {"text": S["portainer"].logs(eid, name, tail=200)}
    except PortainerError:
        raise ApiError(502, "Portainer 조회 실패") from None
