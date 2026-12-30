// Added to every demo page by demo/build.py. HQ itself never loads it.
//
// The demo has no server, so this script gives each press and each request
// its one answer: what the build saved for that address, else one of the
// sentences below, in the page's messages. It also keeps the chosen theme
// (demo-theme.js), and adds "Reset demo" to the user menu, which forgets it.
(() => {
  // A press that would change something, or have HQ read or work.
  const UNCHANGED = "This is a demo, so nothing was changed.";
  // An address with a query the build saved no copy of.
  const NO_ANSWER = "The demo has no saved answer for that, so it shows what it has.";
  // A link the example data made up.
  const EXAMPLE = "That address is an example, so there is nothing to open.";

  const demo = window.hqDemo;
  // Said the way HQ says how a post went: a message over the page, or over
  // the dialog the reader is in.
  let said = null;
  const say = (words) => {
    const shown = [...document.querySelectorAll("dialog:modal")].at(-1) ?? document.getElementById("content");
    if (said?.textContent === words && shown.contains(said) && said.checkVisibility({ visibilityProperty: true })) return;
    if (said?.isConnected) hqUnsay(said);
    said = hqSay(shown, "");
    // The empty info notice the page drew for a script to fill (base.html).
    const note = document.querySelector('template[data-notice="info"]').content.firstElementChild.cloneNode(true);
    note.textContent = words;
    said.replaceChildren(note);
  };

  const markTheme = (theme) => document.querySelectorAll(".menu-theme-option").forEach((option) => {
    option.setAttribute("aria-pressed", String(option.value === (theme || "system")));
  });
  // Every form that posts, before a script of HQ's hears it, so none is left
  // sending. A question (GET) is asked, and answered as any address is.
  const press = (event) => {
    const form = event.target;
    if ((event.submitter?.getAttribute("formmethod") || form.getAttribute("method"))?.toLowerCase() !== "post") return;
    event.preventDefault();
    event.stopImmediatePropagation();
    const theme = new FormData(form, event.submitter).get("theme");
    if (theme) markTheme(demo.theme(theme));
    else say(UNCHANGED);
  };
  window.addEventListener("submit", press, true);

  // An outside address nothing answers: a name kept for examples, one with
  // no domain, a bare IP address, or an example's repository.
  const made = (link) => {
    const host = link.hostname || link.pathname.split("@").at(-1);
    return /(^|\.)example(\.(com|net|org))?$/.test(host) || !/\.[a-z][\w-]*$/.test(host) ||
      (host === "github.com" && /^\/example(\/|$)/.test(link.pathname));
  };
  // A link pressed that nothing of HQ's answered: an example's opens nothing,
  // and an address with a query its saved copy, or says there is none, where
  // it was pressed.
  const follow = async (event) => {
    const link = event.composedPath().find((element) => element.matches?.("a[href]"));
    if (!link || event.defaultPrevented || event.button > 1) return;
    if (link.host !== location.host) {
      if (!made(link)) return;
      event.preventDefault();
      say(EXAMPLE);
      return;
    }
    const elsewhere = event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || link.target;
    const here = link.pathname + link.search === location.pathname + location.search;
    if (!link.search || elsewhere || here || link.hasAttribute("download")) return;
    event.preventDefault();
    const found = await demo.routes();
    const { at } = demo.find(new URL(link.href), found);
    if (found.variants[at] || at === link.pathname) location.assign(link.href);
    else say(NO_ANSWER);
  };
  window.addEventListener("click", follow);
  window.addEventListener("auxclick", follow);

  const plainFetch = window.fetch.bind(window);
  const once = (path) => { let kept; return () => (kept ??= plainFetch(path).then((response) => response.json())); };
  const answers = once("/__fragments__/index.json");
  const sent = once("/__fragments__/headers.json");
  // The address this document was shown at: a list answered in place moves
  // the address bar before it asks for its answer.
  const shownAt = new URL(location.href);
  // fragment.js keeps the page as it stands.
  const asItStands = () => new Response(null, { status: 304 });

  window.fetch = async (input, init = {}) => {
    // A request is asked by a string, a URL (the command center's) or a Request.
    const url = new URL(input instanceof Request ? input.url : String(input), location.href);
    const headers = new Headers(init.headers || {});
    // The page asking for its readings as it opens: nobody pressed anything.
    if ((init.method || "GET").toUpperCase() !== "GET") return asItStands();
    if (!headers.has("X-Fragment") && headers.get("X-Requested-With") !== "XMLHttpRequest") return plainFetch(input, init);
    // This page is being replaced by its address's saved copy
    // (demo-theme.js), and a request it sent would be cut off with it: it
    // is never answered, as hqFetch leaves one a renewal takes away.
    if (demo.leaving) return new Promise(() => {});
    const name = headers.get("X-Fragment") || "";
    const [saved, found] = await Promise.all([answers(), demo.routes()]);
    const { at, near } = demo.find(url, found);
    if (!near) say(NO_ANSWER);
    const part = saved[`${at}|${name}`];
    if (part) return plainFetch(part);
    // The page itself, with the headers HQ sent when the demo was built,
    // which the connection panel reads and a static host can't send.
    if (at === demo.find(shownAt, found).at) {
      return new Response(await (await plainFetch(demo.served)).text(), { headers: await sent() });
    }
    // A saved copy, a whole page the region is found in.
    if (found.variants[at]) return plainFetch(found.variants[at]);
    // What a form as filled would change, which only HQ works out: none is
    // shown, and the form can be sent.
    const preview = document.querySelector("[data-fragment-asks]");
    if (preview && preview.dataset.fragmentName === name) {
      preview.dataset.fragmentAsks = "";
      preview.replaceChildren();
      return asItStands();
    }
    if (!url.search) return plainFetch(input, init);
    say(NO_ANSWER);
    return asItStands();
  };

  document.addEventListener("DOMContentLoaded", () => {
    if (demo.unanswered) say(NO_ANSWER);
    markTheme(demo.theme());
    // A form in one of the Design page's examples is heard only in its own root.
    document.querySelectorAll(".specimen").forEach(({ shadowRoot }) => shadowRoot?.addEventListener("submit", press));

    // Reset demo, among the user menu's places, before Sign out.
    const places = document.querySelector(".menu-places");
    const reset = document.createElement("button");
    reset.type = "button";
    reset.className = "menu-item demo-reset";
    reset.textContent = "Reset demo";
    reset.addEventListener("click", () => { demo.theme("system"); location.assign("/"); });
    if (places) places.insertBefore(reset, places.querySelector(":scope > form"));
    else document.querySelector(".site-header")?.append(reset);
  });
})();
