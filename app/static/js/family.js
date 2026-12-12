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
