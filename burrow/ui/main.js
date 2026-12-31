// Asks Python for the state once a second and lets each part of the page draw itself.

import { app, ask, call, hideNotice, showNotice } from "./app.js";
import { closeDialog, isDialogOpen, openLeftovers, openRecovery, openSettings } from "./dialogs.js";
import { $ } from "./dom.js";
import { clearSelection, draw, resetView, view } from "./files.js";
import { drawLockScreen, setUpLockScreen } from "./lock_screen.js";
import { forgetPictures } from "./pictures.js";
import { drawHealth } from "./health.js";
import { drawQuestions } from "./questions.js";
import { drawDisks } from "./room.js";
import { addFiles } from "./selection.js";
import { say, translatePage, useLanguage } from "./text.js";
import { drawFilm, drawJob, setUpWork } from "./work.js";

const UPDATE_EVERY = 1000;
const TOUCH_EVERY = 20_000;

let wasOpen = null;
let shownRevision = -1;
let shownResult = 0;
let areLeftoversShown = false;

app.update = async () => {
  const state = await ask("get_state");
  app.state = state;
  if (state.is_open !== wasOpen) {
    wasOpen = state.is_open;
    shownRevision = -1;
    showScreen(state);
  }
  $("#lock-waiting").hidden = !state.kept_folders_wait;
  if (!state.is_open) return;

  drawQuestions(view.isVault ? state.questions : []);
  if (state.revision !== shownRevision) {
    shownRevision = state.revision;
    await draw();
  }
  drawHealth(state, view.isVault);
  drawDisks();
  drawFilm(state.film);
  drawJob(state);
  if (state.result && state.result.time !== shownResult) {
    shownResult = state.result.time;
    showNotice(say(state.result), state.result.kind);
  }
  if (!state.leftovers) {
    areLeftoversShown = false;
  } else if (!areLeftoversShown && !isDialogOpen() && !state.job) {
    areLeftoversShown = true;
    openLeftovers(state.leftovers);
  }
};

function showScreen({ is_open: isOpen, other_backup: otherBackup }) {
  $("#lock-screen").hidden = isOpen;
  $("#app").hidden = !isOpen;
  if (isOpen) {
    $("#other-tab").hidden = !otherBackup;
    $("#other-name").textContent = otherBackup ?? "";
    return;
  }
  // Nothing of the vault may stay in a locked window.
  forgetPictures();
  resetView();
  showTab("vault");
  drawQuestions([]);
  hideNotice();
  if (isDialogOpen()) closeDialog();
  drawLockScreen();
}

function showTab(name) {
  view.tab = name;
  $("#add-buttons").hidden = name !== "vault";
  for (const tab of document.querySelectorAll(".tab")) {
    tab.classList.toggle("active", tab.dataset.tab === name);
  }
}

async function openTab(name) {
  if (view.tab === name) return;
  view.folders = [];
  view.filter = "";
  $("#search").value = "";
  view.selected.clear();
  showTab(name);
  drawHealth(app.state, view.isVault);
  await draw();
  if (name === "other") await loadOtherBackup();
}

async function loadOtherBackup() {
  if ((await call("load_other_backup")) && !view.isVault) draw();
}

function redraw() {
  drawQuestions(view.isVault ? app.state.questions : [], true);
  draw();
}

function setUpControls() {
  for (const tab of document.querySelectorAll(".tab")) tab.onclick = () => openTab(tab.dataset.tab);
  for (const button of document.querySelectorAll("#view-switch button")) {
    button.onclick = async () => {
      const showAsGrid = button.dataset.view === "grid";
      app.state.preferences = await call("set_preferences", { show_as_grid: showAsGrid });
      draw();
    };
  }
  let searchTimer = 0;
  $("#search").oninput = () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(clearSelection, 250);
  };
  $("#refresh").onclick = async () => {
    if (view.isVault) await call("refresh");
    else await loadOtherBackup();
    app.update();
  };
  $("#add-folder").onclick = () => addFiles(true);
  $("#add-files").onclick = () => addFiles(false);
  $("#open-settings").onclick = () => openSettings(redraw);
  $("#open-recovery").onclick = openRecovery;
  $("#lock").onclick = async () => {
    await call("lock");
    app.update();
  };
  $("#notice button").onclick = hideNotice;

  // Using the page keeps the vault open.
  let touched = 0;
  for (const event of ["click", "keydown"]) {
    addEventListener(event, () => {
      if (Date.now() - touched < TOUCH_EVERY) return;
      touched = Date.now();
      ask("touch");
    });
  }
}

async function start() {
  const { language } = await ask("get_state");
  await useLanguage(language);
  translatePage();
  setUpControls();
  setUpLockScreen();
  setUpWork();
  for (;;) {
    try {
      await app.update();
    } catch (error) {
      console.error(error);
    }
    await new Promise((resolve) => setTimeout(resolve, UPDATE_EVERY));
  }
}

if (window.pywebview?.api?.get_state) start();
else addEventListener("pywebviewready", start, { once: true });
