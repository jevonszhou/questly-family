/* The shared preview shell uses existing forms and same-document navigation. */
(() => {
  const body = document.querySelector("body.preview-ui");
  if (!body) return;

  // Delegate to the shell so a period change can replace the entire plot.
  function selectDay(plot, index, focus = false) {
    const dots = plot.querySelectorAll(".dot");
    const dot = dots[Math.max(0, Math.min(index, dots.length - 1))];
    if (!dot) return;
    const previous = plot.querySelector('.dot[tabindex="0"]');
    if (previous !== dot) {
      if (previous) previous.tabIndex = -1;
      dot.tabIndex = 0;
    }
    plot.setAttribute("data-inspecting", "");
    if (focus) dot.focus({ preventScroll: true });
  }

  function inspectDate(event, plot) {
    const bounds = plot.getBoundingClientRect();
    const ratio = (event.clientX - bounds.left) / bounds.width;
    selectDay(plot, Math.round(ratio * (Number(plot.dataset.days) - 1)), event.pointerType === "mouse");
  }

  body.addEventListener("pointerdown", event => {
    const plot = event.target.closest(".plot[data-days]");
    body.querySelectorAll(".plot[data-inspecting]").forEach(other => {
      if (plot !== other) other.removeAttribute("data-inspecting");
    });
    if (!plot || !event.isPrimary || event.button !== 0) return;
    if (event.pointerType === "mouse") event.preventDefault();
    plot.setPointerCapture(event.pointerId);
    inspectDate(event, plot);
  });
  body.addEventListener("pointermove", event => {
    const plot = event.target.closest(".plot[data-days]");
    if (plot?.hasPointerCapture(event.pointerId)) inspectDate(event, plot);
  });
  body.addEventListener("pointerup", event => {
    const plot = event.target.closest(".plot[data-days]");
    if (plot?.hasPointerCapture(event.pointerId)) inspectDate(event, plot);
  });
  body.addEventListener("pointercancel", event => {
    event.target.closest(".plot")?.removeAttribute("data-inspecting");
  });
  body.addEventListener("focusin", event => {
    const plot = event.target.closest(".plot");
    if (plot && event.target.matches(".dot:focus-visible")) plot.setAttribute("data-inspecting", "");
  });
  body.addEventListener("focusout", event => {
    const plot = event.target.closest(".plot");
    if (plot && !plot.contains(event.relatedTarget)) plot.removeAttribute("data-inspecting");
  });
  body.addEventListener("keydown", event => {
    const plot = event.target.closest(".plot[data-days]");
    if (!plot || !event.target.matches(".dot")) return;
    const dots = Array.from(plot.querySelectorAll(".dot"));
    const index = dots.indexOf(event.target);
    const positions = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: dots.length - 1 };
    if (event.key === "Escape") plot.removeAttribute("data-inspecting");
    if (Object.hasOwn(positions, event.key)) {
      event.preventDefault();
      selectDay(plot, positions[event.key], true);
    }
  });

  // The family layout uses system fonts. Keep optional display fonts off the render path.
  const fonts = document.querySelector("link[data-preview-fonts]");
  if (fonts) {
    const apply = () => { fonts.media = "all"; };
    if (fonts.sheet) apply();
    else fonts.addEventListener("load", apply, { once: true });
  }

  // Show the original first frame immediately. Only fetch motion when the dog
  // is on screen and the user has settled on this page.
  const meadow = new URL("../icons/preview/", document.currentScript.src);
  const dogHero = '.hero:not([data-pet]), .hero[data-pet="dog"]';
  let motion;
  let motionTimer;
  function loadMotion() {
    if (motion || document.hidden || !body.querySelector(dogHero)) return;
    if (body.querySelector("main[aria-busy=true]")) {
      motionTimer = setTimeout(loadMotion, 500);
      return;
    }
    motion = new Image();
    motion.decoding = "async";
    motion.fetchPriority = "low";
    motion.onload = () => {
      body.style.setProperty("--meadow-image", 'url("' + motion.src + '")');
    };
    motion.onerror = () => {
      // Older WebViews may not decode animated AVIF. Keep the still on failure.
      if (navigator.onLine && motion.src.endsWith(".avif?v=1")) {
        motion.src = new URL("meadow.webp?v=2", meadow).href;
      } else {
        motion = null;
      }
    };
    motion.src = new URL("meadow.avif?v=1", meadow).href;
  }
  function scheduleMotion(visible) {
    clearTimeout(motionTimer);
    if (visible && !motion && !document.hidden) motionTimer = setTimeout(loadMotion, 600);
  }
  const visibility = window.IntersectionObserver && new IntersectionObserver(entries => {
    for (const item of entries) {
      if (item.target.isConnected) scheduleMotion(item.isIntersecting);
    }
  });
  function watchHero() {
    visibility?.disconnect();
    scheduleMotion(false);
    const hero = body.querySelector(dogHero);
    if (!hero || motion || document.hidden) return;
    if (visibility) visibility.observe(hero);
    else scheduleMotion(true);
  }
  document.addEventListener("visibilitychange", watchHero);
  window.addEventListener("online", watchHero);
  body.addEventListener("questly:content", watchHero);
  watchHero();

  const bottomNav = body.querySelector(".preview-bottom");
  if (bottomNav && window.ResizeObserver) {
    const root = document.documentElement;
    function reserveBottomSpace() {
      const height = Math.ceil(bottomNav.getBoundingClientRect().height);
      if (height) {
        root.style.setProperty("--preview-bottom-clearance", "calc(" + height + "px + var(--preview-bottom-offset) + var(--preview-bottom-gap))");
      } else {
        root.style.removeProperty("--preview-bottom-clearance");
      }
    }
    reserveBottomSpace();
    // Watch the bar's padding as well as its content. CSS adds any offset below the bar.
    new ResizeObserver(reserveBottomSpace).observe(bottomNav, { box: "border-box" });
  }

  // Keep the picker next to its trigger without trapping the rest of the page.
  let dropdown;
  function closeDropdown(restoreFocus = false) {
    if (!dropdown) return;
    const { panel, trigger } = dropdown;
    dropdown = null;
    trigger.setAttribute("aria-expanded", "false");
    panel.hidden = true;
    if (restoreFocus && trigger.isConnected) trigger.focus({ preventScroll: true });
  }

  function positionDropdown() {
    if (!dropdown) return;
    const { trigger, panel } = dropdown;
    const rect = trigger.getBoundingClientRect();
    const gap = 8;
    const top = Math.max(gap, body.querySelector(".preview-header")?.getBoundingClientRect().bottom || 0);
    const bottom = bottomNav?.offsetHeight ? bottomNav.getBoundingClientRect().top : innerHeight;
    if (!trigger.isConnected || rect.bottom <= 0 || rect.top >= bottom
        || (!trigger.closest("header") && rect.bottom <= top)) return closeDropdown();
    const above = rect.top - top - gap;
    const below = bottom - rect.bottom - gap * 2;
    const flip = below < Math.min(panel.scrollHeight, 230) && above > below;
    panel.style.maxHeight = Math.max(0, flip ? above : below) + "px";
    const x = rect.left > innerWidth / 2 ? rect.right - panel.offsetWidth : rect.left;
    panel.style.left = Math.max(12, Math.min(x, innerWidth - panel.offsetWidth - 12)) + "px";
    panel.style.top = (flip ? rect.top - gap - panel.offsetHeight : rect.bottom + gap) + "px";
  }

  function toggleDropdown(trigger) {
    const same = dropdown?.trigger === trigger;
    closeDropdown();
    if (same) return;
    const panel = document.getElementById(trigger.getAttribute("aria-controls"));
    if (!panel) return;
    const next = panel.querySelector(".language-picker input[name=next]");
    if (next) next.value = location.pathname + location.search;
    dropdown = { trigger, panel };
    trigger.setAttribute("aria-expanded", "true");
    panel.hidden = false;
    positionDropdown();
    const selected = panel.querySelector('[aria-current="true"]') || panel.querySelector("a, button");
    selected?.focus({ preventScroll: true });
    if (selected) panel.scrollTop = Math.max(0, selected.offsetTop - panel.clientHeight / 2);
  }

  const openFilter = () => body.querySelector(".data-columns[open], .history-dates[open]");
  function dismissOutside(event) {
    const filter = openFilter();
    if (filter && !filter.contains(event.target)) filter.open = false;
    if (dropdown && !dropdown.trigger.contains(event.target) && !dropdown.panel.contains(event.target)) {
      closeDropdown();
    }
  }
  document.addEventListener("focusin", dismissOutside);
  document.addEventListener("click", dismissOutside, true);
  window.addEventListener("scroll", positionDropdown, { passive: true });
  window.addEventListener("resize", positionDropdown);
  body.addEventListener("keydown", event => {
    if (event.key === "Escape") {
      const filter = openFilter();
      if (!filter && !dropdown) return;
      event.preventDefault();
      if (filter) closeFilter(filter);
      else closeDropdown(true);
    } else if (event.key === "ArrowDown" && event.target.matches("[data-preview-dropdown]")) {
      event.preventDefault();
      toggleDropdown(event.target);
    } else if (dropdown && !event.target.matches("select") && ["ArrowUp", "ArrowDown"].includes(event.key)) {
      const options = [...dropdown.panel.querySelectorAll("a, button, select")];
      const step = event.key === "ArrowUp" ? -1 : 1;
      event.preventDefault();
      options[(options.indexOf(event.target) + step + options.length) % options.length]?.focus();
    }
  });

  function setMenu(open) {
    body.classList.toggle("open", open);
    for (const button of body.querySelectorAll("[data-preview-menu][aria-expanded]")) {
      button.setAttribute("aria-expanded", String(open));
    }
  }

  function refreshAssignment(form, changed) {
    const summary = form.querySelector(".quest-summary");
    if (!summary) return;
    const all = form.querySelector("[data-all-children]");
    const chosen = [...form.querySelectorAll('input[name="assigned_to"]:checked')];
    if (changed === all && all.checked) {
      for (const input of chosen) input.checked = false;
      chosen.length = 0;
    }
    if (chosen.length) all.checked = false;
    const missing = !all.checked && !chosen.length;
    form.querySelector("button.btn--primary").disabled = missing;
    const labels = summary.dataset;
    const audience = missing ? labels.none : all.checked ? labels.all : chosen.length === 1
      ? labels.one.replace("{0}", () => chosen[0].dataset.name) : labels.many.replace("{0}", chosen.length);
    const { repeat, times_per_period: times, points } = form.elements;
    form.querySelector("[data-times-title]").textContent = repeat.selectedOptions[0].dataset.timesLabel;
    form.querySelector(".task-icon-picker > span").textContent = form.elements.emoji.value;
    const frequency = times.value === "1" ? labels[repeat.value + "One"]
      : labels[repeat.value].replace("{0}", times.value || "—");
    const reward = points.value === "1" ? labels.point : labels.points.replace("{0}", points.value || "—");
    summary.textContent = [audience, frequency, reward].join(" · ");
  }

  body.addEventListener("input", event => {
    if (event.target.matches(".task-editor :is([name=emoji], [data-all-children], [name=assigned_to], [name=points], [name=repeat], [name=times_per_period])")) {
      refreshAssignment(event.target.form, event.target);
    }
  });

  // Some mobile keyboards resize only the visual viewport, leaving 100dvh unchanged.
  function fitTaskEditor(dialog) {
    const viewport = window.visualViewport;
    if (!viewport) return;
    function fit() {
      if (viewport.scale !== 1) return;
      dialog.style.setProperty("--task-height", viewport.height + "px");
      dialog.style.setProperty("--task-top", viewport.offsetTop + "px");
    }
    fit();
    viewport.addEventListener("resize", fit);
    viewport.addEventListener("scroll", fit);
    dialog.addEventListener("close", () => {
      viewport.removeEventListener("resize", fit);
      viewport.removeEventListener("scroll", fit);
    }, { once: true });
  }

  // Keep only editable values. A fresh form supplies the CSRF and idempotency tokens.
  const draftKey = "questly:points-pending";
  const editable = ["kid_id", "amount", "reason"];
  let pendingPoints;
  document.addEventListener("submit", event => {
    const form = event.target;
    if (event.defaultPrevented || !form.matches("form[data-points-preview]")) return;
    pendingPoints = {
      dialog: form.closest("dialog").id, scope: form.elements.member_scope.value,
      token: form.elements.idempotency_key.value,
      fields: Object.fromEntries(editable.map(name => [name, form.elements[name].value]))
    };
    if (!form.hasAttribute("data-partial-form")) {
      try { sessionStorage.setItem(draftKey, JSON.stringify(pendingPoints)); } catch { /* Optional storage. */ }
    }
  }, true);

  function restorePoints() {
    const draft = pendingPoints;
    pendingPoints = null;
    if (!draft?.token || !draft.fields) return;
    const error = [...document.querySelectorAll("[data-rejected-points]")]
      .find(node => node.dataset.rejectedPoints === draft.token);
    const dialog = document.getElementById(draft.dialog);
    const form = dialog?.querySelector("form[data-points-preview]");
    if (!error || !form || form.elements.member_scope.value !== draft.scope) return;
    if (![...form.elements.kid_id.options].some(option => option.value === draft.fields.kid_id)) return;
    for (const name of editable) form.elements[name].value = draft.fields[name];
    previewBalance(form);
    const message = document.createElement("p");
    message.setAttribute("role", "alert");
    message.dataset.pointsError = "";
    message.className = "flash flash--warn";
    message.textContent = error.querySelector(".flash__text").textContent;
    error.remove();
    form.prepend(message);
    dialog.showModal();
  }
  try {
    const saved = sessionStorage.getItem(draftKey);
    sessionStorage.removeItem(draftKey);
    if (saved) pendingPoints = JSON.parse(saved);
  } catch { /* A private browser can disable session storage. */ }
  restorePoints();
  document.addEventListener("questly:content", restorePoints);

  function previewBalance(form) {
    const child = form.elements.kid_id;
    const amount = form.elements.amount;
    const output = form.elements.projected_balance;
    const selected = child.selectedOptions[0];
    if (selected?.dataset.walletUrl) form.elements.next.value = selected.dataset.walletUrl;
    const initial = Number(selected?.dataset.balance);
    const delta = amount.valueAsNumber;
    const valid = Number.isFinite(initial) && amount.validity.valid && Number.isInteger(delta);
    const projected = initial + (form.elements.negate ? -delta : delta);
    const insufficient = valid && form.elements.negate && projected < Number(form.dataset.floor);
    form.querySelector("[data-balance-warning]").hidden = !insufficient;
    const confirm = form.querySelector("[data-confirm-points]");
    confirm.disabled = !valid || !!insufficient;
    confirm.textContent = confirm.dataset.confirmPoints.replace(/\{([01])\}/g,
      (_, index) => index === "0" ? selected?.textContent || "—" : valid ? String(delta) : "—");
    output.value = valid && !insufficient ? String(projected) : "—";
  }

  function fillRewardEditor(dialog, trigger) {
    const form = dialog.querySelector("form.formgrid");
    const tile = trigger.closest(".reward-tile");
    const values = JSON.parse(trigger.dataset.rewardEdit);
    form.setAttribute("action", tile.querySelector(".reward-menu form").getAttribute("action"));
    form.querySelector('[value="delete"]').dataset.confirm = trigger.dataset.deleteLabel;
    const icons = form.elements.emoji;
    icons.querySelector("[data-custom]")?.remove();
    if (!Array.from(icons.options).some(option => option.value === values.emoji)) {
      const extra = new Option(values.emoji, values.emoji);
      extra.dataset.custom = "";
      icons.add(extra);
    }
    for (const [name, value] of Object.entries(values)) form.elements.namedItem(name).value = value;
    form.querySelector('[name="stock_mode"]:checked').dispatchEvent(new Event("change"));
    dialog.addEventListener("close", () => form.reset(), { once: true });
  }

  body.addEventListener("click", event => {
    const picker = event.target.closest("[data-preview-dropdown]");
    if (picker) {
      toggleDropdown(picker);
      return;
    }
    if (event.target.closest(".preview-dropdown a, .reward-menu button")) closeDropdown(true);
    const menu = event.target.closest("[data-preview-menu]");
    if (menu) setMenu(!body.classList.contains("open"));
    if (event.target.closest("aside a[href]")) setMenu(false);

    const close = event.target.closest("[data-preview-close]");
    if (close) close.closest("dialog")?.close();
    const trigger = event.target.closest("[data-preview-dialog]");
    if (!trigger || trigger.disabled) return;
    const id = trigger.dataset.previewDialog;
    let dialog = document.getElementById(id);
    if (!dialog && id.startsWith("preview-redeem-")) {
      const template = trigger.closest(".reward-tile")?.querySelector("template[data-checkout]");
      if (template) {
        dialog = template.content.firstElementChild.cloneNode(true);
        template.after(dialog);
        dialog.addEventListener("close", () => dialog.remove(), { once: true });
      }
    }
    if (dialog?.showModal && !dialog.open) {
      event.preventDefault();
      if (trigger.dataset.rewardEdit) fillRewardEditor(dialog, trigger);
      const pointsForm = dialog.querySelector("form[data-points-preview]");
      if (pointsForm) {
        pointsForm.reset();
        pointsForm.querySelector("[data-points-error]")?.remove();
        previewBalance(pointsForm);
      }
      // Reuse the new task menu instead of rendering every option for every task.
      const icon = dialog.querySelector("select[data-task-icon]");
      const choices = icon && document.querySelector("#preview-quest-new select[name=emoji]");
      if (choices && icon.options.length === 1) {
        const current = icon.value;
        if (Array.from(choices.options).some(option => option.value === current)) icon.replaceChildren();
        for (const group of choices.children) icon.append(group.cloneNode(true));
        icon.value = current;
      }
      if (dialog.matches(".task-editor")) {
        refreshAssignment(dialog.querySelector("form.formgrid"));
        fitTaskEditor(dialog);
      }
      dialog.showModal();
    }
  });

  body.addEventListener("input", event => {
    const form = event.target.closest("form[data-points-preview]");
    if (form) previewBalance(form);
  });

  body.addEventListener("change", event => {
    const form = event.target.closest("form[data-points-preview]");
    if (form) previewBalance(form);
    const field = event.target.closest("[data-preview-submit]");
    if (field?.form) {
      if (field.form.requestSubmit) field.form.requestSubmit();
      else field.form.submit();
    }
  });

  body.addEventListener("keydown", event => {
    if (event.key === "Escape" && body.classList.contains("open")) setMenu(false);
  });

  let stopRewardRotation;

  function startRewardRotation() {
    stopRewardRotation?.();
    const grid = body.querySelector(".rotating-rewards");
    if (!grid || document.hidden) return;

    const viewport = grid.parentElement;
    const carousel = viewport.parentElement;
    const listeners = new AbortController();
    const options = { signal: listeners.signal };
    const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
    const pageSize = 3;
    let timer, animation, drag, neighbor;
    let distance = 0, offset = 0;
    let dragged = false;

    // A temporary, inert page also handles wrapping when there are only 4 or 5 prizes.
    function prepare(direction) {
      if (neighbor?.direction === direction) return;
      neighbor?.remove();
      distance = grid.getBoundingClientRect().width + parseFloat(getComputedStyle(grid).columnGap);
      const tiles = grid.children;
      neighbor = document.createElement("div");
      neighbor.className = "rewards reward-neighbor";
      neighbor.direction = direction;
      neighbor.inert = true;
      neighbor.setAttribute("aria-hidden", "true");
      neighbor.style.left = direction * distance + "px";
      for (let i = 0; i < pageSize; i++) {
        const index = (tiles.length + direction * pageSize + i) % tiles.length;
        const tile = tiles[index].cloneNode(true);
        tile.hidden = false;
        neighbor.append(tile);
      }
      grid.append(neighbor);
    }

    function settle(direction) {
      animation?.cancel();
      animation = null;
      neighbor?.remove();
      neighbor = null;
      grid.style.transform = "";
      offset = 0;
      if (!direction) return;
      for (let i = 0; i < pageSize; i++) {
        if (direction < 0) grid.prepend(grid.lastElementChild);
        else grid.append(grid.firstElementChild);
      }
      Array.from(grid.children).forEach((tile, index) => { tile.hidden = index >= pageSize; });
    }

    const translate = x => "translateX(" + x + "px)";
    function slide(direction) {
      if (animation) return;
      if (reducedMotion.matches || !grid.animate) {
        settle(direction);
        return;
      }
      if (direction) prepare(direction);
      animation = grid.animate([
        { transform: translate(offset) },
        { transform: translate(-direction * distance) },
      ], { duration: direction ? 320 : 180, easing: "cubic-bezier(.22,.7,.25,1)" });
      animation.onfinish = () => settle(direction);
    }

    function schedule() {
      clearInterval(timer);
      timer = setInterval(() => {
        if (drag || animation || carousel.querySelector(":focus-visible") ||
            (matchMedia("(hover: hover)").matches && carousel.matches(":hover")) ||
            body.querySelector("dialog[open]")) return;
        slide(1);
      }, 5000);
    }

    carousel.addEventListener("click", event => {
      const step = event.target.closest("[data-reward-step]");
      if (!step || drag) return;
      schedule();
      slide(Number(step.dataset.rewardStep));
    }, options);
    viewport.addEventListener("pointerdown", event => {
      if (!event.isPrimary || event.button !== 0) return;
      dragged = !!animation;
      if (animation) return;
      drag = { id: event.pointerId, x: event.clientX, y: event.clientY };
    }, options);
    viewport.addEventListener("pointermove", event => {
      if (drag?.id !== event.pointerId) return;
      const dx = event.clientX - drag.x;
      if (!dragged) {
        const dy = event.clientY - drag.y;
        if (Math.max(Math.abs(dx), Math.abs(dy)) < 8) return;
        if (Math.abs(dy) >= Math.abs(dx)) {
          drag = null;
          return;
        }
        dragged = true;
        viewport.setPointerCapture(event.pointerId);
      }
      prepare(dx < 0 ? 1 : -1);
      offset = Math.max(-distance, Math.min(dx, distance));
      grid.style.transform = translate(offset);
    }, options);

    function endDrag(event) {
      if (event.type === "lostpointercapture" && event.target !== viewport) return;
      if (drag?.id !== event.pointerId) return;
      drag = null;
      if (!dragged) return;
      const committed = event.type === "pointerup" && Math.abs(offset) >= Math.min(distance * .18, 64);
      slide(committed ? -Math.sign(offset) : 0);
      schedule();
    }
    for (const name of ["pointerup", "pointercancel", "lostpointercapture"]) {
      window.addEventListener(name, endDrag, options);
    }
    // A browser may synthesize a click after the swipe, including a short snap-back.
    viewport.addEventListener("click", event => {
      if (event.detail && (dragged || animation)) {
        event.preventDefault();
        event.stopPropagation();
      }
    }, { ...options, capture: true });

    schedule();
    stopRewardRotation = () => {
      clearInterval(timer);
      listeners.abort();
      settle(0);
      stopRewardRotation = null;
    };
  }
  startRewardRotation();
  document.addEventListener("visibilitychange", startRewardRotation);

  function closeFilter(filter) {
    filter.open = false;
    filter.querySelector("summary").focus({ preventScroll: true });
  }
  function updateColumnCount(columns) {
    columns.querySelector(".column-count span").textContent = columns.querySelectorAll("input:checked").length;
  }
  body.addEventListener("change", event => {
    const columns = event.target.closest(".data-columns");
    if (columns) updateColumnCount(columns);
  });
  body.addEventListener("click", event => {
    const clear = event.target.closest("[data-clear-dates]");
    if (!clear) return;
    for (const input of clear.form.querySelectorAll("input[type=date]")) input.value = "";
    if (clear.form.requestSubmit) clear.form.requestSubmit();
    else clear.form.submit();
  });
  body.addEventListener("submit", event => {
    const filter = event.target.closest(".data-columns") || event.target.querySelector(".history-dates[open]");
    if (filter) closeFilter(filter);
  });
  // The toggle event runs after submit has collected the chosen columns.
  body.addEventListener("toggle", event => {
    const filter = event.target;
    if (filter.open) return;
    if (filter.matches(".data-columns")) {
      filter.querySelector("form").reset();
      updateColumnCount(filter);
    } else if (filter.matches(".history-dates")) {
      // Only discard unapplied dates. Search and status share this form.
      for (const input of filter.querySelectorAll("input[type=date]")) input.value = input.defaultValue;
    }
  }, true);

  body.addEventListener("questly:content", () => {
    startRewardRotation();
    closeDropdown();
    setMenu(false);
  });
})();
