// Preview pictures: fetched when they come into view, and moving over one shows other moments.

import { ask } from "./app.js";
import { create } from "./dom.js";
import { clock } from "./text.js";

const MOST_AT_ONCE = 40;
const MOST_PREVIEWS_KEPT = 1500;
const MOST_FRAMES_KEPT = 150;
const ASK_AGAIN_AFTER = 60_000;

const previews = new Map();
const frames = new Map();
const wanted = new Set();
let timer = 0;

const observer = new IntersectionObserver(
  (entries) => {
    for (const { isIntersecting, target } of entries) {
      if (!isIntersecting) continue;
      observer.unobserve(target);
      wanted.add(target);
    }
    schedule();
  },
  { rootMargin: "300px" },
);

function schedule() {
  if (wanted.size && !timer) timer = setTimeout(fetchPreviews, 30);
}

function forgetOldest(map, most) {
  while (map.size > most) map.delete(map.keys().next().value);
}

async function fetchPreviews() {
  const elements = [...wanted].slice(0, MOST_AT_ONCE);
  for (const element of elements) wanted.delete(element);
  try {
    const keys = [...new Set(elements.map((element) => element.dataset.key))];
    const missing = keys.filter((key) => !previews.has(key));
    const answer = missing.length ? await ask("get_previews", missing) : {};
    if (answer.error) return;
    for (const [key, preview] of Object.entries(answer)) previews.set(key, preview);
    elements.forEach(showPreview);
    forgetOldest(previews, MOST_PREVIEWS_KEPT);
  } finally {
    timer = 0;
    schedule();
  }
}

function showPreview(element) {
  const preview = previews.get(element.dataset.key);
  if (!preview || element.querySelector("img, .duration")) return;
  if (preview.picture) {
    element.prepend(create("img", { src: preview.picture, alt: "", draggable: false }));
  }
  if (preview.duration) {
    element.append(create("span", { className: "duration", textContent: clock(preview.duration) }));
  }
}

async function loadFrames(key) {
  if (frames.has(key)) return;
  frames.set(key, []);
  const answer = await ask("get_frames", key);
  if (answer.frames?.length > 1) frames.set(key, answer.frames);
  else setTimeout(() => frames.delete(key), ASK_AGAIN_AFTER);
  forgetOldest(frames, MOST_FRAMES_KEPT);
}

export function attachPicture(element, key) {
  element.dataset.key = key;
  if (previews.has(key)) showPreview(element);
  else observer.observe(element);

  let shown = -1;
  element.addEventListener("mousemove", async (event) => {
    const image = element.querySelector("img");
    if (!image) return;
    await loadFrames(key);
    const pictures = frames.get(key) ?? [];
    if (!pictures.length || !element.matches(":hover")) return;
    const { left, width } = element.getBoundingClientRect();
    const position = Math.floor(((event.clientX - left) / width) * pictures.length);
    const index = Math.max(0, Math.min(pictures.length - 1, position));
    if (index === shown) return;
    shown = index;
    image.src = pictures[index];
    showTimeline(element, index, pictures.length);
  });
  element.addEventListener("mouseleave", () => {
    if (shown < 0) return;
    shown = -1;
    element.querySelector("img").src = previews.get(key)?.picture ?? "";
    element.querySelector(".timeline")?.remove();
  });
}

function showTimeline(element, index, length) {
  let timeline = element.querySelector(".timeline");
  if (!timeline) {
    timeline = create("div", { className: "timeline" }, create("i"));
    element.append(timeline);
  }
  Object.assign(timeline.firstChild.style, {
    left: `${(index / length) * 100}%`,
    width: `${100 / length}%`,
  });
}

/** Nothing of the vault stays in the page after it was locked. */
export function forgetPictures() {
  previews.clear();
  frames.clear();
  wanted.clear();
}
