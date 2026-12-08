from __future__ import annotations

import json
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from fastapi.testclient import TestClient

from app import config as app_config
from app.extractors import (
    _extract_douyin_ids,
    _parse_stream_url_object,
    _pick_quality,
    detect_platform,
    extract_url_from_text,
    normalize_url,
)
from app.main import app, manager
from app.models import Platform


class FakeLiveFlvServer:
    """Serves a real continuous H.264 + AAC FLV stream over HTTP, mimicking TikTok/Douyin live CDNs."""

    def __init__(self, ffmpeg_exe: str) -> None:
        self.ffmpeg_exe = ffmpeg_exe
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.port: int = 0
        self.active_procs: list[subprocess.Popen[bytes]] = []
        self.lock = threading.Lock()

    def start(self) -> str:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if not self.path.endswith(".flv"):
                    self.send_response(404)
                    self.end_headers()
                    return

                self.send_response(200)
                self.send_header("Content-Type", "video/x-flv")
                self.end_headers()

                # Generate infinite real-time H.264 + AAC FLV stream
                cmd = [
                    parent.ffmpeg_exe,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-re",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=size=320x240:rate=20",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:sample_rate=44100",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-tune",
                    "zerolatency",
                    "-pix_fmt",
                    "yuv420p",
                    "-g",
                    "20",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "64k",
                    "-f",
                    "flv",
                    "pipe:1",
                ]
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                with parent.lock:
                    parent.active_procs.append(proc)
                try:
                    assert proc.stdout is not None
                    while True:
                        chunk = proc.stdout.read(16384)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    try:
                        proc.kill()
                        proc.wait(timeout=2)
                    except Exception:
                        pass
                    if proc.stdout:
                        try:
                            proc.stdout.close()
                        except Exception:
                            pass

            def log_message(self, format: str, *args) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return f"http://127.0.0.1:{self.port}/stream.flv"

    def stop(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        with self.lock:
            for p in self.active_procs:
                try:
                    p.kill()
                except Exception:
                    pass
            self.active_procs.clear()


class TopTopToolTests(unittest.TestCase):
    def test_url_extraction_and_platform_detection(self) -> None:
        # TikTok mobile share text
        tt_share = "Xem live hay nè https://vt.tiktok.com/ZS1234567/ vào ngay!"
        self.assertEqual(extract_url_from_text(tt_share), "https://vt.tiktok.com/ZS1234567/")
        self.assertEqual(detect_platform(extract_url_from_text(tt_share)), Platform.TIKTOK)

        # Douyin mobile share text
        dy_share = "#在抖音，记录美好生活#【主播】正在直播 https://v.douyin.com/iABCDEFG/ 复制此链接"
        self.assertEqual(extract_url_from_text(dy_share), "https://v.douyin.com/iABCDEFG/")
        self.assertEqual(detect_platform(extract_url_from_text(dy_share)), Platform.DOUYIN)

        # TikTok handle shorthand
        self.assertEqual(extract_url_from_text("@streamer123"), "https://www.tiktok.com/@streamer123/live")

        # Profile normalization -> /live
        norm_url, platform = normalize_url("https://www.tiktok.com/@demo_user")
        self.assertEqual(norm_url, "https://www.tiktok.com/@demo_user/live")
        self.assertEqual(platform, Platform.TIKTOK)

        # Douyin ID extraction
        web_rid, room_id, sec_uid = _extract_douyin_ids("https://live.douyin.com/80017709309?foo=bar")
        self.assertEqual(web_rid, "80017709309")
        self.assertEqual(room_id, "")
        self.assertEqual(sec_uid, "")

        web_rid2, room_id2, sec_uid2 = _extract_douyin_ids(
            "https://webcast.amemv.com/douyin/webcast/reflow/741234567890?sec_user_id=MS4wLjAB"
        )
        self.assertEqual(web_rid2, "")
        self.assertEqual(room_id2, "741234567890")
        self.assertEqual(sec_uid2, "MS4wLjAB")

    def test_stream_url_parsing_and_quality_selection(self) -> None:
        sample_stream_obj = {
            "live_core_sdk_data": {
                "pull_data": {
                    "stream_data": json.dumps(
                        {
                            "data": {
                                "origin": {
                                    "main": {
                                        "flv": "https://cdn.example/origin.flv",
                                        "hls": "https://cdn.example/origin.m3u8",
                                    }
                                },
                                "hd": {
                                    "main": {
                                        "flv": "https://cdn.example/hd.flv",
                                        "hls": "https://cdn.example/hd.m3u8",
                                    }
                                },
                                "sd": {
                                    "main": {
                                        "flv": "https://cdn.example/sd.flv",
                                    }
                                },
                            }
                        }
                    )
                }
            }
        }
        parsed = _parse_stream_url_object(sample_stream_obj)
        q, url, proto, avail = _pick_quality(parsed, "best")
        self.assertEqual(q, "origin")
        self.assertEqual(url, "https://cdn.example/origin.flv")
        self.assertEqual(proto, "flv")
        self.assertIn("hd", avail)

        q_sd, url_sd, _, _ = _pick_quality(parsed, "sd")
        self.assertEqual(q_sd, "sd")
        self.assertEqual(url_sd, "https://cdn.example/sd.flv")

    def test_parallel_live_recording_graceful_stop_and_valid_mp4(self) -> None:
        ffmpeg_exe = app_config.find_ffmpeg()
        self.assertIsNotNone(ffmpeg_exe, "FFmpeg must be available")
        assert ffmpeg_exe is not None

        orig_settings = app_config.load_settings()
        tmp_dir = tempfile.TemporaryDirectory()
        server = FakeLiveFlvServer(ffmpeg_exe)

        try:
            app_config.save_settings({"output_dir": tmp_dir.name})
            live_url_1 = server.start()
            live_url_2 = live_url_1.replace("stream.flv", "stream2.flv")

            with TestClient(app) as client:
                # 1. Verify health & frontend page
                health = client.get("/api/health")
                self.assertEqual(health.status_code, 200)
                self.assertTrue(health.json()["ffmpeg_available"])

                home = client.get("/")
                self.assertEqual(home.status_code, 200)
                self.assertIn("TopTop Live Studio", home.text)

                # 2. Start TWO concurrent live recording sessions
                r1 = client.post(
                    "/api/sessions/start",
                    json={"url": live_url_1, "custom_name": "Kenh_Live_1"},
                )
                r2 = client.post(
                    "/api/sessions/start",
                    json={"url": live_url_2, "custom_name": "Kenh_Live_2"},
                )
                self.assertEqual(r1.status_code, 200, r1.text)
                self.assertEqual(r2.status_code, 200, r2.text)

                id1 = r1.json()["session"]["id"]
                id2 = r2.json()["session"]["id"]

                # 3. Wait until both sessions are actively recording with real bytes written
                deadline = time.time() + 12.0
                both_recording = False
                while time.time() < deadline:
                    state = client.get("/api/state").json()
                    by_id = {s["id"]: s for s in state["sessions"]}
                    s1 = by_id[id1]
                    s2 = by_id[id2]
                    if (
                        s1["status"] == "recording"
                        and s2["status"] == "recording"
                        and s1["file_size_bytes"] > 10_000
                        and s2["file_size_bytes"] > 10_000
                    ):
                        both_recording = True
                        break
                    time.sleep(0.4)

                self.assertTrue(both_recording, f"Sessions failed to record: {by_id[id1]} | {by_id[id2]}")

                # Let them record another ~1.5 seconds of video/audio
                time.sleep(1.5)

                # 4. Verify WebSocket delivers live state snapshot
                with client.websocket_connect("/ws") as ws:
                    ws_msg = ws.receive_json()
                    self.assertEqual(ws_msg["type"], "state")
                    self.assertGreaterEqual(ws_msg["active_count"], 2)

                # 5. Stop Session 1 first while Session 2 keeps recording!
                stop1 = client.post(f"/api/sessions/{id1}/stop")
                self.assertEqual(stop1.status_code, 200)

                deadline = time.time() + 15.0
                s1_final = None
                while time.time() < deadline:
                    state = client.get("/api/state").json()
                    by_id = {s["id"]: s for s in state["sessions"]}
                    if by_id[id1]["status"] == "completed":
                        s1_final = by_id[id1]
                        # Verify Session 2 is STILL recording!
                        self.assertEqual(by_id[id2]["status"], "recording")
                        break
                    self.assertNotEqual(by_id[id1]["status"], "error", by_id[id1])
                    time.sleep(0.3)

                self.assertIsNotNone(s1_final, "Session 1 did not complete remuxing to MP4")

                # 6. Now stop Session 2
                stop2 = client.post(f"/api/sessions/{id2}/stop")
                self.assertEqual(stop2.status_code, 200)

                deadline = time.time() + 15.0
                s2_final = None
                while time.time() < deadline:
                    state = client.get("/api/state").json()
                    by_id = {s["id"]: s for s in state["sessions"]}
                    if by_id[id2]["status"] == "completed":
                        s2_final = by_id[id2]
                        break
                    self.assertNotEqual(by_id[id2]["status"], "error", by_id[id2])
                    time.sleep(0.3)

                self.assertIsNotNone(s2_final, "Session 2 did not complete remuxing to MP4")

                # 7. Verify both output MP4 files exist, no leftover .part.ts, and FFmpeg decodes them cleanly
                part_files = list(Path(tmp_dir.name).glob("*.part.ts"))
                self.assertEqual(part_files, [], f"Leftover temp files found: {part_files}")

                for sess in (s1_final, s2_final):
                    assert sess is not None
                    mp4_path = Path(sess["output_file"])
                    self.assertTrue(mp4_path.exists(), f"Missing MP4: {mp4_path}")
                    self.assertEqual(mp4_path.suffix.lower(), ".mp4")
                    self.assertGreater(mp4_path.stat().st_size, 15_000)

                    # Validate MP4 integrity by decoding all frames with FFmpeg
                    check = subprocess.run(
                        [ffmpeg_exe, "-v", "error", "-i", str(mp4_path), "-f", "null", "-"],
                        capture_output=True,
                        text=True,
                        timeout=20,
                    )
                    self.assertEqual(
                        check.returncode,
                        0,
                        f"MP4 integrity check failed for {mp4_path.name}: {check.stderr}",
                    )
                    self.assertEqual(check.stderr.strip(), "", f"FFmpeg decode warnings: {check.stderr}")

                    # Verify HTTP playback endpoint returns 200 video/mp4
                    dl = client.get(f"/api/recordings/{mp4_path.name}")
                    self.assertEqual(dl.status_code, 200)
                    self.assertIn("video/mp4", dl.headers.get("content-type", ""))
                    self.assertEqual(len(dl.content), mp4_path.stat().st_size)

                # Cleanup test sessions from manager memory
                client.delete(f"/api/sessions/{id1}")
                client.delete(f"/api/sessions/{id2}")
        finally:
            server.stop()
            app_config.save_settings(orig_settings)
            tmp_dir.cleanup()

    def test_abrupt_stream_drop_still_produces_valid_mp4_and_invalid_url_errors_cleanly(self) -> None:
        ffmpeg_exe = app_config.find_ffmpeg()
        assert ffmpeg_exe is not None

        orig_settings = app_config.load_settings()
        tmp_dir = tempfile.TemporaryDirectory()
        server = FakeLiveFlvServer(ffmpeg_exe)

        try:
            app_config.save_settings({"output_dir": tmp_dir.name})
            live_url = server.start()

            with TestClient(app) as client:
                # 1. Invalid URL returns clean error session
                bad = client.post("/api/sessions/start", json={"url": "https://example.com/not-a-live"})
                self.assertEqual(bad.status_code, 200)
                bad_id = bad.json()["session"]["id"]

                deadline = time.time() + 8.0
                bad_final = None
                while time.time() < deadline:
                    state = client.get("/api/state").json()
                    by_id = {s["id"]: s for s in state["sessions"]}
                    if by_id[bad_id]["status"] == "error":
                        bad_final = by_id[bad_id]
                        break
                    time.sleep(0.2)
                self.assertIsNotNone(bad_final)
                assert bad_final is not None
                self.assertIn("TikTok hoặc Douyin", bad_final["error_message"])
                client.delete(f"/api/sessions/{bad_id}")

                # 2. Abrupt stream drop (broadcaster cuts stream) still saves playable MP4
                rec = client.post(
                    "/api/sessions/start",
                    json={"url": live_url, "custom_name": "DropTest"},
                )
                rec_id = rec.json()["session"]["id"]

                deadline = time.time() + 10.0
                while time.time() < deadline:
                    state = client.get("/api/state").json()
                    s = next(x for x in state["sessions"] if x["id"] == rec_id)
                    if s["status"] == "recording" and s["file_size_bytes"] > 15_000:
                        break
                    time.sleep(0.3)

                # Simulate broadcaster abruptly disconnecting
                server.stop()

                deadline = time.time() + 35.0
                done_sess = None
                while time.time() < deadline:
                    state = client.get("/api/state").json()
                    s = next(x for x in state["sessions"] if x["id"] == rec_id)
                    if s["status"] == "completed":
                        done_sess = s
                        break
                    self.assertNotEqual(s["status"], "error", s)
                    time.sleep(0.3)

                self.assertIsNotNone(done_sess, "Abruptly dropped stream failed to save MP4")
                assert done_sess is not None
                mp4_path = Path(done_sess["output_file"])
                self.assertTrue(mp4_path.exists())
                check = subprocess.run(
                    [ffmpeg_exe, "-v", "error", "-i", str(mp4_path), "-f", "null", "-"],
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(check.returncode, 0, check.stderr)
                client.delete(f"/api/sessions/{rec_id}")
        finally:
            server.stop()
            app_config.save_settings(orig_settings)
            tmp_dir.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
