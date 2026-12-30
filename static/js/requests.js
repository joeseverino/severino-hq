"use strict";

// The session boundary and the one loop, which every script of HQ's crosses
// and keeps time by: `hqFetch` is the page's one request, `hqEvery` its one
// timer. fragment.js builds reads on them; no other script fetches or keeps
// a timer of its own (`lint:js`). With them, what a lost connection or session
// must not cost the reader (their edits), and where the page says so.

const hqWithin = (root, selector) => [...(root.matches?.(selector) ? [root] : []), ...root.querySelectorAll(selector)];

// Where a form sends and whether it posts, as the button that sends it says or
// the form does. Read from the attributes: a field named "action" stands in
// place of the form's own property.
const hqSends = (form, submitter) => {
  const says = (name) => submitter?.getAttribute(`form${name}`) ?? form.getAttribute(name) ?? "";
  return { address: new URL(says("action"), window.location.href).href, posts: says("method").toLowerCase() === "post" };
};
window.hqSends = hqSends;

// What the reader has typed or chosen and not sent outlives an answer that
// draws its field again: each field they changed takes their value back,
// found by its form's address, its name and its place among fields of that
// name. The form being sent takes the server's answer.
const FIELDS = "input:not([type=hidden], [type=submit], [type=button], [type=reset], [type=image]), textarea, select";
const checkable = (field) => field.type === "checkbox" || field.type === "radio";
const fieldKey = (field) => {
  const scope = field.form || field.closest("[id]") || document;
  const same = hqWithin(scope, FIELDS).filter((other) => other.name === field.name);
  const form = field.form?.getAttribute("id") || field.form?.getAttribute("action") || "";
  return `${form} ${field.name} ${checkable(field) ? field.value : same.indexOf(field)}`;
};
// A field's state as it stands, or as the server drew it (`drawn`): none for
// one in a list's row that is gone now, or was not there then (app.js). A list
// drawn with nothing chosen stands at its first choice.
const stateOf = (field, drawn = false) => {
  if (field.closest("[data-row]")?.dataset.row === (drawn ? "added" : "removed")) return null;
  const [checked, selected, value] = drawn
    ? ["defaultChecked", "defaultSelected", "defaultValue"]
    : ["checked", "selected", "value"];
  if (checkable(field)) return field[checked];
  if (!field.matches("select")) return field[value];
  const chosen = [...field.options].map((option) => option[selected]);
  if (field.type === "select-one" && chosen.length && !chosen.includes(true)) chosen[0] = true;
  return chosen.join();
};
const hqEdits = (regions, sent) =>
  new Map(
    regions
      .flatMap((region) => hqWithin(region, FIELDS))
      .filter((field) => field.name && (!sent || field.form !== sent) && stateOf(field) !== stateOf(field, true))
      .map((field) => [fieldKey(field), stateOf(field)]),
  );
const hqReapply = (edits, roots) => {
  if (!edits.size) return;
  roots.flatMap((root) => hqWithin(root, FIELDS)).forEach((field) => {
    const key = field.name && fieldKey(field);
    // A chosen file is the browser's to hold: no script puts one back.
    if (!edits.has(key) || field.type === "file") return;
    const value = edits.get(key);
    if (checkable(field)) field.checked = value;
    else if (field.matches("select")) {
      const chosen = value.split(",");
      [...field.options].forEach((option, at) => { option.selected = chosen[at] === "true"; });
    } else field.value = value;
  });
};
Object.assign(window, { hqWithin, hqEdits, hqReapply });

// Words in a notice, with the link they end in: a clone of the one the server
// draws among words (scripts/requests.html).
const hqWord = (line, text, link) => {
  line.replaceChildren(text);
  if (!link) return;
  const anchor = document.querySelector('template[data-notice-link="warning"]').content.querySelector("a").cloneNode();
  const { label, ...where } = link;
  Object.assign(anchor, where).textContent = label;
  line.append(" ", anchor);
};
// A line among the page's messages, where the server says how a post went,
// cloned from the list the server draws them in (_messages.html).
const hqSay = (region, text, link) => {
  const drawn = document.querySelector("template[data-messages]").content.firstElementChild.cloneNode(true);
  const line = drawn.firstElementChild;
  hqWord(line.firstElementChild, text, link);
  const list = region.querySelector(":scope > .messages");
  if (list) list.append(line);
  else region.prepend(drawn);
  return line;
};
const hqUnsay = (line) => {
  const list = line.parentElement;
  line.remove();
  if (list && !list.children.length) list.remove();
};
Object.assign(window, { hqWord, hqSay, hqUnsay });
// A line that stands for as long as what it says is so: said once however
// often that is found again, over the dialog the reader is in, and taken away
// when it ends.
const standing = (text, link) => {
  let line = null;
  const end = () => {
    if (line) hqUnsay(line);
    line = null;
  };
  const say = () => {
    const shown = [...document.querySelectorAll("dialog:modal")].at(-1) ?? document.querySelector("main");
    if (line?.checkVisibility() && shown.contains(line)) return;
    end();
    line = hqSay(shown, text, link?.());
  };
  return { say, end, stands: () => line !== null };
};
const offline = standing("No connection. Still trying.");
// Signing in opens beside this page, on its own address, so what was typed
// here is still here once it is done.
const signedOut = standing("Signed out.", () => ({
  label: "Sign in to continue.",
  href: window.location.href,
  target: "_blank",
}));
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && signedOut.stands()) {
    hqFetch(window.location.href, { method: "HEAD" }).catch(() => {});
  }
});

// Signing in again changes the token a write proves itself by, so every form
// sends the one the browser holds now: `formdata` is told of a plain submit
// and of a script's `new FormData(form)` alike.
document.addEventListener("formdata", ({ formData }) => {
  const [, token] = document.cookie.match(/(?:^|; )(?:__Host-)?csrftoken=([^;]+)/) ?? [];
  if (token && formData.has("csrfmiddlewaretoken")) formData.set("csrfmiddlewaretoken", token);
});

// Every enhanced request crosses the session boundary the same way: HQ answers
// one whose session has ended with a 401 (`LoginRequiredMiddleware`), and the
// page is opened again, which signs in and comes back, so none is left standing
// with nobody signed in. It is opened once, however many requests are told to.
// A page that holds an edit is never opened again: it says how to sign in, and
// the request ends as one another replaced, which has nothing of its own to say.
// A write form's retry key (`{% write_token %}`) names one sending of it, so a
// resend acts once. Once HQ has answered, the form a post came from, if it is
// still on the page, takes a new key and asks afresh next time. An answer
// that never arrived, or a failure of the server's own, keeps the key, so
// sending again cannot act twice.
const RETRY_KEY = "__retry_key";
const spendKey = (body, response) => {
  if (!(body instanceof FormData) || response.status >= 500) return;
  const sent = body.get(RETRY_KEY);
  if (!sent) return;
  const fresh = `web:${window.crypto.getRandomValues(new Uint8Array(24)).toHex()}`;
  document.querySelectorAll(`input[name="${RETRY_KEY}"]`).forEach((field) => {
    if (field.value === sent) field.value = fresh;
  });
};

let leaving = false;
const hqFetch = async (input, options = {}) => {
  const headers = new Headers(options.headers);
  headers.set("X-Requested-With", "XMLHttpRequest");
  // eslint-disable-next-line no-restricted-properties -- HQ's one request, which every enhanced request crosses
  const send = () => window.fetch(input, { ...options, headers });
  const response = await send().catch((error) => resent(error, options, send));
  spendKey(options.body, response);
  if (response.status !== 401) {
    signedOut.end();
    return response;
  }
  // A press that needs a passkey: HQ kept it, and the provider sends the person back to finish it.
  const passkey = response.headers.get("Location");
  if (passkey) {
    window.location.assign(passkey);
    throw new DOMException("Passkey asked for", "AbortError");
  }
  if (!leaving && hqEdits([document]).size) {
    signedOut.say();
    throw new DOMException("Signed out", "AbortError");
  }
  if (!leaving) window.location.reload();
  leaving = true;
  return new Promise(() => {});
};
window.hqFetch = hqFetch;

// A write that got no answer may still have reached HQ: the network dropped
// it, or WebKit ended it as the reader began to reload, while the old page
// stays up until the new one answers. So it is never said to have failed:
// it is sent again with the same retry key, which HQ acts on once, on the one
// loop (`hqEvery`), until HQ answers or the hour a follow lasts ends. Its
// press stays under way meanwhile, the page says so from the first resend that
// fails, and a page that is going away sends it no more. A request without a
// key, which HQ cannot tell from a second one, fails as it did.
const resent = (error, { body, signal }, send) => {
  if (error.name === "AbortError" || !(body instanceof FormData) || !body.get(RETRY_KEY)) throw error;
  return new Promise((resolve, reject) => {
    hqEvery(
      async () => {
        if (signal?.aborted) {
          reject(signal.reason);
          return false;
        }
        try {
          resolve(await send());
          return false;
        } catch (again) {
          if (again.name !== "AbortError") {
            offline.say();
            return "failed";
          }
          reject(again);
          return false;
        }
      },
      { ms: 2000, follows: true, expired: () => reject(error) },
    );
  }).finally(offline.end);
};

// The one loop. Anything that asks again later is a task here: a write sent
// again, work being followed, a figure that ticks. One timer serves them all.
// A hidden tab runs only the tasks that give a hidden pace, and a tab brought
// back runs what came due while it was away. A task that fails is asked less
// often, up to eight times its pace, until it answers again.
//
// `work` answers false to stop; anything else keeps it going. A task that
// `follows` work under way (a write sent again, an ask) stops after the hour any
// work HQ runs has long since said how it ended in, counted from its start
// whether or not the tab was showing: a shorter bound ends the following of a
// long playbook run while the server still draws it under way.
const hqEvery = (() => {
  const FOLLOW_MS = 60 * 60 * 1000;
  const tasks = new Set();
  let timer = null;
  const pace = (task) =>
    document.visibilityState === "visible" ? task.wait : task.hiddenMs;

  const plan = () => {
    window.clearTimeout(timer);
    timer = null;
    let soonest = Infinity;
    tasks.forEach((task) => {
      if (!task.running && pace(task)) soonest = Math.min(soonest, task.last + pace(task));
    });
    if (soonest < Infinity) {
      // eslint-disable-next-line no-restricted-properties -- the one timer every task that asks again shares
      timer = window.setTimeout(turn, Math.max(0, soonest - Date.now()));
    }
  };

  const settle = (task, answer) => {
    task.running = false;
    task.last = Date.now();
    if (answer === false) tasks.delete(task);
    else task.wait = answer === "failed" ? Math.min(task.wait * 2, task.ms * 8) : task.ms;
    plan();
  };

  const turn = () => {
    const now = Date.now();
    tasks.forEach((task) => {
      if (task.running || !pace(task) || task.last + pace(task) > now) return;
      if (task.until && now >= task.until) {
        tasks.delete(task);
        task.expired?.();
        return;
      }
      task.running = true;
      Promise.resolve()
        .then(task.work)
        .then((answer) => settle(task, answer), () => settle(task, "failed"));
    });
    plan();
  };

  document.addEventListener("visibilitychange", plan);

  return (work, { ms, hiddenMs = 0, follows = false, expired } = {}) => {
    const task = {
      work,
      ms,
      wait: ms,
      hiddenMs,
      expired,
      last: Date.now(),
      until: follows ? Date.now() + FOLLOW_MS : 0,
      running: false,
    };
    tasks.add(task);
    plan();
    return () => tasks.delete(task);
  };
})();
window.hqEvery = hqEvery;

// A row's open line (`{% open_line %}`), drawn after a row that has none; one
// that has a line takes the entries into it, `prepend`ed or `append`ed.
const hqOpenLine = (row, line, join) => {
  const drawn = row.nextElementSibling;
  if (!drawn?.matches("[data-row-detail]")) {
    line.cells[0].colSpan = [...row.cells].reduce((width, cell) => width + cell.colSpan, 0);
    row.after(line);
    return;
  }
  const list = line.querySelector(".row-columns");
  const held = drawn.cells[0].querySelector(":scope > .row-columns");
  if (held) held[join](...list.children);
  else drawn.cells[0].append(list);
};
window.hqOpenLine = hqOpenLine;
