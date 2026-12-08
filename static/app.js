(() => {
  "use strict";

  const ACTIVE_STATES = new Set(["resolving", "recording", "stopping", "finalizing"]);

  const state = {
    sessions: [],
    recordings: [],
    openLogs: new Set(),
    notifiedIds: new Set(),
    hasLoadedOnce: false,
    activeTab: "library",
    ws: null,
    wsRetryTimer: null,
  };

  // DOM refs
  const wsStatusPill = document.getElementById("wsStatusPill");
  const wsStatusText = document.getElementById("wsStatusText");
  const ffmpegStatusPill = document.getElementById("ffmpegStatusPill");
  const ffmpegStatusText = document.getElementById("ffmpegStatusText");

  const recordForm = document.getElementById("recordForm");
  const liveUrlInput = document.getElementById("liveUrlInput");
  const detectedPlatformBadge = document.getElementById("detectedPlatformBadge");
  const btnClearUrl = document.getElementById("btnClearUrl");
  const btnProbe = document.getElementById("btnProbe");
  const btnStartRecord = document.getElementById("btnStartRecord");
  const probeBanner = document.getElementById("probeBanner");
  const qualitySelect = document.getElementById("qualitySelect");
  const customNameInput = document.getElementById("customNameInput");
  const sessionCookieInput = document.getElementById("sessionCookieInput");

  const activeCountBadge = document.getElementById("activeCountBadge");
  const btnStopAll = document.getElementById("btnStopAll");
  const activeSessionsGrid = document.getElementById("activeSessionsGrid");
  const emptyActiveState = document.getElementById("emptyActiveState");

  const libraryCountBadge = document.getElementById("libraryCountBadge");
  const historyCountBadge = document.getElementById("historyCountBadge");
  const savePathHint = document.getElementById("savePathHint");
  const recordingsList = document.getElementById("recordingsList");
  const emptyLibraryState = document.getElementById("emptyLibraryState");
  const historyList = document.getElementById("historyList");
  const emptyHistoryState = document.getElementById("emptyHistoryState");

  const btnOpenFolder = document.getElementById("btnOpenFolder");
  const btnOpenSettings = document.getElementById("btnOpenSettings");

  const videoModal = document.getElementById("videoModal");
  const videoModalTitle = document.getElementById("videoModalTitle");
  const videoPlayer = document.getElementById("videoPlayer");
  const videoDownloadLink = document.getElementById("videoDownloadLink");
  const btnCloseVideoModal = document.getElementById("btnCloseVideoModal");
  const btnCloseVideoModal2 = document.getElementById("btnCloseVideoModal2");

  const settingsModal = document.getElementById("settingsModal");
  const settingsForm = document.getElementById("settingsForm");
  const settingOutputDir = document.getElementById("settingOutputDir");
  const settingDefaultQuality = document.getElementById("settingDefaultQuality");
  const settingTiktokCookie = document.getElementById("settingTiktokCookie");
  const settingDouyinCookie = document.getElementById("settingDouyinCookie");
  const settingProxy = document.getElementById("settingProxy");
  const btnCloseSettingsModal = document.getElementById("btnCloseSettingsModal");
  const btnCancelSettings = document.getElementById("btnCancelSettings");

  const toastStack = document.getElementById("toastStack");

  // Helpers
  function escapeHtml(str) {
    return String(str || "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#039;");
  }

  function formatDuration(sec) {
    const total = Math.max(0, Math.floor(Number(sec) || 0));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    return [h, m, s].map((v) => String(v).padStart(2, "0")).join(":");
  }

  function formatBytes(bytes) {
    const b = Number(bytes) || 0;
    if (b < 1024) return `${b} B`;
    if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
    if (b < 1024 * 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(2)} MB`;
    return `${(b / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  }

  function formatTimestamp(ts) {
    if (!ts) return "";
    try {
      return new Date(ts * 1000).toLocaleString("vi-VN", {
        hour12: false,
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      });
    } catch {
      return "";
    }
  }

  function showToast(message, type = "info") {
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = message;
    toastStack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.25s ease";
      setTimeout(() => el.remove(), 260);
    }, 3600);
  }

  function platformLabel(platform) {
    if (platform === "tiktok") return { text: "TikTok", cls: "chip-tiktok" };
    if (platform === "douyin") return { text: "Douyin", cls: "chip-douyin" };
    if (platform === "direct") return { text: "Direct", cls: "chip-direct" };
    return { text: "Live", cls: "chip-direct" };
  }

  function statusBadgeHtml(status) {
    switch (status) {
      case "resolving":
        return `<span class="state-pill state-resolving">Đang kết nối...</span>`;
      case "recording":
        return `<span class="state-pill state-recording"><span class="pulse"></span>Đang quay</span>`;
      case "stopping":
        return `<span class="state-pill state-stopping">Đang dừng...</span>`;
      case "finalizing":
        return `<span class="state-pill state-finalizing">Đang đóng gói MP4...</span>`;
      case "completed":
        return `<span class="state-pill state-completed">Đã lưu MP4</span>`;
      case "error":
        return `<span class="state-pill state-error">Lỗi</span>`;
      default:
        return `<span class="state-pill">${escapeHtml(status)}</span>`;
    }
  }

  async function api(path, options = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || `HTTP ${res.status}`);
    }
    return data;
  }

  // Detect platform while typing/pasting
  function updatePlatformDetection() {
    const val = liveUrlInput.value.trim();
    btnClearUrl.classList.toggle("hidden", !val);
    const low = val.toLowerCase();
    if (low.includes("tiktok.com") || low.startsWith("@")) {
      detectedPlatformBadge.textContent = "TikTok";
      detectedPlatformBadge.className = "detected-badge chip-tiktok";
    } else if (low.includes("douyin.com") || low.includes("amemv.com") || low.includes("iesdouyin.com")) {
      detectedPlatformBadge.textContent = "Douyin";
      detectedPlatformBadge.className = "detected-badge chip-douyin";
    } else if (low.includes(".m3u8") || low.includes(".flv") || low.startsWith("rtmp://")) {
      detectedPlatformBadge.textContent = "Stream";
      detectedPlatformBadge.className = "detected-badge chip-direct";
    } else {
      detectedPlatformBadge.className = "detected-badge hidden";
    }
  }

  liveUrlInput.addEventListener("input", () => {
    updatePlatformDetection();
    probeBanner.classList.add("hidden");
  });

  btnClearUrl.addEventListener("click", () => {
    liveUrlInput.value = "";
    updatePlatformDetection();
    probeBanner.classList.add("hidden");
    liveUrlInput.focus();
  });

  // Probe URL
  btnProbe.addEventListener("click", async () => {
    const url = liveUrlInput.value.trim();
    if (!url) {
      showToast("Hãy dán URL live trước khi kiểm tra.", "error");
      liveUrlInput.focus();
      return;
    }

    btnProbe.disabled = true;
    btnProbe.textContent = "Đang kiểm tra...";
    probeBanner.classList.add("hidden");

    try {
      const info = await api("/api/probe", {
        method: "POST",
        body: JSON.stringify({
          url,
          quality: qualitySelect.value,
          cookie: sessionCookieInput.value.trim(),
        }),
      });
      const p = platformLabel(info.platform);
      const qualities = (info.available_qualities || []).join(", ") || info.quality;
      probeBanner.className = "probe-banner";
      probeBanner.innerHTML = `
        <div>
          <span class="chip ${p.cls}" style="margin-right:8px">${p.text}</span>
          <strong>${escapeHtml(info.streamer_name)}</strong> — ${escapeHtml(info.room_title)}
          <div style="font-size:12px;color:#94a0b8;margin-top:3px">
            Đang phát trực tiếp · Nguồn: ${escapeHtml(info.resolver_used)} · Định dạng: ${escapeHtml(info.protocol.toUpperCase())} · Chất lượng: ${escapeHtml(qualities)}
          </div>
        </div>
      `;
    } catch (err) {
      probeBanner.className = "probe-banner error";
      probeBanner.textContent = err.message;
    } finally {
      btnProbe.disabled = false;
      btnProbe.innerHTML = "<span>Kiểm tra</span>";
    }
  });

  // Start recording
  recordForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const url = liveUrlInput.value.trim();
    if (!url) return;

    btnStartRecord.disabled = true;
    try {
      await api("/api/sessions/start", {
        method: "POST",
        body: JSON.stringify({
          url,
          quality: qualitySelect.value,
          custom_name: customNameInput.value.trim(),
          cookie: sessionCookieInput.value.trim(),
        }),
      });
      liveUrlInput.value = "";
      customNameInput.value = "";
      probeBanner.classList.add("hidden");
      updatePlatformDetection();
      showToast("Đã bắt đầu phiên ghi mới!", "success");
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      btnStartRecord.disabled = false;
    }
  });

  // Stop all active sessions
  btnStopAll.addEventListener("click", async () => {
    btnStopAll.disabled = true;
    try {
      await api("/api/sessions/stop-all", { method: "POST" });
      showToast("Đang dừng tất cả các phiên và đóng gói MP4...", "info");
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      setTimeout(() => {
        btnStopAll.disabled = false;
      }, 1000);
    }
  });

  // Open recordings folder
  btnOpenFolder.addEventListener("click", async () => {
    try {
      await api("/api/open-folder", { method: "POST" });
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  // Tabs switching
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.activeTab = btn.dataset.tab;
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
      document.getElementById("tabLibrary").classList.toggle("active", state.activeTab === "library");
      document.getElementById("tabHistory").classList.toggle("active", state.activeTab === "history");
    });
  });

  // Video Modal
  function openVideoModal(filename) {
    const encoded = encodeURIComponent(filename);
    const streamUrl = `/api/recordings/${encoded}`;
    videoModalTitle.textContent = filename;
    videoPlayer.src = streamUrl;
    videoDownloadLink.href = `${streamUrl}?download=1`;
    videoDownloadLink.download = filename;
    videoModal.classList.remove("hidden");
    videoPlayer.play().catch(() => {});
  }

  function closeVideoModal() {
    videoPlayer.pause();
    videoPlayer.removeAttribute("src");
    videoPlayer.load();
    videoModal.classList.add("hidden");
  }

  btnCloseVideoModal.addEventListener("click", closeVideoModal);
  btnCloseVideoModal2.addEventListener("click", closeVideoModal);
  videoModal.addEventListener("click", (e) => {
    if (e.target === videoModal) closeVideoModal();
  });

  // Settings Modal
  async function openSettingsModal() {
    try {
      const cfg = await api("/api/settings");
      settingOutputDir.value = cfg.output_dir || "";
      settingDefaultQuality.value = cfg.default_quality || "best";
      settingTiktokCookie.value = cfg.tiktok_cookie || "";
      settingDouyinCookie.value = cfg.douyin_cookie || "";
      settingProxy.value = cfg.proxy || "";
      settingsModal.classList.remove("hidden");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function closeSettingsModal() {
    settingsModal.classList.add("hidden");
  }

  btnOpenSettings.addEventListener("click", openSettingsModal);
  btnCloseSettingsModal.addEventListener("click", closeSettingsModal);
  btnCancelSettings.addEventListener("click", closeSettingsModal);
  settingsModal.addEventListener("click", (e) => {
    if (e.target === settingsModal) closeSettingsModal();
  });

  settingsForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const res = await api("/api/settings", {
        method: "PUT",
        body: JSON.stringify({
          output_dir: settingOutputDir.value.trim(),
          default_quality: settingDefaultQuality.value,
          tiktok_cookie: settingTiktokCookie.value.trim(),
          douyin_cookie: settingDouyinCookie.value.trim(),
          proxy: settingProxy.value.trim(),
        }),
      });
      qualitySelect.value = res.settings.default_quality || "best";
      savePathHint.textContent = `Thư mục lưu: ${res.settings.output_dir}`;
      closeSettingsModal();
      showToast("Đã lưu cài đặt thành công.", "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  // Event delegation for dynamic cards
  document.addEventListener("click", async (e) => {
    const stopBtn = e.target.closest("[data-action='stop']");
    if (stopBtn) {
      const id = stopBtn.dataset.id;
      stopBtn.disabled = true;
      stopBtn.textContent = "Đang chốt MP4...";
      try {
        await api(`/api/sessions/${id}/stop`, { method: "POST" });
        showToast("Đã gửi lệnh dừng. Đang lưu MP4 an toàn...", "info");
      } catch (err) {
        showToast(err.message, "error");
        stopBtn.disabled = false;
      }
      return;
    }

    const logBtn = e.target.closest("[data-action='toggle-log']");
    if (logBtn) {
      const id = logBtn.dataset.id;
      if (state.openLogs.has(id)) state.openLogs.delete(id);
      else state.openLogs.add(id);
      renderAll();
      return;
    }

    const retryBtn = e.target.closest("[data-action='retry']");
    if (retryBtn) {
      const url = retryBtn.dataset.url;
      const quality = retryBtn.dataset.quality || "best";
      try {
        await api("/api/sessions/start", {
          method: "POST",
          body: JSON.stringify({ url, quality }),
        });
        showToast("Đang kết nối quay lại phiên live...", "info");
      } catch (err) {
        showToast(err.message, "error");
      }
      return;
    }

    const removeSessionBtn = e.target.closest("[data-action='remove-session']");
    if (removeSessionBtn) {
      const id = removeSessionBtn.dataset.id;
      try {
        await api(`/api/sessions/${id}`, { method: "DELETE" });
      } catch (err) {
        showToast(err.message, "error");
      }
      return;
    }

    const playBtn = e.target.closest("[data-action='play-file']");
    if (playBtn) {
      openVideoModal(playBtn.dataset.filename);
      return;
    }

    const deleteFileBtn = e.target.closest("[data-action='delete-file']");
    if (deleteFileBtn) {
      const filename = deleteFileBtn.dataset.filename;
      if (!confirm(`Bạn có chắc muốn xóa vĩnh viễn tệp "${filename}"?`)) return;
      try {
        await api(`/api/recordings/${encodeURIComponent(filename)}`, { method: "DELETE" });
        showToast(`Đã xóa ${filename}`, "info");
      } catch (err) {
        showToast(err.message, "error");
      }
    }
  });

  // Rendering
  function renderActiveSessions(activeSessions) {
    activeCountBadge.textContent = String(activeSessions.length);
    activeCountBadge.classList.toggle("live", activeSessions.length > 0);
    btnStopAll.classList.toggle("hidden", activeSessions.length < 2);

    if (activeSessions.length === 0) {
      activeSessionsGrid.innerHTML = "";
      emptyActiveState.classList.remove("hidden");
      return;
    }

    emptyActiveState.classList.add("hidden");
    activeSessionsGrid.innerHTML = activeSessions
      .map((s) => {
        const p = platformLabel(s.platform);
        const isBusyStopping = s.status === "stopping" || s.status === "finalizing";
        const cardStateCls =
          s.status === "recording"
            ? "is-recording"
            : s.status === "finalizing" || s.status === "stopping"
            ? "is-finalizing"
            : "";
        const proto = (s.extra && s.extra.protocol ? s.extra.protocol.toUpperCase() : "LIVE");
        const bitrateText = s.bitrate_kbps > 0 ? `${Math.round(s.bitrate_kbps)} kbps` : "—";
        const logsVisible = state.openLogs.has(s.id);
        const logsHtml = logsVisible
          ? `<div class="log-drawer">${escapeHtml((s.logs || []).join("\n") || "Chưa có nhật ký.")}</div>`
          : "";

        return `
          <article class="session-card ${cardStateCls}">
            <div class="session-top">
              <div class="session-meta">
                <div class="session-badges">
                  <span class="chip ${p.cls}">${p.text}</span>
                  ${statusBadgeHtml(s.status)}
                </div>
                <h4 class="session-streamer" style="margin-top:8px">${escapeHtml(s.streamer_name)}</h4>
                ${s.room_title ? `<p class="session-title" title="${escapeHtml(s.room_title)}">${escapeHtml(s.room_title)}</p>` : ""}
                <p class="session-url" title="${escapeHtml(s.original_url)}">${escapeHtml(s.original_url)}</p>
              </div>
            </div>

            <div class="telemetry-grid">
              <div class="metric">
                <span class="metric-label">Thời lượng</span>
                <span class="metric-value">${formatDuration(s.duration_seconds)}</span>
              </div>
              <div class="metric">
                <span class="metric-label">Dung lượng</span>
                <span class="metric-value">${formatBytes(s.file_size_bytes)}</span>
              </div>
              <div class="metric">
                <span class="metric-label">Bitrate</span>
                <span class="metric-value">${bitrateText}</span>
              </div>
              <div class="metric">
                <span class="metric-label">Luồng</span>
                <span class="metric-value">${escapeHtml(s.quality || "best")} · ${escapeHtml(proto)}</span>
              </div>
            </div>

            <div class="session-footer">
              <span class="session-filename" title="${escapeHtml(s.output_filename)}">
                ${s.output_filename ? `→ ${escapeHtml(s.output_filename)}` : "Đang chuẩn bị file MP4..."}
              </span>
              <div class="session-actions">
                <button class="btn btn-ghost btn-sm" type="button" data-action="toggle-log" data-id="${escapeHtml(s.id)}">
                  ${logsVisible ? "Ẩn log" : "Xem log"}
                </button>
                <button
                  class="btn btn-stop"
                  type="button"
                  data-action="stop"
                  data-id="${escapeHtml(s.id)}"
                  ${isBusyStopping ? "disabled" : ""}
                >
                  ${
                    s.status === "finalizing"
                      ? "Đang xuất MP4..."
                      : s.status === "stopping"
                      ? "Đang dừng..."
                      : "■ Dừng & Lưu MP4"
                  }
                </button>
              </div>
            </div>
            ${logsHtml}
          </article>
        `;
      })
      .join("");
  }

  function renderRecordings(files) {
    libraryCountBadge.textContent = String(files.length);
    if (files.length === 0) {
      recordingsList.innerHTML = "";
      emptyLibraryState.classList.remove("hidden");
      return;
    }
    emptyLibraryState.classList.add("hidden");
    recordingsList.innerHTML = files
      .map((f) => {
        const enc = encodeURIComponent(f.filename);
        const canPreview = f.extension === "mp4";
        return `
          <div class="file-row">
            <div class="file-info">
              <div class="file-icon">${escapeHtml(f.extension || "mp4")}</div>
              <div class="file-text">
                <div class="file-name">${escapeHtml(f.filename)}</div>
                <div class="file-sub">
                  <span>${formatBytes(f.size_bytes)}</span>
                  <span>Lưu lúc ${formatTimestamp(f.modified_at)}</span>
                </div>
              </div>
            </div>
            <div class="file-actions">
              ${
                canPreview
                  ? `<button class="btn btn-ghost btn-sm" type="button" data-action="play-file" data-filename="${escapeHtml(f.filename)}">▶ Xem</button>`
                  : ""
              }
              <a class="btn btn-ghost btn-sm" href="/api/recordings/${enc}?download=1" download>Tải về</a>
              <button class="btn btn-danger-outline btn-sm" type="button" data-action="delete-file" data-filename="${escapeHtml(f.filename)}">Xóa</button>
            </div>
          </div>
        `;
      })
      .join("");
  }

  function renderHistory(finishedSessions) {
    historyCountBadge.textContent = String(finishedSessions.length);
    if (finishedSessions.length === 0) {
      historyList.innerHTML = "";
      emptyHistoryState.classList.remove("hidden");
      return;
    }
    emptyHistoryState.classList.add("hidden");
    historyList.innerHTML = finishedSessions
      .map((s) => {
        const p = platformLabel(s.platform);
        const logsVisible = state.openLogs.has(s.id);
        const logsHtml = logsVisible
          ? `<div class="log-drawer">${escapeHtml((s.logs || []).join("\n") || "Không có nhật ký.")}</div>`
          : "";
        return `
          <div class="history-row">
            <div class="history-top">
              <div style="min-width:0;flex:1">
                <div class="session-badges">
                  <span class="chip ${p.cls}">${p.text}</span>
                  ${statusBadgeHtml(s.status)}
                  <strong style="margin-left:4px">${escapeHtml(s.streamer_name)}</strong>
                </div>
                <div class="file-sub" style="margin-top:5px">
                  <span>${formatTimestamp(s.ended_at || s.created_at)}</span>
                  ${s.duration_seconds > 0 ? `<span>Thời lượng: ${formatDuration(s.duration_seconds)}</span>` : ""}
                  ${s.file_size_bytes > 0 ? `<span>Dung lượng: ${formatBytes(s.file_size_bytes)}</span>` : ""}
                  ${s.output_filename ? `<span>File: ${escapeHtml(s.output_filename)}</span>` : ""}
                </div>
              </div>
              <div class="file-actions">
                ${
                  s.status === "completed" && s.output_filename && s.output_filename.endsWith(".mp4")
                    ? `<button class="btn btn-ghost btn-sm" type="button" data-action="play-file" data-filename="${escapeHtml(s.output_filename)}">▶ Xem MP4</button>`
                    : ""
                }
                <button
                  class="btn btn-ghost btn-sm"
                  type="button"
                  data-action="retry"
                  data-url="${escapeHtml(s.original_url)}"
                  data-quality="${escapeHtml(s.quality || "best")}"
                >Quay lại</button>
                <button class="btn btn-ghost btn-sm" type="button" data-action="toggle-log" data-id="${escapeHtml(s.id)}">
                  ${logsVisible ? "Ẩn log" : "Log"}
                </button>
                <button class="btn btn-danger-outline btn-sm" type="button" data-action="remove-session" data-id="${escapeHtml(s.id)}">Xóa</button>
              </div>
            </div>
            ${s.error_message ? `<div class="error-box">${escapeHtml(s.error_message)}</div>` : ""}
            ${logsHtml}
          </div>
        `;
      })
      .join("");
  }

  function renderAll() {
    const active = state.sessions.filter((s) => ACTIVE_STATES.has(s.status));
    const finished = state.sessions.filter((s) => !ACTIVE_STATES.has(s.status));
    renderActiveSessions(active);
    renderRecordings(state.recordings);
    renderHistory(finished);
  }

  // WebSocket Realtime Sync
  function setWsBadge(mode, text) {
    wsStatusPill.className = `status-pill ${mode}`;
    wsStatusText.textContent = text;
  }

  function connectWebSocket() {
    if (state.wsRetryTimer) {
      clearTimeout(state.wsRetryTimer);
      state.wsRetryTimer = null;
    }
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws`);
    state.ws = ws;

    ws.onopen = () => {
      setWsBadge("ok", "Realtime sẵn sàng");
    };

    ws.onmessage = (ev) => {
      try {
        const data = JSON.parse(ev.data);
        if (data.type === "state") {
          const prevStatusMap = new Map(state.sessions.map((s) => [s.id, s.status]));
          state.sessions = data.sessions || [];
          state.recordings = data.recordings || [];
          renderAll();

          if (state.hasLoadedOnce) {
            for (const s of state.sessions) {
              const prev = prevStatusMap.get(s.id);
              if (
                s.status === "completed" &&
                prev &&
                ACTIVE_STATES.has(prev) &&
                !state.notifiedIds.has(s.id)
              ) {
                state.notifiedIds.add(s.id);
                showToast(`Đã lưu MP4 an toàn: ${s.output_filename}`, "success");
              } else if (
                s.status === "error" &&
                prev &&
                ACTIVE_STATES.has(prev) &&
                !state.notifiedIds.has(s.id)
              ) {
                state.notifiedIds.add(s.id);
                showToast(`Phiên lỗi: ${s.error_message || "Không thể ghi live"}`, "error");
              }
            }
          }
          state.hasLoadedOnce = true;
        }
      } catch {
        // ignore malformed frames
      }
    };

    ws.onclose = () => {
      setWsBadge("err", "Mất kết nối — đang thử lại...");
      state.wsRetryTimer = setTimeout(connectWebSocket, 2000);
    };

    ws.onerror = () => {
      ws.close();
    };
  }

  // Initial Bootstrap
  async function init() {
    try {
      const health = await api("/api/health");
      if (health.ffmpeg_available) {
        ffmpegStatusPill.className = "status-pill ok";
        ffmpegStatusText.textContent = "FFmpeg sẵn sàng";
      } else {
        ffmpegStatusPill.className = "status-pill err";
        ffmpegStatusText.textContent = "Thiếu FFmpeg";
      }
      if (health.output_dir) {
        savePathHint.textContent = `Thư mục lưu: ${health.output_dir}`;
      }
    } catch {
      ffmpegStatusPill.className = "status-pill err";
      ffmpegStatusText.textContent = "Server offline";
    }

    try {
      const cfg = await api("/api/settings");
      if (cfg.default_quality) {
        qualitySelect.value = cfg.default_quality;
      }
    } catch {
      // ignore
    }

    connectWebSocket();
  }

  init();
})();
