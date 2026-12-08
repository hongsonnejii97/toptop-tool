from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config import STATIC_DIR, ensure_directories, find_ffmpeg, load_settings, save_settings
from app.extractors import ExtractionError, detect_platform, extract_url_from_text, resolve_live_stream
from app.models import Platform, ProbeRequest, SettingsUpdateRequest, StartRecordingRequest
from app.recorder import RecorderManager

manager = RecorderManager()


async def _periodic_broadcaster() -> None:
    """Keep realtime telemetry (file size & elapsed time) ticking smoothly while recording."""
    while True:
        await asyncio.sleep(1.0)
        if manager.has_active_sessions():
            manager.broadcast_state()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    ensure_directories()
    loop = asyncio.get_running_loop()
    manager.set_event_loop(loop)
    ticker = asyncio.create_task(_periodic_broadcaster())
    try:
        yield
    finally:
        ticker.cancel()
        try:
            await ticker
        except asyncio.CancelledError:
            pass
        # Safely finalize any active recordings before server exit
        await asyncio.to_thread(manager.stop_all_sessions, 15.0)


app = FastAPI(
    title="TopTop Live Recorder",
    description="Ghi trực tiếp livestream TikTok & Douyin — Xuất MP4 an toàn",
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/api/health")
async def get_health() -> dict[str, Any]:
    ffmpeg_path = find_ffmpeg()
    settings = load_settings()
    return {
        "ok": True,
        "ffmpeg_available": bool(ffmpeg_path),
        "ffmpeg_path": ffmpeg_path or "",
        "output_dir": settings["output_dir"],
        "active_count": sum(
            1
            for s in manager.list_sessions()
            if s.status.value in ("resolving", "recording", "stopping", "finalizing")
        ),
    }


@app.get("/api/state")
async def get_state() -> dict[str, Any]:
    return manager.build_state_payload()


@app.post("/api/probe")
async def probe_stream(req: ProbeRequest) -> dict[str, Any]:
    settings = load_settings()
    extracted = extract_url_from_text(req.url)
    platform = detect_platform(extracted)

    cookie = req.cookie.strip()
    if not cookie:
        if platform == Platform.TIKTOK:
            cookie = settings.get("tiktok_cookie", "")
        elif platform == Platform.DOUYIN:
            cookie = settings.get("douyin_cookie", "")
    proxy = req.proxy.strip() or settings.get("proxy", "")

    try:
        resolved = await asyncio.to_thread(
            resolve_live_stream,
            req.url,
            req.quality or settings.get("default_quality", "best"),
            cookie,
            proxy,
        )
    except ExtractionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Lỗi kiểm tra link: {exc}") from exc

    return {
        "platform": resolved.platform.value,
        "streamer_name": resolved.streamer_name,
        "room_title": resolved.room_title,
        "room_id": resolved.room_id,
        "quality": resolved.quality,
        "available_qualities": resolved.available_qualities,
        "protocol": resolved.stream_protocol,
        "resolver_used": resolved.resolver_used,
    }


@app.post("/api/sessions/start")
async def start_session(req: StartRecordingRequest) -> dict[str, Any]:
    try:
        snap = manager.start_recording(
            url=req.url,
            quality=req.quality,
            custom_name=req.custom_name,
            cookie=req.cookie,
            proxy=req.proxy,
        )
        return {"session": snap.model_dump(mode="json")}
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/sessions/{session_id}/stop")
async def stop_session(session_id: str) -> dict[str, Any]:
    try:
        snap = manager.stop_session(session_id)
        return {"session": snap.model_dump(mode="json")}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/sessions/stop-all")
async def stop_all_sessions() -> dict[str, Any]:
    stopped = []
    for s in manager.list_sessions():
        if s.status.value in ("resolving", "recording"):
            try:
                manager.stop_session(s.id)
                stopped.append(s.id)
            except Exception:
                pass
    return {"stopped_ids": stopped}


@app.delete("/api/sessions/{session_id}")
async def delete_session(session_id: str) -> dict[str, Any]:
    try:
        removed = manager.remove_session(session_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=404, detail="Không tìm thấy phiên ghi.")
    return {"deleted": True}


@app.get("/api/recordings")
async def list_recordings() -> dict[str, Any]:
    return {"recordings": manager.list_recordings()}


@app.get("/api/recordings/{filename}")
async def get_recording_file(
    filename: str,
    download: bool = Query(default=False),
) -> FileResponse:
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Tên file không hợp lệ.")
    settings = load_settings()
    out_root = Path(settings["output_dir"]).resolve()
    target = (out_root / filename).resolve()
    if out_root not in target.parents or not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="Không tìm thấy file video.")

    media_type = "video/mp4" if target.suffix.lower() == ".mp4" else "application/octet-stream"
    if download:
        return FileResponse(
            path=str(target),
            media_type=media_type,
            filename=target.name,
        )
    return FileResponse(path=str(target), media_type=media_type)


@app.delete("/api/recordings/{filename}")
async def delete_recording(filename: str) -> dict[str, Any]:
    try:
        deleted = manager.delete_recording_file(filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="File không tồn tại.")
    return {"deleted": True}


@app.get("/api/settings")
async def get_settings() -> dict[str, Any]:
    data = load_settings()
    return {
        "output_dir": data["output_dir"],
        "default_quality": data["default_quality"],
        "proxy": data["proxy"],
        "has_tiktok_cookie": bool(data.get("tiktok_cookie")),
        "has_douyin_cookie": bool(data.get("douyin_cookie")),
        "tiktok_cookie": data.get("tiktok_cookie", ""),
        "douyin_cookie": data.get("douyin_cookie", ""),
    }


@app.put("/api/settings")
async def update_settings(req: SettingsUpdateRequest) -> dict[str, Any]:
    updates = req.model_dump(exclude_none=True)
    try:
        saved = save_settings(updates)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Không thể lưu cài đặt: {exc}") from exc
    manager.broadcast_state()
    return {"settings": saved}


@app.post("/api/open-folder")
async def open_recordings_folder() -> dict[str, Any]:
    settings = load_settings()
    out_dir = Path(settings["output_dir"])
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(out_dir))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(out_dir)])
        else:
            subprocess.Popen(["xdg-open", str(out_dir)])
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Không thể mở thư mục: {exc}") from exc
    return {"opened": str(out_dir)}


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    queue = manager.subscribe()
    try:
        # Send immediate snapshot upon connect
        await ws.send_json(manager.build_state_payload())
        while True:
            # Wait for either state update or incoming ping
            send_task = asyncio.create_task(queue.get())
            recv_task = asyncio.create_task(ws.receive_text())
            done, pending = await asyncio.wait(
                {send_task, recv_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            if send_task in done:
                payload = send_task.result()
                await ws.send_json(payload)
            if recv_task in done:
                # Client sent keepalive or refresh request
                msg = recv_task.result()
                if msg == "refresh":
                    await ws.send_json(manager.build_state_payload())
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        manager.unsubscribe(queue)


# Serve frontend static files
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def index_page():
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        return JSONResponse(
            {"message": "TopTop Live Recorder API is running. Frontend static/index.html not found."}
        )
    return FileResponse(str(index_file))
