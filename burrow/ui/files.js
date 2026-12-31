// The list: one folder at a time, as pictures or as a table, with sums and filters.

import { app, ask, call } from "./app.js";
import { $, create, icon, placeIcon } from "./dom.js";
import { describeKept } from "./keeping.js";
import { attachPicture } from "./pictures.js";
import { showSelection } from "./selection.js";
import { compare, date, size, t } from "./text.js";

const STATES = {
  both: "Here and in Drive",
  smaller: "Small one here, original in Drive",
  cloud: "Only in Drive",
  local: "Not uploaded yet",
  changed: "Changed here",
  unknown: "Disk not connected",
};
const FILTERS = [
  { name: "both", icon: "both", color: "var(--here)", text: "Here and in Drive" },
  { name: "cloud", icon: "cloud", color: "var(--cloud)", text: "Only in Drive" },
  { name: "other", icon: "local", color: "var(--absent)", text: "Not uploaded or changed" },
];
const SAVED_STATES = ["both", "smaller", "cloud"];

/** What is shown, and which paths are selected. A path that ends with a slash is a folder. */
export const view = {
  tab: "vault",
  folders: [],
  filter: "",
  selected: new Set(),
  get isVault() {
    return this.tab === "vault";
  },
  get search() {
    return $("#search").value;
  },
  get folder() {
    return this.folders.length ? `/${this.folders.join("/")}/` : "/";
  },
  get isGrid() {
    return this.isVault && Boolean(app.state.preferences?.show_as_grid);
  },
};

export function clearSelection() {
  view.selected.clear();
  draw();
}

export function resetView() {
  view.tab = "vault";
  view.folders = [];
  view.filter = "";
  view.selected.clear();
  $("#search").value = "";
  for (const id of ["#files", "#filters", "#share-bar", "#breadcrumb", "#selection", "#total", "#subtitle"]) {
    $(id).replaceChildren();
  }
}

let lastRequest = 0;
let lastPlace = "";

export async function draw() {
  const request = ++lastRequest;
  const { search, folder, filter } = view;
  const method = view.isVault ? "list_folder" : "list_other_backup";
  const listed = await ask(method, folder, filter, search);
  // Something newer was asked for meanwhile, or the vault was locked.
  if (request !== lastRequest || listed.error) return;

  document.body.classList.toggle("blurred", Boolean(app.state.preferences?.blur_previews));
  $("#view-switch").hidden = !view.isVault;
  for (const button of document.querySelectorAll("#view-switch button")) {
    button.classList.toggle("active", (button.dataset.view === "grid") === view.isGrid);
  }
  drawTotals(listed);
  drawBreadcrumb();

  const place = JSON.stringify([view.tab, folder, filter, search]);
  const scrolled = place === lastPlace ? $("#files").scrollTop : 0;
  lastPlace = place;
  drawFiles(listed);
  $("#files").scrollTop = scrolled;
  showSelection();
}

function drawTotals({ totals, duplicate_bytes: duplicates, earlier_bytes: earlier, unverified }) {
  const nothing = { size: 0, count: 0 };
  const total = totals?.in_cloud ?? nothing;
  $("#total").textContent = size(total.size);
  const parts = [
    view.isVault ? t("in Drive, behind two locks") : t("in the other backup"),
    t("{n:file|files}", { n: total.count }),
  ];
  if (duplicates > 1e6) {
    parts.push(t("{duplicates:size} are in two places and count once", { duplicates }));
  }
  // Drive stores equal parts of a file only once, so it can only be less.
  if (earlier) parts.push(t("up to {earlier:size} more for earlier versions", { earlier }));
  if (view.isVault && total.count) {
    parts.push(
      unverified ? t("{n:file is|files are} not verified yet", { n: unverified }) : t("all verified"),
    );
  }
  $("#subtitle").textContent = parts.join(" · ");

  $("#share-bar").replaceChildren(
    ...FILTERS.filter(({ name }) => totals?.[name].size).map(({ name, color }) =>
      create("i", { style: { flex: `${totals[name].size} 1 0`, background: color } }),
    ),
  );
  $("#filters").replaceChildren(
    ...FILTERS.map(({ name, icon: state, text }) =>
      create(
        "button",
        {
          className: view.filter === name ? "active" : "",
          onclick() {
            view.filter = view.filter === name ? "" : name;
            clearSelection();
          },
        },
        placeIcon(state),
        t(text),
        create("b", { textContent: size((totals?.[name] ?? nothing).size) }),
      ),
    ),
  );
}

function openFolder(folders) {
  view.folders = folders;
  clearSelection();
}

/** The first folder of the vault is a drive letter. */
const folderName = (name, depth) => (view.isVault && depth === 0 ? `${name}:` : name);

function drawBreadcrumb() {
  const steps = [create("button", { textContent: t("All"), onclick: () => openFolder([]) })];
  view.folders.forEach((name, depth) => {
    const onclick = () => openFolder(view.folders.slice(0, depth + 1));
    steps.push("›", create("button", { textContent: folderName(name, depth), onclick }));
  });
  $("#breadcrumb").replaceChildren(...steps);
}

// ---------------------------------------------------------------- one entry

/** Folders and files in one shape, so that both views can show them. */
function describeFolder(folder) {
  const [state, ...others] = folder.states;
  const isMixed = others.length > 0;
  const isInCloud = folder.states.some((name) => name !== "local");
  return {
    path: folder.path,
    name: folderName(folder.name, view.folders.length),
    kind: "folder",
    size: folder.size,
    note: folder.kept ? `${t("kept backed up")} · ${describeKept(folder.kept)}` : "",
    detail: t("{n:file|files}", { n: folder.count }),
    where: isMixed
      ? create("span", { className: "where" }, placeIcon(isInCloud ? "changed" : "local"), t("Mixed"))
      : describeState(state, folder.verified),
    cardInfo: [
      `${t("{n:file|files}", { n: folder.count })}, ${size(folder.size)}`,
      ...(folder.kept ? [create("em", { textContent: t("kept backed up") })] : []),
    ],
    open: () => openFolder([...view.folders, folder.name]),
  };
}

function describeFile(file) {
  const isSaved = SAVED_STATES.includes(file.state);
  const isSmaller = file.state === "smaller";
  const isPrepared = file.is_prepared && file.state === "cloud";
  const remark = isSaved && !isSmaller ? (file.verified ? "" : t("not verified")) : t(STATES[file.state]);
  const notes = [];
  if (isSmaller) notes.push(t("{here:size} here, {there:size} in Drive", { here: file.size_here, there: file.size }));
  if (file.earlier) notes.push(t("{n:earlier version|earlier versions}", { n: file.earlier }));
  return {
    path: file.path,
    name: view.search ? file.path.slice(1) : file.path.slice(view.folder.length),
    kind: file.is_video ? "video" : "file",
    key: file.key,
    size: file.size,
    note: notes.join(" · "),
    detail: date(file.modified),
    where: describeState(file.state, file.verified),
    cardInfo: [
      placeIcon(file.state),
      (isSmaller ? `${size(file.size_here)} / ` : "") + size(file.size) + (isPrepared ? ` · ${t("ready to watch")}` : ""),
      ...(remark ? [create("em", { textContent: remark })] : []),
    ],
    open: () => openFile(file),
  };
}

function describeState(state, isVerified) {
  const parts = [placeIcon(state), create("span", { textContent: t(STATES[state]) })];
  if (SAVED_STATES.includes(state) && !isVerified) {
    parts.push(create("em", { textContent: t("not verified") }));
  } else if (SAVED_STATES.includes(state) && view.isVault) {
    const title = t("The hash of the copy in Drive was verified");
    parts.push(create("span", { className: "row", title }, icon("check")));
  }
  return create("span", { className: "where" }, ...parts);
}

async function openFile(file) {
  if (!view.isVault) return;
  if (file.is_video && (file.key || file.state !== "cloud")) {
    await call("watch", file.path, {
      loading: t("Loading…"),
      waiting: t("Downloading, so that it can play through without a stop"),
      no_connection: t("Waiting for the internet"),
      skip: t("Press space to play right away"),
    });
  } else {
    await call("show_in_explorer", file.path);
  }
  app.update();
}

function createCard(entry, input) {
  const picture = create("div", { className: "picture" }, icon(entry.kind));
  if (entry.kind === "video") picture.append(create("span", { className: "play" }, icon("play")));
  if (entry.key) attachPicture(picture, entry.key);
  const stopClick = (event) => event.stopPropagation();
  picture.append(create("label", { className: "check", onclick: stopClick }, input));
  return create(
    "div",
    {
      className: `card ${entry.kind}`,
      title: [entry.name, entry.note].filter(Boolean).join("\n"),
      tabIndex: 0,
      onclick: entry.open,
      onkeydown: (event) => {
        if (event.key === "Enter" && event.target === event.currentTarget) entry.open();
      },
    },
    picture,
    create("div", { className: "card-name", textContent: entry.name.split("/").pop() }),
    create("div", { className: "card-info" }, ...entry.cardInfo),
  );
}

function createRow(entry, input) {
  const name = create("span", { textContent: entry.name });
  return create(
    "tr",
    {},
    create("td", {}, input),
    create(
      "td",
      { className: `name ${entry.kind}`, title: entry.name, onclick: entry.open },
      create("div", {}, icon(entry.kind), name, create("small", { textContent: entry.note ?? "" })),
    ),
    create("td", {}, entry.where),
    create("td", { className: "number", textContent: entry.detail }),
    create("td", { className: "number", textContent: size(entry.size) }),
  );
}

// ---------------------------------------------------------------- all entries

function drawFiles(listed) {
  const entries = [
    ...(listed.folders ?? []).sort((a, b) => compare(a.name, b.name)).map(describeFolder),
    ...(listed.files ?? []).map(describeFile),
  ];
  if (!entries.length) {
    $("#files").replaceChildren(describeEmptiness(listed));
    return;
  }
  const inputs = new Map();
  const everything = createSelectAll(inputs);
  for (const { path } of entries) inputs.set(path, createCheckbox(path, inputs, everything));
  const show = view.isGrid ? createCard : createRow;
  const shown = entries.map((entry) => show(entry, inputs.get(entry.path)));
  const content = view.isGrid
    ? create("div", { className: "grid" }, ...shown)
    : createTable(shown, everything);
  $("#files").replaceChildren(content);
  if (listed.files_not_shown) {
    const text = t("{n:more file|more files}. Select the folder to select all, or search for one.", {
      n: listed.files_not_shown,
    });
    $("#files").append(create("div", { className: "small more", textContent: text }));
  }
}

function createTable(rows, everything) {
  const heading = (text, className = "") => create("th", { textContent: t(text), className });
  return create(
    "table",
    {},
    create(
      "thead",
      {},
      create(
        "tr",
        {},
        create("th", {}, everything),
        heading("Name"),
        heading("Where"),
        heading("Date", "number"),
        heading("Size", "number"),
      ),
    ),
    create("tbody", {}, ...rows),
  );
}

function describeEmptiness({ is_empty: isEmpty }) {
  if (isEmpty === false) return create("div", { className: "empty" }, t("There is no file in this view."));
  const isReading = Boolean(app.state.job) || isEmpty === undefined;
  return create(
    "div",
    { className: "empty" },
    create("h2", { textContent: isReading ? t("Reading the list…") : t("Your vault is empty") }),
    isReading
      ? ""
      : t('Start with "Upload folder". Files are locked twice on this computer before they go to Drive.'),
  );
}

// ---------------------------------------------------------------- selecting

function createSelectAll(inputs) {
  const everything = create("input", {
    type: "checkbox",
    ariaLabel: t("Select all"),
    checked: view.selected.has(view.folder),
    onchange() {
      view.selected.clear();
      if (everything.checked && view.search) for (const path of inputs.keys()) view.selected.add(path);
      else if (everything.checked) view.selected.add(view.folder);
      for (const input of inputs.values()) input.checked = everything.checked;
      showSelection();
    },
  });
  return everything;
}

function createCheckbox(path, inputs, everything) {
  const input = create("input", {
    type: "checkbox",
    ariaLabel: t("Select"),
    checked: view.selected.has(path) || (!view.search && view.selected.has(view.folder)),
    onchange() {
      if (view.selected.delete(view.folder)) {
        // The whole folder was selected; now it is all of its entries but this one.
        for (const [other, { checked }] of inputs) if (checked) view.selected.add(other);
        everything.checked = false;
      } else if (input.checked) {
        view.selected.add(path);
      } else {
        view.selected.delete(path);
      }
      showSelection();
    },
  });
  return input;
}

export const selectEverything = () => {
  view.selected.clear();
  view.selected.add(view.folder);
  draw();
};

export const countText = (total) => `${t("{n:file|files}", { n: total.count })}, ${size(total.size)}`;
