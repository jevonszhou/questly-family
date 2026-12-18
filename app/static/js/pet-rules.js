(() => {
  const form = document.querySelector(".rules-form");
  const { max_hp: limit, ratio_denominator: points, ratio_numerator: hp, enabled } = form.elements;
  const summary = form.querySelector(".rule-summary");
  const labels = summary.dataset;

  function refresh() {
    const invalid = [limit, points, hp].find(input => !input.validity.valid);
    summary.classList.toggle("is-invalid", Boolean(invalid));
    if (invalid) {
      const label = invalid.labels[0].textContent.trim();
      summary.textContent = labels.range.replace("{0}", label).replace("{1}", invalid.min).replace("{2}", invalid.max);
    } else if (!enabled.checked) {
      summary.textContent = labels.off;
    } else if (!form.querySelector("[name=apply_kinds]:checked")) {
      summary.textContent = labels.empty;
    } else {
      summary.textContent = points.valueAsNumber === 1
        ? labels.one.replace("{0}", hp.valueAsNumber)
        : labels.rate.replace("{0}", points.valueAsNumber).replace("{1}", hp.valueAsNumber);
    }
  }

  form.addEventListener("input", event => {
    if (event.target.name !== "reason") refresh();
  });
  window.addEventListener("pageshow", refresh);
  refresh();
})();
