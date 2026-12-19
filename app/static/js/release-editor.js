document.querySelector("#editor").addEventListener("click", (event) => {
  const add = event.target.closest("[data-add-note]");
  if (add) {
    const tpl = document.getElementById("note-template");
    tpl.before(tpl.content.cloneNode(true));
    tpl.previousElementSibling.querySelector("textarea").focus();
  }
  if (event.target.closest("[data-drop-note]")) {
    const group = event.target.closest("fieldset");
    if (group.form.querySelectorAll("fieldset").length > 1) group.remove();
    else group.querySelectorAll("textarea, input").forEach(input => { input.value = ""; });
  }
});
