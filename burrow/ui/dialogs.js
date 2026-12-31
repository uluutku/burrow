// The one dialog of the page, and what is shown in it.

import { app, ask, call, showNotice } from "./app.js";
import { $, create } from "./dom.js";
import { openKeeping } from "./keeping.js";
import { LANGUAGES, count, currentLanguage, date, say, size, t, translatePage, useLanguage } from "./text.js";

export const isDialogOpen = () => $("#dialog").open;

export function closeDialog() {
  $("#dialog").close();
  $("#dialog").replaceChildren();
}

/** Buttons are [text, action, className]; without an action a button only closes the dialog. */
export function openDialog(title, text, content, buttons) {
  if (isDialogOpen()) closeDialog();
  const row = buttons.map(([label, action = closeDialog, className = ""]) =>
    create("button", { textContent: label, className, onclick: action }),
  );
  $("#dialog").replaceChildren(
    create("h2", { textContent: title }),
    create("p", { textContent: text }),
    ...content,
    create("div", { className: "buttons" }, ...row),
  );
  $("#dialog").showModal();
}

/** A question with one way to go on. */
export function confirm(title, text, label, action, content = []) {
  const accept = () => {
    closeDialog();
    action();
  };
  openDialog(title, text, content, [
    [t("Go back"), closeDialog, "quiet"],
    [label, accept, "primary"],
  ]);
}

export function checkbox(label, checked = false) {
  const input = create("input", { type: "checkbox", checked });
  const element = create("label", { className: "option" }, input, create("span", { textContent: label }));
  return { input, element };
}

/** A line whose text is filled in later. */
export const smallText = (textContent = "") => create("div", { className: "small", textContent });

/** The user types the word in their language; Python always gets the English one. */
export function confirmationField() {
  const input = create("input", { type: "text", placeholder: t("DELETE") });
  const typed = () => {
    // The Turkish word is accepted from a keyboard without a dotted capital I too.
    const plain = (word) => word.trim().toLocaleUpperCase(currentLanguage()).replaceAll("İ", "I");
    return plain(input.value) === plain(t("DELETE")) ? "DELETE" : "";
  };
  return { input, typed };
}

// ---------------------------------------------------------------- settings

export async function openSettings(redraw) {
  const buffer = await call("get_buffer");
  if (!buffer) return;
  const { preferences } = app.state;
  const change = async (changes) => {
    app.state.preferences = await call("set_preferences", changes);
    redraw();
  };

  const language = create(
    "select",
    {
      ariaLabel: t("Language"),
      onchange: async () => {
        await ask("set_language", language.value);
        await useLanguage(language.value);
        translatePage();
        redraw();
        openSettings(redraw);
      },
    },
    ...Object.entries(LANGUAGES).map(([value, name]) =>
      create("option", { value, textContent: name, selected: value === currentLanguage() }),
    ),
  );
  const blur = create("input", {
    type: "checkbox",
    checked: preferences.blur_previews,
    ariaLabel: t("Blur the pictures"),
    onchange: () => change({ blur_previews: blur.checked }),
  });
  const limit = create("input", {
    type: "number",
    min: 5,
    max: 4000,
    value: preferences.buffer_gb,
    ariaLabel: t("Limit of the buffer in GB"),
    onchange: async () => {
      await change({ buffer_gb: Number(limit.value) || 100 });
      limit.value = app.state.preferences.buffer_gb;
    },
  });
  const place = create("small");
  const showBuffer = (info) => {
    if (info) place.textContent = t("{folder} · {used:size} used, {free:size} free on this disk", info);
  };
  showBuffer(buffer);

  const button = (text, onclick) => create("button", { textContent: t(text), onclick });
  const setting = (title, explanation, ...controls) => {
    const small = typeof explanation === "string" ? create("small", { textContent: explanation }) : explanation;
    return [create("div", {}, title, small), create("div", { className: "row" }, ...controls)];
  };
  const leaveTo = (action) => () => {
    closeDialog();
    action();
  };
  openDialog(
    t("Settings"),
    "",
    [
      create(
        "div",
        { className: "settings" },
        ...setting(t("Language"), "", language),
        ...setting(
          t("Kept folders"),
          t("Folders whose new and changed files go to Drive by themselves."),
          button("Open", leaveTo(openKeeping)),
        ),
        ...setting(t("Blur the pictures"), t("They become clear when you point at them."), blur),
        ...setting(
          t("Folder of the video buffer"),
          place,
          button("Change", async () => showBuffer(await call("choose_buffer_folder"))),
        ),
        ...setting(
          t("Limit of the buffer"),
          t("Videos you watch from Drive are kept here, locked. When it is full, the oldest goes."),
          limit,
          "GB",
        ),
        ...setting(
          t("Empty the buffer"),
          t("Only the copies made while watching are deleted. Your files stay."),
          button("Empty", async () => showBuffer(await call("clear_buffer"))),
        ),
        ...setting(
          t("Leftovers in Drive"),
          t("Finds what no file needs any more, or what Burrow did not put there. Shows it first."),
          button("Scan", leaveTo(() => call("scan_leftovers"))),
        ),
        ...setting(
          t("Password"),
          t("The recovery sheet stays valid, and nothing is uploaded again."),
          button("Change", leaveTo(changePassword)),
        ),
      ),
    ],
    [[t("Close"), closeDialog, "primary"]],
  );
}

function changePassword() {
  const field = (placeholder) =>
    create("input", { type: "password", placeholder: t(placeholder), autocomplete: "off" });
  const old = field("Current password");
  const first = field("New password");
  const second = field("New password, once more");
  const warning = create("div", { className: "warning" });
  const change = async () => {
    if (first.value !== second.value) {
      warning.textContent = t("The new passwords are not the same.");
      return;
    }
    warning.textContent = t("Changing…");
    const answer = await ask("change_password", old.value, first.value);
    if (answer.error) {
      warning.textContent = say(answer.error);
      return;
    }
    closeDialog();
    showNotice(t("The password was changed."));
  };
  openDialog(
    t("Change the password"),
    t("At least 10 characters. If you forget it, only the recovery sheet lets you in."),
    [create("div", { className: "stacked" }, old, first, second), warning],
    [
      [t("Go back"), closeDialog, "quiet"],
      [t("Change"), change, "primary"],
    ],
  );
}

// ---------------------------------------------------------------- recovery sheet

export function openRecovery() {
  const password = create("input", { type: "password", placeholder: t("Your password") });
  const warning = create("div", { className: "warning" });
  const show = async () => {
    const sheet = await ask("get_recovery_sheet", password.value);
    if (sheet.error) {
      password.value = "";
      warning.textContent = say(sheet.error);
      return;
    }
    showSheet(writeSheet(sheet));
  };
  password.onkeydown = (event) => event.key === "Enter" && show();
  openDialog(
    t("Recovery sheet"),
    t(
      "It holds both keys and the steps to get your files back. If this computer breaks or you" +
        " forget the password, it is the only way in.",
    ),
    [password, warning],
    [
      [t("Go back"), closeDialog, "quiet"],
      [t("Show"), show, "primary"],
    ],
  );
}

function writeSheet({ account, keys, location, second_backup: second, code }) {
  const lines = [
    t("BURROW RECOVERY SHEET ({date})", { date: date(Date.now()) }),
    t("Whoever has this sheet can open your files. Keep it in a safe place away from home."),
    t("Google account: {account}", { account }),
    "",
    t("VAULT (folder in Drive: {folder})", location),
    `  ${t("Lock 1, restic: {restic}", keys)}`,
    `  ${t("Lock 2, rclone crypt: {crypt_password}", keys)}`,
    `     ${t("second password (salt): {crypt_salt}", keys)}`,
    "",
  ];
  if (second) {
    lines.push(
      t("THE OTHER BACKUP"),
      `  ${t("Lock 1, restic: {restic}", second)}`,
      `  ${t("Lock 2, rclone crypt: {crypt_password}", second)}`,
      `     ${t("second password (salt): {crypt_salt}", second)}`,
      "",
    );
  }
  lines.push(
    t("TO OPEN IT WITHOUT BURROW (on any computer, with free programs)"),
    `  1. ${t("Install rclone and restic. With rclone config, add your Google Drive as: drive")}`,
    `  2. ${t("With rclone config, add a crypt remote named vault for drive:{folder}, with both passwords of lock 2", location)}`,
    `  3. restic -r rclone:vault:${location.repository} restore latest --target ${t("FOLDER")}`,
    `     ${t("and enter the key of lock 1 when it asks for a password")}`,
    "",
    t("CODE FOR BURROW ON A NEW COMPUTER"),
    code,
    "",
  );
  return lines.join("\n");
}

function showSheet(text) {
  const sheet = create("pre", { textContent: text });
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      getSelection().selectAllChildren(sheet);
      document.execCommand("copy");
    }
  };
  openDialog(
    t("Recovery sheet"),
    t("Print it or copy it into your password manager. If you save it, do not leave it on this computer."),
    [sheet],
    [
      [t("Close"), closeDialog, "quiet"],
      [t("Copy"), copy],
      [t("Save as a file"), () => call("save_recovery_sheet", text)],
      [t("Print"), () => print(), "primary"],
    ],
  );
}

// ---------------------------------------------------------------- leftovers in Drive

const LEFTOVERS = {
  pieces: ["Pieces without an owner", "Data of interrupted uploads that belongs to no file."],
  remains: [
    "Remains of deleted files",
    "They share a piece with other files. To clean them up, those pieces are uploaded anew.",
  ],
  extras: ["Old helper files", "Lists and pictures of records that no longer exist."],
  copies: ["Double copies", "The same piece, uploaded more than once."],
  unknown: ["Unknown files", "Not put there by Burrow, or locked with another key."],
  records: ["Records of another program", "Backups that something else wrote into this vault."],
  folders: ["Unknown folders", "Deleted if they are empty."],
};
// Nobody can tell whether these are needed, so the user has to choose them.
const NOT_CHOSEN_AT_FIRST = ["unknown", "records"];

export function openLeftovers({ items, count: pieces, size: bytes }) {
  const close = () => {
    closeDialog();
    call("dismiss_leftovers");
  };
  const managed = t("Burrow manages {count:piece|pieces} here, {bytes:size}.", {
    count: pieces,
    bytes,
  });
  if (!items.length) {
    const text = `${managed} ${t("There is nothing superfluous or unknown.")}`;
    openDialog(t("Drive is clean"), text, [], [[t("Close"), close, "primary"]]);
    return;
  }
  const rows = items.map((item) => {
    const [title, explanation] = LEFTOVERS[item.kind].map((text) => t(text));
    const input = create("input", { type: "checkbox", checked: !NOT_CHOSEN_AT_FIRST.includes(item.kind) });
    const amount = item.size ? `${count(item.count)}, ${size(item.size)}` : count(item.count);
    const label = create(
      "label",
      {},
      input,
      create(
        "div",
        {},
        `${title}: ${amount}`,
        create("div", { className: "small", textContent: explanation }),
        ...item.examples.map((path) => create("div", { className: "small", textContent: `· ${path}` })),
      ),
    );
    return { kind: item.kind, input, label };
  });
  const { input, typed } = confirmationField();
  const warning = create("div", { className: "warning" });
  const recover = async () => {
    closeDialog();
    await call("recover_leftovers");
    app.update();
  };
  const remove = async () => {
    const kinds = rows.filter((row) => row.input.checked).map((row) => row.kind);
    if (!kinds.length) {
      warning.textContent = t("Choose what to delete first.");
      return;
    }
    const answer = await ask("delete_leftovers", kinds, typed());
    if (answer.error) {
      warning.textContent = say(answer.error);
      return;
    }
    closeDialog();
    app.update();
  };
  const hint = t(
    "If you are not sure, bring them back into a folder first and look at them. What is deleted" +
      " is gone. To delete, type {word}.",
    { word: t("DELETE") },
  );
  openDialog(
    t("Leftovers found in Drive"),
    `${managed} ${t("What follows belongs to no file in your list.")}`,
    [
      create("div", { className: "leftovers" }, ...rows.map((row) => row.label)),
      input,
      create("div", { className: "small", textContent: hint }),
      warning,
    ],
    [
      [t("Close"), close, "quiet"],
      [t("Bring back into a folder"), recover],
      [t("Delete the chosen ones"), remove, "primary"],
    ],
  );
}
