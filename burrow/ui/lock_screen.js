// Unlocking, and setting up a vault on this computer.

import { app, ask } from "./app.js";
import { openRecovery } from "./dialogs.js";
import { $ } from "./dom.js";
import { say, t } from "./text.js";

export function drawLockScreen() {
  const isSetUp = app.state.is_set_up;
  $("#setup-fields").hidden = $("#use-code").hidden = isSetUp;
  $("#lock-submit").textContent = isSetUp ? t("Open") : t("Set up the vault");
  $("#lock-text").textContent = isSetUp
    ? t("Enter your password to see your files.")
    : t(
        "Choose a password. It protects both keys of everything that goes to Drive, and nobody can" +
          " reset it. Your browser then opens, so that you can allow access to your Drive.",
      );
  $("#password").focus();
}

const warn = (text) => {
  $("#lock-warning").textContent = text;
};

async function submit(event) {
  event.preventDefault();
  warn("");
  const isNew = !app.state.is_set_up;
  const usesCode = !$("#recovery-code").hidden;
  if (isNew && $("#password").value !== $("#password-again").value) {
    warn(t("The passwords are not the same."));
    return;
  }
  const button = $("#lock-submit");
  button.disabled = true;
  button.textContent = isNew ? t("Setting up, this can take a minute…") : t("Opening…");
  const answer = isNew
    ? await ask(
        "set_up",
        $("#password").value,
        usesCode ? $("#recovery-code").value : "",
        $("#client-id").value,
        $("#client-secret").value,
      )
    : await ask("unlock", $("#password").value);
  button.disabled = false;
  drawLockScreen();
  if (answer.error) {
    warn(say(answer.error));
    return;
  }
  for (const input of document.querySelectorAll("#lock-form input")) input.value = "";
  await app.update();
  // Without the sheet, a broken computer would mean that everything is lost.
  if (isNew && !usesCode) openRecovery();
}

export function setUpLockScreen() {
  $("#lock-form").onsubmit = submit;
  $("#use-code").onclick = () => {
    $("#recovery-code").hidden = !$("#recovery-code").hidden;
    $("#recovery-code").focus();
  };
}
