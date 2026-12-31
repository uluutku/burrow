// The disks of this computer, and the one list of what could make room on one of them.

import { app, ask, call, showNotice } from "./app.js";
import { checkbox, closeDialog, openDialog, smallText } from "./dialogs.js";
import { $, bar, create } from "./dom.js";
import { say, size, t } from "./text.js";

const DRAW_EVERY = 10_000;
const LOOK_EVERY = 500;
const GB = 1e9;

const isLow = ({ total, free }) => free < total * 0.1 && free < 100 * GB;

// ---------------------------------------------------------------- disks

let drawn = 0;

export async function drawDisks() {
  if (Date.now() - drawn < DRAW_EVERY) return;
  drawn = Date.now();
  const answer = await ask("get_disks");
  if (answer.error) return;
  $("#disks").replaceChildren(
    ...answer.disks.map((disk) =>
      create(
        "button",
        {
          className: isLow(disk) ? "low" : "",
          title: t("Make room on {letter}:", disk),
          onclick: () => openRoom(disk),
        },
        create("b", { textContent: `${disk.letter}:` }),
        create("span", { textContent: t("{free:size} free", disk) }),
        bar(1 - disk.free / disk.total),
      ),
    ),
  );
}

// ---------------------------------------------------------------- make room

// From what costs nothing to what costs the most.
const KINDS = {
  "in-drive": [
    "Also in Drive",
    "Deleted here once the copy in Drive has passed the check. You can download them any time.",
  ],
  videos: [
    "Videos that can be smaller",
    "They look the same and take less room. The originals are replaced, which can take hours.",
  ],
  folders: ["Only on this computer", "Uploaded to Drive first, and only then deleted here."],
  programs: [
    "Made by programs",
    "Programs make or download these again. Burrow does not delete them; have a look yourself.",
  ],
};
const PROGRAMS = {
  "recycle-bin": "Recycle bin",
  temporary: "Temporary files",
  installers: "Installers in Downloads",
  packages: "Downloaded packages of programming tools",
  browser: "Browser cache",
  graphics: "Cache of the graphics card",
  engine: "Cache of a game engine",
  updates: "Windows updates that were installed",
  crashes: "Reports of crashed programs",
  models: "Downloaded AI models",
};
const WANTED_AT_FIRST = 50;

async function openRoom(disk) {
  if (!(await call("look_for_room", disk.letter))) return;
  const status = smallText();
  openDialog(
    t("Make room on {letter}:", disk),
    t("Looking for what could go. Nothing is changed yet."),
    [bar(null, "checked"), status],
    [[t("Go back"), closeDialog, "quiet"]],
  );
  let room = {};
  while (!room.is_done) {
    await new Promise((resolve) => setTimeout(resolve, LOOK_EVERY));
    // The user went back, or the vault was locked.
    if (!status.isConnected) {
      ask("stop_looking_for_room");
      return;
    }
    room = await ask("get_room");
    if (room.error) return;
    status.textContent = t("{n:file|files} seen", { n: room.files_seen ?? 0 });
  }
  if (status.isConnected) new RoomList(disk, room.items).open();
}

class RoomList {
  constructor(disk, items) {
    this.disk = disk;
    this.rows = items.map((item) => this.createRow(item));
    this.isTouched = false;
    this.wanted = create("input", {
      type: "number",
      min: 1,
      value: WANTED_AT_FIRST,
      ariaLabel: t("Wanted room in GB"),
      oninput: () => this.suggest(),
    });
    this.sum = create("b");
    this.progress = bar(0, "checked");
    this.button = null;
  }

  createRow(item) {
    const isShownOnly = item.kind === "programs";
    const input = isShownOnly
      ? create("span")
      : create("input", {
          type: "checkbox",
          onchange: () => {
            this.isTouched = true;
            this.update();
          },
        });
    const folder = item.folder.split("\\").filter(Boolean).at(-1);
    const about = item.count ? `${item.folder} · ${t("{n:file|files}", { n: item.count })}` : item.folder;
    const amount = item.kind === "videos" ? t("about {size:size}", item) : size(item.size);
    const element = create(
      isShownOnly ? "div" : "label",
      { className: "room-row" },
      input,
      create(
        "div",
        {},
        create("div", { textContent: isShownOnly ? t(PROGRAMS[item.name]) : folder }),
        create("div", { className: "small", textContent: isShownOnly && item.name === "recycle-bin" ? "" : about }),
      ),
      ...(isShownOnly
        ? [
            create("button", {
              className: "quiet",
              textContent: t("Open folder"),
              onclick: () => call("open_room_folder", item.id),
            }),
          ]
        : []),
      create("b", { textContent: amount }),
    );
    return { ...item, input, element };
  }

  open() {
    const { disk } = this;
    if (!this.rows.length) {
      openDialog(t("Make room on {letter}:", disk), t("Nothing large was found that could go."), [], [
        [t("Close"), closeDialog, "primary"],
      ]);
      return;
    }
    const groups = Object.entries(KINDS).flatMap(([kind, [title, explanation]]) => {
      const rows = this.rows.filter((row) => row.kind === kind);
      if (!rows.length) return [];
      return [
        create("h3", { textContent: t(title) }),
        smallText(t(explanation)),
        ...rows.map((row) => row.element),
      ];
    });
    openDialog(
      t("Make room on {letter}:", disk),
      t("{free:size} of {total:size} are free. What costs you the least comes first.", disk),
      [
        create("label", { className: "room-wanted" }, t("Room to make"), this.wanted, "GB"),
        create("div", { className: "room-list" }, ...groups),
        create("div", { className: "room-sum" }, this.sum, this.progress),
      ],
      [
        [t("Go back"), closeDialog, "quiet"],
        [t("Go on"), () => this.confirm(), "primary"],
      ],
    );
    this.button = $("#dialog .buttons .primary");
    this.suggest();
  }

  get goal() {
    return Math.max(0, Number(this.wanted.value) || 0) * GB;
  }

  get chosen() {
    return this.rows.filter((row) => row.input.checked);
  }

  /** What would be freed. A video in a folder that leaves as a whole does not count again. */
  get chosenSize() {
    const leaving = this.chosen.filter((row) => row.kind === "folders").map((row) => `${row.folder}\\`);
    return this.chosen
      .filter((row) => row.kind !== "videos" || !leaving.some((folder) => `${row.folder}\\`.startsWith(folder)))
      .reduce((sum, row) => sum + row.size, 0);
  }

  /** Only what costs nothing is chosen in advance, and only until the user chooses. */
  suggest() {
    if (!this.isTouched) {
      let sum = 0;
      for (const row of this.rows.filter(({ kind }) => kind === "in-drive")) {
        row.input.checked = sum < this.goal;
        if (row.input.checked) sum += row.size;
      }
    }
    this.update();
  }

  update() {
    const { goal, chosenSize } = this;
    this.sum.textContent = t("{chosen:size} chosen of {wanted:size}", { chosen: chosenSize, wanted: goal });
    this.progress.firstChild.style.width = `${goal ? Math.min(1, chosenSize / goal) * 100 : 100}%`;
    this.button.disabled = !this.chosen.length;
  }

  async confirm() {
    const ids = this.chosen.map((row) => row.id);
    const oversized = await call("count_oversized_in_room", ids);
    if (!oversized) return;
    const total = (kind) => {
      const rows = this.chosen.filter((row) => row.kind === kind);
      return { count: rows.reduce((sum, row) => sum + row.count, 0), size: rows.reduce((sum, row) => sum + row.size, 0) };
    };
    const [inDrive, videos, folders] = ["in-drive", "videos", "folders"].map(total);
    const steps = [];
    if (inDrive.count) {
      steps.push(t("{count:file|files} ({size:size}) that are in Drive too are checked there and then deleted here.", inDrive));
    }
    if (videos.count) {
      steps.push(
        t(
          "{count:video|videos} are made smaller. Each new version is checked from start to end and then" +
            " replaces the original, with no way back.",
          videos,
        ),
      );
    }
    if (folders.count) {
      steps.push(t("{count:file|files} ({size:size}) are uploaded, checked in Drive and then deleted here.", folders));
    }
    const { input, element } = checkbox(
      t(
        "{count:file|files} ({size:size}) do not fit into the recycle bin. Delete them for good." +
          " Without this they stay.",
        oversized,
      ),
    );
    const isDeleting = inDrive.count || folders.count;
    const start = async () => {
      closeDialog();
      const answer = await ask("make_room", ids, input.checked);
      if (answer.error) showNotice(say(answer.error), "problem");
      app.update();
    };
    openDialog(
      t("Free {size:size} on {letter}:", { size: this.chosenSize, letter: this.disk.letter }),
      "",
      [
        create("ol", {}, ...steps.map((textContent) => create("li", { textContent }))),
        ...(isDeleting
          ? [
              smallText(
                t(
                  "What is deleted here goes to the recycle bin, so the room is free once you empty it." +
                    " After that the copy in Drive is the only one.",
                ),
              ),
            ]
          : []),
        ...(oversized.count ? [element] : []),
      ],
      [
        [t("Go back"), () => this.open(), "quiet"],
        [t("Start"), start, "primary"],
      ],
    );
  }
}
