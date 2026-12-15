// The password fields remain usable without JavaScript.
document.querySelectorAll(".auth-reveal").forEach((button) => {
  const input = document.getElementById(button.getAttribute("aria-controls"));
  button.hidden = false;
  button.addEventListener("click", () => {
    const show = input.type === "password";
    input.type = show ? "text" : "password";
    button.setAttribute("aria-label", show ? button.dataset.hide : button.dataset.show);
  });
});
