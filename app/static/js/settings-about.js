document.addEventListener("click", (event) => {
  const opener = event.target.closest("[data-open-sheet]");
  if (opener) {
    const sheet = document.getElementById(opener.dataset.openSheet);
    if (sheet && !sheet.open) sheet.showModal();
    return;
  }

  const sheet = event.target.closest("dialog.about-sheet");
  if (!sheet) return;
  if (event.target === sheet || event.target.closest("[data-close-sheet]")) {
    sheet.close();
    return;
  }

  const release = event.target.closest(".release-timeline__item");
  if (!release) return;
  for (const button of sheet.querySelectorAll(".release-timeline__item")) {
    const selected = button === release;
    button.setAttribute("aria-pressed", String(selected));
    document.getElementById(button.getAttribute("aria-controls")).hidden = !selected;
  }
});
