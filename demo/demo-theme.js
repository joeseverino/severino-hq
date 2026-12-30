// Runs first on every demo page, without defer, before the page paints:
// - draws the theme chosen in the demo;
// - opens the saved copy of an address with a query (a filter, a day, Show
//   all, a search), since the static host serves every query the page without
//   it. demo/build.py saved each copy under __q/, listed it in
//   __fragments__/variants.json for demo.js and in the page it is a copy of.
// `hqDemo.unanswered` tells demo.js that the demo has no copy of what was asked.
(() => {
  const STORE = "hq-demo";
  // The theme chosen, kept here since the demo has no account to keep it on.
  const theme = (chosen) => {
    let kept = chosen;
    try {
      if (chosen) localStorage.setItem(STORE, chosen);
      else kept = localStorage.getItem(STORE);
    } catch { /* private window */ }
    if (["light", "dark"].includes(kept)) document.documentElement.dataset.theme = kept;
    else delete document.documentElement.dataset.theme;
    return kept;
  };
  theme();

  // One address however its query was written: its pairs in order, empty ones
  // left out. demo/build.py keys the same way (query_key). A list's filter
  // and search send the order the list is drawn in, the same rows as no sort,
  // which the build names for each list (sorts), so that is left out too.
  const key = (url, found) => {
    const drawn = found.sorts[url.pathname];
    const pairs = [...url.searchParams].filter(([name, value]) => value !== "" && !(name === "sort" && value === drawn));
    pairs.sort(([a, x], [b, y]) => (a < b ? -1 : a > b ? 1 : x < y ? -1 : x > y ? 1 : 0));
    return pairs.length ? `${url.pathname}?${new URLSearchParams(pairs)}` : url.pathname;
  };
  // Where the demo answers an address: at its key, or for a search it has
  // none of, at the nearest word it has: the shortest that starts with the
  // word typed, else the longest it starts with, which is no answer to it.
  const find = (url, found) => {
    const at = key(url, found);
    const word = url.pathname === "/search/" && url.searchParams.get("q")?.trim().toLowerCase();
    if (!word || found.variants[at]) return { at, near: true };
    const longer = found.searches.filter((w) => w.startsWith(word)).sort((a, b) => a.length - b.length)[0];
    const nearest = longer || found.searches.filter((w) => word.startsWith(w)).sort((a, b) => b.length - a.length)[0];
    return nearest ? { at: `/search/?${new URLSearchParams({ q: nearest })}`, near: Boolean(longer) } : { at, near: true };
  };
  let route;
  const routes = () => (route ??= fetch("/__fragments__/variants.json").then((response) => response.json()));
  // Where this document really came from, before its address is put back.
  window.hqDemo = { find, routes, theme, served: location.pathname, unanswered: false, leaving: false };

  const address = document.querySelector('meta[name="hq-demo-address"]')?.content;
  if (address) {
    // A saved copy, shown at the address it is of; its own query says it is
    // the nearest the demo has, and no answer to what was asked.
    window.hqDemo.unanswered = location.search !== "";
    history.replaceState(history.state, "", address + location.hash);
    return;
  }
  if (!location.search) return;
  // The page holds its own address's copies (demo/build.py), so the copy is
  // opened here, before anything of this page is drawn.
  const here = new URL(location.href);
  const held = document.querySelector('meta[name="hq-demo-copies"]')?.content;
  const found = { variants: {}, searches: [], sorts: {}, ...(held ? JSON.parse(held) : {}) };
  const { at, near } = find(here, found);
  const target = found.variants[at];
  if (!target) {
    // A question with nothing chosen is the page itself.
    window.hqDemo.unanswered = at !== here.pathname;
    return;
  }
  // Nothing of this page shows while the copy loads, and demo.js asks for
  // nothing on a page being left.
  document.documentElement.style.visibility = "hidden";
  window.hqDemo.leaving = true;
  location.replace(target + (near ? "" : "?nearest") + here.hash);
})();
