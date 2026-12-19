/* Questly — small, dependency-free interactions. */
(function () {
  "use strict";

  if ("serviceWorker" in navigator &&
      (location.protocol === "https:" || location.hostname === "localhost")) {
    window.addEventListener("load", function () {
      navigator.serviceWorker.register("/service-worker.js", { scope: "/" }).catch(function () {});
    });
  }

  if (window.CSS?.supports("selector(:has(*))")) document.documentElement.classList.add("records-enabled");
  document.addEventListener("click", event => {
    const toggle = event.target.closest(".record-toggle");
    if (toggle) toggle.setAttribute("aria-expanded", String(toggle.getAttribute("aria-expanded") !== "true"));
  });

  // Drafts belong to the unlocked child in this tab. No note text is sent until submission.
  const draftKey = "questly:submission-notes";
  const scope = document.body.dataset.noteScope;
  let drafts = {};
  function loadDrafts() {
    try {
      const saved = JSON.parse(sessionStorage.getItem(draftKey));
      if (scope && saved?.scope === scope) drafts = saved.notes || {};
      else {
        drafts = {};
        sessionStorage.removeItem(draftKey);
      }
    } catch { /* Private browsing may block storage. Keep in-memory drafts for soft navigation. */ }
  }
  loadDrafts();

  function saveDrafts() {
    try {
      if (Object.keys(drafts).length) sessionStorage.setItem(draftKey, JSON.stringify({ scope, notes: drafts }));
      else sessionStorage.removeItem(draftKey);
    } catch { /* Storage is optional. */ }
  }

  function restoreDrafts() {
    const receipt = document.querySelector("[data-submitted-draft]");
    if (receipt) {
      delete drafts[receipt.dataset.submittedDraft];
      receipt.remove();
      saveDrafts();
    }
    for (const editor of document.querySelectorAll("details[data-draft]")) {
      const field = editor.querySelector("textarea");
      const key = editor.dataset.draft;
      // A partial update may reuse the textarea for the next occurrence of a task.
      const text = drafts[key] || "";
      if (field.value !== text) field.value = text;
      editor.querySelector("[data-restored]").hidden = !text;
      if (text) editor.open = true;
    }
  }

  if (scope) {
    document.addEventListener("input", event => {
      if (!event.target.matches("textarea[name=submit_note]")) return;
      const editor = event.target.closest("details[data-draft]");
      if (!editor) return;
      const key = editor.dataset.draft;
      if (event.target.value) drafts[key] = event.target.value;
      else delete drafts[key];
      editor.querySelector("[data-restored]").hidden = true;
      saveDrafts();
    });
    document.addEventListener("questly:content", restoreDrafts);
    window.addEventListener("pageshow", event => {
      if (!event.persisted) return;
      loadDrafts();
      restoreDrafts();
    });
    restoreDrafts();
  }

  const back = document.querySelector("[data-privacy-back]");
  if (back) {
    // A language change posts back to the policy. Keep the original destination for that hop.
    const previous = document.referrer && new URL(document.referrer);
    const fromSite = previous && previous.origin === location.origin && previous.pathname !== location.pathname;
    if (fromSite) {
      back.href = previous.href;
      back.addEventListener("click", event => {
        if (history.length <= 1 || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        history.back();
      });
    } else if (previous && previous.origin === location.origin) {
      try {
        const saved = sessionStorage.getItem("policyReturn");
        sessionStorage.removeItem("policyReturn");
        if (saved && new URL(saved).origin === location.origin) back.href = saved;
      } catch { /* Storage may be disabled. The regular link still works. */ }
    }
    document.querySelector(".privacy-bar form")?.addEventListener("submit", () => {
      const target = new URL(back.href);
      const destination = new URL(target.pathname, location.origin);
      const kid = target.searchParams.get("kid");
      if (kid && target.pathname === "/parent/settings") destination.searchParams.set("kid", kid);
      try { sessionStorage.setItem("policyReturn", destination.href); } catch { /* Optional navigation hint. */ }
    });
  }

  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  const navToggle = document.querySelector("[data-nav-toggle]");
  if (navToggle) {
    const nav = document.getElementById(navToggle.getAttribute("aria-controls"));
    const closeNav = function () {
      nav.classList.remove("is-open");
      navToggle.setAttribute("aria-expanded", "false");
    };
    navToggle.addEventListener("click", function () {
      const open = nav.classList.toggle("is-open");
      navToggle.setAttribute("aria-expanded", String(open));
    });
    document.addEventListener("click", function (event) {
      if (!nav.contains(event.target) && !navToggle.contains(event.target)) closeNav();
    });
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && nav.classList.contains("is-open")) {
        closeNav();
        navToggle.focus();
      }
    });
    window.addEventListener("resize", function () {
      if (window.innerWidth > 1080) closeNav();
    });
  }

  // Keep the native select for form values and as the fallback without scripting.
  let localeId = 0;
  function initLanguages(root) {
    root.querySelectorAll(".locale-control").forEach(control => {
      const select = control.querySelector("select");
      const trigger = control.querySelector(".locale-trigger");
      const list = control.querySelector(".locale-list");
      const options = [...list.children];
      if (select.hidden || !options.length) return;
      list.id = "locale-options-" + ++localeId;
      trigger.setAttribute("aria-controls", list.id);

      function sync() {
        const current = options[select.selectedIndex] || options[0];
        options.forEach(option => option.setAttribute("aria-selected", String(option === current)));
        trigger.querySelector(".locale-current").replaceChildren(current.firstElementChild.cloneNode(true));
        trigger.setAttribute("aria-label", select.getAttribute("aria-label") + " · " + current.textContent.trim());
      }
      function close(restoreFocus) {
        list.hidden = true;
        trigger.setAttribute("aria-expanded", "false");
        if (restoreFocus) trigger.focus({ preventScroll: true });
      }
      function open() {
        list.hidden = false;
        trigger.setAttribute("aria-expanded", "true");
        (options[select.selectedIndex] || options[0]).focus();
      }
      function choose(index) {
        close(true);
        if (index === select.selectedIndex) return;
        select.selectedIndex = index;
        select.dispatchEvent(new Event("change", { bubbles: true }));
      }
      trigger.addEventListener("click", () => list.hidden ? open() : close(true));
      options.forEach((option, index) => option.addEventListener("click", () => choose(index)));
      control.addEventListener("focusout", event => {
        if (!control.contains(event.relatedTarget)) close(false);
      });
      control.addEventListener("keydown", event => {
        const index = options.indexOf(event.target);
        const key = event.key;
        if (list.hidden && !["ArrowUp", "ArrowDown"].includes(key)) return;
        if (!["Enter", " ", "Escape", "ArrowDown", "ArrowUp", "Home", "End"].includes(key)) return;
        event.preventDefault();
        event.stopPropagation();
        if (list.hidden) return open();
        if (key === "Escape") return close(true);
        if (key === "Enter" || key === " ") return index >= 0 ? choose(index) : close(true);
        const last = options.length - 1;
        const next = key === "Home" ? 0 : key === "End" ? last : index + (key === "ArrowUp" ? -1 : 1);
        options[Math.max(0, Math.min(last, next))].focus();
      });
      select.addEventListener("change", () => {
        sync();
        if (select.name === "locale") select.form.requestSubmit();
      });
      sync();
      select.hidden = true;
      trigger.hidden = false;
    });
  }
  initLanguages(document);

  // The header survives partial navigation. Keep the server's time zone across midnight and DST.
  const clock = document.querySelector("[data-clock-zone]");
  if (clock && window.Intl) {
    let formatter;
    try {
      formatter = new Intl.DateTimeFormat("en-GB", {
        timeZone: clock.dataset.clockZone, year: "numeric", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit", hourCycle: "h23", weekday: "long"
      });
    } catch {
      // Some WebViews don't recognise every IANA time zone. Keep the server-rendered date.
    }
    if (formatter?.formatToParts) {
      const weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
      let timer;
      function tick() {
        clearTimeout(timer);
        if (document.hidden) return;
        const now = new Date();
        const parts = Object.fromEntries(formatter.formatToParts(now).map(p => [p.type, p.value]));
        const { year, month, day, hour, minute, weekday } = parts;
        const time = hour + ":" + minute;
        clock.dateTime = now.toISOString();
        clock.textContent = document.documentElement.lang === "en"
          ? year + "-" + month + "-" + day + " " + time + " " + weekday
          : year + "年" + month + "月" + day + "日 " + time + " 星期" + "一二三四五六日"[weekdays.indexOf(weekday)];
        timer = setTimeout(tick, 60000 - now.getTime() % 60000);
      }
      document.addEventListener("visibilitychange", tick);
      window.addEventListener("pageshow", tick);
      tick();
    }
  }

  document.addEventListener("click", async event => {
    const button = event.target.closest("[data-copy-invite]");
    if (!button) return;
    const code = button.closest(".family-code__row").querySelector("code");
    const label = button.querySelector("span");
    if (!code?.textContent) return;
    let copied = false;
    try {
      await navigator.clipboard.writeText(code.textContent);
      copied = true;
    } catch {
      // Keep the code selected for manual copying if the clipboard is unavailable.
      if (!code.isConnected) return;
      const selection = window.getSelection();
      selection.selectAllChildren(code);
      try { copied = document.execCommand("copy"); } catch {}
      if (copied) selection.removeAllRanges();
    }
    if (!button.isConnected) return;
    button.dataset.original ||= label.textContent;
    label.textContent = copied ? button.dataset.copied : button.dataset.manual;
    clearTimeout(button.copyTimer);
    button.copyTimer = setTimeout(() => { label.textContent = button.dataset.original; }, 2500);
  });

  // An action must always be explicitly confirmed. Only its result auto-dismisses.
  const confirmBox = document.getElementById("action-confirm");
  let pendingAction;
  document.addEventListener("click", function (event) {
    const button = event.target.closest("button[data-confirm]");
    if (!button || event.defaultPrevented) return;
    if (!confirmBox?.showModal || !button.form?.requestSubmit) {
      if (!window.confirm(button.dataset.confirm)) event.preventDefault();
      return;
    }
    event.preventDefault();
    if (confirmBox.open) return;
    pendingAction = button;
    confirmBox.querySelector("#confirm-message").textContent = button.dataset.confirm;
    const label = button.textContent.trim();
    const accept = confirmBox.querySelector("[data-accept]");
    accept.dataset.fallback ||= accept.textContent;
    accept.textContent = label && label.length <= 10 ? label : accept.dataset.fallback;
    confirmBox.showModal();
  });
  confirmBox?.addEventListener("click", function (event) {
    if (event.target.closest("[data-cancel]")) {
      pendingAction = null;
      confirmBox.close();
      return;
    }
    if (!event.target.closest("[data-accept]") || !confirmBox.open) return;
    const action = pendingAction;
    pendingAction = null;
    confirmBox.close();
    if (action?.isConnected && !action.disabled) action.form.requestSubmit(action);
  });

  const stack = document.querySelector(".notice-stack");
  function dismiss(flash) {
    if (!flash?.isConnected || flash.classList.contains("is-going")) return;
    flash.classList.add("is-going");
    setTimeout(() => {
      const group = flash.parentElement;
      flash.remove();
      if (group?.matches(".flashes") && !group.childElementCount) group.remove();
    }, reduceMotion ? 0 : 220);
  }

  function present(flash) {
    if (flash.hasAttribute("data-celebrate")) burst();
    const undo = flash.querySelector(".reward-undo");
    if (undo && !undo.form) undo.remove();
    const long = flash.matches(".flash--error, .flash--warn") || !!undo;
    let timer;
    function schedule() {
      clearTimeout(timer);
      if (!flash.matches(":focus-within")) {
        timer = setTimeout(() => dismiss(flash), long ? 8500 : 5000);
      }
    }
    flash.addEventListener("pointerenter", event => {
      if (event.pointerType === "mouse") clearTimeout(timer);
    });
    flash.addEventListener("pointerleave", schedule);
    flash.addEventListener("focusin", () => clearTimeout(timer));
    flash.addEventListener("focusout", () => setTimeout(schedule, 0));
    flash.querySelector("[data-dismiss]").addEventListener("click", () => {
      clearTimeout(timer);
      dismiss(flash);
    });
    schedule();
  }

  let burstFrame;
  stack?.querySelectorAll(".flash").forEach(present);
  document.addEventListener("questly:period-error", () => {
    const error = document.querySelector("#period-error")?.content.firstElementChild.cloneNode(true);
    if (!stack || !error) return;
    stack.querySelector("[data-period-error]")?.remove();
    error.dataset.periodError = "";
    stack.appendChild(error);
    present(error);
  });

  /* ----------------------------------------------------- double-submit guard
     Stops an excited kid tapping "Buy" or "Done!" three times. */
  document.addEventListener("submit", function (event) {
    // Closing a dialog keeps its form and buttons around for the next opening.
    if (event.defaultPrevented || event.target.method === "dialog") return;
    const buttons = event.target.querySelectorAll('button[type="submit"], button:not([type])');
    setTimeout(function () {
      buttons.forEach(function (b) {
        b.disabled = true;
        b.style.opacity = ".6";
      });
    }, 0);
  });

  /* ----------------------------------------------------------- balance count */
  const counter = document.querySelector("[data-count]");
  if (counter && !reduceMotion) {
    const target = parseInt(counter.getAttribute("data-count"), 10) || 0;
    if (target > 0 && target < 100000) {
      const start = performance.now();
      const initialCount = counter.dataset.count;
      const duration = Math.min(900, 260 + target * 6);
      counter.textContent = "0";
      requestAnimationFrame(function step(now) {
        if (counter.dataset.count !== initialCount) return;
        const t = Math.min(1, (now - start) / duration);
        const eased = 1 - Math.pow(1 - t, 3);
        counter.textContent = Math.round(target * eased).toString();
        if (t < 1) requestAnimationFrame(step);
      });
    }
  }

  /* -------------------------------------------------------------- PIN pad */
  const pinForm = document.getElementById("pinform");
  if (pinForm) {
    const value = document.getElementById("pin-value");
    const dots = Array.from(document.querySelectorAll("#pin-dots span"));
    const go = document.getElementById("pin-go");
    const editKeys = Array.from(pinForm.querySelectorAll('[data-key="clear"], [data-key="backspace"]'));
    const automatic = pinForm.hasAttribute("data-auto-pin");
    go.hidden = automatic;
    let entered = "";
    let submitted = false;
    pinForm.addEventListener("submit", event => {
      if (submitted) event.preventDefault();
      if (!event.defaultPrevented) submitted = true;
    });
    window.addEventListener("pageshow", event => {
      if (event.persisted) {
        submitted = false;
        entered = "";
        render();
      }
    });

    function render() {
      if (value.value !== entered) value.value = entered;
      editKeys.forEach(key => { key.disabled = !entered.length; });
      dots.forEach(function (dot, i) {
        dot.classList.toggle("is-on", i < entered.length);
      });
      if (automatic && !submitted && entered.length === dots.length) pinForm.requestSubmit(go);
    }

    function push(digit) {
      if (entered.length >= dots.length) return;
      entered += digit;
      render();
    }

    document.querySelectorAll(".key[data-key]").forEach(function (key) {
      key.addEventListener("click", function () {
        const k = key.getAttribute("data-key");
        if (k === "clear") { entered = ""; render(); }
        else if (k === "backspace") { entered = entered.slice(0, -1); render(); }
        else push(k);
      });
    });

    value.addEventListener("input", () => {
      entered = value.value.replace(/[^0-9]/g, "").slice(0, dots.length);
      render();
    });
    document.addEventListener("keydown", function (e) {
      if (e.defaultPrevented || e.isComposing || e.ctrlKey || e.metaKey || e.altKey) return;
      if (e.target !== document.body && e.target !== document.documentElement && !pinForm.contains(e.target)) return;
      if (e.target.closest("[data-bio-unlock]")) return;
      if (e.key === "Enter" && editKeys.includes(e.target)) return;
      if (e.key === "Enter" && (value.value.length >= value.minLength || e.target === value || e.target === go)) {
        // Suppress the focused keypad button's native click, including on NumPad Enter.
        e.preventDefault();
        if (!e.repeat && !go.disabled && value.value.length >= value.minLength) pinForm.requestSubmit(go);
      } else if (e.target === value) {
        return; // Native numeric input handles mobile keyboards, editing and paste.
      } else if (/^[0-9]$/.test(e.key)) {
        push(e.key);
      } else if (e.key === "Backspace") {
        e.preventDefault();
        entered = entered.slice(0, -1);
        render();
      }
    });

    render();
  }

  /* --------------------------------------------- reward stock mode rows
     Show only the controls belonging to the selected stock mode. Works for
     any number of reward forms on the page. */
  const stockControls = new WeakSet();
  function initStockRows(root) {
    root.querySelectorAll(".stockbox").forEach(function (box) {
      const radios = box.querySelectorAll('input[name="stock_mode"]');
      const rows = box.querySelectorAll(".stockbox__row");

      function sync() {
        const chosen = box.querySelector('input[name="stock_mode"]:checked');
        const mode = chosen ? chosen.value : "unlimited";
        rows.forEach(function (row) {
          row.classList.toggle("is-shown", row.dataset.when === mode);
        });
      }

      if (!stockControls.has(box)) {
        stockControls.add(box);
        box.addEventListener("change", sync);
      }
      sync();
    });
  }
  initStockRows(document);
  document.addEventListener("questly:content", function (event) {
    stack?.querySelectorAll(".reward-undo").forEach(button => {
      if (!button.form) dismiss(button.closest(".flash"));
    });
    const flashes = event.target.querySelector(":scope > .flashes");
    if (flashes && stack) {
      stack.appendChild(flashes);
      flashes.querySelectorAll(".flash").forEach(present);
    }
    initStockRows(event.target);
    initLanguages(event.target);
  });

  function burst() {
    const canvas = document.getElementById("confetti");
    if (!canvas || reduceMotion) return;

    cancelAnimationFrame(burstFrame);
    const ctx = canvas.getContext("2d");
    const dpr = window.devicePixelRatio || 1;
    canvas.width = window.innerWidth * dpr;
    canvas.height = window.innerHeight * dpr;
    ctx.scale(dpr, dpr);
    canvas.style.display = "block";

    const colours = ["#7c4dff", "#ff4d94", "#12d6a0", "#28c8f5", "#ffb300", "#ff7043"];
    const pieces = [];
    const count = window.innerWidth < 600 ? 70 : 120;

    for (let i = 0; i < count; i++) {
      pieces.push({
        x: window.innerWidth / 2 + (Math.random() - 0.5) * 220,
        y: -20 - Math.random() * 120,
        w: 7 + Math.random() * 7,
        h: 9 + Math.random() * 9,
        vx: (Math.random() - 0.5) * 5,
        vy: 2.5 + Math.random() * 4,
        spin: (Math.random() - 0.5) * 0.28,
        angle: Math.random() * Math.PI * 2,
        colour: colours[(Math.random() * colours.length) | 0]
      });
    }

    const started = performance.now();
    (function frame(now) {
      const elapsed = now - started;
      ctx.clearRect(0, 0, window.innerWidth, window.innerHeight);

      pieces.forEach(function (p) {
        p.x += p.vx;
        p.y += p.vy;
        p.vy += 0.055;
        p.angle += p.spin;

        ctx.save();
        ctx.translate(p.x, p.y);
        ctx.rotate(p.angle);
        ctx.globalAlpha = elapsed > 2600 ? Math.max(0, 1 - (elapsed - 2600) / 800) : 1;
        ctx.fillStyle = p.colour;
        ctx.fillRect(-p.w / 2, -p.h / 2, p.w, p.h);
        ctx.restore();
      });

      if (elapsed < 3400) {
        burstFrame = requestAnimationFrame(frame);
      } else {
        ctx.clearRect(0, 0, window.innerWidth, window.innerHeight);
        canvas.style.display = "none";
      }
    })(started);
  }
})();
