// What all parts of the page share: the last known state, calls to Python, and the notice.

import { $ } from "./dom.js";
import { say } from "./text.js";

export const app = {
  /** The last answer of get_state(). */
  state: {},
  /** Asks for the state right now instead of within the next second. */
  update: async () => {},
};

/** Calls a method of api.py. A problem is shown to the user, and the answer is then null. */
export async function call(method, ...values) {
  const answer = await ask(method, ...values);
  if (answer?.error) {
    showNotice(say(answer.error), "problem");
    return null;
  }
  return answer;
}

/** Calls a method and leaves its {error} to the caller. */
export const ask = (method, ...values) => window.pywebview.api[method](...values);

export function showNotice(text, kind = "done") {
  const notice = $("#notice");
  notice.className = `notice ${kind}`;
  notice.firstElementChild.textContent = text;
  notice.hidden = false;
}

export const hideNotice = () => {
  $("#notice").hidden = true;
};
