"use strict";

// Reads, as one component. A part of a page says where it comes from; this
// file fetches it, turns the answer into markup and puts it in place. Nothing
// else in HQ's scripts parses a response or keeps a timer that asks again:
// `FragmentPrimitiveTests` holds the other files to that.
//
//   data-fragment="<url>"     a region: the address that answers it. Empty
//                             means the page it is on.
//   data-fragment-name        the part the server is asked for by name, sent
//                             as `X-Fragment`. A view that knows the name
//                             renders that part alone; one that does not
//                             answers the whole page. Either way the region
//                             is found in the answer by its id, and one with
//                             no id is the answer whole.
//   data-fragment-load        a placeholder: fetched once the page is up, or
//                             when the disclosure or dialog around it opens
//   data-fragment-live="<set>" asked again when a change to the read set it
//                             is drawn from commits, for as long as the
//                             server keeps drawing the attribute
//   data-fragment-until="<s>" beside it: asked again too once that many
//                             seconds pass, when it reads otherwise with no
//                             change to hear (a read nobody answered)
//   data-fragment-part="<k>"  inside a region: parts are swapped one by one,
//                             and only those that changed, while nothing
//                             around them did
//   data-fragment-links       links and forms inside the region that lead to
//                             the region's own page are answered in place
//   data-fragment-history     "replace": an in-place answer replaces the
//                             address. Nothing restores a region's entry
//                             on Back, so one given another value is not
//                             answered in place
//   data-fragment-asks        what the page's form as filled comes to: asked
//                             again by its fields as they change, with a
//                             hidden one only where the page's address names
//                             it. "nothing": the form would change nothing,
//                             so its button is disabled
//   data-fragment-failure     what a region says when it cannot be had
//   data-fragment-fallback    the page that answers the same thing, offered
//                             beside that line
//   data-fragment-target      on a link or a form: the id of the region its
//                             answer belongs in; empty for the region it is
//                             inside
//   data-fragment-auto        on a form: sent by the page itself while it
//                             is showing and the form is in view
//   data-fragment-entries     a list's parts, answered together, each answer
//                             an entry Back and Forward answer too. One inside
//                             another is answered with it
//
// A list's filter bar asks as a choice is made and once typing pauses. A
// search anywhere else asks as it is typed, in the region its form holds.
//
// A button that posts a form from outside it (`{% button %}` with `post`) needs none of
// these: it is answered in the nearest region with an id it sits in that is
// not live, and a page's content is one (base.html's `main`), so every such
// press keeps the page.
//
// Every link and form above works without this file: it only removes the
// page load.

const hqFragment = (() => {
  // The one place in HQ where a string becomes markup, through the one
  // Trusted Types policy the content policy names and allows once, so script
  // that gets onto the page cannot mint another; it is reachable only inside
  // this closure, and its one caller passes a same-origin response HQ rendered.
  const parse = (() => {
    let policy = { createHTML: (html) => html };
    try {
      // eslint-disable-next-line no-restricted-properties -- the one policy the content policy names
      policy = window.trustedTypes.createPolicy("hq-fragment", { createHTML: (html) => html });
    } catch {
      // No Trusted Types, or the policy taken: where enforced, the sink refuses the pass-through.
    }
    return (html) =>
      // eslint-disable-next-line no-restricted-properties -- the one sink, fed a same-origin response HQ rendered
      new DOMParser().parseFromString(policy.createHTML(html), "text/html");
  })();

  // The questions out, each with the parts it would place in, and each part
  // placed with when its question was asked. A part's answer is newer than
  // any asked before it, so an older answer never lands over it.
  const out = new Set();
  const placedAt = new Map();
  let asked = 0;
  const overlaps = (regions, others) =>
    regions.some((region) => others.some((other) => region.contains(other) || other.contains(region)));
  const overtaken = (regions, ticket) =>
    [...placedAt].some(([root, at]) => at > ticket && root.isConnected && overlaps(regions, [root]));
  const stamp = (roots, ticket) => {
    placedAt.forEach((_, root) => {
      if (!root.isConnected) placedAt.delete(root);
    });
    roots.forEach((root) => placedAt.set(root, ticket));
  };
  // Region -> the validator of the answer it shows and the address it came
  // from, presented with the next question so an unchanged part costs a 304.
  const shown = new WeakMap();

  // A notice in a tone, cloned from the empty one the server drew for it
  // (base.html), so a line a script adds is the part the server draws.
  const notice = (tone) =>
    document.querySelector(`template[data-notice="${tone}"]`).content.firstElementChild.cloneNode(true);
  // One line, the same everywhere a part could not be had, and the link that
  // offers where it can (its frame, scripts/requests.html).
  const explain = (region, text, link) => {
    const line = notice("warning");
    hqWord(line, text, link);
    region.replaceChildren(line);
  };
  // Says to assistive technology what a press is doing, why it was refused,
  // and each status an answer changed. Playwright's WebKit is built without it.
  const speak = (text) => { if (text) document.ariaNotify?.(text); };
  const STATUS = "[role=status]";
  const statusesOf = (roots) =>
    roots.flatMap((root) => hqWithin(root, STATUS)).map((line) => line.textContent.trim()).filter(Boolean);

  // Why a press was refused, among the messages of the region it was made in
  // in place of any said before, where the window always shows them while the
  // keyboard stays on the button. The region is found by its id (`submittedTo`), since its
  // answer may have replaced it; one taken off the page leaves the content.
  const sayOn = (region, lines) => {
    document.querySelectorAll(".messages > li:has(> [role=alert])").forEach((line) => {
      hqUnsay(line);
    });
    const shown = document.getElementById(region.id) || document.querySelector("main");
    lines.forEach((line) => hqSay(shown, line));
  };

  // A refusal told to the control pressed, which takes it to say itself.
  const refusal = (said) => new CustomEvent("hq:refused", { bubbles: true, cancelable: true, detail: said });

  // Why a post was refused, as the page it was answered with says it among
  // its messages: the server's own sentence, which nothing else carries once
  // that page is not the one shown. An error is the one notice that is an
  // alert.
  const refusals = (page) =>
    [...page.querySelectorAll(".messages [role=alert]")].map((line) => line.textContent.trim()).filter(Boolean);
  // Why an answer that is not a success was given, where it says: a refusal
  // is a sentence, or the page drawn again with it. A server's failure says
  // nothing a person can act on.
  const failed = async (response) => {
    const failure = new Error(String(response.status));
    const type = response.headers.get("Content-Type") || "";
    if (response.status < 500 && type.startsWith("text/plain")) {
      failure.said = [(await response.text()).trim()].filter(Boolean);
    } else if (response.status < 500 && type.startsWith("text/html")) {
      failure.said = refusals(parse(await response.text()));
    }
    return failure;
  };

  // A region says why it is empty, in its own failure line. One that declares
  // none keeps what it held.
  const fail = (region, error) => {
    region.removeAttribute("aria-busy");
    shown.delete(region);
    if (region.dataset.fragmentFailure) {
      const page = region.dataset.fragmentFallback;
      explain(region, region.dataset.fragmentFailure, error?.link || (page && { href: page, label: "Open the page" }));
    }
  };

  // A question HQ never answers (a network that went away takes the answer
  // with it, and nothing says so) ends here, so what waits for its turn at the
  // address is asked. A write is never ended: it may have acted.
  const UNANSWERED_MS = 60_000;
  const read = async (url, { name, method, body, signal, validator }) => {
    const headers = {};
    if (name) headers["X-Fragment"] = name;
    if (validator) headers["If-None-Match"] = validator;
    const until = method ? signal : AbortSignal.any([signal, AbortSignal.timeout(UNANSWERED_MS)]);
    const response = await hqFetch(url, { method, body, headers, signal: until, credentials: "same-origin" });
    if (response.status === 304) return { response, page: null };
    if (!response.ok) throw await failed(response);
    return { response, page: parse(await response.text()) };
  };

  // What the reader did to a region outlives its replacement: the disclosures
  // and popovers they opened, how far they scrolled inside it, and where the
  // keyboard was.
  const keyOfDisclosure = (details) => details.id || details.dataset.fragmentPart || "";
  const carry = (was, next) => {
    const open = new Map(hqWithin(was, "details").filter(keyOfDisclosure).map((d) => [keyOfDisclosure(d), d.open]));
    hqWithin(next, "details").forEach((details) => {
      const key = keyOfDisclosure(details);
      if (open.has(key)) details.open = open.get(key);
    });
    // A row the reader opened (tables.js) stays as they left it, a fold or a
    // row shown whole, which tables.js fills again once it is placed.
    const rows = new Map(hqWithin(was, "tr[id]").map((row) => [row.id, row]));
    hqWithin(next, "tr[id]").forEach((row) => {
      const before = rows.get(row.id);
      if (!before) return;
      row.toggleAttribute("data-open", before.hasAttribute("data-open"));
      row.classList.toggle("is-expanded", before.classList.contains("is-expanded"));
      const [from, to] = [before, row].map((each) => each.querySelector("[data-row-toggle]"));
      if (!from || !to) return;
      to.setAttribute("aria-expanded", from.getAttribute("aria-expanded"));
      // A row's own toggle says what it does next, in words tables.js set.
      if (to.matches(".row-expand")) to.setAttribute("aria-label", from.getAttribute("aria-label"));
    });
  };

  const scrolled = (was) =>
    hqWithin(was, "[id]")
      .filter((box) => box.scrollTop || box.scrollLeft)
      .map((box) => [box.id, box.scrollTop, box.scrollLeft]);

  const focusKey = (element) => {
    if (element.id) return `#${CSS.escape(element.id)}`;
    // A button that posts on its own (`{% button %}` with `post`) is told apart by where
    // it posts and what it says there, which no other button on the page shares.
    const posts = element.getAttribute("formaction");
    if (posts) {
      const value = element.getAttribute("value");
      return `button[formaction="${CSS.escape(posts)}"]${value ? `[value="${CSS.escape(value)}"]` : ""}`;
    }
    // Boxes of one name are told apart by the value each sends.
    if (element.name) {
      return `[name="${CSS.escape(element.name)}"]${element.matches("[type=checkbox], [type=radio]") ? `[value="${CSS.escape(element.value)}"]` : ""}`;
    }
    if (element.getAttribute("rel")) return `a[rel="${CSS.escape(element.getAttribute("rel"))}"]`;
    const href = element.getAttribute("href");
    if (href) return `a[href="${CSS.escape(href)}"]`;
    const action = element.closest("form")?.getAttribute("action");
    return action ? `form[action="${CSS.escape(action)}"] button` : "";
  };

  // Where the keyboard goes when its control is gone or can no longer be
  // pressed (a row moved to the top, a row deleted): the rest of its row,
  // then the row after it, then the one before.
  const CONTROLS = "a[href], button, input, select, textarea";
  const neighbors = (element) => {
    const row = element.closest("tr, li");
    if (!row) return [];
    const own = [...row.querySelectorAll(CONTROLS)];
    const at = own.indexOf(element);
    const of = (other) => (other ? [...other.querySelectorAll(CONTROLS)] : []);
    return [
      ...own.slice(at + 1),
      ...own.slice(0, Math.max(at, 0)).reverse(),
      ...of(row.nextElementSibling),
      ...of(row.previousElementSibling),
    ];
  };

  const focusOf = (regions, pressed) => {
    const active = pressed || document.activeElement;
    if (!active || !regions.some((region) => region.contains(active))) return null;
    const text = active.matches("input[type=search], input[type=text], input:not([type]), textarea");
    return {
      keys: [active, ...neighbors(active)].map(focusKey).filter(Boolean),
      // What was typed may be past what this answer's render reflects.
      text: text ? { value: active.value, start: active.selectionStart, end: active.selectionEnd } : null,
    };
  };

  const refocus = (memo, roots) => {
    for (const [index, key] of (memo?.keys || []).entries()) {
      for (const root of roots) {
        const revived = root.isConnected ? hqWithin(root, key).find((found) => !found.matches(":disabled")) : null;
        if (!revived) continue;
        const text = index === 0 ? memo.text : null;
        if (text) revived.value = text.value;
        revived.focus({ preventScroll: true });
        if (text && typeof text.start === "number") revived.setSelectionRange(text.start, text.end);
        return;
      }
    }
  };

  // What a region draws around its parts, each part reduced to its key.
  const frameOf = (root) => {
    const copy = root.cloneNode(true);
    copy.querySelectorAll("[data-fragment-part]").forEach((part) => {
      part.replaceWith(document.createComment(part.dataset.fragmentPart));
    });
    return copy.innerHTML;
  };
  // Each region's frame as the server last drew it, once an answer was placed.
  const frames = new WeakMap();

  // A region that names its parts keeps itself and takes only the parts that
  // changed, so an answer that brings nothing new leaves the page exactly as
  // it was. An answer that changed anything around its parts (a page's
  // content holding another region's parts) is placed whole. Its own
  // attributes follow the server either way: that is how it stops being live.
  const byParts = (was, next) => {
    const parts = (root) => [...root.querySelectorAll("[data-fragment-part]")];
    const order = (list) => list.map((part) => part.dataset.fragmentPart).join();
    const [old, fresh] = [parts(was), parts(next)];
    if (!old.length || order(old) !== order(fresh)) return false;
    const frame = frameOf(next);
    const same = (frames.get(was) ?? frameOf(was)) === frame;
    frames.set(same ? was : next, frame);
    if (!same) return false;
    [...was.attributes].forEach(({ name }) => {
      if (name.startsWith("data-fragment") && !next.hasAttribute(name)) was.removeAttribute(name);
    });
    [...next.attributes].forEach(({ name, value }) => {
      if (name.startsWith("data-fragment")) was.setAttribute(name, value);
    });
    old.forEach((part, index) => {
      if (part.outerHTML !== fresh[index].outerHTML) part.replaceWith(fresh[index]);
    });
    return true;
  };

  // A popover is shown only while it is on the page, so one the reader had
  // open is shown again once the element that replaces it, found by its id,
  // is placed: a filter's panel stays open across the answer to its own box.
  const place = (was, nodes) => {
    const raised = hqWithin(was, "[popover][id]:popover-open").map((popover) => popover.id);
    const placed = put(was, nodes);
    raised.forEach((id) => {
      const popover = document.getElementById(id);
      if (popover?.popover && !popover.matches(":popover-open")) popover.showPopover();
    });
    return placed;
  };

  // Puts `nodes` where `was` stands and says what is there now.
  const put = (was, nodes) => {
    const elements = nodes.filter((node) => node.nodeType === Node.ELEMENT_NODE);
    elements.forEach((element) => carry(was, element));
    if (elements.length === 1 && byParts(was, elements[0])) return [was];
    const offsets = scrolled(was);
    if (!elements.length) {
      was.remove();
      return [];
    }
    was.replaceWith(...nodes);
    offsets.forEach(([id, top, left]) => {
      const box = document.getElementById(id);
      if (box) box.scrollTo(left, top);
    });
    return elements;
  };

  // A part placed may bring the page its first live region.
  const arrived = (roots) => {
    roots.forEach((root) => {
      if (!root.isConnected) return;
      expire(root);
      root.dispatchEvent(new CustomEvent("hq:fragment", { bubbles: true }));
      send(root);
    });
    listen();
  };

  const regionsOf = (target) =>
    typeof target === "string" || Array.isArray(target)
      ? [target].flat().map((selector) => [...document.querySelectorAll(selector)])
      : [[target]];

  // What stands in for each region in the answer. A region with an id is
  // found by it. A list of selectors pairs each match with the answer's match
  // in the same position. A region with neither is answered by a bare part:
  // a response that is the part and nothing else.
  const pair = (target, page) => {
    if (typeof target === "string" || Array.isArray(target)) {
      return [target].flat().map((selector) => [...page.querySelectorAll(selector)]);
    }
    const found = target.id ? page.getElementById(target.id) : null;
    if (found) return [[found]];
    // A whole page where a part was expected is never poured into a region.
    if (page.title || page.querySelector("main")) throw new Error("not a part");
    return [[...page.body.childNodes]];
  };

  // Fetches and places. `target` is a region, or selectors whose matches on
  // this page are replaced by the answer's.
  //
  //   url, method, body  the question; the region's own address by default
  //   name               the part asked for; the region's own by default
  //   background         true for a question nobody pressed anything to ask,
  //                      which waits for one somebody did
  //   strict             false lets a selector's matches differ in number: what
  //                      the answer no longer has is removed
  //   busy               the element marked busy; the regions by default
  //   before(page)       sees the answer before anything is placed
  //   history, title     "replace" the address, or "push" one after it; take
  //                      the answer's title
  //   focus              the element whose place keeps the keyboard; the
  //                      focused one by default
  //   page               the answer is the page, the region found in it by
  //                      its id; anything else is shown as the page
  //   gone               a live region of the page's main, outside a dialog,
  //                      that the answered page no longer draws has left it:
  //                      `hq:gone` is told to it, then it is removed
  //   sent               the form being sent, whose fields take the answer's
  //                      values; every other field the reader changed keeps
  //                      what they typed
  //   returns            the reader went back to an answer: every field reads
  //                      as it did there, whatever was typed since
  //
  // Resolves true when the answer was placed, false when it was unchanged or
  // a newer answer stands where it would go.
  // Rejects when it could not be had, with nothing on the page touched but,
  // with `gone`, the parts the answer did hold.
  const swap = async (target, options = {}) => {
    const groups = regionsOf(target);
    const regions = groups.flat();
    if (!regions.length) throw new Error("no region");
    const single = target instanceof Element ? target : null;
    const names = new Set(regions.map((region) => region.dataset.fragmentName || ""));
    const url = options.url || single?.dataset.fragment || window.location.href;
    const key = options.busy || regions[0];
    const busy = options.busy ? [options.busy] : regions;
    // A read nobody pressed for waits for the reader's own question on the
    // same part, whose answer it would otherwise end or overwrite, then asks
    // the part as that answer left it. A post is never sent again.
    const rereads = Boolean(options.background) && !options.method;
    const askAgain = () => {
      const again = single ? (single.isConnected ? single : single.id && document.getElementById(single.id)) : target;
      return again ? swap(again, options) : false;
    };
    const ahead = rereads && [...out].find((question) => !question.background && overlaps(question.regions, regions));
    if (ahead) {
      await ahead.settled;
      return askAgain();
    }

    // A newer question for the same thing ends the older one.
    out.forEach((question) => {
      if (question.key === key) question.controller.abort();
    });
    let settle;
    const question = {
      key,
      busy,
      regions,
      background: Boolean(options.background),
      ticket: ++asked,
      controller: new AbortController(),
      settled: new Promise((resolve) => { settle = resolve; }),
    };
    out.add(question);
    busy.forEach((element) => element.setAttribute("aria-busy", "true"));
    try {
      const held = regions.length === 1 && !options.method ? shown.get(regions[0]) : null;
      // A question a newer one ended is answered by that one: nothing failed.
      const { response, page } = await read(url, {
        name: options.name ?? (names.size === 1 ? [...names][0] : ""),
        method: options.method,
        body: options.body,
        signal: question.controller.signal,
        validator: held && held.url === String(url) ? held.validator : "",
      }).catch((error) => {
        if (error.name === "AbortError") return {};
        throw error;
      });
      // The reader's question that ended one out for several parts answers
      // only the part they pressed in.
      if (question.controller.signal.aborted) return rereads && regions.length > 1 ? askAgain() : false;
      if (!page) return false;
      const landed = response.redirected ? response.url : url;
      let answers;
      try {
        // A post sent on to another page is shown that page.
        const path = (address) => new URL(address, window.location.href).pathname;
        const homes = [window.location.href, single?.dataset.fragment].filter(Boolean).map(path);
        if (options.method && response.redirected && !homes.includes(path(landed))) {
          throw new Error("another page");
        }
        // A press is answered with the page it was made on, never a bare part.
        if (options.page && !(single?.id && page.getElementById(single.id))) throw new Error("not this page");
        answers = pair(target, page);
        // Matches that differ in number are not the page this one was: nothing
        // is touched.
        if (!single && options.strict !== false) {
          groups.forEach((group, index) => {
            if (!group.length || answers[index].length !== group.length) throw new Error("no region");
          });
        }
      } catch (error) {
        // A post that was answered has done its work, so an answer that
        // cannot be placed is read as the page: the one it was sent on to,
        // or for a press this one.
        if (options.method && (response.redirected || options.page)) {
          error.landed = response.redirected ? response.url : window.location.href;
          error.said = refusals(page);
        }
        throw error;
      }
      // An answer to an older question than what the part now shows is not
      // placed; one nobody pressed for asks again, as the part now stands.
      if (overtaken(regions, question.ticket) || !regions.some((region) => region.isConnected)) {
        return rereads ? askAgain() : false;
      }
      options.before?.(page);
      const memo = focusOf(regions, options.focus);
      if (memo && options.returns) memo.text = null;
      const edits = options.returns ? [] : hqEdits(regions, options.sent);
      const said = new Set(statusesOf(regions));
      const at = [window.scrollX, window.scrollY];
      let roots = [];
      let missing = false;
      if (single) {
        roots = place(single, answers[0]);
      } else {
        groups.forEach((group, index) => {
          group.forEach((region, position) => {
            const fresh = answers[index][position];
            if (fresh) roots.push(...place(region, [fresh]));
            else if (!options.gone) region.remove();
            // Only a part of the page's own main can have left it: one in a
            // dialog or outside main is drawn from an answer of its own.
            else if (!region.matches("main [data-fragment-live]:not(dialog *)") || !page.querySelector("main")) missing = true;
            else if (region.dispatchEvent(new CustomEvent("hq:gone", { bubbles: true, cancelable: true }))) region.remove();
          });
        });
      }
      const validator = response.headers.get("ETag");
      if (validator && roots.length === 1) shown.set(roots[0], { url: String(url), validator });
      if (options.title && page.title) document.title = page.title;
      if (options.history === "replace") window.history.replaceState({}, "", landed);
      if (options.history === "push") window.history.pushState({}, "", landed);
      stamp(roots, question.ticket);
      hqReapply(edits, roots);
      refocus(memo, roots);
      if (window.scrollX !== at[0] || window.scrollY !== at[1]) window.scrollTo(at[0], at[1]);
      // A status the answer drew anew is a new element, which assistive
      // technology does not hear: what changed is said for it.
      speak(statusesOf(roots).filter((line) => !said.has(line)).join(" "));
      arrived(roots);
      if (missing) throw new Error("no region");
      return true;
    } finally {
      out.delete(question);
      busy.forEach((element) => {
        if (![...out].some((other) => other.busy.includes(element))) element.removeAttribute("aria-busy");
      });
      settle();
    }
  };

  // A region drawn from what HQ holds names the read set it is drawn from
  // (`data-fragment-live`) and is asked again when a change to that set
  // commits (hq/platform/core/live.py). The page holds one stream, which says
  // only which sets changed. A hidden tab holds none, and one brought back
  // opens it again from the last change it heard. A stream HQ refused, or
  // could not answer while it restarted, is opened again on the one loop,
  // less often each time, and each try asks every live region again first,
  // so a part drawn from what HQ holds is followed while no stream is open.
  const STREAM = document.body.dataset.live;
  const REOPEN_MS = 5000;
  let stream = null;
  let heard = "";
  let reopenMs = REOPEN_MS;
  let reopening = false;
  const lives = () => hqWithin(document.documentElement, "[data-fragment-live]");
  const quiet = () => {
    stream?.close();
    stream = null;
  };

  // What is asked again with nobody pressing anything: a change heard, a
  // moment come, a page's own work ended. An address answers one such
  // question at a time, so a burst never has the server build one page
  // several times at once: what asks meanwhile is asked once more, together,
  // as that answer lands. `target` is a region, which has an id, or a
  // selector for a part of this page. Settles as its question does.
  const turns = new Map();
  const reread = (target) => {
    const [address, selector] =
      target instanceof Element ? [target.dataset.fragment || "", `#${CSS.escape(target.id)}`] : ["", target];
    const turn = turns.get(address) || { ended: Promise.resolve(), next: null };
    turns.set(address, turn);
    if (!turn.next) {
      const due = new Set();
      const answer = turn.ended.then(() => {
        turn.next = null;
        return ask(address, due);
      });
      turn.next = { due, answer };
      turn.ended = answer.catch(() => {});
    }
    turn.next.due.add(selector);
    return turn.next.answer;
  };
  const outermost = (regions) =>
    regions.filter((region) => !regions.some((other) => other !== region && other.contains(region)));
  // One answer holds every part where one of them is asked for with no name,
  // which the whole page answers. Parts that each have a name are asked for
  // one after another, since the page is more than they come to.
  const ask = async (address, due) => {
    const parts = new Map([...due].map((selector) => [document.querySelector(selector), selector]));
    parts.delete(null);
    const outer = outermost([...parts.keys()]);
    const whole = outer.some((part) => !part.dataset.fragmentName);
    let failure = null;
    for (const group of Map.groupBy(outer, (part) => whole || part.dataset.fragmentName).values()) {
      const options = { url: address, background: true, strict: false, gone: true };
      await swap(group.map((part) => parts.get(part)), options).catch((error) => { failure = error; });
    }
    if (failure) throw failure;
  };

  const refresh = (names) => {
    outermost(lives().filter((region) => names.has(region.dataset.fragmentLive)))
      .forEach((region) => reread(region).catch(() => {}));
  };

  const listen = () => {
    if (stream || reopening || !STREAM || document.visibilityState !== "visible" || !lives().length) return;
    const url = new URL(STREAM, window.location.href);
    if (heard) url.searchParams.set("after", heard);
    const source = new EventSource(url);
    stream = source;
    const note = (event) => { heard = event.lastEventId || heard; };
    source.addEventListener("open", () => { reopenMs = REOPEN_MS; });
    source.addEventListener("beat", note);
    source.addEventListener("message", (event) => {
      note(event);
      refresh(new Set(event.data.split(" ")));
      if (!lives().length) quiet();
    });
    source.addEventListener("error", () => {
      if (source.readyState !== EventSource.CLOSED || stream !== source) return;
      stream = null;
      reopening = true;
      hqEvery(() => {
        reopening = false;
        refresh(new Set(lives().map((region) => region.dataset.fragmentLive)));
        listen();
        return false;
      }, { ms: reopenMs });
      reopenMs = Math.min(reopenMs * 2, REOPEN_MS * 12);
    });
  };

  // A live region that reads otherwise at a moment of its own, with nothing
  // to hear then, is asked again at that moment, on the one loop.
  const timed = new WeakSet();
  const expire = (root) => {
    hqWithin(root, "[data-fragment-live][data-fragment-until]").forEach((region) => {
      if (timed.has(region)) return;
      timed.add(region);
      hqEvery(() => {
        if (region.isConnected && region.matches("[data-fragment-live]")) {
          reread(region).catch(() => {});
        }
        return false;
      }, { ms: Number(region.dataset.fragmentUntil) * 1000 });
    });
  };

  // Placeholders: fetched when somebody could be reading them. One inside a
  // closed disclosure or dialog waits for it to open, and is asked again each
  // time it opens for as long as its answer keeps the attribute (Command
  // Center's results). An empty answer leaves nothing behind.
  const closed = (slot) => slot.closest("details:not([open]), dialog:not([open])");
  const load = (slot) =>
    swap(slot, { background: true }).catch((error) => {
      fail(slot, error);
      if (!slot.childElementCount) slot.remove();
    });
  const reveal = (root) => {
    hqWithin(root, "[data-fragment-load]").forEach((slot) => {
      if (!closed(slot) && !slot.matches("[aria-busy=true]")) load(slot);
    });
  };

  // A form marked `data-fragment-auto` is the page asking, with nobody
  // pressing anything, for what it was drawn without. It is sent while the
  // page is showing and the form is in view, once for each form and region:
  // the answer that draws it again, while what it asked for is on its way,
  // does not ask again. A tab brought back, or a disclosure or dialog
  // opened, asks again, which costs nothing if what it asks for is fresh.
  const autoSent = new Set();
  const autoKey = (form) => `${hqSends(form).address} ${regionFor(form)?.id}`;
  const send = (root) => {
    if (document.visibilityState !== "visible") return;
    hqWithin(root, "form[data-fragment-auto]").forEach((form) => {
      const region = regionFor(form);
      if (!region || closed(form) || region.dataset.fragmentLive) return;
      const key = autoKey(form);
      if (autoSent.has(key)) return;
      autoSent.add(key);
      swap(region, { url: hqSends(form).address, method: "POST", body: new FormData(form), background: true })
        .catch(() => {});
    });
  };

  // A disclosure or a dialog that opens reads what it held back: both fire
  // `toggle`, which does not bubble.
  document.addEventListener(
    "toggle",
    (event) => {
      if (!event.target.open) return;
      reveal(event.target);
      hqWithin(event.target, "form[data-fragment-auto]").forEach((form) => autoSent.delete(autoKey(form)));
      send(event.target);
    },
    true,
  );
  // A tab brought back opens its stream again, and its page asks again.
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState !== "visible") return quiet();
    listen();
    autoSent.clear();
    send(document.documentElement);
  });

  const declaredRegion = (control) => {
    if (control.dataset.fragmentTarget) return document.getElementById(control.dataset.fragmentTarget);
    if (control.dataset.fragmentTarget === "") return control.closest("[data-fragment]");
    const region = control.closest("[data-fragment-links]");
    const address = control.matches("form") ? hqSends(control).address : control.href;
    // Within such a region only what opens its own page again opens in
    // place: a record's own page is a page.
    if (!region || new URL(address, window.location.href).pathname !== window.location.pathname) return null;
    return region;
  };
  // A region whose history is anything but "replace" is asked the ordinary
  // way, since Back would show its entry's address over another answer.
  const answerable = (region) => {
    const history = region?.dataset.fragmentHistory;
    return history === undefined || history === "replace" ? region : null;
  };
  const regionFor = (control) => answerable(declaredRegion(control));

  // A list's parts (`data-fragment-entries`: its toolbar and its results)
  // are answered together by what opens their page again from inside them,
  // a link or the toolbar's question, each answer an entry of its own.
  const ENTRIES = "[data-fragment-entries]:not([data-fragment-entries] *)";
  // The address a question (a GET form) asks: its fields in place of the query.
  const question = (action, fields) => `${action.split("?")[0]}?${new URLSearchParams(fields)}`;
  // What was typed goes with whatever is asked first, so its own pause asks nothing more.
  let typing = null;
  const entries = (url, options) => {
    typing?.();
    return swap(ENTRIES, { url, strict: false, title: true, ...options });
  };
  const turn = (url, options) => entries(url, options).catch(() => window.location.assign(url));
  const turnsAt = (control, address) =>
    control.closest(ENTRIES) && new URL(address, window.location.href).pathname === window.location.pathname;

  // Back and Forward between a list's entries are answered the same way. A
  // press is taken by its click or submit, where an answer can replace its
  // entry or add one, which a navigate listener can do for a link only from a
  // precommit handler, not in Safari yet. The keyboard stays where it was,
  // and the page is put back where the entry was left once the answer is in.
  window.navigation?.addEventListener("navigate", (event) => {
    if (event.navigationType !== "traverse" || !event.canIntercept || event.hashChange) return;
    if (!document.querySelector(ENTRIES)) return;
    const url = event.destination.url;
    event.intercept({ focusReset: "manual", scroll: "after-transition", handler: () => turn(url, { returns: true }) });
  });

  // A region's own link (`data-fragment-links`, `data-fragment-target`),
  // whose answer keeps or replaces the address as the region says, and a
  // list's, whose answer adds an entry.
  document.addEventListener("click", (event) => {
    if (event.defaultPrevented || event.button !== 0) return;
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const link = event.target.closest?.("a[href]");
    if (!link || link.target || link.hasAttribute("download")) return;
    const declared = link.dataset.fragmentTarget !== undefined || link.closest("[data-fragment-links]");
    const region = declared ? regionFor(link) : null;
    if (region) {
      event.preventDefault();
      // A failure is the region's line where it has one, with the page the
      // link leads to, and the navigation the link already is where not.
      swap(region, { url: link.href, history: region.dataset.fragmentHistory }).catch((error) => {
        if (!region.dataset.fragmentFailure) window.location.assign(link.href);
        else fail(region, { ...error, link: { href: link.href, label: "Open the page" } });
      });
    } else if (!declared && turnsAt(link, link.href)) {
      event.preventDefault();
      turn(link.href, { history: "push" });
    }
  });

  // A list's filter bar asks as a choice is made, as its form sent would, and
  // once typing pauses, an answer that replaces the search before it rather
  // than adding to Back (from the field of the same name on the page then,
  // which an answer may have replaced). A field the bar sends nothing by is
  // the page's own. A search whose form holds the region it is answered in
  // (Command Center's) asks there. A form that writes asks as any field of it
  // changes, where the page has a region that answers it as filled.
  const filled = (form, region) => {
    // A hidden field is asked with where the page's address named it: the rest are the write's own.
    const named = new URLSearchParams(window.location.search);
    const fields = [...new FormData(form)].filter(([name]) => form.elements[name].type !== "hidden" || named.has(name));
    swap(region, { url: question(window.location.href, fields) }).then(weighed).catch((error) => fail(region, error));
  };
  // A form whose region says it changes nothing is not sent.
  const weighed = () => {
    const region = document.querySelector("[data-fragment-asks]");
    region?.closest("main")?.querySelectorAll("form.form[method=post] [type=submit]").forEach((button) => {
      button.disabled = region.dataset.fragmentAsks === "nothing";
    });
  };
  weighed();
  const search = (typed) => {
    const field = typed.isConnected ? typed : document.querySelector(`${ENTRIES} input[type=search][name="${CSS.escape(typed.name)}"]`);
    const url = field?.form && question(hqSends(field.form).address, new FormData(field.form));
    const region = field?.form.querySelector("[data-fragment]");
    if (!url) return;
    if (field.closest(ENTRIES)) {
      // Nobody asked to leave: a failure keeps the page and what was typed.
      entries(url, { history: "replace" }).catch((error) =>
        document.querySelectorAll(ENTRIES).forEach((part) => fail(part, error)));
    }
    else if (region) swap(region, { url }).catch((error) => fail(region, error));
  };
  document.addEventListener("input", (event) => {
    const field = event.target;
    const answers = field.form && hqSends(field.form).posts && document.querySelector("[data-fragment-asks]");
    if (answers) {
      typing?.();
      typing = hqEvery(() => {
        filled(field.form, document.querySelector("[data-fragment-asks]"));
        return false;
      }, { ms: 150 });
      return;
    }
    if (!field.form || !field.name) return;
    const listed = field.closest(ENTRIES) && !hqSends(field.form).posts;
    if (listed && field.matches("select, [type=checkbox], [type=radio]")) {
      field.form.requestSubmit();
    } else if (field.matches("[type=search]") && (listed || field.form.querySelector("[data-fragment]"))) {
      typing?.();
      typing = hqEvery(() => search(field) ?? false, { ms: 150 });
    }
  });
  // A bar's moment is several parts, each of which reads as a whole moment
  // while the next is typed: it asks once the keyboard leaves its fields.
  const MOMENT = "form[method=get] [type=datetime-local]";
  document.addEventListener("focusout", ({ target, relatedTarget }) => {
    if (!target.matches?.(MOMENT) || !target.closest(ENTRIES) || relatedTarget?.matches(MOMENT)) return;
    const moments = [...target.form.querySelectorAll(MOMENT)];
    if (moments.some((field) => field.value !== field.defaultValue)) target.form.requestSubmit();
  });

  // Every submit keeps the button's label, size, focus and posted value.
  // The button's own busy band gives visible feedback (page.css), and the
  // form's words for it are spoken. Only undo marks this press added.
  const sending = (form, submitter) => {
    const controls = [...form.elements].filter((control) =>
      control.type === "submit" && !control.hasAttribute("aria-disabled"));
    form.setAttribute("aria-busy", "true");
    controls.forEach((control) => control.setAttribute("aria-disabled", "true"));
    submitter?.setAttribute("aria-busy", "true");
    speak(form.dataset.submitLabel);
    return () => {
      form.removeAttribute("aria-busy");
      controls.forEach((control) => control.removeAttribute("aria-disabled"));
      submitter?.removeAttribute("aria-busy");
    };
  };

  const here = () => window.location.pathname + window.location.search;
  const opened = here();

  // A form answered in place. A question (GET) that cannot be answered here
  // is asked the ordinary way. A post is never sent twice: what went wrong is
  // said beside the form, in its `[data-fragment-status]` or in the region,
  // in the server's words where its answer gives them: a refusal is answered
  // here even when the server sent it on to another page, since showing that
  // page would read it again without them. Any other post answered with
  // another page, or one that is not this page's, shows that page, as the
  // post would have without this file.
  //
  // A button that names its form from outside it (a posting `{% button %}`, which posts
  // the one form base.html draws) is answered in the region it sits in, and
  // the keyboard stays where it pressed.
  const submit = async (form, submitter, region) => {
    const body = new FormData(form, submitter);
    const { address, posts: posting } = hqSends(form, submitter);
    const url = posting ? address : question(address, body);
    const pressed = submitter && !form.contains(submitter) ? submitter : null;
    // The one form a press posts was drawn with the page's first address; a
    // region answered in place since may have moved it (a month paged), and
    // the press comes back to where the reader is now, or to the page a region
    // of another's is read from (the connection, in the header's dialog).
    if (pressed && body.has("next") && (region.dataset.fragment || here() !== opened)) {
      body.set("next", region.dataset.fragment || here());
    }
    // A press's region is the page's, whose status lines are other forms'.
    const status =
      form.querySelector("[data-fragment-status]") || (pressed ? null : region.querySelector("[data-fragment-status]"));
    const finish = sending(form, submitter);
    if (status) status.textContent = "";
    // Asked before the swap: afterwards the region is another element.
    const box = form.closest("dialog");
    const done = box && !box.contains(region) ? box : null;
    let declined = [];
    try {
      const placed = await swap(region, {
        url,
        method: posting ? "POST" : undefined,
        body: posting ? body : undefined,
        history: region.dataset.fragmentHistory,
        // A press is marked busy on its form, which nobody sees: the region
        // stays as it was drawn until the answer replaces it.
        busy: pressed ? form : undefined,
        sent: form,
        focus: pressed,
        page: Boolean(pressed),
        // A press refused and sent back to this page is answered with it,
        // its refusal among the page's messages; read before the answer's
        // nodes move into this page.
        before: (page) => {
          declined = pressed ? refusals(page) : [];
        },
      });
      // One a newer question answered has nothing to say of its own.
      if (!placed) return;
      if (declined.length) sayOn(region, declined);
      if (status) status.textContent = "";
      // A form that saved from inside a dialog has nothing more to say there.
      done?.close();
    } catch (error) {
      const refused = posting && error.said?.length ? error.said : null;
      if (!refused && (!posting || error.landed)) {
        window.location.assign(posting ? error.landed : url);
        return;
      }
      const said = refused || [
        form.dataset.fragmentFailure || region.dataset.fragmentFailure || "Couldn't send. Try again.",
      ];
      // A control that says how its own work went takes it (`hq:refused`).
      if (submitter && !submitter.dispatchEvent(refusal(said))) return;
      // A press's region is the page's content, which keeps what it shows:
      // each line is said where the server says how a post went, among the
      // page's messages, whose alert is heard. Anywhere else it is
      // spoken too.
      if (pressed && !status?.isConnected) {
        sayOn(region, said);
        return;
      }
      if (status?.isConnected) status.textContent = said.join(" ");
      else explain(region, said.join(" "));
      speak(said.join(" "));
    } finally {
      finish();
    }
  };

  // The region a press is answered in: the form's own, when the form names
  // one; else, for a button outside its form, the nearest region it sits in
  // that has an id, by which the answer's page is found again, as the page's
  // content always can be. A live region is passed over: it follows its read
  // set only while the server draws it so, and what a press changes can move
  // its part elsewhere (a row dismissed into its fold).
  const submittedTo = (form, submitter) => {
    if (form.dataset.fragmentTarget !== undefined || form.closest("[data-fragment-links]")) return regionFor(form);
    if (!submitter || form.contains(submitter)) return null;
    return answerable(submitter.closest("[data-fragment][id]:not([data-fragment-live])"));
  };

  // On the window, so it hears a submit after every listener on the
  // document: a script that answers a press of its own (ask.js) has it first.
  window.addEventListener("submit", (event) => {
    const form = event.target;
    if (event.defaultPrevented || !(form instanceof HTMLFormElement)) return;
    const region = submittedTo(form, event.submitter);
    const { address, posts } = hqSends(form);
    if (!region && !posts && turnsAt(form, address)) {
      event.preventDefault();
      turn(question(address, new FormData(form, event.submitter)), { history: "push" });
      return;
    }
    if (!region && !form.hasAttribute("data-submit-busy")) return;
    if (form.getAttribute("aria-busy") === "true") {
      event.preventDefault();
      return;
    }
    if (region) {
      event.preventDefault();
      submit(form, event.submitter, region);
    } else {
      // Keep native navigation. Restore the form before Back can bring it back.
      window.addEventListener("pagehide", sending(form, event.submitter), { once: true });
    }
  });

  // A script's setup for the elements a selector matches, run once for each:
  // on the page as drawn, and in every part placed since, so an element an
  // answer brings in is set up as the one it replaced was. A setup that
  // listens beyond its element (the window, the document) does so once,
  // outside it, since a replaced element's setup is never undone.
  const each = (selector, setup) => {
    const done = new WeakSet();
    const run = (root) => hqWithin(root, selector).forEach((element) => {
      if (done.has(element)) return;
      done.add(element);
      setup(element);
    });
    run(document.documentElement);
    document.addEventListener("hq:fragment", (event) => run(event.target));
  };

  reveal(document);
  expire(document.documentElement);
  listen();
  send(document.documentElement);

  return { swap, reread, fail, each };
})();
window.hqFragment = hqFragment;
