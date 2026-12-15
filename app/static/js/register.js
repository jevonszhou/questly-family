const registrationForm = document.querySelector("[data-registration-form]");
const sendCode = registrationForm.querySelector('button[value="send-code"]');
const address = registrationForm.elements.namedItem("email");
const status = registrationForm.querySelector("[data-registration-status]");

sendCode.type = "button";

sendCode.addEventListener("click", async (event) => {
  event.preventDefault();
  if (!address.reportValidity()) return;

  const email = address.value;
  const payload = new URLSearchParams({
    action: "send-code",
    email,
    _csrf: registrationForm.elements.namedItem("_csrf").value,
  });
  sendCode.disabled = true;
  status.textContent = status.dataset.sending;
  try {
    const response = await fetch(registrationForm.getAttribute("action"), {
      method: "POST", headers: { Accept: "application/json" }, body: payload,
    });
    const result = response.status === 429 ? { message: status.dataset.limited } : await response.json();
    status.textContent = result.message || status.dataset.failed;
    if (response.ok && address.value === email) registrationForm.elements.namedItem("code").focus();
  } catch {
    status.textContent = status.dataset.failed;
  } finally {
    sendCode.disabled = false;
  }
});
