document.querySelectorAll("[data-open-sheet]").forEach((button) => {
  const sheet = document.getElementById(button.dataset.openSheet);
  button.addEventListener("click", () => sheet.showModal());
  sheet.querySelector("[data-close-sheet]").addEventListener("click", () => sheet.close());
  sheet.addEventListener("click", (event) => {
    if (event.target === sheet) sheet.close();
  });
});

const releaseButtons = document.querySelectorAll(".release-timeline__item");
releaseButtons.forEach((button) => {
  button.addEventListener("click", () => {
    releaseButtons.forEach((item) => {
      const selected = item === button;
      item.setAttribute("aria-pressed", String(selected));
      document.getElementById(item.getAttribute("aria-controls")).hidden = !selected;
    });
  });
});
