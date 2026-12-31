// Earlier versions of one file, and how to get one back.

import { app, call } from "./app.js";
import { closeDialog, openDialog } from "./dialogs.js";
import { create } from "./dom.js";
import { date, size, t } from "./text.js";

function describeStay({ until, is_original: isOriginal }) {
  if (isOriginal) return t("the original of a video you made smaller, stays");
  return until ? t("stays until {date}", { date: date(until) }) : t("is deleted soon");
}

export async function openVersions(path) {
  const answer = await call("get_versions", path);
  if (!answer) return;
  const restore = (version, elsewhere) => async () => {
    closeDialog();
    await call("restore_version", path, version.snapshot, elsewhere);
    app.update();
  };
  const rows = answer.versions.map((version) =>
    create(
      "div",
      { className: "kept" },
      create(
        "div",
        {},
        create("div", { textContent: t("Replaced {time:when}", { time: version.replaced }) }),
        create("div", { className: "small", textContent: `${size(version.size)} · ${describeStay(version)}` }),
      ),
      create("button", { textContent: t("Download beside it"), onclick: restore(version, false) }),
      create("button", { className: "quiet", textContent: t("Into another folder"), onclick: restore(version, true) }),
    ),
  );
  openDialog(
    t("Earlier versions of {name}", { name: path.split("/").pop() }),
    t("The version you choose gets a name with its date. The file you have now is not touched."),
    [create("div", { className: "kept-list" }, ...rows)],
    [[t("Close"), closeDialog, "primary"]],
  );
}
