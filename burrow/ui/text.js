// Everything the user reads passes through here: translation, numbers, sizes and times.
//
// The English text is its own key. A placeholder says how its value is shown:
//   {name}                    as it is
//   {free:size}               bytes, as "1.2 GB"
//   {count:file|files}        a number and the fitting word
//   {time:when}               a point in time, as "tonight at 03:09"
//   {reason:text}             a text that is translated too
//   {left:optional: %n left.} only when the number is not zero

let table = {};
let locale = "en";

export const LANGUAGES = { en: "English", tr: "Türkçe" };

/** An empty choice means the language of Windows. */
export async function useLanguage(chosen) {
  const wanted = chosen || navigator.language.slice(0, 2);
  locale = wanted in LANGUAGES ? wanted : "en";
  table = locale === "en" ? {} : await (await fetch(`${locale}.json`)).json();
  document.documentElement.lang = locale;
}

export const currentLanguage = () => locale;

export function t(text, values = {}) {
  const template = table[text] ?? text;
  return template.replace(/\{(\w+)(?::([^}]*))?\}/g, (_, name, format) =>
    show(values[name], format),
  );
}

/** A message from Python. */
export const say = (message) => t(message.text, message.params);

function show(value, format) {
  if (format === undefined) return typeof value === "number" ? count(value) : value;
  if (format === "size") return size(value);
  if (format === "text") return t(value);
  if (format === "when") return when(value);
  if (format.startsWith("optional:")) {
    return value ? format.slice("optional:".length).replace("%n", count(value)) : "";
  }
  const [one, many = one] = format.split("|");
  return `${count(value)} ${value === 1 ? one : many}`;
}

export const count = (number) => number.toLocaleString(locale);
export const compare = (a, b) => a.localeCompare(b, locale, { numeric: true });

const decimal = (number, digits) =>
  number.toLocaleString(locale, { minimumFractionDigits: digits, maximumFractionDigits: digits });

export function size(bytes) {
  if (bytes < 1e6) return `${Math.max(bytes ? 1 : 0, Math.round(bytes / 1e3))} KB`;
  if (bytes < 1e9) return `${decimal(bytes / 1e6, 0)} MB`;
  if (bytes < 1e12) return `${decimal(bytes / 1e9, 1)} GB`;
  return `${decimal(bytes / 1e12, 2)} TB`;
}

export const speed = (bytesPerSecond) => t("{speed} MB/s", { speed: decimal(bytesPerSecond / 1e6, 1) });

export const percent = (share) =>
  Math.min(1, share).toLocaleString(locale, { style: "percent", roundingMode: "floor" });

export const date = (text) => new Date(text).toLocaleDateString(locale);

const FIRST_LIGHT = 6;

/** "tonight at 03:09": the day in words as long as it is a recent one. */
export function when(text) {
  const moment = new Date(text);
  const time = moment.toLocaleTimeString(locale, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
  const midnight = (day) => new Date(day).setHours(0, 0, 0, 0);
  const daysAgo = Math.round((midnight(Date.now()) - midnight(moment)) / 86_400_000);
  if (daysAgo === -1) return t("tomorrow at {time}", { time });
  if (daysAgo === 1) return t("yesterday at {time}", { time });
  if (daysAgo) return t("on {date} at {time}", { date: date(moment), time });
  return moment.getHours() < FIRST_LIGHT ? t("tonight at {time}", { time }) : t("today at {time}", { time });
}

/** "about how long", in the largest unit that makes sense */
export function duration(seconds) {
  if (seconds > 172800) return t("{n:day|days}", { n: Math.round(seconds / 86400) });
  if (seconds > 5400) return t("{n:hour|hours}", { n: Math.round(seconds / 3600) });
  if (seconds > 90) return t("{n:minute|minutes}", { n: Math.round(seconds / 60) });
  return t("{n:second|seconds}", { n: Math.max(1, Math.round(seconds)) });
}

/** 1:02:03 */
export function clock(seconds) {
  const whole = Math.round(seconds);
  const parts = [Math.floor(whole / 3600), Math.floor(whole / 60) % 60, whole % 60];
  if (!parts[0]) parts.shift();
  return parts.map((part, i) => (i ? String(part).padStart(2, "0") : part)).join(":");
}

/** Fills in the texts that stand in index.html. */
export function translatePage() {
  for (const element of document.querySelectorAll("[data-text]")) {
    element.textContent = t(element.dataset.text);
  }
  for (const element of document.querySelectorAll("[data-placeholder]")) {
    element.placeholder = t(element.dataset.placeholder);
  }
  for (const element of document.querySelectorAll("[data-label]")) {
    element.title = t(element.dataset.label);
    element.setAttribute("aria-label", element.title);
  }
}
