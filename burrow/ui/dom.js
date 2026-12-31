// Small helpers around the DOM.

export const $ = (selector) => document.querySelector(selector);

/** create("button", { className: "quiet", onclick }, "Close") */
export function create(tag, properties = {}, ...children) {
  const element = document.createElement(tag);
  const { style, ariaLabel, ...others } = properties;
  Object.assign(element, others);
  if (style) Object.assign(element.style, style);
  if (ariaLabel) element.setAttribute("aria-label", ariaLabel);
  element.append(...children);
  return element;
}

const ICONS = {
  folder:
    '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
  video: '<rect x="3" y="5" width="18" height="14" rx="3"/><path d="m10 9 5 3-5 3z"/>',
  file: '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8zM14 3v5h5"/>',
  check: '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
  play: '<path d="M8 5.5v13l11-6.5z"/>',
};

export function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.innerHTML = ICONS[name];
  return svg;
}

// Left: on this computer. Right: in the cloud.
const PLACES = {
  both: ["here", "cloud"],
  smaller: ["here small", "cloud"],
  cloud: ["", "cloud"],
  local: ["here", ""],
  changed: ["changed", "cloud"],
  unknown: ["", "cloud"],
};

export function placeIcon(state) {
  const [here, cloud] = PLACES[state];
  return create(
    "span",
    { className: "place" },
    create("i", { className: here }),
    create("i", { className: cloud }),
  );
}

export function bar(share, className = "") {
  const fill = create("i");
  if (share != null) fill.style.width = `${Math.min(1, share) * 100}%`;
  return create("div", { className: `bar ${className} ${share == null ? "waiting" : ""}` }, fill);
}
