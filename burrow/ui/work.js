// The two panels at the bottom: the film that is being watched and the job that is running.

import { app, call } from "./app.js";
import { confirm } from "./dialogs.js";
import { $, bar, create } from "./dom.js";
import { clock, count, duration, percent, say, size, speed, t } from "./text.js";

const SLOWEST_SHOWN = 10_000;

// ---------------------------------------------------------------- film

const FILM_PROBLEMS = {
  "no-room": "The buffer has no room for this video. Raise its limit or choose another disk in the settings.",
  offline: "Drive could not be reached. Check your internet connection and try again.",
  damaged: 'A part from Drive could not be verified, so the video was stopped. Select the file and choose "Check".',
  moved: 'The parts of this video were not found in Drive. Select the file and choose "Check".',
  "not-playable": "This video could not be opened. It may be damaged, or its format is not supported.",
};

function describeFilm(film) {
  if (film.problem) return t(FILM_PROBLEMS[film.problem]);
  if (film.is_offline) return t("Waiting for the internet");
  if (film.phase === "waiting") {
    const text = t("{time} more to download, so that it can play through without a stop", {
      time: duration(film.seconds_left),
    });
    const isMoving = film.bytes_per_second > SLOWEST_SHOWN;
    return isMoving ? `${text} · ${speed(film.bytes_per_second)}` : text;
  }
  if (film.phase === "playing") {
    const position = film.duration ? ` · ${clock(film.position)} / ${clock(film.duration)}` : "";
    return t("Playing") + position;
  }
  return t("Opening…");
}

export function drawFilm(film) {
  $("#film").hidden = !film;
  if (!film) return;
  const isWaiting = film.phase === "waiting" && !film.problem;
  const isBeforeStart = isWaiting && !film.position;
  $("#film-name").textContent = film.name;
  $("#film-status").textContent = describeFilm(film);
  $("#film-bar").hidden = Boolean(film.problem) || film.phase === "playing";
  const share = isBeforeStart && film.bytes_needed ? film.bytes_ready / film.bytes_needed : null;
  $("#film-bar").classList.toggle("waiting", share === null);
  if (share !== null) $("#film-bar i").style.width = `${Math.min(1, share) * 100}%`;
  $("#film-now").hidden = !isBeforeStart;
}

// ---------------------------------------------------------------- job

const OBSTACLES = {
  full: "Drive is full. This goes on by itself once there is room.",
  limit: "Google takes no more uploads right now, most likely because of its daily limit. This goes on by itself.",
  offline: "Drive cannot be reached. This goes on by itself once you are online.",
};

const TIME_TO_MEASURE = 60;

function describeStep({ total, done, unit, seconds }, isLong = false) {
  const parts = [];
  if (unit === "bytes") {
    if (total) parts.push(`${size(done)} / ${size(total)}`);
  } else if (total) {
    parts.push(`${count(Math.min(done, total))} / ${count(total)} ${unit && t(unit)}`.trim());
  } else if (done) {
    parts.push(count(done));
  }
  // Hours are counted down instead of up.
  if (isLong && done && seconds > TIME_TO_MEASURE) {
    parts.push(t("about {time} left", { time: duration((seconds * (total - done)) / done) }));
  } else if (seconds > 3) parts.push(t("for {time}", { time: duration(seconds) }));
  return parts.join(" · ");
}

function describeUpload(upload, step, isPaused) {
  const parts = [`${size(upload.total)}, ${t("{n:file|files}", { n: upload.files })}`];
  if (upload.repaired) parts.push(t("{n:damaged piece|damaged pieces} uploaded again", { n: upload.repaired }));
  if (upload.sent < upload.total && !step && !isPaused) {
    const rate = upload.bytes_per_second;
    if (rate > SLOWEST_SHOWN) {
      const left = duration((upload.total - upload.sent) / rate);
      parts.push(speed(rate), t("about {time} left", { time: left }));
    } else {
      parts.push(t("measuring the speed"));
    }
  }
  return parts.join(" · ");
}

function describeTitle({ is_paused: isPaused, jobs_waiting: waiting, step, upload, upload_detail: detail }) {
  const isUpload = upload?.total > 0;
  let text = "";
  if (upload?.obstacle) text = t(OBSTACLES[upload.obstacle]);
  else if (isUpload && step && upload.sent >= upload.total) text = t("Everything was sent, last checks");
  else if (step) text = say(step.text);
  else if (detail) text = say(detail);
  if (isPaused) text = `${t("Paused.")} ${text}`;
  if (waiting) text += ` (${t("{n:more job|more jobs} waiting", { n: waiting })})`;
  return text;
}

export function drawJob(state) {
  const { job, step, upload, is_paused: isPaused } = state;
  $("#job").hidden = !job;
  if (!job) return;
  // A move also uploads, but only to find out that Drive has everything already.
  const isKeeping = job === "keep";
  const isUpload = (job === "upload" || isKeeping) && upload !== null;
  const share = step?.total ? step.done / step.total : null;
  $("#job-title").textContent = describeTitle({ ...state, upload: isUpload ? upload : null });
  $("#job-status").textContent = isUpload
    ? describeUpload(upload, step, isPaused)
    : step
      ? describeStep(step, job === "shrink")
      : "";

  const amount = (bytes) => `${size(bytes)} · ${percent(bytes / upload.total)}`;
  const bars = [];
  if (isUpload) {
    bars.push(
      [t("Sent to Drive"), bar(upload.sent / upload.total), amount(upload.sent)],
      [t("Hash verified"), bar(upload.verified / upload.total, "checked"), amount(upload.verified)],
    );
    if (step) bars.push([say(step.text), bar(share, "checked"), describeStep(step)]);
  } else if (step) {
    bars.push([null, bar(share, "checked"), null]);
  }
  drawBars(bars, isUpload);

  const isSending = isUpload && !(step && upload.sent >= upload.total);
  $("#job-pause").hidden = !isSending;
  // The kept folders have a limit of their own.
  $("#limit").hidden = !isSending || isKeeping;
  $("#job-pause").textContent = isPaused ? t("Go on") : t("Pause");
  $("#job-cancel").hidden = !state.can_cancel || job === "previews";
  if (Date.now() - limitTouched > 4000) {
    $("#limit-slider").value = state.upload_limit ? Math.min(25, Math.round(state.upload_limit * 10)) : 26;
    showLimit();
  }
}

/** Bars that are there already are only changed, so that they move smoothly. */
function drawBars(bars, hasLabels) {
  const container = $("#job-bars");
  container.hidden = !bars.length;
  const shape = JSON.stringify(bars.map(([label, element]) => [label, element.className]));
  if (container.dataset.shape !== shape) {
    container.dataset.shape = shape;
    container.className = hasLabels ? "several" : "";
    container.replaceChildren(
      ...bars.flatMap(([label, element, value]) =>
        hasLabels
          ? [create("span", { textContent: label }), element, create("b", { textContent: value })]
          : [element],
      ),
    );
    return;
  }
  const fills = container.querySelectorAll(".bar i");
  const values = container.querySelectorAll("b");
  bars.forEach(([, element, value], i) => {
    fills[i].style.width = element.firstChild.style.width;
    if (values[i]) values[i].textContent = value;
  });
}

// ---------------------------------------------------------------- controls

// The last position of the slider means: no limit.
const NO_LIMIT = 26;
let limitTouched = 0;
const chosenLimit = () => {
  const value = Number($("#limit-slider").value);
  return value >= NO_LIMIT ? 0 : value / 10;
};
const showLimit = () => {
  const limit = chosenLimit();
  $("#limit-value").textContent = limit ? speed(limit * 1e6) : t("none");
};

function cancelJob() {
  const { job, upload } = app.state;
  const cancel = async () => {
    await call("cancel");
    app.update();
  };
  if (job !== "upload") {
    cancel();
    return;
  }
  const texts = [
    ...(upload?.sent ? [t("{sent:size} that went to Drive will be deleted.", upload)] : []),
    t(
      "The files on this computer are not touched. If you want to go on later, do not cancel: pause" +
        " it or close Burrow, and it goes on from here.",
    ),
  ];
  confirm(t("Cancel the upload"), texts.join(" "), t("Cancel and delete from Drive"), cancel);
}

export function setUpWork() {
  $("#film-now").onclick = () => call("play_now");
  $("#film-close").onclick = async () => {
    await call("close_film");
    app.update();
  };
  $("#job-cancel").onclick = cancelJob;
  $("#job-pause").onclick = async () => {
    await call("pause", !app.state.is_paused);
    app.update();
  };
  $("#limit-slider").oninput = () => {
    limitTouched = Date.now();
    showLimit();
  };
  $("#limit-slider").onchange = () => {
    limitTouched = Date.now();
    call("set_upload_limit", chosenLimit());
  };
}
