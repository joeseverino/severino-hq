"use strict";

// The topology is useful HTML before this runs: every card's select control
// is a link that focuses the node, answered in the one panel beside the lanes.
// This enhancement filters, and isolates a node's immediate neighborhood.
const drawMap = (workspace) => {
  const nodes = [...workspace.querySelectorAll("[data-topology-node]")];
  const lanes = [...workspace.querySelectorAll("[data-topology-lane]")];
  // Each answer is a panel of its own.
  const detail = () => workspace.querySelector("[data-topology-detail]");
  const search = workspace.querySelector("[data-topology-search]");
  const kindControls = [...workspace.querySelectorAll('[data-toggle-set="kind"] input')];
  // The bar's count says its own words; this rewrites only the number shown.
  const shown = workspace.querySelector("[data-filter-bar-shown]");
  const reset = workspace.querySelector("[data-topology-reset]");
  let focused = nodes.some((node) => node.dataset.topologyNode === workspace.dataset.focus)
    ? workspace.dataset.focus : "";

  // Whether the toolbar alone would show this node, ignoring any focus. Asked
  // before rendering, so a focus the filter hides is dropped before painting.
  const passesToolbar = (node) => {
    const terms = (search?.value || "").trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
    const shownKinds = new Set(kindControls.filter((control) => control.checked).map((control) => control.value));
    return shownKinds.has(node.dataset.topologyNodeKind)
      && terms.every((term) => node.dataset.topologySearchText.toLocaleLowerCase().includes(term));
  };

  // A trace's page draws the trace: its focus selected shows every card the
  // trace holds, and only another card selected isolates that card's links.
  const render = () => {
    const selected = nodes.find((node) => node.dataset.topologyNode === focused);
    const related = new Set(selected?.dataset.topologyNeighbors.split(" ").filter(Boolean) || []);
    const isolated = Boolean(selected) && focused !== workspace.dataset.focus;
    reset.hidden = !selected;
    detail().hidden = !selected;
    nodes.forEach((node) => {
      const id = node.dataset.topologyNode;
      const matchesFilter = passesToolbar(node);
      const inNeighborhood = !isolated || id === focused || related.has(id);
      node.hidden = !matchesFilter || !inNeighborhood;
      node.classList.toggle("is-related", related.has(id));
      const select = node.querySelector("[data-topology-select]");
      if (id === focused) select?.setAttribute("aria-current", "true");
      else select?.removeAttribute("aria-current");
    });
    lanes.forEach((lane) => {
      const visible = [...lane.querySelectorAll("[data-topology-node]")]
        .filter((node) => !node.hidden);
      lane.hidden = visible.length === 0;
      const count = lane.querySelector(".section-head .count");
      if (count) {
        count.textContent = visible.length;
        const label = `${visible.length} shown`;
        count.title = label;
        count.setAttribute("aria-label", label);
      }
    });
    if (shown) shown.textContent = nodes.filter((node) => !node.hidden).length.toLocaleString("en-US");
  };

  // Isolating a node shrinks the lanes under whatever the page was scrolled
  // to, so the selection is brought back into view.
  const reveal = () => {
    const selected = nodes.find((node) => node.dataset.topologyNode === focused);
    if (!selected) return;
    const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    selected.scrollIntoView({
      behavior: reduce ? "auto" : "smooth",
      block: "nearest",
      inline: "center",
    });
  };

  const filter = () => {
    // A pick the toolbar has just excluded is dropped before anything is
    // painted.
    const selected = nodes.find((node) => node.dataset.topologyNode === focused);
    if (selected && !passesToolbar(selected)) reset.click();
    else render();
  };

  // A card's link and Clear selection are answered in the panel (fragment.js).
  // Here the map follows the press at once, before the answer is in. A press
  // on the card whose details are shown clears it. A modified press is the
  // browser's.
  workspace.addEventListener("click", (event) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const link = event.target.closest?.("[data-topology-select], [data-topology-reset]");
    if (!link) return;
    const id = link.closest("[data-topology-node]")?.dataset.topologyNode ?? "";
    if (id && id === focused && detail().dataset.topologyDetail === id) {
      event.preventDefault();
      reset.click();
      return;
    }
    focused = id;
    render();
    reveal();
  });

  search?.addEventListener("input", filter);
  kindControls.forEach((control) => control.addEventListener("change", filter));
  search?.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      search.value = "";
      filter();
    } else if (event.key === "Enter") {
      // The field is in the view's form, whose Filter Enter would send: here
      // Enter opens the first card the words find instead.
      event.preventDefault();
      const first = nodes.find((node) => !node.hidden);
      if (first) {
        const select = first.querySelector("[data-topology-select]");
        select.click();
        select.focus();
      }
    }
  });
  render();
};

hqFragment.each("[data-topology]", drawMap);
