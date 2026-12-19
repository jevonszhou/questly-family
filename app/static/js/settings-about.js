document.addEventListener("click", (event) => {
  const opener = event.target.closest("[data-open-sheet]");
  if (opener) {
    const sheet = document.getElementById(opener.dataset.openSheet);
    if (sheet && !sheet.open) {
      sheet.showModal();
      sheet.querySelector(".about-sheet__body").scrollTop = 0;
      sheet.addEventListener("close", () => {
        if (opener.isConnected) opener.focus({preventScroll: true});
      }, {once: true});
    }
    return;
  }

  const sheet = event.target.closest("dialog.about-sheet");
  if (!sheet) return;
  if (event.target === sheet || event.target.closest("[data-close-sheet]")) {
    sheet.close();
    return;
  }

  const tab = event.target.closest("[data-release-filter]");
  if (tab) {
    for (const button of sheet.querySelectorAll("[data-release-filter]")) {
      button.setAttribute("aria-pressed", String(button === tab));
    }
    const filter = tab.dataset.releaseFilter;
    for (const row of sheet.querySelectorAll("details[data-platform]")) {
      row.hidden = filter !== "all" && filter !== row.dataset.platform;
    }
    sheet.querySelector(".release-archive").hidden = filter === "harmony";
    sheet.querySelector(".release-empty").hidden = !!sheet.querySelector("details:not([hidden])");
    return;
  }
  const check = event.target.closest(".update-button");
  if (check) {
    checkRelease(check, sheet);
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
  const current = event.target.closest(".release-timeline__item, [data-release-filter]");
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

async function checkRelease(button, sheet) {
  const {dataset: labels} = button.parentElement;
  const result = button.nextElementSibling;
  const controller = new AbortController();
  const cancel = () => controller.abort();
  const timer = setTimeout(cancel, 8000);
  sheet.addEventListener("close", cancel, {once:true});
  const title = button.dataset.title || button.textContent;
  button.dataset.title = title;
  button.disabled = true;
  result.textContent = labels.busy;
  try {
    const res = await fetch(labels.updateUrl, {signal:controller.signal, cache:"no-store", redirect:"error"});
    if (!res.ok) throw new Error();
    const data = await res.json();
    if (data.status === "update" && data.version && new URL(data.url).protocol === "https:") {
      const link = document.createElement("a");
      link.href = data.url;
      link.rel = "noopener noreferrer";
      link.textContent = labels.open;
      result.replaceChildren(labels.update + " " + data.version + " · ", link);
    } else if (data.status === "unknown" || data.status === "current") {
      result.textContent = labels[data.status];
    } else throw new Error();
    button.textContent = title;
  } catch {
    result.textContent = sheet.open ? labels.failed : "";
    button.textContent = sheet.open ? labels.retry : title;
  } finally {
    clearTimeout(timer);
    sheet.removeEventListener("close", cancel);
    button.disabled = false;
  }
}
