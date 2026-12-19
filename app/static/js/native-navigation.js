// Loaded only for named pilot families. This port carries menu keys, never URLs or credentials.
window.initQuestlyDock = function (role, select) {
  const root = document.documentElement;
  const dock = document.querySelector("nav.preview-bottom");
  if (!dock || !root.hasAttribute("data-questly-harmony") || window !== window.top ||
      location.protocol !== "https:" || !["parent", "kid"].includes(role)) return;
  const keys = ["home", "tasks", role === "parent" ? "pending" : "wallet", "gift", "menu"];
  const buttons = Array.from(dock.children);
  if (buttons.length !== keys.length || buttons.some((node, i) => i === 4
    ? !node.matches("button[data-preview-menu]") : node.dataset.previewKey !== keys[i] ||
      !node.dataset.partialLink || node.origin !== location.origin)) return;
  const selected = () => dock.querySelector("a.is-active")?.dataset.previewKey || "menu";
  // Only a server-rendered parent dashboard may hand off its content area.
  const main = document.querySelector("main[data-partial-scope]");
  const marker = () => role === "parent" && selected() === "home" &&
    main?.querySelector("[data-home-binding]");
  let covered = false;
  function uncover() {
    if (!covered) return;
    covered = false;
    main.style.removeProperty("visibility");
    main.inert = false;
    delete root.dataset.nativeHome;
  }
  function overview(action, child, binding) {
    if (action === "release") return uncover();
    const node = marker();
    if (!node || node.dataset.homeBinding !== binding || document.hidden) return;
    if (action === "recheck") {
      main.replaceChildren();
      uncover();
      location.replace(location.href);
      return;
    }
    if (blocked()) return;
    if (action === "cover") {
      if (child !== node.dataset.homeChild || main.matches('[aria-busy="true"]')) return;
      covered = true;
      main.style.visibility = "hidden";
      main.inert = true;
      root.dataset.nativeHome = "1";
      return;
    }
    if (!covered) return;
    let target;
    if (action === "child") {
      target = [...main.querySelectorAll("#preview-child-options a.pick")]
        .find(link => new URL(link.href).searchParams.get("kid") === child);
    } else if (action === "add" || action === "deduct") {
      target = main.querySelector('[data-preview-dialog="preview-points-' + action + '"]');
    } else if (action === "pet") target = main.querySelector(".hero a.petpill");
    else if (["tasks", "gift", "pending", "review", "family"].includes(action)) {
      target = node.querySelector('[data-home-route="' + action + '"]');
    }
    uncover();
    if (!target || (target.href && target.origin !== location.origin)) return;
    target.click();
    sync();
  }
  const blocked = () => !!document.querySelector('dialog[open], [data-preview-dropdown][aria-expanded=true], .data-columns[open], .history-dates[open]') ||
    document.body.classList.contains("open") || document.activeElement?.matches("input,textarea,select,[contenteditable=true]");
  const geometry = () => {
    const rect = dock.getBoundingClientRect();
    const data = { gap: Math.round(innerHeight - rect.bottom), width: Math.round(rect.width),
      blocked: !!blocked(), inner: !!history.state?.questlyInner };
    const node = marker();
    const header = document.querySelector(".preview-header");
    const flow = main?.querySelector("[data-flow]");
    if (flow && header && !document.hidden && !data.blocked && !main.querySelector(":scope > .flashes")) {
      data.flow = flow.dataset.flow;
      data.binding = flow.dataset.binding;
      data.kid = flow.dataset.kid;
      data.top = Math.round(header.getBoundingClientRect().bottom);
    }
    if (node && header && !document.hidden && !data.blocked && !main.querySelector(":scope > .flashes")) {
      data.home = node.dataset.homeBinding;
      data.child = node.dataset.homeChild;
      data.days = Number(node.dataset.homeDays);
      data.top = Math.round(header.getBoundingClientRect().bottom);
    } else if (!data.flow || data.flow === "adjust") uncover();
    return data;
  };
  let port, timer, watchdog, lastBeat, serial = 0, ready = false;
  let lastGeometry = "";
  const navigation = performance.getEntriesByType("navigation")[0];
  // On a cold document no click exists. Keep its timing separate from tab reads.
  if (navigation) window.addEventListener("load", () => {
    console.info("Questly document", { headers:Math.round(navigation.responseStart),
      interactive:Math.round(navigation.domInteractive) });
  }, { once:true });
  const observer = new MutationObserver(sync);
  function send(type, data = {}) {
    try { port?.postMessage(JSON.stringify({ v: 1, type, ...data })); }
    catch { reset(false); }
  }
  function reset(notify = true) {
    uncover();
    if (notify && port) send("close");
    clearTimeout(timer);
    clearInterval(watchdog);
    observer.disconnect();
    port?.close();
    port = null;
    ready = false;
    serial = 0;
    lastGeometry = "";
    delete root.dataset.nativeDock;
    dock.style.removeProperty("visibility");
    dock.inert = false;
  }
  function sync() {
    if (!ready) return;
    const data = geometry();
    if (!data.width || data.gap < 0 || data.gap > 100) return reset();
    const next = JSON.stringify(data);
    if (lastGeometry !== next) {
      lastGeometry = next;
      send("layout", data);
    }
  }
  function offer(event) {
    if (!event.isTrusted || event.data !== "questly-nav-v1" || event.ports.length !== 1 ||
        (event.source && (event.source !== window || event.origin !== location.origin)) ||
        (!event.source && event.origin && event.origin !== "null" && event.origin !== location.origin)) return;
    const data = geometry();
    if (!data.width || data.gap < 0 || data.gap > 100) return;
    reset();
    const channel = port = event.ports[0];
    channel.onmessageerror = () => { if (port === channel) reset(); };
    channel.onmessage = event => {
      if (port !== channel || typeof event.data !== "string" || event.data.length > 384) return;
      let msg;
      try { msg = JSON.parse(event.data); } catch { return reset(); }
      if (msg?.v !== 1 || msg.type === "close") return reset(false);
      if (msg.type === "accept" && msg.cap === "dock" && !ready) {
        clearTimeout(timer);
        ready = true;
        lastBeat = Date.now();
        dock.inert = true;
        dock.style.visibility = "hidden";
        root.dataset.nativeDock = "1";
        observer.observe(document.body, { attributes:true, subtree:true, childList:true,
          attributeFilter:["open","aria-expanded","class"] });
        send("active", { key:selected(), ...geometry() });
        watchdog = setInterval(() => {
          if (!document.hidden && Date.now() - lastBeat > 6500) reset();
        }, 2000);
        return;
      }
      if (!ready) return reset();
      if (msg.type === "flow") {
        const flow = main?.querySelector("[data-flow]");
        if (msg.action === "release") return uncover();
        if (!flow || flow.dataset.binding !== msg.home || document.hidden) return;
        if (flow.dataset.flow === "news" && ["seen", "unread"].includes(msg.action)) {
          const dot = document.querySelector("[data-navigation-unread]");
          if (dot) {
            dot.hidden = msg.action === "seen";
            dot.closest(".bell")?.classList.toggle("has-new", !dot.hidden);
          }
        } else if (msg.action === "cover" && !blocked()) {
          covered = true;
          main.style.visibility = "hidden";
          main.inert = true;
        } else if (msg.action === "recheck" || msg.action === "web") {
          main.replaceChildren();
          uncover();
          const url = new URL(location.href);
          // Revalidate on a server-rendered page, without re-entering a failing native flow.
          url.searchParams.set("view", "web");
          location.replace(url.href);
        }
        return;
      }
      if (msg.type === "overview") {
        overview(msg.action, msg.child, msg.home);
        return;
      }
      if (msg.type === "ping") {
        lastBeat = Date.now();
        send("pong");
        return;
      }
      if (!["pick","refresh"].includes(msg.type) || !Number.isSafeInteger(msg.id) || msg.id <= serial ||
          (msg.type === "pick" && !keys.includes(msg.key))) return;
      serial = msg.id;
      if (blocked() || document.hidden) return result(msg, "cancel");
      send("reading", {id:msg.id, ...geometry()});
      select(msg, buttons[keys.indexOf(msg.key)]);
    };
    timer = setTimeout(reset, 1800);
    send("hello", { role, cap:"dock", key:selected(), english:root.lang.startsWith("en"), ...data });
  }
  function result(intent, state, timing = {}) {
    if (!ready || (intent && intent.id !== serial)) return;
    // commit() already installed this DOM. Its MutationObserver runs next.
    // Advertise the child once so the reader does not cancel and repeat /session.
    const data = geometry();
    lastGeometry = JSON.stringify(data);
    send(state, { id:intent?.id || 0, key:selected(), ...data, ...timing });
  }
  window.addEventListener("message", offer);
  window.addEventListener("pagehide", () => reset());
  window.addEventListener("resize", sync);
  document.addEventListener("visibilitychange", () => { lastBeat = Date.now(); sync(); });
  for (const name of ["focusin","focusout"]) document.addEventListener(name, () => requestAnimationFrame(sync));
  return { result, reset, get active() { return ready; }, get key() { return selected(); } };
};
