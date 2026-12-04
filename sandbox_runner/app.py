"""Minimal Docker-isolated sandbox runner service for Sophos.

Only this service mounts /var/run/docker.sock. It exposes fixed, validated
workspace filesystem and command execution endpoints over an internal network.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import stat
import struct
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiohttp
from aiohttp import web

logger = logging.getLogger("sandbox_runner")

RUNNER_TOKEN = os.environ.get("SANDBOX_RUNNER_TOKEN", "")
DATA_DIR = Path(os.environ.get("DATA_DIR", "/app/data")).resolve()
HOST_DATA_DIR = os.environ.get("HOST_DATA_DIR", str(DATA_DIR)).rstrip("/")
SANDBOX_IMAGE = os.environ.get("SANDBOX_IMAGE", "sophos-sandbox-env:local")
SANDBOX_EGRESS_NETWORK = os.environ.get("SANDBOX_EGRESS_NETWORK", "sophos_sandbox_egress")
SANDBOX_RUNTIME = os.environ.get("SANDBOX_RUNTIME", "").strip()
DOCKER_SOCKET = os.environ.get("DOCKER_SOCKET", "/var/run/docker.sock")
MIN_FREE_BYTES = int(os.environ.get("STORAGE_MIN_FREE_BYTES", str(3 * 1024 * 1024 * 1024)))
IDLE_STOP_SECONDS = int(os.environ.get("SANDBOX_IDLE_STOP_SECONDS", "600"))
PORT = int(os.environ.get("PORT", "8090"))

WORKSPACES_DIR = DATA_DIR / "workspaces"
BLOBS_DIR = DATA_DIR / "files" / "blobs"

_MAX_OUTPUT_HEAD = 4096
_MAX_OUTPUT_TAIL = 4096
_MAX_LOG_BYTES = 1024 * 1024
_DEFAULT_PIDS_LIMIT = 128
_FSIZE_LIMIT_BYTES = 256 * 1024 * 1024

_last_activity: dict[int, float] = {}
_ws_locks: dict[int, asyncio.Lock] = {}


def _ws_lock(conv_id: int) -> asyncio.Lock:
    lock = _ws_locks.get(conv_id)
    if lock is None:
        lock = _ws_locks[conv_id] = asyncio.Lock()
    return lock


def _container_name(conv_id: int) -> str:
    return f"sophos-sb-{conv_id}"


def _workspace_dir(conv_id: int) -> Path:
    ws = WORKSPACES_DIR / f"conv_{conv_id}"
    ws.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(PermissionError):
        os.chown(ws, 1000, 1000)
    return ws


def _safe_workspace_path(ws_dir: Path, raw_path: str, *, allow_root: bool = False) -> Path:
    cleaned = (raw_path or "").strip()
    if cleaned.startswith("/workspace/"):
        cleaned = cleaned[len("/workspace/") :]
    elif cleaned == "/workspace":
        cleaned = ""
    cleaned = cleaned.lstrip("/")
    ws_resolved = ws_dir.resolve()
    if not cleaned:
        if allow_root:
            return ws_resolved
        raise web.HTTPBadRequest(reason="path cannot be empty")
    candidate = (ws_resolved / cleaned).resolve()
    if not candidate.is_relative_to(ws_resolved):
        raise web.HTTPBadRequest(reason="path escapes workspace")
    # Verify no intermediate symlink escapes workspace
    cur = ws_resolved
    for part in Path(cleaned).parts:
        if part in {".", ""}:
            continue
        if part == "..":
            raise web.HTTPBadRequest(reason="parent traversal not allowed")
        cur = cur / part
        if cur.is_symlink():
            target = cur.resolve()
            if not target.is_relative_to(ws_resolved):
                raise web.HTTPBadRequest(reason="symlink escapes workspace")
    return candidate


def _dir_size_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            p = Path(root) / name
            try:
                st = p.lstat()
                if stat.S_ISREG(st.st_mode):
                    total += st.st_size
            except OSError:
                continue
    return total


def _snapshot_files(ws_dir: Path) -> dict[str, tuple[float, int]]:
    snap: dict[str, tuple[float, int]] = {}
    if not ws_dir.exists():
        return snap
    for root, dirs, files in os.walk(ws_dir, followlinks=False):
        dirs[:] = [d for d in dirs if d != ".sophos"]
        for name in files:
            p = Path(root) / name
            try:
                st = p.lstat()
                if stat.S_ISREG(st.st_mode):
                    rel = str(p.relative_to(ws_dir))
                    snap[rel] = (st.st_mtime, st.st_size)
            except OSError:
                continue
    return snap


def _truncate_text(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace")
    if len(text) <= _MAX_OUTPUT_HEAD + _MAX_OUTPUT_TAIL + 64:
        return text
    omitted = len(text) - _MAX_OUTPUT_HEAD - _MAX_OUTPUT_TAIL
    return f"{text[:_MAX_OUTPUT_HEAD]}\n... [truncated {omitted} chars] ...\n{text[-_MAX_OUTPUT_TAIL:]}"


def _demux_docker_stream(payload: bytes) -> tuple[bytes, bytes]:
    """Demultiplex Docker attach/exec non-TTY framed stream into (stdout, stderr)."""
    out = bytearray()
    err = bytearray()
    pos = 0
    n = len(payload)
    while pos + 8 <= n:
        stream_type, _r1, _r2, _r3, size = struct.unpack(">BBBBI", payload[pos : pos + 8])
        pos += 8
        chunk = payload[pos : pos + size]
        pos += size
        if stream_type == 1:
            out.extend(chunk)
        elif stream_type == 2:
            err.extend(chunk)
        else:
            out.extend(chunk)
    if pos == 0 and payload:
        # Fallback if stream was unframed
        out.extend(payload)
    return bytes(out), bytes(err)


def _check_disk_floor() -> None:
    WORKSPACES_DIR.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(WORKSPACES_DIR)
    if usage.free < MIN_FREE_BYTES:
        raise web.HTTPInsufficientStorage(
            reason=f"disk free space {usage.free}B below safety floor {MIN_FREE_BYTES}B"
        )


class DockerClient:
    """Minimal async Docker Engine REST client over Unix socket."""

    def __init__(self, socket_path: str = DOCKER_SOCKET) -> None:
        self._connector = aiohttp.UnixConnector(path=socket_path)
        self._session = aiohttp.ClientSession(connector=self._connector)
        self._base = "http://localhost/v1.45"

    async def close(self) -> None:
        await self._session.close()

    async def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> tuple[int, bytes]:
        url = f"{self._base}{path}"
        async with self._session.request(
            method,
            url,
            json=json_body,
            params=params,
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as resp:
            return resp.status, await resp.read()

    async def inspect_container(self, name: str) -> dict[str, Any] | None:
        status, body = await self.request("GET", f"/containers/{quote(name, safe='')}/json")
        if status == 404:
            return None
        if status != 200:
            raise RuntimeError(f"docker inspect failed ({status}): {body.decode(errors='replace')}")
        return json.loads(body)

    async def remove_container(self, name: str, *, force: bool = True) -> None:
        await self.request(
            "DELETE",
            f"/containers/{quote(name, safe='')}",
            params={"force": "1" if force else "0"},
            timeout=20.0,
        )

    async def stop_container(self, name: str, *, wait_seconds: int = 2) -> None:
        await self.request(
            "POST",
            f"/containers/{quote(name, safe='')}/stop",
            params={"t": str(wait_seconds)},
            timeout=wait_seconds + 10,
        )

    async def ensure_egress_network(self) -> None:
        status, _ = await self.request("GET", f"/networks/{quote(SANDBOX_EGRESS_NETWORK, safe='')}")
        if status == 200:
            return
        body = {
            "Name": SANDBOX_EGRESS_NETWORK,
            "Driver": "bridge",
            "CheckDuplicate": True,
            "Options": {
                "com.docker.network.bridge.enable_icc": "false",
            },
            "Labels": {
                "sophos.sandbox": "true",
            },
        }
        status, raw = await self.request("POST", "/networks/create", json_body=body, timeout=15.0)
        if status not in (200, 201, 409):
            raise RuntimeError(
                f"docker network create {SANDBOX_EGRESS_NETWORK} failed ({status}): "
                f"{raw.decode(errors='replace')}"
            )

    async def ensure_running_container(
        self,
        conv_id: int,
        *,
        cpu: float,
        memory_mb: int,
        network_mode: str,
        pids_limit: int = _DEFAULT_PIDS_LIMIT,
    ) -> str:
        name = _container_name(conv_id)
        desired_net = "none" if network_mode == "none" else SANDBOX_EGRESS_NETWORK
        desired_mem = max(128, int(memory_mb)) * 1024 * 1024
        desired_nano_cpus = max(int(0.25 * 1e9), int(float(cpu) * 1e9))

        info = await self.inspect_container(name)
        recreate = False
        if info is not None:
            hc = info.get("HostConfig") or {}
            cur_net = hc.get("NetworkMode") or ""
            cur_mem = int(hc.get("Memory") or 0)
            cur_cpu = int(hc.get("NanoCpus") or 0)
            cur_img = (info.get("Config") or {}).get("Image") or ""
            if cur_net != desired_net or cur_img != SANDBOX_IMAGE:
                recreate = True
            elif cur_mem != desired_mem or cur_cpu != desired_nano_cpus:
                # Recreate cleanly if limits changed (avoids swap/cgroup update quirks)
                recreate = True

        if recreate:
            await self.remove_container(name, force=True)
            info = None

        if info is None:
            if desired_net == SANDBOX_EGRESS_NETWORK:
                await self.ensure_egress_network()
            host_ws = f"{HOST_DATA_DIR}/workspaces/conv_{conv_id}"
            host_blobs = f"{HOST_DATA_DIR}/files/blobs"
            host_config: dict[str, Any] = {
                "Binds": [
                    f"{host_ws}:/workspace:rw",
                    f"{host_blobs}:/sophos/files:ro",
                ],
                "NetworkMode": desired_net,
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges:true"],
                "Memory": desired_mem,
                "MemorySwap": desired_mem,
                "NanoCpus": desired_nano_cpus,
                "PidsLimit": pids_limit,
                "Ulimits": [{"Name": "fsize", "Soft": _FSIZE_LIMIT_BYTES, "Hard": _FSIZE_LIMIT_BYTES}],
                "RestartPolicy": {"Name": "no"},
            }
            if SANDBOX_RUNTIME:
                host_config["Runtime"] = SANDBOX_RUNTIME

            create_body = {
                "Image": SANDBOX_IMAGE,
                "User": "1000:1000",
                "WorkingDir": "/workspace",
                "Cmd": ["sleep", "infinity"],
                "Env": [
                    "HOME=/home/sandbox",
                    "VIRTUAL_ENV=/opt/venv",
                    "PATH=/opt/venv/bin:/usr/local/bin:/usr/bin:/bin",
                    "MPLCONFIGDIR=/tmp/matplotlib",
                    "MATPLOTLIBRC=/etc/matplotlibrc",
                    "LANG=C.UTF-8",
                ],
                "Labels": {
                    "sophos.sandbox": "true",
                    "sophos.conversation_id": str(conv_id),
                },
                "HostConfig": host_config,
            }
            status, body = await self.request(
                "POST",
                "/containers/create",
                params={"name": name},
                json_body=create_body,
                timeout=30.0,
            )
            if status not in (200, 201):
                raise RuntimeError(f"docker create failed ({status}): {body.decode(errors='replace')}")
            cid = json.loads(body)["Id"]
        else:
            cid = info["Id"]

        running = bool((info or {}).get("State", {}).get("Running"))
        if not running:
            status, body = await self.request("POST", f"/containers/{cid}/start", timeout=20.0)
            if status not in (204, 304):
                raise RuntimeError(f"docker start failed ({status}): {body.decode(errors='replace')}")
        return cid

    async def exec_command(
        self,
        container_id: str,
        command: str,
        *,
        timeout: int,
        ws_dir: Path,
        max_disk_bytes: int,
    ) -> dict[str, Any]:
        status, body = await self.request(
            "POST",
            f"/containers/{container_id}/exec",
            json_body={
                "AttachStdout": True,
                "AttachStderr": True,
                "Tty": False,
                "WorkingDir": "/workspace",
                "User": "1000:1000",
                "Cmd": ["bash", "-c", command],
            },
            timeout=15.0,
        )
        if status not in (200, 201):
            raise RuntimeError(f"docker exec create failed ({status}): {body.decode(errors='replace')}")
        exec_id = json.loads(body)["Id"]

        started = time.monotonic()
        timed_out = False
        quota_exceeded = False
        raw_stream = b""

        async def _run_exec() -> bytes:
            st, out = await self.request(
                "POST",
                f"/exec/{exec_id}/start",
                json_body={"Detach": False, "Tty": False},
                timeout=timeout + 15,
            )
            if st != 200:
                raise RuntimeError(f"docker exec start failed ({st}): {out.decode(errors='replace')}")
            return out

        exec_task = asyncio.create_task(_run_exec())
        deadline = started + timeout
        try:
            while not exec_task.done():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    await asyncio.wait_for(asyncio.shield(exec_task), timeout=min(5.0, remaining))
                except TimeoutError:
                    if max_disk_bytes > 0 and _dir_size_bytes(ws_dir) > max_disk_bytes:
                        quota_exceeded = True
                        break
            if timed_out or quota_exceeded:
                exec_task.cancel()
                await self.stop_container(container_id, wait_seconds=1)
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await exec_task
            else:
                raw_stream = await exec_task
        except asyncio.CancelledError:
            exec_task.cancel()
            await self.stop_container(container_id, wait_seconds=1)
            raise

        duration_ms = int((time.monotonic() - started) * 1000)
        exit_code = -1
        if not timed_out and not quota_exceeded:
            st, inspect_body = await self.request("GET", f"/exec/{exec_id}/json", timeout=10.0)
            if st == 200:
                exit_code = int(json.loads(inspect_body).get("ExitCode", -1))

        stdout_bytes, stderr_bytes = _demux_docker_stream(raw_stream)
        return {
            "exit_code": exit_code,
            "timed_out": timed_out,
            "quota_exceeded": quota_exceeded,
            "stdout_bytes": stdout_bytes,
            "stderr_bytes": stderr_bytes,
            "duration_ms": duration_ms,
        }

    async def list_sandbox_containers(self) -> list[dict[str, Any]]:
        filters = json.dumps({"label": ["sophos.sandbox=true"]})
        status, body = await self.request(
            "GET",
            "/containers/json",
            params={"all": "1", "filters": filters},
            timeout=15.0,
        )
        if status != 200:
            return []
        return json.loads(body)


@web.middleware
async def auth_middleware(request: web.Request, handler):
    if request.path == "/health":
        return await handler(request)
    if RUNNER_TOKEN:
        auth = request.headers.get("Authorization", "")
        if auth != f"Bearer {RUNNER_TOKEN}":
            raise web.HTTPUnauthorized(reason="invalid sandbox token")
    return await handler(request)


@web.middleware
async def error_middleware(request: web.Request, handler):
    try:
        return await handler(request)
    except web.HTTPException as exc:
        return web.json_response({"error": exc.reason, "status": exc.status}, status=exc.status)
    except Exception as exc:
        logger.exception("Unhandled error on %s %s", request.method, request.path)
        return web.json_response({"error": str(exc), "status": 500}, status=500)


routes = web.RouteTableDef()


def _parse_conv_id(request: web.Request) -> int:
    try:
        cid = int(request.match_info["conv_id"])
        if cid <= 0:
            raise ValueError
        return cid
    except ValueError:
        raise web.HTTPBadRequest(reason="invalid conversation_id") from None


@routes.get("/health")
async def health(request: web.Request) -> web.Response:
    docker: DockerClient = request.app["docker"]
    status, _ = await docker.request("GET", "/_ping", timeout=5.0)
    return web.json_response(
        {
            "status": "ok" if status == 200 else "degraded",
            "image": SANDBOX_IMAGE,
            "egress_network": SANDBOX_EGRESS_NETWORK,
        },
        status=200 if status == 200 else 503,
    )


@routes.get("/workspaces")
async def list_workspaces(request: web.Request) -> web.Response:
    docker: DockerClient = request.app["docker"]
    containers = await docker.list_sandbox_containers()
    by_conv: dict[int, dict[str, Any]] = {}
    for c in containers:
        labels = c.get("Labels") or {}
        try:
            cid = int(labels.get("sophos.conversation_id", "0"))
        except ValueError:
            continue
        if cid > 0:
            by_conv[cid] = c

    items = []
    if WORKSPACES_DIR.exists():
        for entry in sorted(WORKSPACES_DIR.iterdir()):
            if not entry.is_dir() or not entry.name.startswith("conv_"):
                continue
            try:
                cid = int(entry.name.removeprefix("conv_"))
            except ValueError:
                continue
            c = by_conv.get(cid)
            items.append(
                {
                    "conversation_id": cid,
                    "status": "running" if (c and c.get("State") == "running") else "stopped",
                    "container_id": c.get("Id") if c else None,
                    "size_bytes": _dir_size_bytes(entry),
                }
            )
    return web.json_response({"items": items})


@routes.post("/workspaces/{conv_id}/fs/list")
async def fs_list(request: web.Request) -> web.Response:
    conv_id = _parse_conv_id(request)
    payload = await request.json()
    ws = _workspace_dir(conv_id)
    target = _safe_workspace_path(ws, str(payload.get("path") or ""), allow_root=True)
    max_entries = max(1, min(int(payload.get("max_entries") or 200), 500))
    if not target.exists():
        raise web.HTTPNotFound(reason="directory not found")
    if not target.is_dir():
        raise web.HTTPBadRequest(reason="path is not a directory")

    entries = []
    for child in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name)):
        if child.name == ".sophos":
            continue
        try:
            st = child.lstat()
        except OSError:
            continue
        entries.append(
            {
                "name": child.name,
                "path": str(child.relative_to(ws.resolve())),
                "is_dir": stat.S_ISDIR(st.st_mode),
                "size_bytes": st.st_size if stat.S_ISREG(st.st_mode) else 0,
            }
        )
        if len(entries) >= max_entries:
            break
    _last_activity[conv_id] = time.monotonic()
    return web.json_response({"entries": entries, "workspace_bytes": _dir_size_bytes(ws)})


@routes.post("/workspaces/{conv_id}/fs/read")
async def fs_read(request: web.Request) -> web.Response:
    conv_id = _parse_conv_id(request)
    payload = await request.json()
    ws = _workspace_dir(conv_id)
    target = _safe_workspace_path(ws, str(payload.get("path") or ""))
    if not target.exists():
        raise web.HTTPNotFound(reason="file not found")
    fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise web.HTTPBadRequest(reason="not a regular file")
        if st.st_size > 2 * 1024 * 1024:
            raise web.HTTPBadRequest(reason="file too large to read as text (>2 MiB)")
        raw = os.read(fd, st.st_size)
    finally:
        os.close(fd)

    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    start_line = max(1, int(payload.get("start_line") or 1))
    end_line = int(payload.get("end_line") or min(len(lines), start_line + 299))
    end_line = min(len(lines), max(start_line, end_line))
    sliced = lines[start_line - 1 : end_line]
    numbered = "\n".join(f"{start_line + i}: {line}" for i, line in enumerate(sliced))
    if len(numbered) > 24000:
        numbered = numbered[:24000] + "\n... [truncated]"
    _last_activity[conv_id] = time.monotonic()
    return web.json_response(
        {
            "path": str(target.relative_to(ws.resolve())),
            "total_lines": len(lines),
            "start_line": start_line,
            "end_line": end_line,
            "content": numbered,
        }
    )


@routes.post("/workspaces/{conv_id}/fs/write")
async def fs_write(request: web.Request) -> web.Response:
    conv_id = _parse_conv_id(request)
    _check_disk_floor()
    payload = await request.json()
    ws = _workspace_dir(conv_id)
    target = _safe_workspace_path(ws, str(payload.get("path") or ""))
    content = str(payload.get("content") or "")
    max_disk_bytes = int(payload.get("max_disk_bytes") or 0)
    data = content.encode("utf-8")

    async with _ws_lock(conv_id):
        if max_disk_bytes > 0 and _dir_size_bytes(ws) + len(data) > max_disk_bytes:
            raise web.HTTPInsufficientStorage(reason="workspace disk quota exceeded")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink():
            raise web.HTTPBadRequest(reason="cannot write through symlink")
        tmp = target.parent / f".tmp-{uuid.uuid4().hex}"
        tmp.write_bytes(data)
        with contextlib.suppress(PermissionError):
            os.chown(tmp, 1000, 1000)
        os.replace(tmp, target)
        _last_activity[conv_id] = time.monotonic()
        return web.json_response(
            {
                "path": str(target.relative_to(ws.resolve())),
                "size_bytes": len(data),
                "workspace_bytes": _dir_size_bytes(ws),
            }
        )


@routes.post("/workspaces/{conv_id}/fs/edit")
async def fs_edit(request: web.Request) -> web.Response:
    conv_id = _parse_conv_id(request)
    _check_disk_floor()
    payload = await request.json()
    ws = _workspace_dir(conv_id)
    target = _safe_workspace_path(ws, str(payload.get("path") or ""))
    old_text = str(payload.get("old_text") or "")
    new_text = str(payload.get("new_text") or "")
    if not old_text:
        raise web.HTTPBadRequest(reason="old_text cannot be empty")
    if not target.exists():
        raise web.HTTPNotFound(reason="file not found")

    async with _ws_lock(conv_id):
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise web.HTTPBadRequest(reason="not a regular file")
            raw = os.read(fd, st.st_size)
        finally:
            os.close(fd)
        text = raw.decode("utf-8", errors="replace")
        count = text.count(old_text)
        if count == 0:
            raise web.HTTPBadRequest(reason="old_text not found in file")
        updated = text.replace(old_text, new_text)
        data = updated.encode("utf-8")
        tmp = target.parent / f".tmp-{uuid.uuid4().hex}"
        tmp.write_bytes(data)
        with contextlib.suppress(PermissionError):
            os.chown(tmp, 1000, 1000)
        os.replace(tmp, target)
        _last_activity[conv_id] = time.monotonic()
        return web.json_response(
            {
                "path": str(target.relative_to(ws.resolve())),
                "replacements": count,
                "size_bytes": len(data),
            }
        )


@routes.post("/workspaces/{conv_id}/import")
async def ws_import(request: web.Request) -> web.Response:
    conv_id = _parse_conv_id(request)
    _check_disk_floor()
    payload = await request.json()
    blob_rel = str(payload.get("blob_rel_path") or "").lstrip("/")
    dest_name = Path(str(payload.get("dest_name") or "")).name
    if not blob_rel or not dest_name:
        raise web.HTTPBadRequest(reason="blob_rel_path and dest_name are required")

    blob_root = BLOBS_DIR.resolve()
    src = (blob_root / blob_rel).resolve()
    if not src.is_relative_to(blob_root) or not src.is_file():
        raise web.HTTPNotFound(reason="source blob not found")

    ws = _workspace_dir(conv_id)
    dest = _safe_workspace_path(ws, f"inputs/{dest_name}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(PermissionError):
        os.chown(dest.parent, 1000, 1000)
    shutil.copyfile(src, dest)
    with contextlib.suppress(PermissionError):
        os.chown(dest, 1000, 1000)
    _last_activity[conv_id] = time.monotonic()
    return web.json_response(
        {
            "container_path": f"/workspace/inputs/{dest_name}",
            "rel_path": f"inputs/{dest_name}",
            "size_bytes": dest.stat().st_size,
        }
    )


@routes.post("/workspaces/{conv_id}/export")
async def ws_export(request: web.Request) -> web.Response:
    conv_id = _parse_conv_id(request)
    payload = await request.json()
    ws = _workspace_dir(conv_id)
    target = _safe_workspace_path(ws, str(payload.get("path") or ""))
    max_bytes = int(payload.get("max_bytes") or 100 * 1024 * 1024)
    if not target.exists():
        raise web.HTTPNotFound(reason="export file not found")
    fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise web.HTTPBadRequest(reason="export target must be a regular file")
        if st.st_size > max_bytes:
            raise web.HTTPRequestEntityTooLarge(max_size=max_bytes, actual_size=st.st_size)
        data = os.read(fd, st.st_size)
    finally:
        os.close(fd)
    _last_activity[conv_id] = time.monotonic()
    return web.Response(
        body=data,
        content_type="application/octet-stream",
        headers={"X-Export-Filename": target.name},
    )


@routes.post("/workspaces/{conv_id}/exec")
async def ws_exec(request: web.Request) -> web.Response:
    conv_id = _parse_conv_id(request)
    _check_disk_floor()
    payload = await request.json()
    command = str(payload.get("command") or "").strip()
    if not command:
        raise web.HTTPBadRequest(reason="command cannot be empty")
    timeout = max(5, min(int(payload.get("timeout") or 60), 600))
    cpu = float(payload.get("cpu") or 1.0)
    memory_mb = int(payload.get("memory_mb") or 512)
    disk_mb = int(payload.get("disk_mb") or 512)
    network_mode = str(payload.get("network_mode") or "egress")
    if network_mode not in {"egress", "none"}:
        raise web.HTTPBadRequest(reason="invalid network_mode")

    ws = _workspace_dir(conv_id)
    max_disk_bytes = disk_mb * 1024 * 1024
    if _dir_size_bytes(ws) > max_disk_bytes:
        raise web.HTTPInsufficientStorage(reason=f"workspace exceeds quota ({disk_mb} MiB)")

    docker: DockerClient = request.app["docker"]
    async with _ws_lock(conv_id):
        _last_activity[conv_id] = time.monotonic()
        before = _snapshot_files(ws)
        cid = await docker.ensure_running_container(
            conv_id,
            cpu=cpu,
            memory_mb=memory_mb,
            network_mode=network_mode,
        )
        res = await docker.exec_command(
            cid,
            command,
            timeout=timeout,
            ws_dir=ws,
            max_disk_bytes=max_disk_bytes,
        )
        _last_activity[conv_id] = time.monotonic()
        after = _snapshot_files(ws)
        changed = sorted(k for k, v in after.items() if before.get(k) != v)

        # Persist full log (capped at 1 MiB) inside workspace/.sophos/logs
        log_dir = ws / ".sophos" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        exec_tag = uuid.uuid4().hex[:12]
        log_file = log_dir / f"{exec_tag}.log"
        full_log = (
            f"$ {command}\n--- STDOUT ---\n".encode()
            + res["stdout_bytes"]
            + b"\n--- STDERR ---\n"
            + res["stderr_bytes"]
        )[:_MAX_LOG_BYTES]
        log_file.write_bytes(full_log)

        return web.json_response(
            {
                "container_id": cid,
                "exit_code": res["exit_code"],
                "timed_out": res["timed_out"],
                "quota_exceeded": res["quota_exceeded"],
                "stdout": _truncate_text(res["stdout_bytes"]),
                "stderr": _truncate_text(res["stderr_bytes"]),
                "changed_files": changed[:50],
                "workspace_bytes": _dir_size_bytes(ws),
                "duration_ms": res["duration_ms"],
                "log_path": f".sophos/logs/{exec_tag}.log",
            }
        )


@routes.post("/workspaces/{conv_id}/stop")
async def ws_stop(request: web.Request) -> web.Response:
    conv_id = _parse_conv_id(request)
    docker: DockerClient = request.app["docker"]
    await docker.stop_container(_container_name(conv_id), wait_seconds=2)
    return web.json_response({"status": "stopped"})


@routes.post("/workspaces/{conv_id}/reset")
async def ws_reset(request: web.Request) -> web.Response:
    conv_id = _parse_conv_id(request)
    docker: DockerClient = request.app["docker"]
    async with _ws_lock(conv_id):
        await docker.remove_container(_container_name(conv_id), force=True)
        ws = WORKSPACES_DIR / f"conv_{conv_id}"
        if ws.exists():
            shutil.rmtree(ws, ignore_errors=True)
        ws = _workspace_dir(conv_id)
        _last_activity.pop(conv_id, None)
    return web.json_response({"status": "reset", "workspace_bytes": _dir_size_bytes(ws)})


async def _idle_reaper(app: web.Application) -> None:
    docker: DockerClient = app["docker"]
    while True:
        await asyncio.sleep(60)
        try:
            now = time.monotonic()
            containers = await docker.list_sandbox_containers()
            for c in containers:
                if c.get("State") != "running":
                    continue
                labels = c.get("Labels") or {}
                try:
                    cid = int(labels.get("sophos.conversation_id", "0"))
                except ValueError:
                    continue
                last = _last_activity.get(cid, 0.0)
                if last == 0.0:
                    _last_activity[cid] = now
                    continue
                if now - last > IDLE_STOP_SECONDS and not _ws_lock(cid).locked():
                    logger.info("Stopping idle sandbox container for conv=%d", cid)
                    await docker.stop_container(_container_name(cid), wait_seconds=2)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Idle reaper error")


async def _on_startup(app: web.Application) -> None:
    WORKSPACES_DIR.mkdir(parents=True, exist_ok=True)
    docker = DockerClient()
    app["docker"] = docker
    try:
        await docker.ensure_egress_network()
    except Exception:
        logger.warning("Could not pre-create egress network %s on startup", SANDBOX_EGRESS_NETWORK, exc_info=True)
    app["reaper_task"] = asyncio.create_task(_idle_reaper(app))


async def _on_cleanup(app: web.Application) -> None:
    task = app.get("reaper_task")
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    docker: DockerClient | None = app.get("docker")
    if docker is not None:
        await docker.close()


def create_runner_app() -> web.Application:
    app = web.Application(middlewares=[error_middleware, auth_middleware])
    app.router.add_routes(routes)
    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    return app


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-8s | sandbox_runner | %(message)s",
    )
    web.run_app(create_runner_app(), host="0.0.0.0", port=PORT)
