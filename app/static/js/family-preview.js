/* The shared preview shell uses existing forms and same-document navigation. */
(() => {
  const body = document.querySelector("body.preview-ui");
  if (!body) return;

  // The family layout uses system fonts. Keep optional display fonts off the render path.
  const fonts = document.querySelector("link[data-preview-fonts]");
  if (fonts) {
    const apply = () => { fonts.media = "all"; };
    if (fonts.sheet) apply();
    else fonts.addEventListener("load", apply, { once: true });
  }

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
    form.querySelector('button[type="submit"]').disabled = !valid || !!insufficient;
    output.value = valid && !insufficient ? String(projected) : "—";
  }

  body.addEventListener("click", event => {
    const picker = event.target.closest("[data-preview-dropdown]");
    if (picker) {
      toggleDropdown(picker);
      return;
    }
    if (event.target.closest(".preview-dropdown a")) closeDropdown(true);
    const menu = event.target.closest("[data-preview-menu]");
    if (menu) setMenu(!body.classList.contains("open"));
    if (event.target.closest("aside a[href]")) setMenu(false);

    const close = event.target.closest("[data-preview-close]");
    if (close) close.closest("dialog")?.close();
    const trigger = event.target.closest("[data-preview-dialog]");
    const dialog = trigger && !trigger.disabled && document.getElementById(trigger.dataset.previewDialog);
    if (dialog?.showModal && !dialog.open) {
      event.preventDefault();
      const pointsForm = dialog.querySelector("form[data-points-preview]");
      if (pointsForm) previewBalance(pointsForm);
      // Reuse the new task menu instead of rendering every option for every task.
      const icon = dialog.querySelector("select[data-task-icon]");
      const choices = icon && document.querySelector("#preview-quest-new select[name=emoji]");
      if (choices && icon.options.length === 1) {
        const current = icon.value;
        if (Array.from(choices.options).some(option => option.value === current)) icon.replaceChildren();
        for (const group of choices.children) icon.append(group.cloneNode(true));
        icon.value = current;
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

  let rotation, rewardFade;

  function changeRewards(grid, direction) {
    const rotate = () => {
      // Wrap incomplete groups to keep all three positions filled.
      for (let i = 0; i < 3; i++) {
        if (direction < 0) grid.prepend(grid.lastElementChild);
        else grid.append(grid.firstElementChild);
      }
      Array.from(grid.children).forEach((tile, index) => { tile.hidden = index >= 3; });
    };
    if (!grid.animate || matchMedia("(prefers-reduced-motion: reduce)").matches) {
      rotate();
      return;
    }
    const fade = grid.animate({ opacity: [1, 0] }, { duration: 140, easing: "ease-in" });
    rewardFade = fade;
    fade.onfinish = () => {
      if (rewardFade !== fade || !grid.isConnected || body.querySelector("dialog[open]")) return;
      rotate();
      rewardFade = grid.animate({ opacity: [0, 1] }, { duration: 180, easing: "ease-out" });
    };
  }

  function startRewardRotation() {
    clearInterval(rotation);
    rewardFade?.cancel();
    rewardFade = null;
    const grid = body.querySelector(".rotating-rewards");
    if (!grid || document.hidden) return;
    const toggle = grid.closest(".card").querySelector(".rotation-toggle");
    rotation = setInterval(() => {
      if (toggle.getAttribute("aria-pressed") === "true" || grid.matches(":focus-within") ||
          (matchMedia("(hover: hover)").matches && grid.parentElement.matches(":hover")) ||
          body.querySelector("dialog[open]")) return;
      changeRewards(grid, 1);
    }, 5000);
  }
  startRewardRotation();
  document.addEventListener("visibilitychange", startRewardRotation);
  body.addEventListener("click", event => {
    const toggle = event.target.closest(".rotation-toggle");
    const step = event.target.closest("[data-reward-step]");
    if (!toggle && !step) return;
    if (toggle) toggle.setAttribute("aria-pressed", toggle.getAttribute("aria-pressed") !== "true");
    startRewardRotation();
    if (step) changeRewards(step.closest(".reward-carousel").querySelector(".rotating-rewards"), Number(step.dataset.rewardStep));
  });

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
