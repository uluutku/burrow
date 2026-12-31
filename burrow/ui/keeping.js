// Folders that are backed up by themselves: the dialog in which they are chosen and timed.

import { app, call } from "./app.js";
import { checkbox, closeDialog, isDialogOpen, openDialog, smallText } from "./dialogs.js";
import { create } from "./dom.js";
import { t } from "./text.js";

const PROBLEMS = {
  unreachable: "Not reachable",
  unreadable: "Some files could not be read",
  "many-changes": "Paused, because unusually many files have changed",
};

/** "last checked tonight at 03:10 · 12 files are waiting" */
export function describeKept({ checked, problem, waiting }) {
  const parts = [checked ? t("last checked {time:when}", { time: checked }) : t("not checked yet")];
  if (problem) parts.unshift(t(PROBLEMS[problem]));
  if (waiting) parts.push(t("{n:file is|files are} waiting", { n: waiting }));
  return parts.join(" · ");
}

export async function openKeeping() {
  const keeping = await call("get_keeping");
  if (!keeping) return;
  /** Does something and shows the dialog anew. */
  const act = async (method, ...values) => {
    const answer = await call(method, ...values);
    app.update();
    if (answer) openKeeping();
  };
  const change = (changes) => call("change_keeping", changes);

  const rows = keeping.folders.map((entry) =>
    create(
      "div",
      { className: "kept" },
      create(
        "div",
        {},
        create("div", { textContent: entry.folder }),
        create("div", { className: `small ${entry.problem && "bad"}`, textContent: describeKept(entry) }),
      ),
      create("button", {
        className: "quiet",
        textContent: t("Stop"),
        title: t("Nothing is deleted, here or in Drive."),
        onclick: () => act("stop_keeping", entry.folder),
      }),
    ),
  );
  const time = (name, ariaLabel) => {
    const input = create("input", {
      type: "time",
      value: keeping[name],
      ariaLabel,
      onchange: () => input.value && change({ [name]: input.value }),
    });
    return input;
  };
  const limit = create("input", {
    type: "number",
    min: 0,
    step: 0.5,
    value: keeping.limit || "",
    placeholder: t("none"),
    ariaLabel: t("Speed limit in MB/s"),
    onchange: () => change({ limit: Math.max(0, Number(limit.value) || 0) }),
  });
  const stay = checkbox(t("Stay unlocked until the backup of the night is done"), keeping.stays_unlocked);
  stay.input.onchange = () => change({ stays_unlocked: stay.input.checked });
  const { is_paused: isPaused } = keeping;

  openDialog(
    t("Kept folders"),
    t(
      "What is new or changed in these folders goes to Drive by itself, with both locks. Nothing in them" +
        " is changed or deleted, and what you delete there stays in Drive. When a file changes, its earlier" +
        " version stays for 30 days.",
    ),
    [
      create("div", { className: "kept-list" }, ...rows),
      create("button", { textContent: t("Add a folder"), onclick: () => act("choose_kept_folder") }),
      create(
        "div",
        { className: "kept-times" },
        create("span", {}, t("Between")),
        create("span", { className: "row" }, time("start", t("From")), "–", time("end", t("Until"))),
        create("span", {}, t("Speed limit")),
        create("span", { className: "row" }, limit, t("MB/s")),
      ),
      stay.element,
      smallText(
        t(
          "Otherwise Burrow locks itself as usual. A backup that found it locked starts as soon as you" +
            " open the vault. Burrow has to be running, and it does not wake the computer.",
        ),
      ),
    ],
    [
      ...(rows.length
        ? [
            [isPaused ? t("Go on") : t("Pause"), () => act("change_keeping", { is_paused: !isPaused }), "quiet"],
            [t("Back up now"), startNow],
          ]
        : []),
      [t("Close"), closeDialog, "primary"],
    ],
  );
}

async function startNow() {
  closeDialog();
  await call("check_kept_folders");
  app.update();
}

export async function keepFolders(paths) {
  if ((await call("keep_folders", paths)) && !isDialogOpen()) openKeeping();
}
