from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from app.config import HISTORY_FILE, find_ffmpeg, load_settings
from app.extractors import ExtractionError, detect_platform, extract_url_from_text, resolve_live_stream
from app.models import Platform, ResolvedStream, SessionSnapshot, SessionStatus

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SKIP_FFMPEG_HEADERS = {"host", "content-length", "accept-encoding", "connection"}


def sanitize_filename(name: str, max_len: int = 60) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._-")
    if not cleaned:
        cleaned = "live"
    return cleaned[:max_len]


def format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _build_header_blob(headers: dict[str, str]) -> str:
    lines: list[str] = []
    for k, v in headers.items():
        if not k or not v:
            continue
        if k.lower() in SKIP_FFMPEG_HEADERS:
            continue
        # Strip CR/LF to avoid header injection into ffmpeg arg
        safe_v = str(v).replace("\r", "").replace("\n", "")
        lines.append(f"{k}: {safe_v}")
    if not lines:
        return ""
    return "\r\n".join(lines) + "\r\n"


def _parse_out_time(value: str) -> float | None:
    """Parse HH:MM:SS.ffffff into seconds."""
    m = re.match(r"^(\d+):(\d+):(\d+(?:\.\d+)?)$", value.strip())
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


@dataclass
class RecordingSession:
    id: str
    original_url: str
    platform: Platform
    quality: str
    custom_name: str = ""
    cookie: str = ""
    proxy: str = ""
    streamer_name: str = ""
    room_title: str = ""
    resolver_used: str = ""
    status: SessionStatus = SessionStatus.RESOLVING
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    ended_at: float | None = None
    duration_seconds: float = 0.0
    file_size_bytes: int = 0
    bitrate_kbps: float = 0.0
    speed: str = ""
    output_file: str = ""
    output_filename: str = ""
    temp_file: str = ""
    error_message: str = ""
    logs: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    # Runtime-only fields
    process: subprocess.Popen[bytes] | None = field(default=None, repr=False)
    stop_requested: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add_log(self, message: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {message}"
        with self.lock:
            self.logs.append(line)
            if len(self.logs) > 60:
                self.logs = self.logs[-60:]

    def snapshot(self) -> SessionSnapshot:
        with self.lock:
            # Refresh live file size from disk while recording
            size = self.file_size_bytes
            if self.status in (SessionStatus.RECORDING, SessionStatus.STOPPING) and self.temp_file:
                try:
                    p = Path(self.temp_file)
                    if p.exists():
                        size = max(size, p.stat().st_size)
                except OSError:
                    pass
            elif self.status == SessionStatus.COMPLETED and self.output_file:
                try:
                    p = Path(self.output_file)
                    if p.exists():
                        size = p.stat().st_size
                except OSError:
                    pass

            dur = self.duration_seconds
            if self.status == SessionStatus.RECORDING and self.started_at and dur <= 0:
                dur = max(0.0, time.time() - self.started_at)

            bitrate = self.bitrate_kbps
            if bitrate <= 0 and dur >= 1.0 and size > 0:
                bitrate = (size * 8.0) / 1000.0 / dur

            return SessionSnapshot(
                id=self.id,
                platform=self.platform,
                original_url=self.original_url,
                streamer_name=self.streamer_name or "Đang lấy thông tin...",
                room_title=self.room_title,
                quality=self.quality,
                resolver_used=self.resolver_used,
                status=self.status,
                created_at=self.created_at,
                started_at=self.started_at,
                ended_at=self.ended_at,
                duration_seconds=round(dur, 1),
                file_size_bytes=size,
                bitrate_kbps=round(bitrate, 1),
                speed=self.speed,
                output_file=self.output_file,
                output_filename=self.output_filename,
                temp_file=self.temp_file,
                error_message=self.error_message,
                logs=list(self.logs[-25:]),
                extra=dict(self.extra),
            )


class RecorderManager:
    def __init__(self) -> None:
        self._sessions: dict[str, RecordingSession] = {}
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._listeners: set[asyncio.Queue[dict[str, Any]]] = set()
        self._history_lock = threading.Lock()
        self._load_history_into_sessions()

    def set_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=32)
        self._listeners.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._listeners.discard(q)

    def broadcast_state(self) -> None:
        if not self._loop or not self._listeners:
            return
        payload = self.build_state_payload()

        def _push() -> None:
            for q in list(self._listeners):
                try:
                    if q.full():
                        try:
                            q.get_nowait()
                        except asyncio.QueueEmpty:
                            pass
                    q.put_nowait(payload)
                except Exception:
                    pass

        try:
            self._loop.call_soon_threadsafe(_push)
        except RuntimeError:
            pass

    def has_active_sessions(self) -> bool:
        with self._lock:
            return any(
                s.status
                in (
                    SessionStatus.RESOLVING,
                    SessionStatus.RECORDING,
                    SessionStatus.STOPPING,
                    SessionStatus.FINALIZING,
                )
                for s in self._sessions.values()
            )

    def list_sessions(self) -> list[SessionSnapshot]:
        with self._lock:
            ordered = sorted(
                self._sessions.values(),
                key=lambda s: s.created_at,
                reverse=True,
            )
        return [s.snapshot() for s in ordered]

    def get_session(self, session_id: str) -> RecordingSession | None:
        with self._lock:
            return self._sessions.get(session_id)

    def build_state_payload(self) -> dict[str, Any]:
        sessions = [s.model_dump(mode="json") for s in self.list_sessions()]
        files = self.list_recordings()
        return {
            "type": "state",
            "sessions": sessions,
            "recordings": files,
            "active_count": sum(
                1
                for s in sessions
                if s["status"]
                in (
                    SessionStatus.RESOLVING.value,
                    SessionStatus.RECORDING.value,
                    SessionStatus.STOPPING.value,
                    SessionStatus.FINALIZING.value,
                )
            ),
            "timestamp": time.time(),
        }

    def start_recording(
        self,
        url: str,
        quality: str = "best",
        custom_name: str = "",
        cookie: str = "",
        proxy: str = "",
    ) -> SessionSnapshot:
        ffmpeg_exe = find_ffmpeg()
        if not ffmpeg_exe:
            raise RuntimeError(
                "Không tìm thấy FFmpeg. Hãy cài imageio-ffmpeg hoặc thêm ffmpeg vào PATH."
            )

        extracted_url = extract_url_from_text(url)
        platform = detect_platform(extracted_url)
        settings = load_settings()

        effective_quality = (quality or settings.get("default_quality") or "best").strip()
        effective_proxy = (proxy or settings.get("proxy") or "").strip()

        effective_cookie = (cookie or "").strip()
        if not effective_cookie:
            if platform == Platform.TIKTOK:
                effective_cookie = settings.get("tiktok_cookie", "").strip()
            elif platform == Platform.DOUYIN:
                effective_cookie = settings.get("douyin_cookie", "").strip()

        session_id = uuid.uuid4().hex[:10]
        session = RecordingSession(
            id=session_id,
            original_url=url.strip(),
            platform=platform,
            quality=effective_quality,
            custom_name=custom_name.strip(),
            cookie=effective_cookie,
            proxy=effective_proxy,
        )
        session.add_log("Đang phân tích URL và lấy đường truyền live...")

        with self._lock:
            self._sessions[session_id] = session

        self.broadcast_state()

        worker = threading.Thread(
            target=self._run_session,
            args=(session, ffmpeg_exe),
            name=f"recorder-{session_id}",
            daemon=True,
        )
        worker.start()

        return session.snapshot()

    def stop_session(self, session_id: str) -> SessionSnapshot:
        session = self.get_session(session_id)
        if not session:
            raise KeyError(f"Không tìm thấy phiên ghi {session_id}")

        with session.lock:
            if session.status in (SessionStatus.COMPLETED, SessionStatus.ERROR):
                return session.snapshot()
            session.stop_requested = True
            proc = session.process
            if session.status in (SessionStatus.RESOLVING, SessionStatus.RECORDING):
                session.status = SessionStatus.STOPPING

        session.add_log("Đã nhận lệnh dừng từ người dùng. Đang chốt dữ liệu an toàn...")
        self.broadcast_state()

        if proc and proc.poll() is None:
            threading.Thread(
                target=self._gracefully_terminate_ffmpeg,
                args=(session, proc),
                daemon=True,
            ).start()

        return session.snapshot()

    def stop_all_sessions(self, wait_timeout: float = 15.0) -> None:
        with self._lock:
            active = [
                s
                for s in self._sessions.values()
                if s.status
                in (
                    SessionStatus.RESOLVING,
                    SessionStatus.RECORDING,
                    SessionStatus.STOPPING,
                )
            ]
        for s in active:
            try:
                self.stop_session(s.id)
            except Exception:
                pass

        deadline = time.time() + wait_timeout
        while time.time() < deadline:
            if not self.has_active_sessions():
                break
            time.sleep(0.25)

    def remove_session(self, session_id: str) -> bool:
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return False
            if session.status in (
                SessionStatus.RESOLVING,
                SessionStatus.RECORDING,
                SessionStatus.STOPPING,
                SessionStatus.FINALIZING,
            ):
                raise RuntimeError("Không thể xóa phiên đang chạy. Hãy bấm Dừng trước.")
            del self._sessions[session_id]

        self._persist_history()
        self.broadcast_state()
        return True

    def list_recordings(self) -> list[dict[str, Any]]:
        settings = load_settings()
        out_dir = Path(settings["output_dir"])
        if not out_dir.exists():
            return []

        items: list[dict[str, Any]] = []
        for entry in out_dir.iterdir():
            if not entry.is_file():
                continue
            if entry.name.endswith(".part.ts"):
                continue
            if entry.suffix.lower() not in (".mp4", ".ts", ".mkv", ".flv"):
                continue
            try:
                stat = entry.stat()
            except OSError:
                continue
            items.append(
                {
                    "filename": entry.name,
                    "path": str(entry),
                    "size_bytes": stat.st_size,
                    "modified_at": stat.st_mtime,
                    "extension": entry.suffix.lower().lstrip("."),
                }
            )

        items.sort(key=lambda x: x["modified_at"], reverse=True)
        return items

    def delete_recording_file(self, filename: str) -> bool:
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            raise ValueError("Tên file không hợp lệ.")
        settings = load_settings()
        target = (Path(settings["output_dir"]) / filename).resolve()
        out_root = Path(settings["output_dir"]).resolve()
        if out_root not in target.parents:
            raise ValueError("Đường dẫn file nằm ngoài thư mục lưu trữ.")
        if not target.exists():
            return False
        target.unlink()
        self.broadcast_state()
        return True

    def _gracefully_terminate_ffmpeg(
        self, session: RecordingSession, proc: subprocess.Popen[bytes]
    ) -> None:
        # 1. Ask FFmpeg nicely to finish writing and flush by sending 'q'
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.write(b"q\n")
                proc.stdin.flush()
        except Exception:
            pass

        try:
            proc.wait(timeout=5.0)
            return
        except subprocess.TimeoutExpired:
            pass

        # 2. Terminate gracefully
        try:
            session.add_log("FFmpeg phản hồi chậm, gửi tín hiệu kết thúc...")
            proc.terminate()
            proc.wait(timeout=3.0)
            return
        except subprocess.TimeoutExpired:
            pass
        except Exception:
            pass

        # 3. Last resort kill — safe because we capture to packet-based MPEG-TS (.part.ts)
        try:
            proc.kill()
        except Exception:
            pass

    def _run_session(self, session: RecordingSession, ffmpeg_exe: str) -> None:
        try:
            # Resolve live stream URL
            resolved = resolve_live_stream(
                raw_url=session.original_url,
                quality=session.quality,
                cookie=session.cookie,
                proxy=session.proxy,
            )

            with session.lock:
                session.platform = resolved.platform
                session.streamer_name = session.custom_name or resolved.streamer_name
                session.room_title = resolved.room_title
                session.quality = resolved.quality
                session.resolver_used = resolved.resolver_used
                session.extra = {
                    "protocol": resolved.stream_protocol,
                    "available_qualities": resolved.available_qualities,
                    "room_id": resolved.room_id,
                    "resolved_url": resolved.resolved_url,
                }
                if session.stop_requested:
                    session.status = SessionStatus.ERROR
                    session.error_message = "Đã hủy trước khi bắt đầu ghi."
                    session.ended_at = time.time()
                    self.broadcast_state()
                    return

            session.add_log(
                f"Đã tìm thấy luồng {resolved.stream_protocol.upper()} ({resolved.quality}) qua {resolved.resolver_used}."
            )

            # Prepare output paths
            settings = load_settings()
            output_dir = Path(settings["output_dir"])
            output_dir.mkdir(parents=True, exist_ok=True)

            ts_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_streamer = sanitize_filename(session.streamer_name)
            base_name = f"{resolved.platform.value}_{safe_streamer}_{ts_stamp}_{session.id[:4]}"
            temp_ts_path = output_dir / f"{base_name}.part.ts"
            final_mp4_path = output_dir / f"{base_name}.mp4"

            with session.lock:
                session.temp_file = str(temp_ts_path)
                session.output_file = str(final_mp4_path)
                session.output_filename = final_mp4_path.name
                session.status = SessionStatus.RECORDING
                session.started_at = time.time()

            self.broadcast_state()

            # Build FFmpeg command for crash-safe MPEG-TS live capture
            cmd = self._build_capture_cmd(
                ffmpeg_exe=ffmpeg_exe,
                resolved=resolved,
                temp_ts_path=temp_ts_path,
                proxy=session.proxy,
            )

            session.add_log(f"Bắt đầu ghi trực tiếp vào tệp tạm an toàn ({temp_ts_path.name})...")

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=CREATE_NO_WINDOW,
            )

            with session.lock:
                session.process = proc
                should_stop_now = session.stop_requested

            if should_stop_now:
                self._gracefully_terminate_ffmpeg(session, proc)

            # Read stdout (-progress pipe:1) & stderr concurrently so pipes never deadlock
            stderr_lines: list[str] = []
            stderr_thread = threading.Thread(
                target=self._consume_stderr,
                args=(session, proc, stderr_lines),
                daemon=True,
            )
            stderr_thread.start()

            self._consume_progress(session, proc)
            proc.wait()
            stderr_thread.join(timeout=2.0)

            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe:
                    try:
                        pipe.close()
                    except Exception:
                        pass

            with session.lock:
                session.process = None

            # Stage 2: Finalize & lossless remux .part.ts -> .mp4
            self._finalize_recording(
                session=session,
                ffmpeg_exe=ffmpeg_exe,
                temp_ts_path=temp_ts_path,
                final_mp4_path=final_mp4_path,
                return_code=proc.returncode,
                stderr_lines=stderr_lines,
            )

        except ExtractionError as exc:
            with session.lock:
                session.status = SessionStatus.ERROR
                session.error_message = str(exc)
                session.ended_at = time.time()
            session.add_log(f"Lỗi trích xuất: {exc}")
            self.broadcast_state()
            self._persist_history()
        except Exception as exc:
            with session.lock:
                session.status = SessionStatus.ERROR
                session.error_message = f"Lỗi không mong muốn: {exc}"
                session.ended_at = time.time()
            session.add_log(f"Lỗi hệ thống: {exc}")
            self.broadcast_state()
            self._persist_history()

    def _build_capture_cmd(
        self,
        ffmpeg_exe: str,
        resolved: ResolvedStream,
        temp_ts_path: Path,
        proxy: str = "",
    ) -> list[str]:
        cmd: list[str] = [
            ffmpeg_exe,
            "-hide_banner",
            "-loglevel",
            "warning",
            "-y",
        ]

        is_http = resolved.stream_url.lower().startswith(("http://", "https://"))
        is_network = is_http or resolved.stream_url.lower().startswith(("rtmp://", "rtmps://"))

        if is_http:
            cmd.extend(
                [
                    "-reconnect",
                    "1",
                    "-reconnect_streamed",
                    "1",
                    "-reconnect_delay_max",
                    "3",
                    "-reconnect_max_retries",
                    "2",
                    "-reconnect_delay_total_max",
                    "10",
                ]
            )
            header_blob = _build_header_blob(resolved.http_headers)
            if header_blob:
                cmd.extend(["-headers", header_blob])
            if proxy and proxy.lower().startswith(("http://", "https://")):
                cmd.extend(["-http_proxy", proxy])

        if is_network:
            # 15 seconds network read timeout (in microseconds)
            cmd.extend(["-rw_timeout", "15000000"])

        cmd.extend(
            [
                "-i",
                resolved.stream_url,
                "-map",
                "0:v?",
                "-map",
                "0:a?",
                "-c",
                "copy",
                "-f",
                "mpegts",
                "-progress",
                "pipe:1",
                "-nostats",
                str(temp_ts_path),
            ]
        )
        return cmd

    def _consume_progress(
        self, session: RecordingSession, proc: subprocess.Popen[bytes]
    ) -> None:
        if not proc.stdout:
            return

        last_push = 0.0
        for raw_line in iter(proc.stdout.readline, b""):
            line = raw_line.decode("utf-8", errors="replace").strip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            val = val.strip()

            with session.lock:
                if key == "out_time_us" and val not in ("N/A", ""):
                    try:
                        us = int(val)
                        if us >= 0:
                            session.duration_seconds = us / 1_000_000.0
                    except ValueError:
                        pass
                elif key == "out_time" and val not in ("N/A", ""):
                    parsed = _parse_out_time(val)
                    if parsed is not None and parsed >= 0:
                        session.duration_seconds = parsed
                elif key == "total_size" and val not in ("N/A", ""):
                    try:
                        session.file_size_bytes = int(val)
                    except ValueError:
                        pass
                elif key == "bitrate" and val not in ("N/A", ""):
                    m = re.search(r"([\d.]+)\s*kbits/s", val)
                    if m:
                        try:
                            session.bitrate_kbps = float(m.group(1))
                        except ValueError:
                            pass
                elif key == "speed" and val not in ("N/A", ""):
                    session.speed = val

            if key == "progress":
                now = time.time()
                if now - last_push >= 0.45:
                    last_push = now
                    self.broadcast_state()

    def _consume_stderr(
        self,
        session: RecordingSession,
        proc: subprocess.Popen[bytes],
        stderr_lines: list[str],
    ) -> None:
        if not proc.stderr:
            return
        for raw_line in iter(proc.stderr.readline, b""):
            text = raw_line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            stderr_lines.append(text)
            if len(stderr_lines) > 40:
                del stderr_lines[:-40]
            # Keep user logs focused on relevant warnings/errors
            if any(
                kw in text.lower()
                for kw in ("error", "403", "404", "401", "timeout", "reconnect", "failed", "http")
            ):
                session.add_log(f"FFmpeg: {text[:180]}")

    def _finalize_recording(
        self,
        session: RecordingSession,
        ffmpeg_exe: str,
        temp_ts_path: Path,
        final_mp4_path: Path,
        return_code: int,
        stderr_lines: list[str],
    ) -> None:
        has_data = temp_ts_path.exists() and temp_ts_path.stat().st_size > 1024

        if not has_data:
            if temp_ts_path.exists():
                try:
                    temp_ts_path.unlink()
                except OSError:
                    pass
            reason = (
                "Đã dừng trước khi nhận được khung hình video nào."
                if session.stop_requested
                else (
                    stderr_lines[-1]
                    if stderr_lines
                    else f"FFmpeg kết thúc với mã lỗi {return_code} và không ghi được dữ liệu."
                )
            )
            with session.lock:
                session.status = SessionStatus.ERROR
                session.error_message = reason
                session.ended_at = time.time()
                session.output_file = ""
                session.output_filename = ""
            session.add_log(f"Ghi thất bại: {reason}")
            self.broadcast_state()
            self._persist_history()
            return

        with session.lock:
            session.status = SessionStatus.FINALIZING
        session.add_log("Đang đóng gói sang MP4 an toàn (remux không giảm chất lượng)...")
        self.broadcast_state()

        # Progressive lossless remux attempts -> guarantees valid MP4 faststart atom
        remux_variants = [
            [
                ffmpeg_exe,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(temp_ts_path),
                "-c",
                "copy",
                "-bsf:a",
                "aac_adtstoasc",
                "-movflags",
                "+faststart",
                str(final_mp4_path),
            ],
            [
                ffmpeg_exe,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(temp_ts_path),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(final_mp4_path),
            ],
            [
                ffmpeg_exe,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(temp_ts_path),
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-movflags",
                "+faststart",
                str(final_mp4_path),
            ],
        ]

        remux_ok = False
        last_err = ""
        for cmd in remux_variants:
            try:
                res = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=300,
                    creationflags=CREATE_NO_WINDOW,
                )
                if res.returncode == 0 and final_mp4_path.exists() and final_mp4_path.stat().st_size > 0:
                    remux_ok = True
                    break
                last_err = (res.stderr or "").strip()
            except Exception as exc:
                last_err = str(exc)

        if remux_ok:
            try:
                temp_ts_path.unlink(missing_ok=True)
            except OSError:
                pass
            final_size = final_mp4_path.stat().st_size
            with session.lock:
                session.output_file = str(final_mp4_path)
                session.output_filename = final_mp4_path.name
                session.temp_file = ""
                session.file_size_bytes = final_size
                session.ended_at = time.time()
                if session.duration_seconds <= 0 and session.started_at:
                    session.duration_seconds = max(0.0, session.ended_at - session.started_at)
                session.status = SessionStatus.COMPLETED
            stop_note = (
                "Đã dừng theo yêu cầu" if session.stop_requested else "Phiên live đã kết thúc"
            )
            session.add_log(
                f"{stop_note}. Đã lưu MP4 an toàn: {final_mp4_path.name} ({final_size / (1024 * 1024):.2f} MB)."
            )
        else:
            # Never lose recorded data: keep playable .ts file if MP4 container remux failed
            fallback_ts = final_mp4_path.with_suffix(".ts")
            try:
                temp_ts_path.rename(fallback_ts)
                saved_path = fallback_ts
            except OSError:
                saved_path = temp_ts_path

            final_size = saved_path.stat().st_size if saved_path.exists() else 0
            with session.lock:
                session.output_file = str(saved_path)
                session.output_filename = saved_path.name
                session.temp_file = ""
                session.file_size_bytes = final_size
                session.ended_at = time.time()
                session.status = SessionStatus.COMPLETED
            session.add_log(
                f"Lưu dự phòng định dạng TS ({saved_path.name}) do không remux được MP4: {last_err[:120]}"
            )

        self.broadcast_state()
        self._persist_history()

    def _load_history_into_sessions(self) -> None:
        if not HISTORY_FILE.exists():
            return
        try:
            raw = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                return
            for item in raw[:30]:
                try:
                    snap = SessionSnapshot(**item)
                    # Only load terminal sessions from prior runs
                    if snap.status not in (SessionStatus.COMPLETED, SessionStatus.ERROR):
                        continue
                    s = RecordingSession(
                        id=snap.id,
                        original_url=snap.original_url,
                        platform=snap.platform,
                        quality=snap.quality,
                        streamer_name=snap.streamer_name,
                        room_title=snap.room_title,
                        resolver_used=snap.resolver_used,
                        status=snap.status,
                        created_at=snap.created_at,
                        started_at=snap.started_at,
                        ended_at=snap.ended_at,
                        duration_seconds=snap.duration_seconds,
                        file_size_bytes=snap.file_size_bytes,
                        bitrate_kbps=snap.bitrate_kbps,
                        speed=snap.speed,
                        output_file=snap.output_file,
                        output_filename=snap.output_filename,
                        error_message=snap.error_message,
                        logs=snap.logs,
                        extra=snap.extra,
                    )
                    self._sessions[s.id] = s
                except Exception:
                    continue
        except Exception:
            pass

    def _persist_history(self) -> None:
        with self._history_lock:
            snaps = [
                s.model_dump(mode="json")
                for s in self.list_sessions()
                if s.status in (SessionStatus.COMPLETED, SessionStatus.ERROR)
            ][:30]
            try:
                HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
                HISTORY_FILE.write_text(
                    json.dumps(snaps, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception:
                pass
