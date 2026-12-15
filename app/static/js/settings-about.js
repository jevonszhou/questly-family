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
  const timeline = release.closest(".release-timeline");
  for (const button of timeline.querySelectorAll(".release-timeline__item")) {
    const selected = button === release;
    button.setAttribute("aria-pressed", String(selected));
    document.getElementById(button.getAttribute("aria-controls")).hidden = !selected;
  }
  // Keep the chosen version in view without scrolling the dialog or page.
  const item = release.getBoundingClientRect();
  const rail = timeline.getBoundingClientRect();
  timeline.scrollLeft += item.left + item.width / 2 - rail.left - rail.width / 2;
});

document.addEventListener("keydown", (event) => {
  const current = event.target.closest(".release-timeline__item");
  if (!current || event.altKey || event.ctrlKey || event.metaKey) return;
  const timeline = current.parentElement;
  const next = {
    ArrowLeft: current.previousElementSibling,
    ArrowRight: current.nextElementSibling,
    Home: timeline.firstElementChild,
    End: timeline.lastElementChild,
  }[event.key];
  if (!(next instanceof HTMLButtonElement)) return;
  event.preventDefault();
  next.focus({ preventScroll: true });
  next.click();
});
