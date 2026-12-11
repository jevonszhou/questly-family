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
  status.textContent = "正在发送验证码…";
  try {
    const response = await fetch(registrationForm.getAttribute("action"), {
      method: "POST", headers: { Accept: "application/json" }, body: payload,
    });
    const result = response.status === 429 ? { message: "请求过于频繁，请稍后再试。" } : await response.json();
    status.textContent = result.message;
    if (response.ok && address.value === email) registrationForm.elements.namedItem("code").focus();
  } catch {
    status.textContent = "验证码发送失败，请稍后重试。";
  } finally {
    sendCode.disabled = false;
  }
});
