"""FastAPI bridge: HTTP/JSON in, C++ engine call, JSON out. No simulation logic lives here."""
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent.parent
EXE = "sentinel_engine.exe" if sys.platform == "win32" else "sentinel_engine"
ENGINE = Path(os.environ.get("SENTINEL_ENGINE", ROOT / "engine" / EXE))
DATA = Path(os.environ.get("SENTINEL_DATA", ROOT / "data"))
COOKIE = "sentinel_sid"
_SID_RE = re.compile(r"^[0-9a-f]{32}$")
_SESSION_TTL = 24 * 60 * 60
_MAX_SESSIONS = 200

app = FastAPI(title="Sentinel API", version="1.0")
_meta_lock = threading.Lock()
_locks: dict[str, threading.Lock] = {}


def _get_lock(key: str) -> threading.Lock:
    with _meta_lock:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _locks[key] = lock
        return lock


def _session_for(request: Request) -> tuple[Path, threading.Lock]:
    sid = request.cookies.get(COOKIE)
    if sid and _SID_RE.match(sid):
        return DATA / "sessions" / sid, _get_lock(sid)
    return DATA, _get_lock("__default__")


def _prune_sessions() -> None:
    sessions_dir = DATA / "sessions"
    if not sessions_dir.is_dir():
        return
    now = time.time()
    entries: list[tuple[float, Path]] = []
    for p in sessions_dir.iterdir():
        if not p.is_dir():
            continue
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        if now - mtime > _SESSION_TTL:
            shutil.rmtree(p, ignore_errors=True)
            with _meta_lock:
                _locks.pop(p.name, None)
        else:
            entries.append((mtime, p))
    if len(entries) > _MAX_SESSIONS:
        entries.sort(key=lambda x: x[0])
        for _, p in entries[: len(entries) - _MAX_SESSIONS]:
            shutil.rmtree(p, ignore_errors=True)
            with _meta_lock:
                _locks.pop(p.name, None)


@app.middleware("http")
async def session_cookie_middleware(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path in ("/", "/index.html"):
        sid = request.cookies.get(COOKIE)
        if not (sid and _SID_RE.match(sid)):
            response.set_cookie(COOKIE, secrets.token_hex(16), max_age=7 * 24 * 60 * 60, httponly=True, samesite="lax", path="/")
    if path in ("/", "/index.html") or path.endswith((".js", ".css")):
        response.headers["Cache-Control"] = "no-cache"
    return response


def engine(request: Request, command: str, **kwargs) -> dict:
    """Run one engine command (argument list, never a shell) and return its parsed JSON."""
    if not ENGINE.exists():
        raise HTTPException(503, f"C++ engine not built: {ENGINE}. Run build.bat / make in engine/.")
    data_dir, lock = _session_for(request)
    args = [str(ENGINE), command, f"data={data_dir}"] + [f"{k}={v}" for k, v in kwargs.items() if v is not None]
    with lock:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=20)
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise HTTPException(500, f"Engine returned invalid output: {proc.stdout[:200]} {proc.stderr[:200]}")
    if not payload.get("ok"):
        status = 404 if "No organization" in payload.get("error", "") else 400
        raise HTTPException(status, payload.get("error", "Engine error"))
    return payload


class OrganizationIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    level: int = Field(3, ge=1, le=5)
    employees: int = Field(50, ge=1, le=100000)
    servers: int = Field(3, ge=0, le=20)
    databases: int = Field(2, ge=0, le=20)
    devices: int = Field(3, ge=0, le=20)


class DefenseSetting(BaseModel):
    key: str
    enabled: bool
    level: int = Field(ge=0, le=100)


class DefenseIn(BaseModel):
    defenses: list[DefenseSetting] = Field(min_length=1)


class AttackIn(BaseModel):
    attack: str
    target: str = Field(min_length=1)
    seed: Optional[int] = Field(None, ge=0, le=2_000_000_000)


class ReportIn(BaseModel):
    type: str = "summary"


@app.post("/create-organization")
def create_organization(request: Request, body: OrganizationIn):
    _prune_sessions()
    return engine(request, "create-org", **body.model_dump())


@app.post("/configure-defense")
def configure_defense(request: Request, body: DefenseIn):
    packed = ",".join(f"{d.key}:{int(d.enabled)}:{d.level}" for d in body.defenses)
    return engine(request, "configure-defense", defenses=packed)


@app.post("/launch-attack")
def launch_attack(request: Request, body: AttackIn):
    return engine(request, "launch-attack", attack=body.attack, target=body.target, seed=body.seed)


@app.get("/analyze-risk")
def analyze_risk(request: Request):
    return engine(request, "analyze-risk")


@app.post("/generate-report")
def generate_report(request: Request, body: ReportIn):
    return engine(request, "generate-report", type=body.type)


@app.get("/history")
def history(request: Request, limit: int = Query(100, ge=1, le=10000)):
    return engine(request, "history", limit=limit)


@app.get("/state")
def state(request: Request):
    try:
        return engine(request, "state")
    except HTTPException as e:
        if e.status_code == 404:  # no organization yet is a normal first-run state, not an error
            return {"ok": True, "organization": None}
        raise


@app.post("/repair")
def repair(request: Request):
    return engine(request, "repair")


# Frontend last, so the API routes above win.
app.mount("/", StaticFiles(directory=ROOT / "web", html=True), name="web")
