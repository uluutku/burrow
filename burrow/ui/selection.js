// What can be done with the selected files.

import { app, ask, call } from "./app.js";
import { checkbox, closeDialog, confirm, confirmationField, openDialog } from "./dialogs.js";
import { $, create } from "./dom.js";
import { clearSelection, countText, selectEverything, view } from "./files.js";
import { keepFolders } from "./keeping.js";
import { openShrinking, shrinkOption } from "./shrinking.js";
import { t } from "./text.js";
import { openVersions } from "./versions.js";

let lastRequest = 0;

export async function showSelection() {
  const request = ++lastRequest;
  const paths = [...view.selected];
  const hasSelection = paths.length > 0;
  $("#files").classList.toggle("selecting", hasSelection);
  $("#search").hidden = $("#refresh").hidden = hasSelection;
  if (!hasSelection) {
    $("#selection").replaceChildren();
    return;
  }
  if (!view.isVault) {
    const text = t("This backup is made by another computer.");
    $("#selection").replaceChildren(create("span", { className: "small", textContent: text }));
    return;
  }
  const answer = await ask("summarize_selection", paths, view.filter);
  if (request !== lastRequest || answer.error) return;
  const selection = new Selection(paths, view.filter, answer);
  const text = create("span", { className: "small", textContent: countText(selection.total) });
  $("#selection").replaceChildren(text, ...selection.createButtons());
}

const explainChanged = (n, originalsKept) =>
  t(
    "{n:file has|files have} changed since the upload. Once the new version is verified in Drive, it" +
      " replaces the old one for good. If the file here is damaged, go back and first download the" +
      " good version into another folder.",
    { n },
  ) +
  (originalsKept
    ? ` ${t(
        "{n:of them was|of them were} made smaller here before. Their originals are not replaced; they" +
          " stay in Drive as earlier versions.",
        { n: originalsKept },
      )}`
    : "");

class Selection {
  constructor(paths, filter, answer) {
    const { states } = answer;
    this.paths = paths;
    this.filter = filter;
    this.states = states;
    this.videos = answer.videos_in_cloud;
    this.videosHere = answer.videos_here;
    this.newVideos = answer.new_videos;
    this.earlierVersions = answer.earlier_versions;
    this.originalsKept = answer.originals_kept;
    this.total = Object.values(states).reduce(
      (sum, state) => ({ size: sum.size + state.size, count: sum.count + state.count }),
      { size: 0, count: 0 },
    );
  }

  count(...names) {
    return names.reduce((sum, name) => sum + (this.states[name]?.count ?? 0), 0);
  }

  /** Starts a job with these files. */
  async run(method, ...values) {
    const answer = await call(method, this.paths, this.filter, ...values);
    if (answer) clearSelection();
    app.update();
  }

  createButtons() {
    const inCloud = this.count("both", "smaller", "cloud", "changed", "unknown");
    const onlyInCloud = this.count("cloud", "unknown");
    const canSelectAll = view.isGrid && !view.search && !view.selected.has(view.folder);
    const actions = [
      [canSelectAll, "Select all", selectEverything, "", "quiet"],
      [this.count("local", "changed"), "Upload", () => this.upload()],
      [
        this.videos,
        "Prepare to watch",
        () => this.run("prepare_to_watch"),
        "Downloads the video in advance, locked. Then it opens without waiting.",
      ],
      [
        onlyInCloud,
        "I moved these",
        () => this.run("show_new_place"),
        "Choose the folder where these files are now",
      ],
      [inCloud, "Download", () => this.restore(inCloud, onlyInCloud)],
      [
        this.earlierVersions && this.paths.length === 1 && !this.paths[0].endsWith("/"),
        "Earlier versions",
        () => openVersions(this.paths[0]),
        "What this file was before it changed",
      ],
      [
        inCloud,
        "Check",
        () => this.run("check"),
        "Compares the hashes of the pieces in Drive. Downloads no files.",
      ],
      [
        this.videosHere,
        "Make smaller",
        () => openShrinking(this.paths, this.filter, clearSelection),
        "Videos in a newer format take less room and look the same.",
      ],
      [
        this.paths.every((path) => path.endsWith("/")) && this.count("both", "smaller", "local", "changed"),
        "Keep backed up",
        () => keepFolders(this.paths),
        "What is new or changed in this folder goes to Drive by itself every night.",
      ],
      [this.count("both", "smaller"), "Delete here", () => this.removeHere()],
      [
        this.count("local"),
        "Take off the list",
        () => this.takeOffList(inCloud),
        "Burrow no longer shows and watches these files. Nothing on this computer is deleted.",
        "quiet",
      ],
      [inCloud, "Delete from Drive", () => this.removeFromCloud(inCloud, onlyInCloud), "", "quiet"],
    ];
    return actions
      .filter(([isPossible]) => isPossible)
      .map(([, text, onclick, title = "", className = ""]) =>
        create("button", { textContent: t(text), title: title && t(title), className, onclick }),
      );
  }

  upload() {
    const changed = this.count("changed");
    if (!changed && !this.newVideos) {
      this.run("upload");
      return;
    }
    const option = shrinkOption(() => call("plan_shrinking", this.paths, this.filter, true));
    confirm(
      t("Upload"),
      changed ? explainChanged(changed, this.originalsKept) : "",
      t("Upload"),
      () => this.run("upload", option.isChosen()),
      this.newVideos ? option.elements : [],
    );
  }

  async restore(count, onlyInCloud) {
    const found = await call("find_here", this.paths, this.filter);
    if (!found) return;
    let text = t("Files that are in place are never overwritten.");
    if (this.count("smaller")) {
      text += ` ${t("Of videos that you made smaller, you get the original.")}`;
    }
    if (found.count) {
      const hint = t(
        "{count:of them was|of them were} found on this computer already: {folder}. Instead of" +
          ' downloading, you can choose "Note the new place" in the question above.',
        found,
      );
      text = `${hint} ${text}`;
    }
    const start = (elsewhere) => () => {
      closeDialog();
      this.run("restore", elsewhere);
    };
    const buttons = [
      [t("Go back"), closeDialog, "quiet"],
      [t("Into another folder"), start(true)],
    ];
    if (onlyInCloud) buttons.push([t("To the old place"), start(false), "primary"]);
    openDialog(t("Download {count:file|files}", { count }), text, [], buttons);
  }

  async removeHere() {
    const oversized = await call("count_oversized", this.paths, this.filter);
    if (!oversized) return;
    const { input, element } = checkbox(
      t(
        "{count:file|files} ({size:size}) do not fit into the recycle bin. Delete them for good." +
          " Without this they stay.",
        oversized,
      ),
    );
    confirm(
      t("Delete {count:file|files} from this computer", { count: this.count("both", "smaller") }),
      t(
        "First the hashes of the pieces in Drive and the files here are compared; nothing is" +
          " downloaded. Only files that are whole and identical go to the recycle bin. Once you" +
          " empty it, the copy in Drive is the only one: if you lose your Google account or the" +
          " keys, the files are gone.",
      ) + (this.count("smaller") ? ` ${t("Of videos that you made smaller, Drive has the original.")}` : ""),
      t("Check and delete"),
      () => this.run("remove_here", input.checked),
      oversized.count ? [element] : [],
    );
  }

  takeOffList(inCloud) {
    const texts = [
      t("{n:file that is|files that are} not uploaded will no longer be shown. They stay on this computer.", {
        n: this.count("local"),
      }),
      ...(inCloud ? [t("{n:file|files} in Drive stay in the list.", { n: inCloud })] : []),
      t('To get them back, add the folder again with "Upload folder".'),
    ];
    const start = async () => {
      if (await call("take_off_list", this.paths)) clearSelection();
      app.update();
    };
    confirm(t("Take off the list"), texts.join(" "), t("Take off the list"), start);
  }

  removeFromCloud(count, onlyInCloud) {
    const { input: field, typed } = confirmationField();
    const { input: offTheList, element } = checkbox(
      t("Take them off the list too. The files on this computer stay."),
      true,
    );
    const isAlsoHere = this.count("both", "smaller", "changed") > 0;
    const smaller = this.count("smaller");
    const warnings = [
      onlyInCloud
        ? t("{n:of them is|of them are} not on this computer and will be lost completely.", { n: onlyInCloud })
        : t("This cannot be undone."),
    ];
    if (smaller) {
      warnings.push(t("Of {n:video|videos}, only the smaller version here would be left.", { n: smaller }));
    }
    if (this.earlierVersions) {
      warnings.push(t("{n:earlier version goes|earlier versions go} too.", { n: this.earlierVersions }));
    }
    const start = () => {
      const confirmation = typed();
      if (!confirmation) {
        field.focus();
        field.select();
        return;
      }
      const takeOff = isAlsoHere && offTheList.checked;
      closeDialog();
      this.run("remove_from_cloud", confirmation, takeOff);
    };
    openDialog(
      t("Delete {count:file|files} from Drive for good", { count }),
      `${warnings.join(" ")} ${t("To confirm, type {word}.", { word: t("DELETE") })}`,
      isAlsoHere ? [field, element] : [field],
      [
        [t("Go back"), closeDialog, "quiet"],
        [t("Delete for good"), start],
      ],
    );
  }
}

// ---------------------------------------------------------------- adding files

export async function addFiles(isFolder) {
  const question = await call("choose_for_upload", isFolder);
  app.update();
  if (!question?.moved && !question?.changed && !question?.videos) return;
  const option = shrinkOption(() => call("plan_shrinking_of_chosen"));
  const start = (recordMoves) => async () => {
    closeDialog();
    await call("confirm_upload", recordMoves, option.isChosen());
    app.update();
  };
  const texts = [];
  const buttons = [[t("Go back"), closeDialog, "quiet"]];
  if (question.moved) {
    texts.push(
      t(
        "{moved:file is|files are} in the vault under an old place: {old_folder}. If the records" +
          " follow, each file has one record. The other files you chose are uploaded.",
        question,
      ),
    );
    buttons.push([t("Upload as new files"), start(false)], [t("Let the records follow"), start(true), "primary"]);
  } else {
    buttons.push([t("Upload"), start(false), "primary"]);
  }
  if (question.changed) texts.push(explainChanged(question.changed, question.originals_kept));
  const title = question.moved ? t("These files are in the vault already") : t("Upload");
  openDialog(title, texts.join(" "), question.videos ? option.elements : [], buttons);
}
