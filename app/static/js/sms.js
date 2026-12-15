(() => {
  const button = document.querySelector('[data-sms-wait]');
  if (!button) return;
  const readyAt = Date.now() + Number(button.dataset.smsWait) * 1000;
  const label = button.textContent;
  function update() {
    const remaining = Math.ceil((readyAt - Date.now()) / 1000);
    button.disabled = remaining > 0;
    button.textContent = remaining > 0 ? label + ' (' + remaining + 's)' : label;
    if (remaining > 0) window.setTimeout(update, 1000);
  }
  update();
})();
