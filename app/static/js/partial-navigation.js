/* Same-document navigation and opt-in forms for the family pages. */
(function () {
  "use strict";

  const main = document.querySelector("main[data-partial-scope]");
  if (!main || !window.fetch || !window.AbortController || !history.pushState) return;

  const schema = "main-v1";
  const formSchema = "form-v1";
  const shell = main.dataset.partialShell;
  const links = Array.from(document.querySelectorAll(":is(.topbar, .tabbar, .parent-dock) a[data-partial-link]"));
  const routes = new Map(links.map(link => [new URL(link.href).pathname, link.dataset.partialLink]));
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
  let transition;
  let animation;
  let failedUrl;
  let failedRefresh;
  let submitting = false;
  let needsRefresh = false;

  function newEntry() {
    return String(performance.timeOrigin) + ":" + ++entryNumber;
  }

  history.replaceState({ ...history.state, questlyEntry: entry }, "");
  history.scrollRestoration = "manual";

  function rememberPosition() {
    positions.set(entry, { x: window.scrollX, y: window.scrollY, focus: document.activeElement?.id });
  }

  function showBadge(element, count) {
    if (!element) return;
    element.textContent = String(count);
    element.hidden = count === 0;
  }

  function commit(payload, url, restoredEntry, refresh) {
    if (restoredEntry) {
      entry = restoredEntry;
    } else if (!refresh) {
      entry = newEntry();
      history.pushState({ questlyEntry: entry }, "", url);
    }
    current = url;
    needsRefresh = false;
    main.innerHTML = payload.mainHtml;
    document.title = payload.title;
    for (const link of links) {
      if (!link.closest("nav")) continue;
      const selected = link.dataset.partialLink === payload.nav.page;
      link.classList.toggle("is-active", selected);
      if (selected) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
    showBadge(approvals, payload.nav.approvals);
    showBadge(unread, payload.nav.unread);
    unread?.closest(".bell")?.classList.toggle("has-new", payload.nav.unread > 0);
    if (points && points.dataset.count !== String(payload.nav.points)) {
      points.dataset.count = String(payload.nav.points);
      points.textContent = points.dataset.count;
    }
    if (menu?.getAttribute("aria-expanded") === "true") menu.click();
    main.dispatchEvent(new CustomEvent("questly:content", {
      bubbles: true, detail: { celebrate: payload.celebrate, nav: payload.nav }
    }));

    const position = positions.get(entry);
    const focus = (position?.focus && document.getElementById(position.focus))
      || main.querySelector(refresh ? ".flash, h2" : ".section__head--page h2, h2") || main;
    if (focus.tabIndex < 0) focus.tabIndex = -1;
    focus.focus({ preventScroll: true });
    window.scrollTo(position?.x || 0, position?.y || 0);
  }

  async function swap(update, controller) {
    if (reduceMotion.matches) {
      update();
      return;
    }
    if (typeof document.startViewTransition === "function") {
      document.documentElement.classList.add("questly-view-transition");
      const active = document.startViewTransition(update);
      transition = active;
      active.ready.catch(() => {});
      active.finished.catch(() => {}).finally(() => {
        if (transition === active) {
          transition = null;
          document.documentElement.classList.remove("questly-view-transition");
        }
      });
      await active.updateCallbackDone;
      return;
    }
    if (!main.animate) {
      update();
      return;
    }
    const duration = parseFloat(getComputedStyle(main).getPropertyValue("--questly-page-transition")) || 220;
    animation = main.animate([{ opacity: 1 }, { opacity: 0.65 }], { duration: duration * 0.35, fill: "forwards" });
    await animation.finished.catch(() => {});
    if (controller.signal.aborted) return;
    animation.cancel();
    update();
    animation = main.animate([{ opacity: 0.65 }, { opacity: 1 }], {
      duration: duration * 0.65, easing: "ease-out"
    });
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

  async function navigate(url, restoredEntry, refresh = false) {
    pending?.abort();
    transition?.skipTransition();
    animation?.cancel();
    if (!restoredEntry || !pending) rememberPosition();
    const controller = new AbortController();
    pending = controller;
    const timeout = setTimeout(() => controller.abort(), 12000);
    failedUrl = null;
    retry.hidden = true;
    status.textContent = status.dataset.loading;
    main.setAttribute("aria-busy", "true");

    try {
      const response = await fetch(url, {
        headers: { "X-Questly-Partial": schema },
        credentials: "same-origin", cache: "no-store", redirect: "manual", signal: controller.signal
      });
      if (pending !== controller) return;
      const isJson = response.headers.get("Content-Type")?.startsWith("application/json");
      if (response.type === "opaqueredirect" || (response.ok && !isJson)) {
        fullNavigation(url, restoredEntry || refresh);
        return;
      }
      const payload = isJson ? await response.json() : null;
      if (pending !== controller || controller.signal.aborted) return;
      if (!response.ok) {
        if (accessRedirect(response, payload, schema)) return;
        throw new Error("Navigation failed");
      }
      if (payload?.schema !== schema || payload.shell !== shell || payload.scope !== main.dataset.partialScope
          || typeof payload.title !== "string" || typeof payload.mainHtml !== "string"
          || payload.nav?.page !== routes.get(url.pathname)
          || !Number.isInteger(payload.nav.approvals) || !Number.isInteger(payload.nav.unread)
          || (points && !Number.isInteger(payload.nav.points))) {
        fullNavigation(url, restoredEntry || refresh);
        return;
      }
      clearTimeout(timeout);
      if (refresh) commit(payload, url, restoredEntry, true);
      else await swap(() => {
        if (!controller.signal.aborted) commit(payload, url, restoredEntry, false);
      }, controller);
    } catch {
      if (pending !== controller) return;
      if (restoredEntry) {
        fullNavigation(url, restoredEntry);
        return;
      }
      showFailure(url, refresh);
    } finally {
      clearTimeout(timeout);
      if (pending === controller) {
        pending = null;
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
    if (url.origin !== location.origin || url.hash || !routes.has(url.pathname)) return;
    event.preventDefault();
    if (submitting) return;
    if (url.href !== current.href || pending) navigate(url);
  });

  retry.addEventListener("click", () => {
    if (failedUrl && !submitting) navigate(failedUrl, null, failedRefresh);
  });

  window.addEventListener("popstate", event => {
    const url = new URL(location.href);
    if (submitting) {
      location.reload();
      return;
    }
    if (!event.state?.questlyEntry && url.pathname === current.pathname && url.search === current.search) return;
    if (event.state?.questlyEntry && routes.has(url.pathname)) {
      navigate(url, event.state.questlyEntry);
    } else {
      location.reload();
    }
  });

  document.addEventListener("submit", async event => {
    const form = event.target;
    if (event.defaultPrevented || !main.contains(form) || !form.matches("form[data-partial-form]")) return;
    const button = event.submitter;
    const action = new URL(form.action);
    if (action.origin !== location.origin || form.method !== "post" || form.target
        || button?.hasAttribute("formaction")) return;
    event.preventDefault();
    if (pending || submitting || needsRefresh) return;
    const body = new URLSearchParams(new FormData(form));
    if (button?.name) body.append(button.name, button.value);
    submitting = true;
    needsRefresh = true;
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
      if (response.status === 409) {
        location.replace("/");
        return;
      }
      if (destination.origin !== location.origin || !routes.has(destination.pathname)) {
        throw new Error("Unexpected form destination");
      }
      if (destination.href !== current.href) {
        history.replaceState({ ...history.state, questlyEntry: entry }, "", destination);
      }
      await navigate(destination, null, true);
    } catch {
      showFailure(current, true);
    } finally {
      clearTimeout(timeout);
      submitting = false;
      if (button?.isConnected) button.disabled = false;
      main.removeAttribute("aria-busy");
    }
  }, true);

  window.addEventListener("pagehide", event => {
    pending?.abort();
    if (event.persisted && submitting) needsRefresh = true;
  });
  window.addEventListener("pageshow", event => {
    if (event.persisted && needsRefresh) location.replace(location.href);
  });
})();
