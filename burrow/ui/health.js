// How the backups are doing: a dot beside each tab, and the words above its files.

import { $, create } from "./dom.js";
import { openKeeping } from "./keeping.js";
import { say, t } from "./text.js";

export function drawHealth({ keeping, backup_health: otherHealth }, isVault) {
  drawDot($("#vault-dot"), keeping?.health);
  drawDot($("#backup-dot"), otherHealth);
  const health = isVault ? keeping?.health : otherHealth;
  const strip = $("#backup-health");
  strip.hidden = !health;
  if (!health) return;
  const [first, ...others] = health.lines.map(say);
  const parts = [first];
  if (isVault && keeping.waiting) parts.push(t("{n:file is|files are} waiting", { n: keeping.waiting }));
  const shown = JSON.stringify([isVault, keeping?.folders, health.state, parts, others]);
  // Drawn only when something is different, or a click could get lost.
  if (strip.dataset.shown === shown) return;
  strip.dataset.shown = shown;
  strip.replaceChildren(
    create("i", { className: `dot ${health.state}` }),
    ...(isVault
      ? [
          create("button", {
            className: "quiet",
            textContent: t("{n:kept folder|kept folders}", { n: keeping.folders }),
            onclick: openKeeping,
          }),
        ]
      : []),
    create("span", { textContent: parts.join(" · ") }),
    ...others.map((line) => create("b", { textContent: line })),
  );
}

function drawDot(dot, health) {
  dot.hidden = !health;
  if (!health) return;
  dot.className = `dot ${health.state}`;
  dot.title = health.lines.map(say).join(" ");
}
