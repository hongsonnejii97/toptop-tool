from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class Platform(str, Enum):
    TIKTOK = "tiktok"
    DOUYIN = "douyin"
    DIRECT = "direct"
    UNKNOWN = "unknown"


class SessionStatus(str, Enum):
    RESOLVING = "resolving"
    RECORDING = "recording"
    STOPPING = "stopping"
    FINALIZING = "finalizing"
    COMPLETED = "completed"
    ERROR = "error"


@dataclass
class ResolvedStream:
    platform: Platform
    original_url: str
    resolved_url: str
    stream_url: str
    stream_protocol: str  # "hls" | "flv" | "unknown"
    streamer_name: str
    room_title: str
    room_id: str = ""
    quality: str = "best"
    available_qualities: list[str] = field(default_factory=list)
    http_headers: dict[str, str] = field(default_factory=dict)
    resolver_used: str = ""


class StartRecordingRequest(BaseModel):
    url: str = Field(..., min_length=4, description="TikTok or Douyin live URL")
    quality: str = Field(default="best", description="best | origin | hd | sd")
    custom_name: str = Field(default="", description="Optional filename prefix")
    cookie: str = Field(default="", description="Optional Cookie header override")
    proxy: str = Field(default="", description="Optional HTTP/SOCKS proxy URL")


class ProbeRequest(BaseModel):
    url: str = Field(..., min_length=4)
    quality: str = Field(default="best")
    cookie: str = Field(default="")
    proxy: str = Field(default="")


class SettingsUpdateRequest(BaseModel):
    output_dir: str | None = None
    default_quality: str | None = None
    tiktok_cookie: str | None = None
    douyin_cookie: str | None = None
    proxy: str | None = None


class SessionSnapshot(BaseModel):
    id: str
    platform: Platform
    original_url: str
    streamer_name: str
    room_title: str
    quality: str
    resolver_used: str
    status: SessionStatus
    created_at: float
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
    logs: list[str] = Field(default_factory=list)
    extra: dict[str, Any] = Field(default_factory=dict)
