/* Shared helpers for QueueFlow pages. */

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function fmtDuration(seconds) {
  seconds = Math.max(0, Math.round(Number(seconds) || 0));
  if (seconds < 60) return `${seconds}s`;
  const m = Math.floor(seconds / 60);
  if (m < 60) {
    const s = seconds % 60;
    return s ? `${m}m ${s}s` : `${m}m`;
  }
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

function fmtClock(secondsRemaining) {
  const s = Math.max(0, Math.round(Number(secondsRemaining) || 0));
  const m = Math.floor(s / 60);
  return `${String(m).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
}

function fmtTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function toast(message, kind = "info") {
  const host = document.getElementById("toasts");
  if (!host) return;
  const el = document.createElement("div");
  el.className = `toast toast-${kind}`;
  el.textContent = message;
  host.appendChild(el);
  setTimeout(() => el.classList.add("toast-out"), 7000);
  setTimeout(() => el.remove(), 7600);
}

/* Subscribe to a Server-Sent Events endpoint.
 * onPayload receives parsed JSON. Reconnects automatically via the browser.
 */
function connectStream(url, onPayload, onStatus) {
  let source = null;
  let wasDown = false;

  function open() {
    source = new EventSource(url);
    source.onopen = () => {
      if (onStatus) onStatus(true);
      if (wasDown) { toast("Live updates reconnected.", "info"); wasDown = false; }
    };
    source.onmessage = (event) => {
      try { onPayload(JSON.parse(event.data)); } catch (e) { console.error(e); }
    };
    source.onerror = () => {
      if (onStatus) onStatus(false);
      if (source.readyState === EventSource.CLOSED) {
        wasDown = true;
        source.close();
        setTimeout(open, 4000);
      }
    };
  }
  open();
  return { close: () => source && source.close() };
}

/* Re-render a "time ago"-style label every second without a server round trip. */
function everySecond(fn) {
  fn();
  setInterval(fn, 1000);
}

/* ---------------------------------------------------------------------------
 * Cookie-free session fallback.
 * Some embedding contexts (sandboxed preview iframes) block cookies entirely.
 * When the server authed us via a signed token in the URL, it exposes it as
 * window.QF_SESSION_TOKEN; we then append it to same-origin links and forms so
 * navigation keeps working. No-op when cookies work normally.
 * ------------------------------------------------------------------------- */
(function () {
  const token = window.QF_SESSION_TOKEN;
  const csrfToken = window.QF_CSRF_TOKEN;

  function withToken(url) {
    if (!token || !url || url.startsWith("#") || url.startsWith("mailto:")) return url;
    if (/^(https?:)?\/\//.test(url) && url.indexOf(window.location.host) === -1) return url;
    const parsed = new URL(url, window.location.href);
    if (parsed.searchParams.has("s")) return url;
    parsed.searchParams.set("s", token);
    return url.startsWith("/") ? parsed.pathname + parsed.search + parsed.hash : parsed.href;
  }

  if (token) {
    document.querySelectorAll("a[href]").forEach((a) => {
      const href = a.getAttribute("href");
      if (href && href.startsWith("/")) a.setAttribute("href", withToken(href));
    });
  }

  document.querySelectorAll("form").forEach((form) => {
    const action = form.getAttribute("action") || "";
    if (token && action.startsWith("/")) form.setAttribute("action", withToken(action));
    if (csrfToken && form.method.toLowerCase() === "post" && !form.querySelector("input[name='csrf_token']")) {
      const hidden = document.createElement("input");
      hidden.type = "hidden";
      hidden.name = "csrf_token";
      hidden.value = csrfToken;
      form.appendChild(hidden);
    }
  });

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (csrfToken && form instanceof HTMLFormElement && form.method.toLowerCase() === "post" &&
        !form.querySelector("input[name='csrf_token']")) {
      const hidden = document.createElement("input");
      hidden.type = "hidden";
      hidden.name = "csrf_token";
      hidden.value = csrfToken;
      form.appendChild(hidden);
    }
  }, true);

  // Live streams opened by page scripts need the token too.
  if (token) {
    const nativeEventSource = window.EventSource;
    window.EventSource = function (url, config) {
      return new nativeEventSource(withToken(url), config);
    };
    window.EventSource.prototype = nativeEventSource.prototype;
    window.QF_SESSION_TOKEN_APPEND = withToken;
  }
})();


/* Close the header profile dropdown when clicking elsewhere or pressing Esc. */
(function () {
  document.addEventListener("click", (event) => {
    document.querySelectorAll("details.profile-menu[open]").forEach((menu) => {
      if (!menu.contains(event.target)) menu.removeAttribute("open");
    });
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      document.querySelectorAll("details.profile-menu[open]").forEach((menu) => {
        menu.removeAttribute("open");
      });
    }
  });
})();
