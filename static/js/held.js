"use strict";

// What the reader holds in a part of the page outlives the answer that
// replaces it: the disclosures and rows they opened, how far they scrolled
// inside it, where the keyboard was, and what they typed and have not sent.
// fragment.js is its one caller, around every answer it places.
/* exported hqHeld */

const hqHeld = (() => {
  const keyOfDisclosure = (details) => details.id || details.dataset.fragmentPart || "";

  const within = (root, selector) => [
    ...(root.matches?.(selector) ? [root] : []),
    ...root.querySelectorAll(selector),
  ];

  const carry = (was, next) => {
    const open = new Map(
      within(was, "details").filter(keyOfDisclosure).map((d) => [keyOfDisclosure(d), d.open]),
    );
    within(next, "details").forEach((details) => {
      const key = keyOfDisclosure(details);
      if (open.has(key)) details.open = open.get(key);
    });
    // A row the reader opened (tables.js) stays as they left it: a fold and
    // the rows under it, or a row shown whole, which tables.js fills again
    // once it is placed.
    const rows = new Map(within(was, "tr[id]").map((row) => [row.id, row]));
    within(next, "tr[id]").forEach((row) => {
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
    within(was, "[id]")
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
    if (element.name) return `[name="${CSS.escape(element.name)}"]`;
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
        const revived = root.isConnected ? within(root, key).find((found) => !found.matches(":disabled")) : null;
        if (!revived) continue;
        const text = index === 0 ? memo.text : null;
        if (text) revived.value = text.value;
        revived.focus({ preventScroll: true });
        if (text && typeof text.start === "number") revived.setSelectionRange(text.start, text.end);
        return;
      }
    }
  };

  // What the reader has typed or chosen and not sent outlives an answer that
  // draws its field again: each field they changed takes their value back,
  // found by its form's address, its name and its place among fields of that
  // name. The form being sent takes the server's answer.
  const FIELDS = "input:not([type=hidden], [type=submit], [type=button], [type=reset], [type=image], [type=file]), textarea, select";
  const checkable = (field) => field.type === "checkbox" || field.type === "radio";
  const fieldKey = (field) => {
    const scope = field.form || field.closest("[id]") || document;
    const same = within(scope, FIELDS).filter((other) => other.name === field.name);
    const form = field.form?.id || field.form?.getAttribute("action") || "";
    return `${form} ${field.name} ${checkable(field) ? field.value : same.indexOf(field)}`;
  };
  const stateOf = (field) =>
    checkable(field)
      ? field.checked
      : field.matches("select")
        ? [...field.options].map((option) => option.selected).join()
        : field.value;
  const drawnState = (field) =>
    checkable(field)
      ? field.defaultChecked
      : field.matches("select")
        ? [...field.options].map((option) => option.defaultSelected).join()
        : field.defaultValue;
  const editsOf = (regions, sent) =>
    new Map(
      regions
        .flatMap((region) => within(region, FIELDS))
        .filter((field) => field.name && (!sent || field.form !== sent) && stateOf(field) !== drawnState(field))
        .map((field) => [fieldKey(field), stateOf(field)]),
    );
  const reapply = (edits, roots) => {
    if (!edits.size) return;
    roots.flatMap((root) => within(root, FIELDS)).forEach((field) => {
      const key = field.name && fieldKey(field);
      if (!edits.has(key)) return;
      const value = edits.get(key);
      if (checkable(field)) field.checked = value;
      else if (field.matches("select")) {
        const chosen = value.split(",");
        [...field.options].forEach((option, at) => { option.selected = chosen[at] === "true"; });
      } else field.value = value;
    });
  };
  return { within, carry, scrolled, focusOf, refocus, editsOf, reapply };
})();
