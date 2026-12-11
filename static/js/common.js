window.AMBULINK = (function () {
  let socket = null;
  const listeners = {};

  async function api(url, options = {}) {
    const cfg = {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    };
    if (cfg.body && typeof cfg.body !== "string") {
      cfg.body = JSON.stringify(cfg.body);
    }
    const resp = await fetch(url, cfg);
    const data = await resp.json().catch(() => ({ ok: false, error: "Invalid server response" }));
    if (!resp.ok || data.ok === false) {
      throw new Error(data.error || `Request failed (${resp.status})`);
    }
    return data;
  }

  function showToast(title, message, severity = "INFO") {
    const container = document.getElementById("ambulink-toast-container");
    if (!container) return;
    const accentMap = {
      CRITICAL: "#dc2626",
      WARNING: "#d97706",
      SUCCESS: "#059669",
      INFO: "#2563eb",
    };
    const accent = accentMap[severity] || accentMap.INFO;
    const el = document.createElement("div");
    el.className = "toast show mb-2 shadow-sm";
    el.style.cssText = `background: #ffffff; color: #0f172a; border: 1px solid #e2e8f0; border-left: 3px solid ${accent}; border-radius: 8px;`;
    el.setAttribute("role", "alert");
    el.innerHTML = `
      <div class="toast-header bg-transparent border-0 pb-1">
        <strong class="me-auto small text-dark">${escapeHtml(title)}</strong>
        <small class="text-muted">Live</small>
        <button type="button" class="btn-close btn-sm ms-2" onclick="this.closest('.toast').remove()"></button>
      </div>
      <div class="toast-body pt-0 small text-secondary">${escapeHtml(message)}</div>
    `;
    container.prepend(el);
    setTimeout(() => {
      if (el.parentNode) el.remove();
    }, 6500);
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatEta(seconds) {
    if (seconds === null || seconds === undefined) return "—";
    const s = Math.max(0, Math.round(Number(seconds)));
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    const rem = s % 60;
    return `${m}m ${rem}s`;
  }

  function signalBadge(state) {
    const st = state || "NORMAL";
    return `<span class="signal-lamp sig-${escapeHtml(st)}">${escapeHtml(st)}</span>`;
  }

  function congestionBadge(level) {
    const lv = level || "LOW";
    return `<span class="badge cong-${escapeHtml(lv)}">${escapeHtml(lv)}</span>`;
  }

  function initSocket(joinInfo = {}) {
    if (typeof io === "undefined") return null;
    if (!socket) {
      socket = io();
      socket.on("connect", () => {
        const badge = document.getElementById("ws-status-badge");
        if (badge) {
          badge.className = "badge rounded-pill bg-success-subtle text-success border border-success-subtle";
          badge.innerHTML = '<i class="bi bi-broadcast me-1"></i> Live Socket.IO';
        }
        socket.emit("join_dashboard", joinInfo);
      });
      socket.on("disconnect", () => {
        const badge = document.getElementById("ws-status-badge");
        if (badge) {
          badge.className = "badge rounded-pill bg-secondary-subtle text-secondary border";
          badge.innerHTML = '<i class="bi bi-wifi-off me-1"></i> Reconnecting';
        }
      });
      socket.on("notification", (data) => {
        showToast(data.title || "AMBULINK Update", data.message || "", data.severity || "INFO");
        emitLocal("notification", data);
      });
      ["corridor_created", "corridor_update", "corridor_closed", "junction_update", "ambulance_location", "hospital_notification", "hospital_eta_update"].forEach((ev) => {
        socket.on(ev, (payload) => emitLocal(ev, payload));
      });
    }
    return socket;
  }

  function on(event, handler) {
    listeners[event] = listeners[event] || [];
    listeners[event].push(handler);
  }

  function emitLocal(event, payload) {
    (listeners[event] || []).forEach((fn) => {
      try { fn(payload); } catch (e) { console.error(e); }
    });
  }

  return {
    api,
    showToast,
    escapeHtml,
    formatEta,
    signalBadge,
    congestionBadge,
    initSocket,
    on,
  };
})();
