// How the backup of the other computer is doing.

import { $, create } from "./dom.js";
import { say } from "./text.js";

/** The dot is always there; the words only above the files of that backup. */
export function drawHealth(health, isShown) {
  const dot = $("#backup-dot");
  const strip = $("#backup-health");
  dot.hidden = !health;
  strip.hidden = !health || !isShown;
  if (!health) return;
  const [first, ...others] = health.lines.map(say);
  dot.className = `dot ${health.state}`;
  dot.title = [first, ...others].join(" ");
  strip.replaceChildren(
    create("i", { className: `dot ${health.state}` }),
    create("span", { textContent: first }),
    ...others.map((line) => create("b", { textContent: line })),
  );
}
