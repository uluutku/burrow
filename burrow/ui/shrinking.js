// Making videos smaller: what it would bring, and the question before originals are replaced.

import { app, call } from "./app.js";
import { checkbox, closeDialog, openDialog, smallText } from "./dialogs.js";
import { create } from "./dom.js";
import { count, t } from "./text.js";

const describe = (plan) =>
  t("{count:video|videos}, {size:size} now, about {size_after:size} afterwards.", plan);

const describeLeftAlone = ({ left_alone: groups }) =>
  groups.map(({ reason, count: n }) => `${count(n)} × ${t(reason)}`).join(", ");

const REPLACED =
  "The new version takes the place of the original and keeps its name, date, size of the picture and" +
  " sound. That happens only after it was checked from start to end.";

const NO_WAY_BACK = "There is no way back to the original afterwards.";

export async function openShrinking(paths, filter, clearSelection) {
  openDialog(t("Make videos smaller"), t("Looking at the videos…"), [], [[t("Go back"), closeDialog, "quiet"]]);
  const waiting = document.querySelector("#dialog").firstChild;
  const plan = await call("plan_shrinking", paths, filter, false);
  // The user went back meanwhile.
  if (!waiting.isConnected) return;
  if (!plan) {
    closeDialog();
    return;
  }
  const leftAlone = describeLeftAlone(plan);
  const hints = leftAlone ? [smallText(t("These stay as they are: {reasons}.", { reasons: leftAlone }))] : [];
  if (!plan.count) {
    const text = t("None of these videos would get smaller without losing something.");
    openDialog(t("Make videos smaller"), text, hints, [[t("Close"), closeDialog, "primary"]]);
    return;
  }
  const notInDrive = plan.count - plan.in_drive;
  const paragraphs = [];
  if (plan.in_drive) {
    paragraphs.push(
      t(
        "{n:of them is|of them are} in Drive. The original stays there, and you can download it at any" +
          " time.",
        { n: plan.in_drive },
      ),
    );
  }
  if (notInDrive) {
    const text = t("{n:of them is|of them are} not in Drive.", { n: notInDrive });
    paragraphs.push(`${text} ${t(NO_WAY_BACK)} ${t("If you upload the originals first, they stay in Drive.")}`);
  }
  const start = (originalsFirst) => async () => {
    closeDialog();
    if (await call("shrink", originalsFirst)) clearSelection();
    app.update();
  };
  openDialog(
    t("Make {count:video|videos} smaller?", plan),
    `${describe(plan)} ${t(REPLACED)}`,
    [
      ...paragraphs.map((textContent) => create("p", { textContent })),
      smallText(t("It can take hours and goes on in the background, also after a restart.")),
      ...hints,
    ],
    [
      [t("Go back"), closeDialog, "quiet"],
      ...(notInDrive
        ? [
            [t("Replace for good"), start(false)],
            [t("Upload the originals first"), start(true), "primary"],
          ]
        : [[t("Make smaller"), start(false), "primary"]]),
    ],
  );
}

/** For uploads. The videos are only looked at when the user wants it. */
export function shrinkOption(plan) {
  const { input, element } = checkbox(t("Make videos smaller first"));
  const text = smallText();
  let hasPlan = false;
  input.onchange = async () => {
    hasPlan = false;
    text.textContent = "";
    if (!input.checked) return;
    text.textContent = t("Looking at the videos…");
    input.disabled = true;
    const found = await plan();
    input.disabled = false;
    hasPlan = Boolean(found?.count);
    input.checked = hasPlan;
    if (!found) text.textContent = "";
    else if (hasPlan) text.textContent = `${describe(found)} ${t(REPLACED)} ${t(NO_WAY_BACK)}`;
    else text.textContent = t("None of these videos would get smaller without losing something.");
  };
  return { elements: [element, text], isChosen: () => hasPlan && input.checked };
}
