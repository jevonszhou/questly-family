/* The document is the only draft store. Never persist credentials, records or a write queue. */
(() => {
  "use strict";
  const body = document.body;
  const scope = body.dataset.pageScope;
  let channel;
  try {
    channel = new BroadcastChannel("questly-session");
    // A hint only. No claims about identity are accepted from another tab.
    channel.postMessage("check");
  } catch { /* Embedded clients also verify on foreground entry. */ }
  if (!scope || !window.fetch) return;
  const panel = document.querySelector("[data-connection]");
  const retry = panel.querySelector("[data-connection-retry]");
  const notice = document.querySelector("[data-new-records]");
  const main = document.querySelector("main.page");
  const root = document.documentElement;
  const label = document.title;
  let revision, operation, dirty = false, leaving = false, paused = false;
  let dialogs = [];
  let generation = 0;
  let title = label;
  const originPage = () => location.pathname + location.search + location.hash;

  function pause(offline) {
    if (!paused) {
      title = document.title;
      dialogs = Array.from(document.querySelectorAll("dialog[open]"));
      dialogs.forEach(dialog => dialog.close());
    }
    paused = true;
    root.classList.add("questly-paused");
    document.title = "Questly · 核对连接";
    panel.hidden = false;
    retry.hidden = !offline;
    panel.querySelector("[data-connection-title]").textContent =
      offline ? "暂时无法连接家庭服务器" : "正在核对当前成员…";
    panel.querySelector("[data-connection-text]").textContent = offline
      ? "已暂停提交。未提交的内容仅保留在当前页面。重新连接后请先核对记录。"
      : "连接恢复后再继续操作。";
  }

  function leave(url) {
    leaving = true;
    pause(false);
    location.replace(url);
  }

  function showCounts(state) {
    for (const key of ["approvals", "unread"]) {
      for (const badge of document.querySelectorAll("[data-navigation-" + key + "]")) {
        badge.textContent = String(state[key]);
        badge.hidden = state[key] === 0;
        badge.closest(".bell")?.classList.toggle("has-new", state[key] > 0);
      }
    }
    for (const amount of document.querySelectorAll("[data-navigation-points]")) {
      if (Number.isInteger(state.points)) {
        amount.dataset.count = String(state.points);
        amount.textContent = String(state.points);
      }
    }
    body.dataset.countApprovals = String(state.approvals);
    body.dataset.countUnread = String(state.unread);
    body.dataset.walletPoints = state.points == null ? "" : String(state.points);
  }

  function cancelCheck() {
    generation++;
    operation?.abort();
    operation = null;
  }

  function offline() {
    cancelCheck();
    pause(true);
  }

  async function verify() {
    if (leaving || document.hidden || operation) return;
    if (!navigator.onLine) return offline();
    const id = ++generation;
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    operation = controller;
    const timer = setTimeout(() => { if (id === generation) offline(); }, 9000);
    try {
      const response = await fetch("/session/status", {
        headers: { "X-Questly-Scope": scope }, credentials: "same-origin", cache: "no-store",
        redirect: "manual", signal: controller?.signal
      });
      if (id !== generation) return;
      if ([401,403,409].includes(response.status) || response.type === "opaqueredirect") return leave("/");
      if (!response.ok) throw Error();
      const state = await response.json();
      if (id !== generation || document.hidden) return;
      if (!Number.isInteger(state.approvals) || !Number.isInteger(state.unread) ||
          typeof state.revision !== "string") throw Error();
      const changed = (revision !== undefined && revision !== state.revision) ||
        Number(body.dataset.countApprovals) !== state.approvals ||
        Number(body.dataset.countUnread) !== state.unread ||
        (state.points !== null && Number(body.dataset.walletPoints) !== state.points);
      revision = state.revision;
      showCounts(state);
      if (paused) {
        document.title = title;
        dialogs.forEach(dialog => { if (dialog.isConnected && !dialog.open) dialog.showModal(); });
        dialogs = [];
      }
      paused = false;
      root.classList.remove("questly-paused");
      panel.hidden = true;
      if (changed) {
        if (!dirty && !main.querySelector("dialog[open],details[open],:focus") &&
            !main.hasAttribute("aria-busy") && !document.querySelector("[data-navigation-retry]:not([hidden])")) {
          return leave(originPage());
        }
        notice.hidden = false;
      }
    } catch {
      if (id === generation) offline();
    } finally {
      clearTimeout(timer);
      if (id === generation) operation = null;
    }
  }
  function resume() {
    cancelCheck();
    if (!document.hidden) verify();
  }

  document.addEventListener("input", event => {
    if (main.contains(event.target)) dirty = true;
  });
  document.addEventListener("questly:content", event => {
    dirty = false;
    notice.hidden = true;
    revision = undefined;
    if (event.detail?.nav) showCounts(event.detail.nav);
    resume();
  });
  // Run before opt-in form interception. Reconnection only performs a GET.
  document.addEventListener("submit", event => {
    if (paused || !navigator.onLine || leaving) {
      event.preventDefault();
      event.stopImmediatePropagation();
      if (!navigator.onLine) offline();
    }
  }, true);
  notice.querySelector("button").onclick = () => {
    if (!dirty || confirm("刷新后会清除尚未提交的内容。确认刷新？")) leave(originPage());
  };
  retry.onclick = resume;
  window.addEventListener("offline", offline);
  window.addEventListener("online", resume);
  window.addEventListener("focus", verify);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      cancelCheck();
      pause(false);
    } else resume();
  });
  window.addEventListener("pagehide", () => {
    cancelCheck();
    pause(false);
  });
  window.addEventListener("pageshow", event => {
    if (event.persisted) {
      leaving = false;
      resume();
    }
  });
  if (channel) channel.onmessage = () => {
    if (document.hidden || leaving) return;
    pause(false);
    resume();
  };
  setInterval(() => {
    if (!document.hidden && !main.hasAttribute("aria-busy")) verify();
  }, 30000);
  if (document.hidden) pause(false);
  else verify();
})();
