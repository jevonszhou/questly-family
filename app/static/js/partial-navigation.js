/* Same-document navigation and opt-in forms for the family pages. */
(function () {
  "use strict";

  const main = document.querySelector("main[data-partial-scope]");
  if (!main || !window.fetch || !window.AbortController || !history.pushState) return;

  const schema = "main-v1";
  const formSchema = "form-v1";
  const shell = main.dataset.partialShell;
  const links = Array.from(document.querySelectorAll(":is(.topbar, .tabbar, .preview-nav, .preview-bottom) a[data-partial-link]"));
  const previewLinks = document.querySelectorAll("nav [data-preview-key]");
  const routes = new Map();
  function indexRoutes() {
    routes.clear();
    for (const link of links) routes.set(new URL(link.href).pathname, link.dataset.partialLink);
  }
  indexRoutes();
  const routeFor = path => routes.get(path);
  const status = document.querySelector("[data-navigation-status]");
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
  let away = false;

  function newEntry() {
    return String(performance.timeOrigin) + ":" + ++entryNumber;
  }

  history.replaceState({ ...history.state, questlyEntry: entry }, "");
  history.scrollRestoration = "manual";

  function rememberPosition() {
    positions.set(entry, { x: window.scrollX, y: window.scrollY, focus: document.activeElement?.id });
    if (positions.size > 100) positions.delete(positions.keys().next().value);
  }

  function showBadge(element, count) {
    if (!element) return;
    element.textContent = String(count);
    element.hidden = count === 0;
  }

  function commit(payload, url, restoredEntry, refresh, background) {
    if (restoredEntry) {
      entry = restoredEntry;
    } else if (!refresh) {
      entry = newEntry();
      history.pushState({ questlyEntry: entry }, "", url);
    }
    current = url;
    needsRefresh = false;
    edited = false;
    main.innerHTML = payload.mainHtml;
    document.title = payload.title;
    const heading = document.querySelector("[data-preview-heading]");
    if (heading && payload.nav.heading) heading.textContent = payload.nav.heading;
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
      let changed = false;
      for (const link of previewLinks) {
        const href = nextLinks.get(link.dataset.previewKey);
        if (href && href !== link.getAttribute("href")) {
          link.href = href;
          changed = true;
        }
      }
      if (changed) indexRoutes();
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
    if (background) return;
    const position = positions.get(entry);
    const focus = (position?.focus && document.getElementById(position.focus))
      || (refresh && main.querySelector(".flash")) || main.querySelector(".section__head--page h2")
      || main.querySelector("h2") || main;
    if (focus.tabIndex < 0) focus.tabIndex = -1;
    focus.focus({ preventScroll: true });
    window.scrollTo(position?.x || 0, position?.y || 0);
  }

  function fullNavigation(url, restoredEntry) {
    if (restoredEntry) location.replace(url.href);
    else location.assign(url.href);
  }

  function showFailure(url, refresh) {
    failedUrl = url;
    failedRefresh = refresh;
    status.textContent = needsRefresh ? status.dataset.refreshError : status.dataset.error;
    retry.textContent = refresh ? retry.dataset.refresh : retry.dataset.retry;
    retry.hidden = false;
  }

  function accessRedirect(response, payload, expectedSchema) {
    if (![401, 403].includes(response.status) || payload?.schema !== expectedSchema
        || typeof payload.location !== "string") return false;
    const destination = new URL(payload.location, location.origin);
    if (destination.origin !== location.origin) return false;
    location.replace(destination.href);
    return true;
  }

  async function navigate(url, restoredEntry, refresh = false, background = false) {
    // Multiple taps on one destination share its request. A different destination still wins.
    if (pending && pending.href === url.href && pending.entry === restoredEntry) return;
    const duration = !refresh && !reduceMotion.matches && main.animate && window.Animation
        && "finished" in Animation.prototype
      ? parseFloat(getComputedStyle(main).getPropertyValue("--questly-page-transition")) || 220 : 0;
    const opacity = duration && animation ? Number(getComputedStyle(main).opacity) : 1;
    pending?.controller.abort();
    animation?.cancel();
    if (!restoredEntry || !pending) rememberPosition();
    const controller = new AbortController();
    pending = { controller, href: url.href, entry: restoredEntry, background };
    const timeout = setTimeout(() => controller.abort(), 12000);
    failedUrl = null;
    retry.hidden = true;
    status.textContent = background ? "" : status.dataset.loading;
    main.setAttribute("aria-busy", "true");
    main.inert = !refresh;
    if (duration) {
      animation = main.animate([{ opacity }, { opacity: 0 }], {
        duration: duration * 0.4 * opacity, fill: "forwards", easing: "ease-out"
      });
    }
    const leaving = duration ? animation.finished.catch(() => {}) : null;

    try {
      const response = await fetch(url, {
        headers: { "X-Questly-Partial": schema },
        credentials: "same-origin", cache: "no-store", redirect: "manual", signal: controller.signal
      });
      if (pending?.controller !== controller) return;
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
      clearTimeout(timeout);
      if (leaving) await leaving;
      if (pending?.controller !== controller || controller.signal.aborted) return;
      if (background && !canRefresh()) return;
      main.inert = false;
      animation?.cancel();
      commit(payload, url, restoredEntry, refresh, background);
      if (duration) {
        animation = main.animate([{ opacity: 0 }, { opacity: 1 }], {
          duration: duration * 0.6, easing: "ease-out"
        });
      }
    } catch {
      if (pending?.controller !== controller) return;
      if (restoredEntry) {
        fullNavigation(url, restoredEntry);
        return;
      }
      animation?.cancel();
      showFailure(url, refresh);
    } finally {
      clearTimeout(timeout);
      if (pending?.controller === controller) {
        pending = null;
        main.inert = false;
        main.removeAttribute("aria-busy");
        if (!failedUrl) status.textContent = "";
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
    link.closest("dialog[open]")?.close();
    if (url.href !== current.href || pending) navigate(url);
    else if (link.hasAttribute("data-partial-refresh")) navigate(url, null, true);
  });

  retry.addEventListener("click", () => {
    if (failedUrl && !submitting) navigate(failedUrl, null, failedRefresh);
  });

  // Only read back the current state on reconnect. Never replay a write.
  window.addEventListener("online", () => {
    if (failedUrl && !pending && !submitting && (needsRefresh || !edited)) {
      navigate(failedUrl, null, failedRefresh);
    }
  });

  function canRefresh() {
    return !edited && !submitting && !document.hidden && !document.querySelector("dialog[open]")
      && !document.body.classList.contains("open") && !main.contains(document.activeElement?.closest("form"));
  }
  main.addEventListener("input", event => {
    if (!event.target.matches("[data-preview-submit]")) edited = true;
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      away = true;
    } else if (away) {
      away = false;
      if (canRefresh() && !pending && !failedUrl && routeFor(current.pathname)) {
        navigate(current, null, true, true);
      }
    }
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
      const url = new URL(form.action);
      if (url.origin !== location.origin || !routeFor(url.pathname)) return;
      event.preventDefault();
      url.search = new URLSearchParams(new FormData(form));
      if (!submitting && (url.href !== current.href || pending)) navigate(url);
      return;
    }
    if (!form.matches("form[data-partial-form]")) return;
    const button = event.submitter;
    const action = new URL(form.action);
    if (action.origin !== location.origin || form.method !== "post" || form.target
        || button?.hasAttribute("formaction")) return;
    event.preventDefault();
    if (pending?.background) {
      pending.controller.abort();
      pending = null;
    }
    if (pending || submitting || needsRefresh) return;
    const body = new URLSearchParams(new FormData(form));
    if (button?.name) body.append(button.name, button.value);
    submitting = true;
    needsRefresh = true;
    // A modal sits above the global retry button in the browser's top layer.
    form.closest("dialog[open]")?.close();
    failedUrl = null;
    if (button) button.disabled = true;
    main.setAttribute("aria-busy", "true");
    status.textContent = status.dataset.loading;
    retry.hidden = true;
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
      if (response.status === 409 || destination.pathname !== current.pathname) {
        location.replace(destination.href);
        return;
      }
      await navigate(current, null, true);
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
    pending?.controller.abort();
    if (event.persisted) document.documentElement.classList.add("questly-revalidating");
  });
  window.addEventListener("pageshow", event => {
    if (event.persisted) location.reload();
  });
})();
