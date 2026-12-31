// Questions about what changed on this computer. Nothing happens before they are answered.

import { app, call } from "./app.js";
import { $, create } from "./dom.js";
import { size, t } from "./text.js";

const lastPart = (path) => path.split("\\").filter(Boolean).pop();

const DESCRIPTIONS = {
  moved(question) {
    const name = lastPart(question.file || question.new_folder);
    const answer = (accepted) => call("answer_move", question.id, accepted);
    if (question.is_recorded_twice) {
      return {
        title: t("{name} is in the list twice, and one place is empty now. Remove that record?", { name }),
        text: t(
          "It goes: {old_folder}, {count:file|files}. It stays: {new_folder}. The contents are" +
            " compared first, and the copy in Drive stays.",
          question,
        ),
        yes: t("Remove the record"),
        no: t("No"),
        answer,
      };
    }
    const texts = [
      `${question.old_folder} → ${question.new_folder}`,
      t("{count:file|files}, {size:size}. The contents are compared first, and nothing is uploaded again.", question),
    ];
    if (question.different) {
      texts.push(t("{different:file has|files have} other content and keep the old record.", question));
    }
    return {
      title: t("{name} seems to have moved. Note the new place?", { name }),
      text: texts.join(" · "),
      yes: t("Note the new place"),
      no: t("No"),
      answer,
    };
  },

  new: (question) => ({
    title: t("There are {count:new file|new files}. Upload?", question),
    text: [size(question.size), question.folder].filter(Boolean).join(" · "),
    yes: t("Upload"),
    no: t("Not now"),
    answer: (accepted) => call("answer_new_files", accepted),
  }),

  "many-changes": (question) => ({
    title: t("{count:file has|files have} changed in {folder}. Upload them?", question),
    text: t(
      "That is unusually many of {total:file|files}, so nothing went up from there. Open some of them first:" +
        " a damaged disk or malware looks like this too. The earlier versions stay in Drive for 30 days.",
      question,
    ),
    yes: t("They are fine, upload"),
    no: t("Not now"),
    answer: (accepted) => call("answer_many_changes", question.folder, accepted),
  }),

  "old-versions": (question) => ({
    title: t("Drive still has {count:older version|older versions} of changed files. Delete?", question),
    text: t(
      "About {size:size}. The latest versions stay. From now on, an older version is deleted by" +
        " itself as soon as the new one is verified.",
      question,
    ),
    yes: t("Delete the older ones"),
    no: t("Not now"),
    answer: (accepted) => call("answer_old_versions", accepted),
  }),
};

let shown = "";

export function drawQuestions(questions, force = false) {
  const wanted = JSON.stringify(questions);
  if (wanted === shown && !force) return;
  shown = wanted;
  $("#questions").replaceChildren(
    ...questions.map((question) => {
      const { title, text, yes, no, answer } = DESCRIPTIONS[question.kind](question);
      const reply = (accepted) => async (event) => {
        event.currentTarget.disabled = true;
        await answer(accepted);
        app.update();
      };
      return create(
        "div",
        { className: "question" },
        create(
          "div",
          {},
          create("b", { textContent: title }),
          create("div", { className: "small", textContent: text }),
        ),
        create("button", { className: "quiet", textContent: no, onclick: reply(false) }),
        create("button", { className: "primary", textContent: yes, onclick: reply(true) }),
      );
    }),
  );
}
