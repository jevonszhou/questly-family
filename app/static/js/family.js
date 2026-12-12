// Delegation keeps the dialog functional after a partial page replacement.
(() => {
  function preview(form) {
    const output = form.querySelector("output");
    const amount = form.elements.amount.valueAsNumber;
    const balance = Number(output.dataset.balance);
    const after = balance + (form.elements.negate.value ? -amount : amount);
    const valid = form.elements.amount.validity.valid && after >= 0;
    output.textContent = valid ? "当前 " + balance + " 分，预计剩余 " + after + " 分"
      : after < 0 ? "可用积分不足" : "请输入 1 至 1000 的整数";
    form.querySelector('button[type="submit"]').disabled = !valid;
  }
  document.addEventListener("click", event => {
    const button = event.target.closest("[data-adjust]");
    if (button) {
      const modal = button.closest(".q-overview").querySelector(".q-dialog");
      const form = modal.querySelector("form");
      const deduct = button.dataset.adjust === "minus";
      form.reset();
      form.elements.negate.value = deduct ? "1" : "";
      form.querySelector("[data-direction]").textContent = deduct ? "扣分" : "加分";
      preview(form);
      modal.showModal();
    }
    const cancel = event.target.closest(".q-dialog [data-close-adjustment]");
    if (cancel) cancel.closest("dialog").close();
  });
  document.addEventListener("input", event => {
    if (event.target.matches('.q-dialog [name="amount"]')) preview(event.target.form);
  });
})();

// Keep these controls usable after a partial navigation replaces the main element.
document.addEventListener("input", event => {
  const el = event.target;
  const catalog = el.closest(".q-tools")?.closest(".q-catalog");
  if (catalog) {
    const value = selector => catalog.querySelector(selector)?.value || "";
    const name = value("[data-query]").trim().toLowerCase();
    const state = value("[data-state]");
    const kid = value("[data-child]");
    const mode = value("[data-mode]");
    let count = 0;
    for (const row of catalog.querySelectorAll("[data-item]")) {
      const data = row.dataset;
      row.hidden = !data.item.toLowerCase().includes(name) ||
        !!(state && data.status !== state) || !!(mode && data.kind !== mode) ||
        !!(kid && data.kids && !data.kids.split(" ").includes(kid));
      for (const line of row.querySelectorAll("[data-for]")) {
        line.hidden = !!kid && kid !== line.dataset.for;
      }
      if (!row.hidden) count++;
    }
    catalog.querySelector("[data-matches]").textContent = count ? count + " 项" : "没有匹配项";
  }
  if (el.matches("[data-species]")) {
    el.parentElement.querySelector(".q-face").textContent =
      {cat:"🐱", dog:"🐶", rabbit:"🐰", dinosaur:"🦖"}[el.value];
  }
  const preview = el.form?.querySelector("[data-rule-preview]");
  if (preview) {
    const fields = el.form.elements;
    const n = fields.ratio_numerator.valueAsNumber;
    const d = fields.ratio_denominator.valueAsNumber;
    const change = Math.trunc(10 * n / d);
    preview.textContent = !fields.enabled.checked || !el.form.querySelector("[name=apply_kinds]:checked")
      ? "积分变化不影响宠物生命值"
      : !fields.ratio_numerator.validity.valid || !fields.ratio_denominator.validity.valid
        ? "请检查比例" : "所选类型每笔变动 10 分对应 " + change + " 点生命值，实际变化受上下限约束";
  }
});
