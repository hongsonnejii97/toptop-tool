from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from app.models import Platform, ResolvedStream

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/132.0.0.0 Safari/537.36"
)

MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/17.5 Mobile/15E148 Safari/604.1"
)

URL_REGEX = re.compile(r"https?://[^\s<>\"'\u3000\u3002\uff0c\uff01\uff1f\u3010\u3011]+")


class ExtractionError(Exception):
    """Raised when a livestream URL cannot be resolved."""


def extract_url_from_text(raw_input: str) -> str:
    """Extract the first HTTP(S) URL from raw text (supports mobile share copy-paste)."""
    cleaned = raw_input.strip()
    match = URL_REGEX.search(cleaned)
    if match:
        url = match.group(0).rstrip(".,;:!?)")
        return url
    if cleaned.startswith("@"):
        return f"https://www.tiktok.com/{cleaned}/live"
    return cleaned


def detect_platform(url: str) -> Platform:
    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    path = (parsed.path or "").lower()

    if any(d in host for d in ("tiktok.com", "tiktokv.com", "tiktokcdn.com")):
        return Platform.TIKTOK
    if any(d in host for d in ("douyin.com", "iesdouyin.com", "amemv.com", "douyincdn.com")):
        return Platform.DOUYIN
    if path.endswith(".m3u8") or path.endswith(".flv") or parsed.scheme in ("rtmp", "rtmps"):
        return Platform.DIRECT
    return Platform.UNKNOWN


def _build_httpx_client(
    headers: dict[str, str],
    proxy: str = "",
    timeout: float = 15.0,
) -> httpx.Client:
    kwargs: dict[str, Any] = {
        "headers": headers,
        "follow_redirects": True,
        "timeout": httpx.Timeout(timeout),
    }
    if proxy:
        kwargs["proxy"] = proxy
    return httpx.Client(**kwargs)


def expand_short_url(url: str, cookie: str = "", proxy: str = "") -> str:
    """Follow redirects on short links (vt.tiktok.com, vm.tiktok.com, v.douyin.com)."""
    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    is_short = host in {
        "vt.tiktok.com",
        "vm.tiktok.com",
        "v.douyin.com",
        "t.tiktok.com",
    }
    if not is_short:
        return url

    headers = {
        "User-Agent": MOBILE_UA if "douyin" in host else DESKTOP_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    if cookie:
        headers["Cookie"] = cookie

    try:
        with _build_httpx_client(headers=headers, proxy=proxy, timeout=12.0) as client:
            resp = client.get(url)
            final_url = str(resp.url)
            if final_url:
                return final_url
    except Exception:
        pass
    return url


def normalize_url(raw_input: str, cookie: str = "", proxy: str = "") -> tuple[str, Platform]:
    url = extract_url_from_text(raw_input)
    if not url.startswith(("http://", "https://", "rtmp://", "rtmps://")):
        raise ExtractionError(
            "URL không hợp lệ. Hãy dán link bắt đầu bằng https:// (TikTok hoặc Douyin)."
        )

    expanded = expand_short_url(url, cookie=cookie, proxy=proxy)
    platform = detect_platform(expanded)
    if platform == Platform.UNKNOWN:
        platform = detect_platform(url)

    if platform == Platform.TIKTOK:
        parsed = urlparse(expanded)
        # Convert https://www.tiktok.com/@username -> https://www.tiktok.com/@username/live
        user_match = re.match(r"^/@([^/]+)/?$", parsed.path or "")
        if user_match:
            expanded = f"https://www.tiktok.com/@{user_match.group(1)}/live"

    return expanded, platform


def _pick_quality(
    stream_map: dict[str, dict[str, str]],
    requested_quality: str,
) -> tuple[str, str, str, list[str]]:
    """
    Choose best (quality_key, stream_url, protocol, available_qualities).
    stream_map maps quality -> {"flv": url, "hls": url}
    """
    available = [q for q, urls in stream_map.items() if urls.get("flv") or urls.get("hls")]
    if not available:
        return "", "", "", []

    req = (requested_quality or "best").lower().strip()
    rank_best = [
        "origin",
        "full_hd1",
        "uhd_60",
        "uhd",
        "hd_60",
        "hd1",
        "hd",
        "sd2",
        "sd1",
        "sd",
        "ld",
        "ao",
    ]
    rank_hd = ["hd_60", "hd1", "hd", "full_hd1", "origin", "sd2", "sd1", "sd", "ld"]
    rank_sd = ["sd2", "sd1", "sd", "ld", "hd1", "hd", "origin"]

    if req in ("sd", "low"):
        order = rank_sd
    elif req == "hd":
        order = rank_hd
    else:
        order = rank_best

    normalized_keys = {k.lower(): k for k in available}
    chosen_key = ""
    if req in normalized_keys:
        chosen_key = normalized_keys[req]
    else:
        for candidate in order:
            if candidate in normalized_keys:
                chosen_key = normalized_keys[candidate]
                break
    if not chosen_key:
        chosen_key = available[0]

    urls = stream_map[chosen_key]
    # Prefer FLV for ultra-low-latency direct live recording; fall back to HLS
    if urls.get("flv"):
        return chosen_key, urls["flv"], "flv", available
    return chosen_key, urls["hls"], "hls", available


def _parse_stream_url_object(stream_url_obj: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Extract normalized quality -> {'flv': ..., 'hls': ...} from TikTok/Douyin stream_url JSON."""
    result: dict[str, dict[str, str]] = {}

    if not isinstance(stream_url_obj, dict):
        return result

    def add_entry(q: str, proto: str, link: str) -> None:
        if not link or not isinstance(link, str):
            return
        key = q.lower().strip() or "best"
        result.setdefault(key, {})
        if proto not in result[key]:
            result[key][proto] = link

    # 1. live_core_sdk_data.pull_data.stream_data (most complete modern format)
    sdk_data = stream_url_obj.get("live_core_sdk_data") or {}
    pull_data = sdk_data.get("pull_data") or {}
    raw_stream_data = pull_data.get("stream_data")
    if raw_stream_data:
        try:
            parsed_sd = (
                json.loads(raw_stream_data)
                if isinstance(raw_stream_data, str)
                else raw_stream_data
            )
            data_map = parsed_sd.get("data") or {}
            for q_name, q_info in data_map.items():
                main = (q_info or {}).get("main") or {}
                if main.get("flv"):
                    add_entry(q_name, "flv", main["flv"])
                if main.get("hls"):
                    add_entry(q_name, "hls", main["hls"])
        except Exception:
            pass

    # 2. Direct flv_pull_url dict
    flv_pull = stream_url_obj.get("flv_pull_url")
    if isinstance(flv_pull, dict):
        for q_name, link in flv_pull.items():
            add_entry(q_name, "flv", link)
    elif isinstance(flv_pull, str):
        add_entry("origin", "flv", flv_pull)

    # 3. Direct hls_pull_url_map / hls_pull_url
    hls_map = stream_url_obj.get("hls_pull_url_map")
    if isinstance(hls_map, dict):
        for q_name, link in hls_map.items():
            add_entry(q_name, "hls", link)
    hls_single = stream_url_obj.get("hls_pull_url")
    if isinstance(hls_single, str) and hls_single:
        add_entry("origin", "hls", hls_single)
    elif isinstance(hls_single, dict):
        for q_name, link in hls_single.items():
            add_entry(q_name, "hls", link)

    # 4. Fallback rtmp_pull_url
    rtmp_pull = stream_url_obj.get("rtmp_pull_url")
    if isinstance(rtmp_pull, str) and rtmp_pull:
        proto = "hls" if ".m3u8" in rtmp_pull else "flv"
        add_entry("origin", proto, rtmp_pull)

    return result


def _find_key_recursive(node: Any, target_keys: set[str]) -> Any:
    if isinstance(node, dict):
        for k in target_keys:
            if k in node and node[k]:
                return node[k]
        for v in node.values():
            found = _find_key_recursive(v, target_keys)
            if found is not None:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _find_key_recursive(item, target_keys)
            if found is not None:
                return found
    return None


def _extract_tiktok_username(url: str) -> str:
    parsed = urlparse(url)
    match = re.search(r"/@([^/?#]+)", parsed.path or "")
    if match:
        return match.group(1)
    return ""


def _resolve_with_ytdlp(
    url: str,
    platform: Platform,
    quality: str,
    cookie: str = "",
    proxy: str = "",
) -> ResolvedStream:
    import yt_dlp

    headers: dict[str, str] = {
        "User-Agent": DESKTOP_UA,
        "Referer": "https://www.tiktok.com/"
        if platform == Platform.TIKTOK
        else "https://live.douyin.com/",
    }
    if cookie:
        headers["Cookie"] = cookie

    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 15,
        "http_headers": headers,
    }
    if proxy:
        ydl_opts["proxy"] = proxy

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if not info:
        raise ExtractionError("yt-dlp không trả về thông tin phòng live.")

    if "entries" in info and info["entries"]:
        info = info["entries"][0]

    formats = info.get("formats") or []
    stream_map: dict[str, dict[str, str]] = {}
    format_headers: dict[str, str] = {}

    for fmt in formats:
        f_url = fmt.get("url")
        if not f_url:
            continue
        fmt_id = str(fmt.get("format_id") or fmt.get("format") or "best").lower()
        proto = str(fmt.get("protocol") or "").lower()
        ext = str(fmt.get("ext") or "").lower()
        is_hls = "m3u8" in proto or ".m3u8" in f_url.lower()
        kind = "hls" if is_hls else ("flv" if ext == "flv" or ".flv" in f_url.lower() else "hls")

        # Normalize yt-dlp format_id like "origin-0", "hd1", "flv-origin"
        q_label = re.sub(r"^(flv|hls)[-_]?", "", fmt_id)
        q_label = re.sub(r"[-_]?\d+$", "", q_label) or fmt_id
        stream_map.setdefault(q_label, {})
        stream_map[q_label].setdefault(kind, f_url)
        if not format_headers and isinstance(fmt.get("http_headers"), dict):
            format_headers = {str(k): str(v) for k, v in fmt["http_headers"].items()}

    if not stream_map and info.get("url"):
        direct = info["url"]
        kind = "hls" if ".m3u8" in direct.lower() else "flv"
        stream_map["origin"] = {kind: direct}

    chosen_q, stream_url, protocol, available = _pick_quality(stream_map, quality)
    if not stream_url:
        raise ExtractionError("Không tìm thấy đường truyền video trong phản hồi yt-dlp.")

    merged_headers = dict(headers)
    merged_headers.update(format_headers)
    if cookie:
        merged_headers["Cookie"] = cookie

    streamer = (
        info.get("uploader")
        or info.get("creator")
        or info.get("channel")
        or _extract_tiktok_username(url)
        or info.get("id")
        or platform.value
    )
    title = info.get("title") or f"{streamer} Live"
    room_id = str(info.get("id") or "")

    return ResolvedStream(
        platform=platform,
        original_url=url,
        resolved_url=url,
        stream_url=stream_url,
        stream_protocol=protocol,
        streamer_name=str(streamer),
        room_title=str(title),
        room_id=room_id,
        quality=chosen_q or quality,
        available_qualities=available,
        http_headers=merged_headers,
        resolver_used="yt-dlp",
    )


def _resolve_with_streamlink(
    url: str,
    platform: Platform,
    quality: str,
    cookie: str = "",
    proxy: str = "",
) -> ResolvedStream:
    from streamlink import Streamlink

    session = Streamlink()
    headers = {
        "User-Agent": DESKTOP_UA,
        "Referer": "https://www.tiktok.com/"
        if platform == Platform.TIKTOK
        else "https://live.douyin.com/",
    }
    if cookie:
        headers["Cookie"] = cookie

    session.set_option("http-headers", headers)
    if proxy:
        session.set_option("http-proxy", proxy)

    _, plugin_cls, resolved_url = session.resolve_url(url)
    plugin = plugin_cls(session, resolved_url)
    streams = plugin.streams()
    if not streams:
        raise ExtractionError("Streamlink không tìm thấy luồng live đang phát (có thể phòng đang offline).")

    available = [k for k in streams.keys() if k not in ("best", "worst")]
    req = (quality or "best").lower()
    chosen_key = ""
    if req in streams:
        chosen_key = req
    elif req in ("sd", "low"):
        for k in available:
            if "sd" in k.lower() or "ld" in k.lower():
                chosen_key = k
                break
        chosen_key = chosen_key or ("worst" if "worst" in streams else next(iter(streams.keys())))
    elif req == "hd":
        for k in available:
            if "hd" in k.lower() and "uhd" not in k.lower() and "full_hd" not in k.lower():
                chosen_key = k
                break
        chosen_key = chosen_key or ("best" if "best" in streams else next(iter(streams.keys())))
    else:
        chosen_key = "best" if "best" in streams else next(iter(streams.keys()))

    stream_obj = streams[chosen_key]
    stream_url = getattr(stream_obj, "url", "")
    if not stream_url:
        raise ExtractionError("Streamlink không trích xuất được URL stream trực tiếp.")

    stream_headers = dict(headers)
    extra_args = getattr(stream_obj, "args", None)
    if isinstance(extra_args, dict) and isinstance(extra_args.get("headers"), dict):
        stream_headers.update({str(k): str(v) for k, v in extra_args["headers"].items()})

    proto = "hls" if ".m3u8" in stream_url.lower() else "flv"
    fallback_name = (
        _extract_tiktok_username(url)
        or urlparse(url).path.strip("/").split("/")[-1]
        or platform.value
    )
    streamer = str(plugin.get_author() or fallback_name)
    title = str(plugin.get_title() or f"{streamer} Live")
    room_id = str(plugin.get_id() or "")

    return ResolvedStream(
        platform=platform,
        original_url=url,
        resolved_url=resolved_url,
        stream_url=stream_url,
        stream_protocol=proto,
        streamer_name=streamer,
        room_title=title,
        room_id=room_id,
        quality=chosen_key,
        available_qualities=available or [chosen_key],
        http_headers=stream_headers,
        resolver_used="streamlink",
    )


def _resolve_tiktok_public(
    url: str,
    quality: str,
    cookie: str = "",
    proxy: str = "",
) -> ResolvedStream:
    username = _extract_tiktok_username(url)
    headers = {
        "User-Agent": DESKTOP_UA,
        "Accept": "application/json, text/html, */*",
        "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": "https://www.tiktok.com/",
    }
    if cookie:
        headers["Cookie"] = cookie

    room_info: dict[str, Any] | None = None
    streamer_name = username or "tiktok_live"
    room_id = ""
    room_title = ""

    with _build_httpx_client(headers=headers, proxy=proxy, timeout=15.0) as client:
        # Step 1: Query public TikTok live room endpoint by uniqueId
        if username:
            try:
                api_url = (
                    "https://www.tiktok.com/api-live/user/room/"
                    f"?aid=1988&sourceType=54&uniqueId={username}"
                )
                r = client.get(api_url)
                if r.status_code == 200 and r.text.strip().startswith("{"):
                    payload = r.json()
                    data = payload.get("data") or {}
                    live_room = data.get("liveRoom") or {}
                    user_info = data.get("user") or {}
                    if user_info.get("nickname"):
                        streamer_name = user_info["nickname"]
                    status = live_room.get("status")
                    room_id = str(data.get("liveRoom", {}).get("roomId") or user_info.get("roomId") or "")
                    room_title = live_room.get("title") or ""
                    if status == 4:
                        raise ExtractionError(
                            f"Kênh TikTok @{username} hiện đang offline (không phát livestream)."
                        )
                    if live_room.get("streamData") or live_room.get("stream_url"):
                        room_info = live_room
            except ExtractionError:
                raise
            except Exception:
                pass

        # Step 2: If we have room_id but no stream_url yet, query webcast room info
        if room_id and not room_info:
            try:
                wc_url = f"https://webcast.tiktok.com/webcast/room/info/?aid=1988&room_id={room_id}"
                r = client.get(wc_url)
                if r.status_code == 200 and r.text.strip().startswith("{"):
                    wc_data = (r.json().get("data") or {})
                    if wc_data.get("status") == 4:
                        raise ExtractionError(
                            f"Phòng live TikTok ({streamer_name}) đã kết thúc hoặc đang offline."
                        )
                    if wc_data.get("stream_url"):
                        room_info = wc_data
                        room_title = wc_data.get("title") or room_title
                        owner = wc_data.get("owner") or {}
                        streamer_name = owner.get("nickname") or streamer_name
            except ExtractionError:
                raise
            except Exception:
                pass

        # Step 3: Parse public HTML page (__UNIVERSAL_DATA_FOR_REHYDRATION__ / SIGI_STATE)
        if not room_info:
            r = client.get(url)
            html = r.text
            for script_id in ("__UNIVERSAL_DATA_FOR_REHYDRATION__", "SIGI_STATE"):
                pattern = rf'<script[^>]+id="{script_id}"[^>]*>(.*?)</script>'
                m = re.search(pattern, html, re.S)
                if not m:
                    continue
                try:
                    blob = json.loads(m.group(1))
                except Exception:
                    continue
                found = _find_key_recursive(blob, {"liveRoom", "LiveRoom"})
                if isinstance(found, dict):
                    candidate = found.get("liveRoomUserInfo", {}).get("liveRoom") or found
                    if isinstance(candidate, dict):
                        if candidate.get("status") == 4:
                            raise ExtractionError(
                                f"Kênh TikTok @{username or streamer_name} hiện đang offline."
                            )
                        room_info = candidate
                        room_title = candidate.get("title") or room_title
                        owner = candidate.get("owner") or found.get("liveRoomUserInfo", {}).get("user") or {}
                        streamer_name = owner.get("nickname") or streamer_name
                        room_id = str(candidate.get("roomId") or candidate.get("id_str") or room_id)
                        break

    if not room_info:
        raise ExtractionError(
            "Không thể lấy thông tin phòng live TikTok. Kênh có thể đang offline hoặc yêu cầu Cookie trình duyệt."
        )

    stream_map: dict[str, dict[str, str]] = {}
    if isinstance(room_info.get("stream_url"), dict):
        stream_map = _parse_stream_url_object(room_info["stream_url"])

    if not stream_map and isinstance(room_info.get("streamData"), dict):
        pull_data = room_info["streamData"].get("pull_data") or {}
        stream_map = _parse_stream_url_object({"live_core_sdk_data": {"pull_data": pull_data}})

    chosen_q, stream_url, proto, available = _pick_quality(stream_map, quality)
    if not stream_url:
        raise ExtractionError(
            "Phòng live TikTok không có luồng video khả dụng (có thể phòng giới hạn tuổi/đăng nhập — hãy thử thêm Cookie)."
        )

    return ResolvedStream(
        platform=Platform.TIKTOK,
        original_url=url,
        resolved_url=url,
        stream_url=stream_url,
        stream_protocol=proto,
        streamer_name=streamer_name,
        room_title=room_title or f"{streamer_name} Live",
        room_id=room_id,
        quality=chosen_q or quality,
        available_qualities=available,
        http_headers=headers,
        resolver_used="tiktok-web",
    )


def _extract_douyin_ids(url: str) -> tuple[str, str, str]:
    """Return (web_rid, room_id, sec_user_id) if found in URL."""
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    path = parsed.path or ""

    room_id = ""
    web_rid = ""
    sec_user_id = (qs.get("sec_user_id") or [""])[0]

    reflow_match = re.search(r"/reflow/(\d+)", path)
    if reflow_match:
        room_id = reflow_match.group(1)

    if not room_id and qs.get("room_id"):
        room_id = qs["room_id"][0]

    if "live.douyin.com" in (parsed.netloc or "").lower():
        rid_match = re.match(r"^/([A-Za-z0-9_-]+)", path)
        if rid_match and rid_match.group(1) not in ("webcast", "category"):
            web_rid = rid_match.group(1)
    else:
        follow_match = re.search(r"/follow/live/([A-Za-z0-9_-]+)", path)
        if follow_match:
            web_rid = follow_match.group(1)

    return web_rid, room_id, sec_user_id


def _resolve_douyin_public(
    url: str,
    quality: str,
    cookie: str = "",
    proxy: str = "",
) -> ResolvedStream:
    web_rid, room_id, sec_user_id = _extract_douyin_ids(url)

    headers = {
        "User-Agent": DESKTOP_UA,
        "Accept": "application/json, text/html, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://live.douyin.com/",
    }
    if cookie:
        headers["Cookie"] = cookie

    room_obj: dict[str, Any] | None = None
    streamer_name = web_rid or room_id or "douyin_live"
    room_title = ""

    with _build_httpx_client(headers=headers, proxy=proxy, timeout=15.0) as client:
        # Path 1: Mobile share reflow API (works great for v.douyin.com mobile live links!)
        if room_id:
            try:
                reflow_api = (
                    "https://webcast.amemv.com/webcast/room/reflow/info/"
                    f"?type_id=0&live_id=1&room_id={room_id}&sec_user_id={sec_user_id}"
                    "&version_code=99.99.99&app_id=1128"
                )
                r = client.get(reflow_api, headers={**headers, "User-Agent": MOBILE_UA})
                if r.status_code == 200 and r.text.strip().startswith("{"):
                    data = (r.json().get("data") or {})
                    room = data.get("room") or {}
                    if room:
                        if room.get("status") == 4:
                            raise ExtractionError("Phòng live Douyin này đã kết thúc (offline).")
                        if room.get("stream_url"):
                            room_obj = room
                            room_title = room.get("title") or ""
                            owner = room.get("owner") or {}
                            streamer_name = owner.get("nickname") or streamer_name
            except ExtractionError:
                raise
            except Exception:
                pass

        # Path 2: live.douyin.com webcast web/enter API (especially reliable when cookie is provided)
        if not room_obj and web_rid:
            try:
                enter_api = (
                    "https://live.douyin.com/webcast/room/web/enter/"
                    f"?aid=6383&app_name=douyin_web&live_id=1&device_platform=web"
                    f"&enter_from=web_live&web_rid={web_rid}"
                )
                # Ensure session gets standard cookies if user didn't provide any
                if not cookie:
                    client.get(f"https://live.douyin.com/{web_rid}")
                r = client.get(enter_api)
                if r.status_code == 200 and r.text.strip().startswith("{"):
                    payload = r.json()
                    data = payload.get("data") or {}
                    rooms = data.get("data") or []
                    user = data.get("user") or {}
                    if user.get("nickname"):
                        streamer_name = user["nickname"]
                    if rooms and isinstance(rooms[0], dict):
                        room = rooms[0]
                        if room.get("status") == 4 or data.get("room_status") == 2:
                            raise ExtractionError(
                                f"Phòng live Douyin ({streamer_name}) hiện đang offline."
                            )
                        if room.get("stream_url"):
                            room_obj = room
                            room_id = str(room.get("id_str") or room_id)
                            room_title = room.get("title") or ""
                            owner = room.get("owner") or {}
                            streamer_name = owner.get("nickname") or streamer_name
            except ExtractionError:
                raise
            except Exception:
                pass

        # Path 3: Parse HTML embedded state from live.douyin.com/<web_rid>
        if not room_obj:
            try:
                r = client.get(url)
                html = r.text
                # Look for embedded JSON containing stream_url
                pace_chunks = re.findall(r'self\.__pace_f\.push\(\[1,"(.*?)"\]\)', html, re.S)
                combined = "\n".join(pace_chunks) if pace_chunks else html
                unescaped = combined.replace('\\"', '"').replace("\\\\", "\\")

                # Extract stream_url JSON object if present
                su_idx = unescaped.find('"stream_url":{')
                if su_idx != -1:
                    decoder = json.JSONDecoder()
                    brace_start = unescaped.find("{", su_idx)
                    if brace_start != -1:
                        su_obj, _ = decoder.raw_decode(unescaped[brace_start:])
                        room_obj = {"stream_url": su_obj}
                        title_m = re.search(r'"title":"([^"]{1,120})"', unescaped[:su_idx + 2000])
                        nick_m = re.search(r'"nickname":"([^"]{1,80})"', unescaped[:su_idx + 2000])
                        if title_m:
                            room_title = title_m.group(1)
                        if nick_m:
                            streamer_name = nick_m.group(1)
            except Exception:
                pass

    if not room_obj or not isinstance(room_obj.get("stream_url"), dict):
        raise ExtractionError(
            "Không thể lấy luồng live Douyin. Phòng có thể đang offline hoặc Douyin yêu cầu Cookie trình duyệt (hãy dán Cookie live.douyin.com trong Cài đặt nâng cao)."
        )

    stream_map = _parse_stream_url_object(room_obj["stream_url"])
    chosen_q, stream_url, proto, available = _pick_quality(stream_map, quality)
    if not stream_url:
        raise ExtractionError("Phòng live Douyin không có URL phát hợp lệ.")

    return ResolvedStream(
        platform=Platform.DOUYIN,
        original_url=url,
        resolved_url=url,
        stream_url=stream_url,
        stream_protocol=proto,
        streamer_name=streamer_name,
        room_title=room_title or f"{streamer_name} Live",
        room_id=room_id or web_rid,
        quality=chosen_q or quality,
        available_qualities=available,
        http_headers=headers,
        resolver_used="douyin-web",
    )


def resolve_live_stream(
    raw_url: str,
    quality: str = "best",
    cookie: str = "",
    proxy: str = "",
) -> ResolvedStream:
    """Resolve a TikTok, Douyin, or direct livestream URL using multi-strategy fallbacks."""
    normalized_url, platform = normalize_url(raw_url, cookie=cookie, proxy=proxy)

    if platform == Platform.DIRECT:
        proto = "hls" if ".m3u8" in normalized_url.lower() else "flv"
        parsed = urlparse(normalized_url)
        name = PathLikeName(parsed.path)
        return ResolvedStream(
            platform=Platform.DIRECT,
            original_url=raw_url.strip(),
            resolved_url=normalized_url,
            stream_url=normalized_url,
            stream_protocol=proto,
            streamer_name=name,
            room_title=f"Direct Stream ({name})",
            quality=quality,
            available_qualities=["best"],
            http_headers={"User-Agent": DESKTOP_UA},
            resolver_used="direct",
        )

    if platform == Platform.UNKNOWN:
        raise ExtractionError(
            "URL không thuộc TikTok hoặc Douyin. Hãy dán link như https://www.tiktok.com/@user/live, https://vt.tiktok.com/..., https://live.douyin.com/... hoặc https://v.douyin.com/..."
        )

    errors: list[str] = []
    offline_signals: list[str] = []

    if platform == Platform.TIKTOK:
        strategies = [
            ("streamlink", lambda: _resolve_with_streamlink(normalized_url, platform, quality, cookie, proxy)),
            ("tiktok-web", lambda: _resolve_tiktok_public(normalized_url, quality, cookie, proxy)),
            ("yt-dlp", lambda: _resolve_with_ytdlp(normalized_url, platform, quality, cookie, proxy)),
        ]
    else:  # DOUYIN
        is_reflow = "amemv.com" in normalized_url.lower()
        if is_reflow:
            strategies = [
                ("douyin-web", lambda: _resolve_douyin_public(normalized_url, quality, cookie, proxy)),
                ("streamlink", lambda: _resolve_with_streamlink(normalized_url, platform, quality, cookie, proxy)),
                ("yt-dlp", lambda: _resolve_with_ytdlp(normalized_url, platform, quality, cookie, proxy)),
            ]
        else:
            strategies = [
                ("streamlink", lambda: _resolve_with_streamlink(normalized_url, platform, quality, cookie, proxy)),
                ("douyin-web", lambda: _resolve_douyin_public(normalized_url, quality, cookie, proxy)),
                ("yt-dlp", lambda: _resolve_with_ytdlp(normalized_url, platform, quality, cookie, proxy)),
            ]

    for name, fn in strategies:
        try:
            resolved = fn()
            resolved.original_url = raw_url.strip()
            return resolved
        except ExtractionError as exc:
            msg = str(exc)
            low = msg.lower()
            if "offline" in low or "đã kết thúc" in low:
                offline_signals.append(f"[{name}] {msg}")
            errors.append(f"[{name}] {msg}")
        except Exception as exc:
            err_text = str(exc).strip()
            low = err_text.lower()
            if "offline" in low or "not live" in low or "is not currently live" in low:
                offline_signals.append(f"[{name}] {err_text}")
            errors.append(f"[{name}] {err_text}")

    # Only report offline after EVERY strategy failed to find a live stream
    if len(offline_signals) >= 2:
        raise ExtractionError(
            "Kênh này hiện đang offline (không phát livestream) hoặc phiên live đã kết thúc."
        )

    joined = " | ".join(errors[-2:]) if errors else "Không rõ nguyên nhân"
    hint = (
        "Hãy kiểm tra xem kênh có đang phát live không. Nếu live yêu cầu đăng nhập hoặc chặn vùng, "
        "hãy dán Cookie trình duyệt trong mục Cài đặt nâng cao."
    )
    raise ExtractionError(f"Không thể trích xuất luồng live. {hint} (Chi tiết: {joined})")


def PathLikeName(path: str) -> str:
    clean = path.rstrip("/").split("/")[-1]
    clean = re.sub(r"\.(m3u8|flv|ts|mp4)$", "", clean, flags=re.I)
    return clean or "stream"
