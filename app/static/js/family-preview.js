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
    const menu = event.target.closest("[data-preview-menu]");
    if (menu) setMenu(!body.classList.contains("open"));
    if (event.target.closest("aside a[href]")) setMenu(false);

    const close = event.target.closest("[data-preview-close]");
    if (close) close.closest("dialog")?.close();
    const trigger = event.target.closest("[data-preview-dialog]");
    const dialog = trigger && document.getElementById(trigger.dataset.previewDialog);
    if (dialog?.showModal && !dialog.open) {
      event.preventDefault();
      const pointsForm = dialog.querySelector("form[data-points-preview]");
      if (pointsForm) previewBalance(pointsForm);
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

  body.addEventListener("questly:content", () => setMenu(false));
})();
