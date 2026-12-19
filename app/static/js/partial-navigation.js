/* Same-document navigation and opt-in forms for the family pages. */
(function () {
  "use strict";

  const main = document.querySelector("main[data-partial-scope], main[data-period-scope]");
  if (!main || !window.fetch || !window.AbortController || !history.pushState) return;

  const schema = "main-v1";
  const formSchema = "form-v1";
  const shell = main.dataset.partialShell;
  const links = Array.from(document.querySelectorAll(":is(.topbar, .tabbar, .preview-nav, .preview-bottom, .preview-header) a[data-partial-link]"));
  const previewLinks = document.querySelectorAll("nav [data-preview-key]");
  const routes = new Map();
  function indexRoutes() {
    routes.clear();
    if (shell === "ops") routes.set(location.pathname, "ops.home");
    for (const link of links) routes.set(new URL(link.href).pathname, link.dataset.partialLink);
    // The shell lists one child's URLs. Register the other members' server-rendered
    // destinations so the same endpoint can be visited without a document reload.
    for (const link of main.querySelectorAll("#preview-child-options a[data-partial-link]")) {
      if (links.some(item => item.dataset.partialLink === link.dataset.partialLink)) {
        routes.set(new URL(link.href).pathname, link.dataset.partialLink);
      }
    }
  }
  indexRoutes();
  const routeFor = path => routes.get(path);
  const status = document.querySelector("[data-navigation-status]");
  const cancel = document.querySelector("[data-navigation-cancel]");
  const retry = document.querySelector("[data-navigation-retry]");
  const approvals = document.querySelector("[data-navigation-approvals]");
  const unread = document.querySelector("[data-navigation-unread]");
  const points = document.querySelector("[data-navigation-points]");
  const menu = document.querySelector("[data-nav-toggle]");
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const positions = new Map();
  let entryNumber = 0;
  let entry = newEntry();
  let current = new URL(location.href);
  let pending;
  let animation;
  let failedUrl;
  let failedRefresh;
  let submitting = false;
  let needsRefresh = false;
  let edited = false;
  let editedDialog = null;
  let away = false;
  let walletRequest;

  // A period picker is also available when page navigation is disabled.
  document.addEventListener("submit", event => {
    const form = event.target;
    if (event.defaultPrevented || !main.contains(form) || !form.matches("form[data-wallet-period]")) return;
    const url = new URL(form.getAttribute("action"), location.href);
    if (url.origin !== location.origin || url.pathname !== current.pathname || form.method !== "get") return;
    event.preventDefault();
    cancelRead();
    if (pending || submitting || needsRefresh) {
      form.elements.days.value = current.searchParams.get("days") === "30" ? "30" : "7";
      return;
    }
    url.search = new URLSearchParams(new FormData(form));
    updateWallet(form, url);
  }, true);
  window.addEventListener("pagehide", cancelWalletRequest);
  if (!main.dataset.partialScope) return;

  function newEntry() {
    return String(performance.timeOrigin) + ":" + ++entryNumber;
  }

  history.replaceState({ ...history.state, questlyEntry: entry }, "");
  history.scrollRestoration = "manual";

  // Keep view preferences in memory for this document and member only.
  const visits = new Map();
  const dock = window.initQuestlyDock?.(shell, chooseMenu);
  let failedMenu = null;
  function mayLeave() {
    return !edited || window.confirm(document.documentElement.lang.startsWith("en")
      ? "Discard your unsaved changes?" : "有尚未保存的修改，确定放弃吗？");
  }
  function rememberMenu() {
    if (!dock?.active || dock.key === "menu") return;
    const anchor = document.querySelector('.preview-bottom a.is-active');
    if (!anchor || current.pathname !== anchor.pathname) return;
    visits.set(dock.key, { anchor:anchor.href, url:current.href, x:window.scrollX, y:window.scrollY });
  }
  function chooseMenu(intent, button) {
    if (submitting || needsRefresh || (pending && !pending.cancellable)) return dock.result(intent, "cancel");
    if (intent.type === "refresh") {
      if (pending || edited || walletRequest) return dock.result(intent, "cancel");
      return navigate(current, null, { refresh:true, intent });
    }
    if (failedMenu) {
      failedMenu = failedUrl = null;
      setStatus("");
    }
    if (intent.key === "menu") {
      cancelRead();
      button.click();
      return dock.result(intent, "cancel");
    }
    if (intent.key === dock.key) {
      cancelRead();
      return dock.result(intent, "cancel");
    }
    if (!intent.back && !mayLeave()) return dock.result(intent, "cancel");
    const prior = visits.get(intent.key);
    const restore = prior?.anchor === button.href ? prior : null;
    const target = new URL(restore?.url || button.href);
    if (target.origin !== location.origin || routeFor(target.pathname) !== button.dataset.partialLink)
      return dock.result(intent, "cancel");
    navigate(target, null, { intent, restore });
  }
  window.addEventListener("questly:before-back", event => {
    if (submitting || needsRefresh || pending || !mayLeave()) {
      event.preventDefault();
      cancelRead();
    }
  });

  function rememberPosition() {
    positions.set(entry, { x: window.scrollX, y: window.scrollY, focus: document.activeElement?.id });
    if (positions.size > 100) positions.delete(positions.keys().next().value);
  }

  function showBadge(element, count) {
    if (!element) return;
    element.textContent = String(count);
    element.hidden = count === 0;
  }

  function sameView(url) {
    if (!main.classList.contains("body")) return false;
    const page = routeFor(url.pathname);
    return page && page === routeFor(current.pathname)
      && url.searchParams.get("tab") === current.searchParams.get("tab")
      && url.searchParams.get("section") === current.searchParams.get("section");
  }

  // Reuse stable nodes on the same screen. Keep POST forms atomic: a changed
  // child, quote or token must never be combined with an old form's live inputs.
  function patchChildren(parent, source) {
    const nodes = root => Array.from(root.childNodes).filter(n => n.nodeType === 1 || n.textContent.trim());
    const before = nodes(parent);
    const after = nodes(source);
    const matches = (a, b) => a && b && a.nodeName === b.nodeName && a.id === b.id
      && a.getAttribute?.("name") === b.getAttribute?.("name");
    let i = 0;
    for (let j = 0; j < after.length; j++) {
      const next = after[j];
      if (!matches(before[i], next) && matches(before[i + 1], next)) before[i++].remove();
      const node = before[i];
      if (!matches(node, next)) {
        parent.insertBefore(next, node || null);
        continue;
      }
      i++;
      // Template contents (including quote tokens) are outside childNodes.
      if (node.nodeName === "TEMPLATE") {
        node.replaceWith(next);
        continue;
      }
      if (node.isEqualNode(next) && !node.querySelector?.("template[data-checkout]")) continue;
      if (node.nodeType === 3) {
        node.data = next.data;
      } else if (node.matches("dialog, form[method=post], svg, .plot, tbody")) {
        node.replaceWith(next);
      } else {
        for (const attr of Array.from(node.attributes)) {
          if (node.localName === "details" && attr.name === "open") continue;
          if (!next.hasAttribute(attr.name)) node.removeAttribute(attr.name);
        }
        for (const attr of next.attributes) {
          if (node.getAttribute(attr.name) !== attr.value) node.setAttribute(attr.name, attr.value);
        }
        patchChildren(node, next);
      }
    }
    for (; i < before.length; i++) before[i].remove();
  }

  function updateContent(html) {
    const template = document.createElement("template");
    template.innerHTML = html;
    // Flashes are optional siblings before the page, not part of the page layout.
    main.querySelector(":scope > .flashes")?.remove();
    const flashes = template.content.querySelector(".flashes");
    flashes?.remove();
    patchChildren(main, template.content);
    if (flashes) main.prepend(flashes);
    // Default values came from the server. Sync live controls on history traversal too.
    for (const form of main.querySelectorAll("form[data-preview-get]")) form.reset();
  }

  function commit(payload, url, restoredEntry, refresh, background, local, read) {
    if (dock?.active && !payload.nativeNav) dock.reset();
    if (!refresh) rememberMenu();
    if (restoredEntry) {
      entry = restoredEntry;
    } else if (!refresh) {
      entry = newEntry();
      // Filters belong to this tab. Web detail screens keep their own entry
      // above the native stack, including pages opened via the More drawer.
      if (dock?.active && (local || (read.intent && dock.key !== "menu" && !history.state?.questlyInner))) {
        history.replaceState({ questlyEntry:entry, questlyInner:!!history.state?.questlyInner }, "", url);
      } else {
        history.pushState({ questlyEntry: entry, questlyInner: !!dock?.active }, "", url);
      }
    }
    current = url;
    needsRefresh = false;
    edited = false;
    if (local) updateContent(payload.mainHtml);
    else main.innerHTML = payload.mainHtml;
    if (document.title !== payload.title) document.title = payload.title;
    const heading = document.querySelector("[data-preview-heading]");
    if (heading && payload.nav.heading && heading.textContent !== payload.nav.heading) heading.textContent = payload.nav.heading;
    for (const link of links) {
      if (!link.closest("nav")) continue;
      const selected = link.dataset.previewKey
        ? link.dataset.previewKey === payload.nav.previewKey
        : link.dataset.partialLink === payload.nav.page;
      link.classList.toggle("is-active", selected);
      if (link.dataset.previewKey) {
        link.classList.toggle(link.closest(".preview-bottom") ? "green" : "chosen", selected);
      }
      if (selected) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
    if (previewLinks.length && payload.nav.previewLinks) {
      const nextLinks = new Map(payload.nav.previewLinks.map(item => [item.key, item.url]));
      for (const link of previewLinks) {
        const href = nextLinks.get(link.dataset.previewKey);
        if (href && href !== link.getAttribute("href")) link.href = href;
      }
      if (shell === "parent" && nextLinks.has("home")) {
        const kid = new URL(nextLinks.get("home"), location.origin).searchParams.get("kid");
        for (const link of links) {
          if (!link.closest(".preview-header")) continue;
          const target = new URL(link.href);
          if (kid) target.searchParams.set("kid", kid);
          else target.searchParams.delete("kid");
          if (link.href !== target.href) link.href = target.href;
        }
      }
      indexRoutes();
    }
    showBadge(approvals, payload.nav.approvals);
    showBadge(unread, payload.nav.unread);
    unread?.closest(".bell")?.classList.toggle("has-new", payload.nav.unread > 0);
    const approvalDot = document.querySelector("[data-preview-approval-dot]");
    if (approvalDot) approvalDot.hidden = payload.nav.approvals === 0;
    if (points && points.dataset.count !== String(payload.nav.points)) {
      points.dataset.count = String(payload.nav.points);
      points.textContent = points.dataset.count;
    }
    if (menu?.getAttribute("aria-expanded") === "true") menu.click();
    main.dispatchEvent(new CustomEvent("questly:content", {
      bubbles: true, detail: { celebrate: payload.celebrate }
    }));

    // Don't move focus or jump back to an earlier scroll offset during an idle refresh.
    if (background || (local && !restoredEntry)) return;
    const position = read.restore || positions.get(entry);
    const focus = (position?.focus && document.getElementById(position.focus))
      || main.querySelector(".section__head--page h2")
      || main.querySelector("h2") || main;
    if (focus.tabIndex < 0) focus.tabIndex = -1;
    focus.focus({ preventScroll: true });
    window.scrollTo(position?.x || 0, position?.y || 0);
  }

  function fullNavigation(url, restoredEntry) {
    if (restoredEntry) location.replace(url.href);
    else location.assign(url.href);
  }

  const notices = status.closest(".notice-stack");
  let nativeActive = false;
  function setStatus(message, failed = false, reading = false) {
    const panel = status.parentElement;
    const loading = !!message && !failed;
    let native = false;
    try {
      // Only writes need the modal bridge. Older clients only have setLoading.
      const bridge = window.QuestlyLoader;
      if ((nativeActive || (submitting && loading)) && !reading && bridge?.setLoading) {
        if (bridge.setSubmitting) bridge.setSubmitting(loading);
        else bridge.setLoading(loading);
        nativeActive = loading;
        native = true;
      }
    } catch { /* The embedded view may have detached. Use the web indicator. */ }
    // Avoid the fixed toast stack's transform and overflow clipping the centered loader.
    if (loading && !native) document.body.append(panel);
    else if (notices && panel.parentElement !== notices) notices.prepend(panel);
    panel.hidden = !message || (loading && native);
    panel.classList.toggle("flash--error", failed);
    panel.classList.toggle("flash--info", !failed);
    status.textContent = message;
    panel.classList.toggle("is-reading", reading);
    cancel.hidden = !reading;
    retry.hidden = !failed;
  }

  function showFailure(url, refresh) {
    failedUrl = url;
    failedRefresh = refresh;
    retry.textContent = refresh ? retry.dataset.refresh : retry.dataset.retry;
    setStatus(needsRefresh ? status.dataset.refreshError : status.dataset.error, true);
  }

  function accessRedirect(response, payload, expectedSchema) {
    if (![401, 403].includes(response.status) || payload?.schema !== expectedSchema
        || typeof payload.location !== "string") return false;
    const destination = new URL(payload.location, location.origin);
    if (destination.origin !== location.origin) return false;
    location.replace(destination.href);
    return true;
  }

  // On dashboards and wallets only the period totals and chart change. Keep focus,
  // transaction list, dialogs and scroll position intact.
  function cancelWalletRequest() {
    if (!walletRequest) return;
    const { form, controller } = walletRequest;
    walletRequest = null;
    controller.abort();
    form.removeAttribute("aria-busy");
    form.elements.days.value = current.searchParams.get("days") === "30" ? "30" : "7";
  }

  async function updateWallet(form, url) {
    const days = url.searchParams.get("days");
    document.querySelector("[data-period-error]")?.remove();
    cancelWalletRequest();
    form.elements.days.value = days;
    const controller = new AbortController();
    walletRequest = { form, controller };
    const timer = setTimeout(() => controller.abort(), 12000);
    form.setAttribute("aria-busy", "true");
    try {
      const response = await fetch(url, {
        headers: { "X-Questly-Partial": "wallet-v1" },
        credentials: "same-origin", cache: "no-store", redirect: "manual", signal: controller.signal
      });
      if (walletRequest?.controller !== controller) return;
      if (response.type === "opaqueredirect") return location.replace(url);
      if (!response.ok) throw new Error("Wallet unavailable");
      const payload = await response.json();
      if (walletRequest?.controller !== controller || !form.isConnected) return;
      if (payload.schema !== "wallet-v1" || payload.scope !== (main.dataset.partialScope || main.dataset.periodScope) ||
          payload.kid !== form.dataset.walletPeriod) return location.replace(url);
      const template = document.createElement("template");
      template.innerHTML = payload.trend;
      const trend = template.content.querySelector("[data-trend-panel]");
      if (!trend || String(payload.days) !== days || !Number.isInteger(payload.net)) {
        throw new Error("Invalid wallet period");
      }
      const net = main.querySelector("[data-wallet-net]");
      const range = main.querySelector("[data-wallet-range]");
      if (range) range.textContent = form.elements.days.selectedOptions[0].textContent;
      const panel = main.querySelector("[data-trend-panel]");
      if (net) {
        net.textContent = payload.net > 0 ? "+" + payload.net : String(payload.net);
        net.classList.toggle("credit", payload.net > 0);
        net.classList.toggle("debit", payload.net < 0);
      }
      if (panel.classList.contains("trend") && trend.classList.contains("trend")) {
        for (const part of [".stats", ".plot"]) panel.querySelector(part).replaceWith(trend.querySelector(part));
      } else if (panel.classList.contains("trend") !== trend.classList.contains("trend")) {
        panel.replaceWith(trend);
      }
      for (const link of main.querySelectorAll("#preview-child-options a[data-partial-link]")) {
        if (link.dataset.partialLink !== routeFor(url.pathname)) continue;
        const target = new URL(link.href);
        target.searchParams.set("days", days);
        link.search = target.search;
      }
      for (const option of main.querySelectorAll("option[data-wallet-url]")) {
        const target = new URL(option.dataset.walletUrl, location.href);
        target.searchParams.set("days", days);
        option.dataset.walletUrl = target.pathname + target.search;
      }
      for (const next of main.querySelectorAll('form[data-points-preview] input[name="next"]')) {
        next.value = url.pathname + url.search;
      }
      for (const option of form.elements.days.options) option.defaultSelected = option.value === days;
      history.replaceState(history.state, "", url);
      current = url;
    } catch {
      if (walletRequest?.controller !== controller) return;
      form.elements.days.value = current.searchParams.get("days") === "30" ? "30" : "7";
      document.dispatchEvent(new CustomEvent("questly:period-error"));
    } finally {
      clearTimeout(timer);
      if (walletRequest?.controller === controller) {
        walletRequest = null;
        form.removeAttribute("aria-busy");
      }
    }
  }

  function stopTransition() {
    animation?.cancel();
    animation = null;
  }

  function restorePicker(field) {
    field.selectedIndex = Math.max(0, Array.from(field.options).findIndex(o => o.defaultSelected));
  }

  function abortRead(read) {
    if (read.intent) dock?.result(read.intent, "cancel");
    // Keep the picker aligned with the rendered results, unless a newer selection is underway.
    if (read.filter && read.filter.value === read.filterValue) restorePicker(read.filter);
    read.controller.abort();
  }

  // Only abandon replaceable reads. History traversal already changed the URL,
  // and a POST or its reconciliation must finish without being replayed.
  function cancelRead() {
    if (!pending?.cancellable) return;
    const read = pending;
    pending = null;
    clearTimeout(read.hint);
    clearTimeout(read.timeout);
    abortRead(read);
    main.removeAttribute("aria-busy");
    setStatus("");
  }
  cancel.addEventListener("click", cancelRead);

  function recordTiming(read, result) {
    const elapsed = Math.round(performance.now() - read.start);
    if (read.intent || (result === "ok" && !read.background)) {
      dock?.result(read.intent, result === "ok" ? "commit" : "fail", {
        elapsed, headers:read.headers || 0, timeout:result === "timeout"
      });
    }
    if (elapsed < 800 && result === "ok") return;
    // No URLs, query strings, family identifiers, response bodies or form values.
    console.info("Questly navigation", { id: read.id, result, elapsed,
      headers: read.headers, body: read.body, server: read.server });
  }

  async function navigate(url, restoredEntry, { refresh = false, background = false, filter = null,
                                               intent = null, restore = null } = {}) {
    cancelWalletRequest();
    // Multiple taps on one destination share its request. A different destination still wins.
    if (pending && pending.href === url.href && pending.entry === restoredEntry) {
      if (intent) pending.intent = intent;
      return;
    }
    const local = sameView(url);
    const cancellable = !restoredEntry && !submitting && !needsRefresh;
    const interactive = cancellable && !background && !refresh && !local;
    if (pending) abortRead(pending);
    stopTransition();
    if (!restoredEntry || !pending) rememberPosition();
    const controller = new AbortController();
    const budget = cancellable || restoredEntry ? 6500 : 12000;
    const read = { controller, href: url.href, entry: restoredEntry, background, cancellable, intent, restore,
      filter, filterValue: filter?.value,
      start: performance.now(), deadline: Date.now() + budget };
    pending = read;
    failedMenu = null;
    read.timeout = setTimeout(() => controller.abort(), budget);
    failedUrl = null;
    setStatus(submitting ? status.dataset.loading : "");
    if ((interactive || restoredEntry) && !intent) {
      read.hint = setTimeout(() => {
        if (pending === read && !document.hidden) setStatus(status.dataset.loading, false, interactive);
      }, 250);
    }
    main.setAttribute("aria-busy", "true");
    let stage = "network";
    try {
      const response = await fetch(url, {
        headers: { "X-Questly-Partial": schema },
        credentials: "same-origin", cache: "no-store", redirect: "manual", signal: controller.signal
      });
      if (pending?.controller !== controller) return;
      read.id = response.headers.get("X-Questly-Request");
      read.server = response.headers.get("Server-Timing");
      read.headers = Math.round(performance.now() - read.start);
      stage = response.ok ? "body" : "http-" + response.status;
      const isJson = response.headers.get("Content-Type")?.startsWith("application/json");
      if (response.type === "opaqueredirect" || (response.ok && !isJson)) {
        fullNavigation(url, restoredEntry || refresh);
        return;
      }
      const payload = isJson ? await response.json() : null;
      if (pending?.controller !== controller) return;
      if (controller.signal.aborted) throw new Error("Navigation timed out");
      if (!response.ok) {
        if (accessRedirect(response, payload, schema)) return;
        throw new Error("Navigation failed");
      }
      if (payload?.schema !== schema || payload.shell !== shell || payload.scope !== main.dataset.partialScope
          || typeof payload.title !== "string" || typeof payload.mainHtml !== "string"
          || payload.nav?.page !== routeFor(url.pathname)
          || !Number.isInteger(payload.nav.approvals) || !Number.isInteger(payload.nav.unread)
          || (points && !Number.isInteger(payload.nav.points))) {
        fullNavigation(url, restoredEntry || refresh);
        return;
      }
      read.body = Math.round(performance.now() - read.start);
      if (background && !canRefresh()) return;
      stage = "render";
      commit(payload, url, restoredEntry, refresh, background, local, read);
      recordTiming(read, "ok");
      if (!local && !refresh && !reduceMotion.matches && !document.hidden && main.animate) {
        try {
          const duration = parseFloat(getComputedStyle(main).getPropertyValue("--questly-page-transition")) || 220;
          animation = main.animate([{ opacity: 0.78 }, { opacity: 1 }], {
            duration: duration * 0.6, easing: "ease-out"
          });
        } catch { /* An optional visual effect must never block navigation. */ }
      }
    } catch {
      if (pending !== read) return;
      recordTiming(read, controller.signal.aborted ? "timeout" : stage);
      if (background) return;
      if (restoredEntry) {
        fullNavigation(url, restoredEntry);
        return;
      }
      stopTransition();
      if (local) {
        for (const field of main.querySelectorAll("form[data-preview-get] [data-preview-submit]")) {
          if (field.tagName === "SELECT") restorePicker(field);
          else field.value = field.defaultValue;
        }
      }
      if (read.intent) failedMenu = { intent:read.intent, restore:read.restore };
      showFailure(url, refresh);
    } finally {
      clearTimeout(read.hint);
      clearTimeout(read.timeout);
      if (pending === read) {
        pending = null;
        main.removeAttribute("aria-busy");
        if (!failedUrl) setStatus("");
      }
    }
  }

  document.addEventListener("click", event => {
    const link = event.target.closest("a[data-partial-link]");
    if (!link || event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey
        || event.shiftKey || event.altKey || (link.target && link.target !== "_self") || link.hasAttribute("download")) return;
    const url = new URL(link.href);
    if (url.origin !== location.origin || url.hash || !routeFor(url.pathname)) return;
    event.preventDefault();
    if (submitting) return;
    if (dock?.active && edited && !mayLeave()) return;
    link.closest("dialog[open]")?.close();
    if (url.href === current.href && pending?.cancellable && !link.hasAttribute("data-partial-refresh")) {
      cancelRead();
      return;
    }
    if (url.href !== current.href || pending || walletRequest) navigate(url);
    else if (link.hasAttribute("data-partial-refresh")) navigate(url, null, { refresh: true });
  });

  retry.addEventListener("click", () => {
    if (failedUrl && !submitting) navigate(failedUrl, null, { refresh: failedRefresh, ...failedMenu });
  });

  // Only read back the current state on reconnect. Never replay a write.
  window.addEventListener("online", () => {
    if (failedUrl && !pending && !submitting && (needsRefresh || !edited)) {
      navigate(failedUrl, null, { refresh: failedRefresh, ...failedMenu });
    }
  });

  function canRefresh() {
    return !edited && !submitting && !walletRequest && !document.hidden
      && !document.querySelector('dialog[open], [data-preview-dropdown][aria-expanded="true"]')
      && !document.body.classList.contains("open") && !main.contains(document.activeElement?.closest("form"));
  }
  // A user working on the still-visible page takes precedence over a delayed read.
  main.addEventListener("click", event => {
    // Native pickers can emit a final click after change has submitted this filter.
    // A new value still cancels the old request on input below.
    if (pending?.filter?.contains(event.target)) return;
    if (event.target.closest("button, input, select, textarea, summary, a:not([data-partial-link])")) cancelRead();
  }, true);
  main.addEventListener("input", event => {
    cancelRead();
    if (!event.target.matches("[data-preview-submit]")) {
      edited = true;
      editedDialog = event.target.closest("dialog");
    }
  });
  main.addEventListener("close", event => {
    if (dock?.active && event.target === editedDialog) {
      edited = false;
      editedDialog = null;
    }
  }, true);
  function resume() {
    stopTransition();
    if (pending && Date.now() >= pending.deadline) pending.controller.abort();
    if (!away || document.hidden) return;
    away = false;
    if (canRefresh() && !pending && !failedUrl && routeFor(current.pathname)) {
      navigate(current, null, { refresh: true, background: true });
    }
  }
  function suspend() {
    away = true;
    stopTransition();
    cancelRead();
    cancelWalletRequest();
  }
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) suspend();
    else resume();
  });
  window.addEventListener("questly:suspend", suspend);
  window.addEventListener("questly:resume", resume);
  window.addEventListener("questly:before-refresh", event => {
    if (pending || submitting || walletRequest || (edited && !needsRefresh)) event.preventDefault();
  });

  window.addEventListener("popstate", event => {
    const url = new URL(location.href);
    if (submitting) {
      location.reload();
      return;
    }
    if (!event.state?.questlyEntry && url.pathname === current.pathname && url.search === current.search) return;
    if (event.state?.questlyEntry && routeFor(url.pathname)) {
      navigate(url, event.state.questlyEntry);
    } else {
      location.reload();
    }
  });

  document.addEventListener("submit", async event => {
    const form = event.target;
    if (event.defaultPrevented || !main.contains(form)) return;
    if (form.matches("form[data-preview-get]") && form.method === "get" && !form.target) {
      const url = new URL(form.getAttribute("action") || location.href, location.href);
      if (url.origin !== location.origin || !routeFor(url.pathname)) return;
      event.preventDefault();
      url.search = new URLSearchParams(new FormData(form));
      if (!submitting && (url.href !== current.href || pending)) {
        const filter = form.querySelector("select[data-preview-submit]");
        navigate(url, undefined, { filter });
      }
      return;
    }
    if (!form.matches("form[data-partial-form]")) return;
    const button = event.submitter;
    // A control named "action" shadows the built-in form.action property.
    const action = new URL(form.getAttribute("action") || location.href, location.href);
    if (action.origin !== location.origin || form.method !== "post" || form.target
        || button?.hasAttribute("formaction")) return;
    event.preventDefault();
    cancelRead();
    if (pending || submitting || needsRefresh) return;
    cancelWalletRequest();
    const body = new URLSearchParams(new FormData(form));
    if (button?.name) body.append(button.name, button.value);
    submitting = true;
    needsRefresh = true;
    // A modal sits above the global retry button in the browser's top layer.
    form.closest("dialog[open]")?.close();
    failedUrl = null;
    if (button) button.disabled = true;
    main.setAttribute("aria-busy", "true");
    setStatus(status.dataset.loading);
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 12000);
    try {
      const response = await fetch(action, {
        method: "POST", body, credentials: "same-origin", cache: "no-store", redirect: "manual",
        signal: controller.signal,
        headers: { "X-Questly-Partial": formSchema, "X-Questly-Scope": main.dataset.partialScope }
      });
      const payload = response.headers.get("Content-Type")?.startsWith("application/json")
        ? await response.json() : null;
      if (accessRedirect(response, payload, formSchema)) return;
      if (response.type === "opaqueredirect") {
        // An older backend can already have processed the POST. Continue only with a GET.
        location.replace(current.href);
        return;
      }
      if (![200, 409, 422].includes(response.status) || payload?.schema !== formSchema
          || typeof payload.location !== "string") throw new Error("Unexpected form response");
      const destination = new URL(payload.location, location.origin);
      if (destination.origin !== location.origin || !routeFor(destination.pathname)) {
        throw new Error("Unexpected form destination");
      }
      if (response.status === 409) {
        location.replace(destination.href);
        return;
      }
      if (response.ok && form.isConnected) form.reset();
      // Dashboard children share a pathname. Follow the selected child only on success.
      const followTarget = form.hasAttribute("data-points-preview")
        ? response.ok && destination.href !== current.href
        : destination.pathname !== current.pathname;
      if (followTarget) {
        await navigate(destination);
      } else {
        await navigate(current, null, { refresh: true });
      }
    } catch {
      showFailure(current, true);
    } finally {
      clearTimeout(timeout);
      submitting = false;
      if (button?.isConnected && !needsRefresh) button.disabled = false;
      main.removeAttribute("aria-busy");
    }
  }, true);

  window.addEventListener("pagehide", event => {
    cancelRead();
    pending?.controller.abort();
    if (event.persisted) document.documentElement.classList.add("questly-revalidating");
  });
  window.addEventListener("pageshow", event => {
    if (event.persisted) location.reload();
  });
})();
