"use strict";

// The session boundary and the one loop, which every script of HQ's crosses
// and keeps time by: `hqFetch` is the page's one request, `hqEvery` its one
// timer. fragment.js builds reads on them; no other script fetches or keeps
// a timer of its own (`lint:js`).

// Every enhanced request crosses the session boundary the same way: HQ answers
// one whose session has ended with a 401 (`LoginRequiredMiddleware`), and the
// page is opened again, which signs in and comes back, so none is left standing
// with nobody signed in. It is opened once, however many requests are told to.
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
  if (response.status !== 401) return response;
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
// press stays under way meanwhile, and a page that is going away sends it no
// more. A request without a key, which HQ cannot tell from a second one,
// fails as it did.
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
          if (again.name !== "AbortError") return "failed";
          reject(again);
          return false;
        }
      },
      { ms: 2000, follows: true, expired: () => reject(error) },
    );
  });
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
