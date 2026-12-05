"use strict";

// A section group is a disclosure (partials/_site_header.html), and these
// lines give it what a menu has: a press outside an open group or Escape
// closes it, Escape handing focus back to its button. In the sections
// drawer a press outside the drawer closes the drawer, the browser's work.
{
  // eslint-disable-next-line no-restricted-syntax -- the chrome, which no fragment holds
  const groups = document.querySelectorAll(".primary-nav .nav-group");
  document.addEventListener("pointerdown", (event) => {
    for (const group of groups) if (group.open && !group.contains(event.target)) group.open = false;
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    for (const group of groups) {
      if (!group.open) continue;
      group.open = false;
      // The press closes the group alone, never the drawer around it too.
      event.preventDefault();
      if (group.contains(document.activeElement)) group.querySelector(":scope > summary").focus();
    }
  });

  // On the bar a group opens on hover where the pointer can hover, after a
  // small delay that absorbs a pointer crossing it, and closes once the
  // pointer has left unless a press kept it. A press on a group hover opened
  // keeps it open rather than toggling it shut. Touch, the keyboard and the
  // drawer open on a press only.
  if (window.matchMedia("(hover: hover) and (pointer: fine)").matches) {
    const OPEN_DELAY_MS = 90;
    const CLOSE_DELAY_MS = 240;
    // The groups hover opened and no press has kept since.
    const hovered = new WeakSet();
    groups.forEach((group) => {
      const button = group.querySelector(":scope > summary");
      const inDrawer = () => group.closest(".primary-nav:popover-open") !== null;
      let timer;
      const later = (delay, then) => {
        clearTimeout(timer);
        timer = setTimeout(then, delay);
      };
      group.addEventListener("pointerenter", () => {
        if (inDrawer()) return;
        later(OPEN_DELAY_MS, () => {
          if (group.open) return;
          hovered.add(group);
          group.open = true;
        });
      });
      group.addEventListener("pointerleave", () => {
        if (inDrawer()) return;
        later(CLOSE_DELAY_MS, () => {
          if (hovered.has(group)) group.open = false;
        });
      });
      button.addEventListener("click", (event) => {
        clearTimeout(timer);
        if (hovered.delete(group) && group.open) event.preventDefault();
      });
      group.addEventListener("toggle", () => {
        if (group.open) return;
        clearTimeout(timer);
        hovered.delete(group);
      });
    });
  }
}

document.addEventListener("change", (event) => {
  const control = event.target.closest("[data-submit-on-change]");
  if (control?.form) control.form.requestSubmit();
});

// Dense pages provide only stable section metadata and ordinary fragment
// targets. HQ marks the section currently being read; links and history still
// work as plain HTML when this enhancement is unavailable. The chrome's heights
// are the stylesheet's (`--site-header-height`, `--page-nav-height`). A map an
// answer brings in (a search's groups) is marked as the one it replaced was.
(() => {
  // Each map on the page -> the link it last brought into its row's view.
  const maps = new Map();
  let frame = null;

  // A link is brought into the row's view by the row alone: `container:
  // "nearest"` never moves the page, which update() runs beside while a
  // person scrolls it. Focus needs this too, since Chromium leaves a focused
  // link that is partly in view where it is.
  const reveal = (link) => link.scrollIntoView({ block: "nearest", inline: "nearest", container: "nearest" });

  /* eslint-disable no-restricted-syntax -- which section is under the reading line: CSS scroll markers (`:target-current`) answer this in Chromium alone, and WebKit has none */
  const mark = (navigation) => {
    const links = [...navigation.querySelectorAll("[data-page-nav-link]")];
    const sections = links.map((link) => document.getElementById(link.hash.slice(1))).filter(Boolean);
    // Where the nav sticks is the header's height, resolved by the stylesheet.
    const threshold =
      parseFloat(getComputedStyle(navigation).insetBlockStart)
      + navigation.getBoundingClientRect().height + 16;
    let current = sections[0];
    sections.forEach((section) => {
      if (section.getBoundingClientRect().top <= threshold) current = section;
    });
    // The last section often cannot reach the reading line because the footer
    // leaves no page below it. At the document end it is nevertheless the
    // section being read, and the local map should say so. Only once the page
    // has moved: a page short enough to show whole is at its end before
    // anybody scrolls, and the reader is at the top of it.
    if (window.scrollY > 0
      && window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 2) {
      current = sections.at(-1);
    }
    links.forEach((link) => {
      if (current && link.hash === `#${current.id}`) {
        link.setAttribute("aria-current", "location");
        if (maps.get(navigation) !== link) reveal(link);
        maps.set(navigation, link);
      } else {
        link.removeAttribute("aria-current");
      }
    });
  };
  /* eslint-enable no-restricted-syntax */

  const update = () => {
    frame = null;
    maps.forEach((_, navigation) => {
      if (navigation.isConnected) mark(navigation);
      else maps.delete(navigation);
    });
  };
  const schedule = () => {
    if (frame === null) frame = window.requestAnimationFrame(update);
  };
  window.addEventListener("scroll", schedule, { passive: true });
  window.addEventListener("resize", schedule);
  window.addEventListener("hashchange", schedule);

  hqFragment.each("[data-page-navigation]", (navigation) => {
    maps.set(navigation, null);
    navigation.addEventListener("focusin", (event) => {
      const link = event.target.closest("[data-page-nav-link]");
      if (link) reveal(link);
    });
    schedule();
  });
})();

// Dismissing a queue row, or restoring one, happens in place: the row's own
// button posts as it would without script, and the row answers at once
// instead of the whole queue being composed and drawn again. A dismissed row
// becomes one quiet line with the way back; the counts over it and the
// header's follow. "Dismiss all" and a family's "Dismiss" stay ordinary
// posts, since what they cover is the server's to say.
document.addEventListener("click", (event) => {
  // The row's own Dismiss or Restore posts the row's key (action_tags.triage).
  const button = event.target.closest('[data-attention-item] .row-actions button[name="key"][formaction]');
  if (!button || event.defaultPrevented) return;
  const row = button.closest("[data-attention-item]");
  const form = document.getElementById(button.getAttribute("form"));
  if (!row || !form) return;
  event.preventDefault();
  const was = { action: button.getAttribute("formaction"), label: button.textContent };
  const other = button.dataset.other ? JSON.parse(button.dataset.other) : null;
  const dismissing = !("dismissed" in row.dataset) && !row.closest("[data-set-aside]");
  const body = new FormData(form, button);
  button.disabled = true;
  hqFetch(was.action, { method: "POST", body, credentials: "same-origin" })
    .then((response) => {
      if (!response.ok) throw new Error(String(response.status));
      // Counts over the row: its family's row, its domain's row group, its section's.
      const step = dismissing ? -1 : 1;
      const counts = new Set();
      for (let box = row.parentElement; box; box = box.parentElement) {
        const count = box.querySelector(":scope > tr.row-group .count, :scope[data-queue] > .section-head .count");
        if (count) counts.add(count);
      }
      const family = row.dataset.folded && document.getElementById(row.dataset.folded);
      const familyCount = family?.querySelector(".count");
      if (familyCount) counts.add(familyCount);
      if (dismissing) row.querySelector(".row-expand[aria-expanded=true]")?.click();
      counts.forEach((count) => { count.textContent = String(Math.max(0, Number(count.textContent) + step)); });
      // A family with nothing left to do folds away, as the server draws it,
      // and leaves each of its rows standing on its quiet line.
      if (family) {
        family.hidden = familyCount?.textContent === "0";
        if (family.hidden) document.querySelectorAll(`tr[data-folded="${CSS.escape(family.id)}"]`).forEach((each) => each.toggleAttribute("data-open", true));
      }
      if (!row.closest("[data-set-aside]")) {
        document.querySelectorAll("[data-action-count]").forEach((badge) => {
          const next = Math.max(0, Number(badge.textContent || 0) + step);
          badge.textContent = String(next);
          badge.hidden = next === 0;
        });
      }
      // The button becomes its opposite, posting to the other route.
      if (dismissing) row.dataset.dismissed = `Dismissed: ${row.querySelector("[data-attention-title]")?.textContent.trim() || ""}`;
      else delete row.dataset.dismissed;
      const routes = document.querySelector("[data-triage-routes]")?.dataset;
      const next = other || {
        action: dismissing ? routes?.restore : routes?.dismiss,
        label: dismissing ? "Restore" : "Dismiss",
      };
      button.dataset.other = JSON.stringify(was);
      button.setAttribute("formaction", next.action);
      button.textContent = next.label;
    })
    // Whatever went wrong, the plain form still works.
    .catch(() => { button.setAttribute("form", form.id); form.requestSubmit(button); })
    .finally(() => { button.disabled = false; });
});

// Long-running forms stay ordinary HTML forms: uploads and commands still work
// without JavaScript and keep Django's redirect/error semantics. Enhancement
// only makes the committed state explicit, prevents accidental double-submit,
// and gives assistive technology a live status while the server works. A
// submit another listener prevented sends nothing, so nothing is working.
document.addEventListener("submit", (event) => {
  const form = event.target.closest("form[data-submit-busy]");
  if (!form || event.defaultPrevented) return;

  form.setAttribute("aria-busy", "true");
  form.querySelectorAll("button[type=submit], input[type=submit]").forEach((control) => {
    if (control instanceof HTMLButtonElement && form.dataset.submitLabel) {
      control.textContent = form.dataset.submitLabel;
    }
  });

  const status = form.querySelector("[data-submit-status]");
  if (status) status.hidden = false;
});
// A disabled button is left out of the form's data, which is gathered after
// the submit event, so the buttons are disabled once it is: the one pressed
// (a switch's yes or no) goes along as a native submit sends it.
document.addEventListener("formdata", (event) => {
  const form = event.target;
  if (!form.matches("form[data-submit-busy][aria-busy=true]")) return;
  form.querySelectorAll("button[type=submit], input[type=submit]").forEach((control) => {
    control.disabled = true;
  });
});

// Choosing what a command acts on loads that record's current values into
// the form, by asking for the same page with the choice in its address.
document.addEventListener("change", (event) => {
  const target = event.target;
  if (!(target instanceof HTMLSelectElement) || target.name !== "__target") return;
  if (!target.form?.matches("[data-command-hydrate-target]") || !target.value) return;
  const url = new URL(window.location.href);
  url.searchParams.set("target", target.value);
  window.location.assign(url);
});

// Modals. A trigger is always a real link to a page that does the same job, so
// this only intercepts when there is in fact a dialog here to open, otherwise
// the link is followed and the operator lands on the full page instead. A
// link cannot carry a `command`, so this opens it; its close button is the
// platform's.
document.addEventListener("click", (event) => {
  const opener = event.target.closest("[data-modal-open]");
  const dialog = opener && document.getElementById(`modal-${opener.dataset.modalOpen}`);
  if (!(dialog instanceof HTMLDialogElement)) return;
  event.preventDefault();
  dialog.showModal();
});

// The dialog element is the backdrop's hit target; its content sits in an
// inner panel, so a click landing on the dialog itself was outside the panel.
// Asked of the document, so a dialog a fragment brings in closes the same way.
document.addEventListener("click", (event) => {
  if (event.target instanceof HTMLDialogElement && event.target.matches("dialog.modal")) event.target.close();
});

// The command center is an operator palette over the same authorization-aware
// discovery used by the full search page. The normal GET form remains the
// fallback: without JavaScript, or with no palette choice active, Enter searches
// every record scope as usual. The results inside it are its own to answer,
// and it binds them again each time.
// eslint-disable-next-line no-restricted-syntax -- the frame's dialog, which no fragment holds
document.querySelectorAll("[data-command-center-form]").forEach((form) => {
  const dialog = form.closest("dialog");
  const input = form.querySelector("[data-command-center-input]");
  let results = form.querySelector("[data-command-center-results]");
  let options = [];
  let activeIndex = -1;
  let debounceTimer;

  const setActive = (index, { scroll = true } = {}) => {
    if (!options.length) index = -1;
    if (index >= options.length) index = 0;
    if (index < -1) index = options.length - 1;
    activeIndex = index;
    options.forEach((option, optionIndex) => {
      const active = optionIndex === activeIndex;
      option.setAttribute("aria-selected", active ? "true" : "false");
    });
    const active = options[activeIndex];
    if (active) {
      input.setAttribute("aria-activedescendant", active.id);
      if (scroll) active.scrollIntoView({ block: "nearest" });
    } else {
      input.removeAttribute("aria-activedescendant");
    }
  };

  const bindResults = () => {
    options = [...results.querySelectorAll("[data-command-center-option]")];
    setActive(-1, { scroll: false });
    options.forEach((option, index) => {
      // Movement, not merely appearing under a stationary pointer. Results are
      // replaced while the operator types, so `pointerenter` would promote
      // whatever new row lands under the cursor and make Enter navigate when
      // the operator intended the full search fallback.
      option.addEventListener("pointermove", () => setActive(index, { scroll: false }));
      option.addEventListener("focus", () => setActive(index, { scroll: false }));
    });
  };

  const load = async () => {
    const url = new URL(form.action, window.location.href);
    if (input.value.trim()) url.searchParams.set("q", input.value.trim());
    try {
      await hqFragment.swap(results, { url });
      results = form.querySelector("[data-command-center-results]");
      bindResults();
    } catch (error) {
      // Typing on makes its own request; the one it replaced is not a failure.
      if (error.name !== "AbortError") hqFragment.fail(results, error);
    }
  };

  const open = () => {
    if (!dialog) return false;
    if (!dialog.open) dialog.showModal();
    input.setAttribute("aria-expanded", "true");
    input.focus();
    input.select();
    load();
    return true;
  };

  // The header search is the visible doorway into this same search surface.
  // It stays a normal GET form for progressive enhancement; with JS, clicking
  // it opens the richer palette and carries over any query already present.
  document.addEventListener("click", (event) => {
    const opener = event.target.closest("[data-command-center-open]");
    if (!opener) return;
    const openerInput = opener.querySelector("input[name=q]");
    if (openerInput?.value.trim()) input.value = openerInput.value;
    if (!open()) return;
    event.preventDefault();
  });

  document.addEventListener("keydown", (event) => {
    if (!(event.key?.toLowerCase() === "k" && (event.metaKey || event.ctrlKey))) return;
    if (!open()) return;
    event.preventDefault();
  });
  dialog?.addEventListener("close", () => {
    input.setAttribute("aria-expanded", "false");
    clearTimeout(debounceTimer);
    setActive(-1, { scroll: false });
  });
  input.addEventListener("input", () => {
    setActive(-1, { scroll: false });
    clearTimeout(debounceTimer);
    debounceTimer = setTimeout(load, 110);
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      setActive(activeIndex + (event.key === "ArrowDown" ? 1 : -1));
    } else if (event.key === "Escape") {
      event.preventDefault();
      dialog?.close();
    }
  });
  form.addEventListener("submit", (event) => {
    const active = options[activeIndex];
    if (!active) return;
    event.preventDefault();
    window.location.assign(active.href);
  });
});

// Dropzones. The file input already is the click and drop target, so this adds
// only what the browser will not: the drag highlight, and telling the operator
// which files are staged before they commit to importing them.
// Asked of the document, so a zone a fragment brings in works the same way.
(() => {
  const zoneOf = (event) => {
    const zone = event.target.closest?.("[data-dropzone]");
    return zone?.querySelector("input[type=file]") ? zone : null;
  };
  ["dragenter", "dragover"].forEach((type) =>
    document.addEventListener(type, (event) => {
      const zone = zoneOf(event);
      if (!zone) return;
      event.preventDefault();
      zone.classList.add("is-dragging");
    }),
  );
  document.addEventListener("dragleave", (event) => {
    // Crossing between the zone and its own children fires dragleave; only a
    // pointer that has actually left should drop the highlight.
    const zone = zoneOf(event);
    if (zone && !zone.contains(event.relatedTarget)) zone.classList.remove("is-dragging");
  });
  document.addEventListener("drop", (event) => {
    const zone = zoneOf(event);
    if (!zone) return;
    event.preventDefault();
    zone.classList.remove("is-dragging");
    const input = zone.querySelector("input[type=file]");
    input.files = event.dataTransfer.files;
    input.dispatchEvent(new Event("change", { bubbles: true }));
  });
  document.addEventListener("change", (event) => {
    const zone = zoneOf(event);
    const input = event.target;
    const chosen = zone?.querySelector("[data-dropzone-files]");
    if (!chosen || !input.matches("input[type=file]")) return;
    const files = Array.from(input.files || []);
    // Each a line the zone draws for it (_dropzone.html).
    const line = zone.querySelector("template[data-dropzone-file]").content.firstElementChild;
    chosen.replaceChildren(
      ...files.map((file) => {
        const row = line.cloneNode(true);
        row.textContent = `${file.name} · ${Math.max(1, Math.round(file.size / 1024))} KB`;
        return row;
      }),
    );
    chosen.hidden = files.length === 0;
  });
})();

// A file field says the largest file it takes, and how many (forms.FileField).
// A choice over either is refused as it is made, in the field's own words, so
// the browser never sends what the proxy in front of HQ would refuse with an
// error page of its own. The form stays unsent until the choice is changed.
document.addEventListener("change", (event) => {
  const input = event.target;
  if (!input.matches?.("input[type=file][data-max-bytes]")) return;
  const files = Array.from(input.files || []);
  const over = files.find((file) => file.size > Number(input.dataset.maxBytes));
  const many = input.dataset.maxFiles && files.length > Number(input.dataset.maxFiles);
  input.setCustomValidity(over ? `${over.name} ${input.dataset.tooLarge}` : many ? input.dataset.tooMany : "");
  input.reportValidity();
});

// Tooltips, for chart marks and anything else carrying data-tip. The SVG
// <title> element is the browser's own tooltip: it waits a second or two,
// cannot be styled, and does not follow the pointer, long enough that reading
// a chart stops feeling like reading. This shows the same text immediately,
// tracking the cursor, and beside an element that takes keyboard focus.
(() => {
  // Pointer devices only, for the same reason the nav menus are. A touch drag
  // across a chart fires pointermove but never pointerleave, so a tooltip
  // raised by a scroll gesture would have nothing to dismiss it.
  // Touch already has the chart's data table, which is always rendered.
  if (!window.matchMedia("(hover: hover) and (pointer: fine)").matches) return;

  // eslint-disable-next-line no-restricted-syntax -- the frame's tip (base.html), which no fragment holds
  const tip = document.querySelector("[data-tip-shown]");
  if (!tip) return;

  const place = ({ clientX, clientY }) => {
    // Measured after the text is set, so a tooltip near an edge flips to the
    // side with room instead of being clipped by the viewport.
    // eslint-disable-next-line no-restricted-syntax -- a tooltip placed at the pointer, which no CSS anchor follows, flips by its own size
    const { width, height } = tip.getBoundingClientRect();
    const gap = 14;
    const left = Math.min(
      Math.max(gap, clientX + gap),
      window.innerWidth - width - gap,
    );
    const above = clientY - height - gap;
    tip.style.left = `${left}px`;
    tip.style.top = `${above < gap ? clientY + gap : above}px`;
  };

  // What only this browser knows. A page is served over TLS or not at all, so
  // on the very name a certificate is served for, this page loading in a
  // secure context is the browser having trusted that name's certificate.
  const textOf = (mark) => {
    const host = mark.dataset.tipHost;
    const trusted = host && window.isSecureContext && location.hostname === host;
    if (!trusted) return mark.dataset.tip;
    const [verdict, ...rest] = mark.dataset.tip.split("\n");
    return [`${verdict} · trusted by this browser`, ...rest].join("\n");
  };

  const show = (mark, at) => {
    const text = textOf(mark);
    if (tip.textContent !== text) tip.textContent = text;
    tip.hidden = false;
    place(at);
  };

  // Delegated from the document rather than bound per chart: a calendar that
  // pages to another month is replaced in place, and per-element listeners
  // would have gone with the node it swapped out.
  document.addEventListener("pointermove", (event) => {
    const mark = event.target.closest("[data-tip]");
    if (!mark) {
      if (!tip.hidden && !document.activeElement?.matches("[data-tip]")) tip.hidden = true;
      return;
    }
    show(mark, event);
  });
  document.addEventListener("pointerleave", () => {
    tip.hidden = true;
  });
  document.addEventListener("focusin", (event) => {
    const mark = event.target.closest("[data-tip]");
    if (!mark) return;
    // eslint-disable-next-line no-restricted-syntax -- a focused mark stands where the pointer would, so the one placement serves both
    const box = mark.getBoundingClientRect();
    show(mark, { clientX: box.left, clientY: box.top });
  });
  document.addEventListener("focusout", () => {
    tip.hidden = true;
  });
})();

// An empty date, time or moment is marked, so the stylesheet can stop WebKit
// drawing today's date in it as though it were a value.
(() => {
  const moment = "input:is([type=date], [type=time], [type=datetime-local])";
  const mark = (input) => input.toggleAttribute("data-empty", !input.value);
  hqFragment.each(moment, mark);
  for (const type of ["input", "change"]) {
    document.addEventListener(type, (event) => {
      if (event.target.matches?.(moment)) mark(event.target);
    });
  }
})();

// A key that works a control: any link or button carrying data-hotkey, while
// nothing is being typed. The control stays the source of truth, so a key
// does exactly what clicking it would.
document.addEventListener("keydown", (event) => {
  if (event.metaKey || event.ctrlKey || event.altKey || event.defaultPrevented) return;
  if (event.target.closest("input, textarea, select, [contenteditable], dialog[open]")) return;
  const key = event.key.length === 1 ? event.key.toLowerCase() : event.key;
  // A control may answer several keys: data-hotkey="ArrowRight j n".
  const control = document.querySelector(`[data-hotkey~="${CSS.escape(key)}"]`);
  if (!control) return;
  event.preventDefault();
  control.click();
});

// A list field's own controls. The rows are real inputs whether or not this
// runs (one spare row is always rendered) so this only adds the
// convenience of more rows and of dropping one without clearing it by hand.
document.addEventListener("click", (event) => {
  const add = event.target.closest("[data-name-list-add]");
  if (add) {
    const list = add.closest("[data-name-list]");
    const rows = list.querySelectorAll(".name-list-row");
    const last = rows[rows.length - 1];
    const row = last.cloneNode(true);
    row.querySelector("input").value = "";
    // The spare row has nothing to remove; a row added here does.
    if (!row.querySelector("[data-name-list-remove]")) {
      row.append(list.querySelector("template[data-name-list-remover]").content.firstElementChild.cloneNode(true));
    }
    last.after(row);
    row.querySelector("input").focus();
    return;
  }
  const remove = event.target.closest("[data-name-list-remove]");
  if (!remove) return;
  const list = remove.closest("[data-name-list]");
  const row = remove.closest(".name-list-row");
  // Never leave nothing to type in: the last row empties rather than going.
  if (list.querySelectorAll(".name-list-row").length > 1) row.remove();
  else row.querySelector("input").value = "";
});


// A form that is about to do something says so on the button that does it.
// The consequence is declared by the provider and rendered onto the field, so
// this reads it rather than knowing which fields matter.
hqFragment.each("form.form", (form) => {
  const effects = form.querySelectorAll("[data-change-effect]");
  if (!effects.length) return;
  const submit = form.querySelector('button[type="submit"], .form-actions button');
  if (!submit) return;
  const original = submit.textContent.trim();
  const initial = new Map();
  const inputs = () =>
    [...effects].flatMap((field) => [...field.querySelectorAll("input, textarea, select")]);
  inputs().forEach((input) => initial.set(input, input.value));

  const review = () => {
    // Rows can be added and removed, so a changed *count* is a change even
    // when every surviving row still holds what it held.
    const current = inputs();
    const changed =
      current.length !== initial.size ||
      current.some((input) => !initial.has(input) || initial.get(input) !== input.value);
    submit.textContent = changed ? "Save and apply" : original;
    form.classList.toggle("has-change-effect", changed);
  };
  form.addEventListener("input", review);
  form.addEventListener("click", () => setTimeout(review, 0));
});

// The box that makes a submission a preview, which changes nothing, sets the
// confirmation of a change aside and says so on the button, as the server
// draws them when the box arrives ticked. The server decides again as it
// reads the post, so this only spares a press the browser would refuse.
hqFragment.each("form.form", (form) => {
  const preview = form.querySelector("[data-preview-words]");
  const box = preview?.querySelector('input[type="checkbox"]');
  const submit = form.querySelector('.form-actions button[type="submit"]');
  if (!box || !submit) return;
  box.addEventListener("change", () => {
    submit.textContent = box.checked ? preview.dataset.previewWords : preview.dataset.changeWords;
    form.querySelectorAll("[data-confirms]").forEach((confirmation) => {
      confirmation.hidden = box.checked;
      confirmation.querySelectorAll("input").forEach((input) => {
        input.required = !box.checked;
      });
    });
  });
});

// Cancel restores what was stored and closes, without asking the server for a
// page it already has.
document.addEventListener("click", (event) => {
  const cancel = event.target.closest("[data-live-cancel]");
  if (!cancel) return;
  const form = cancel.closest("form");
  if (form) form.reset();
  const dialog = cancel.closest("dialog");
  // In a dialog, closing is the whole of cancelling; the link is for the page.
  if (dialog) {
    event.preventDefault();
    dialog.close();
  }
});

// A long form's closing row is pinned to the screen once there is something
// to save: the first edit marks the form, and a press that only posts
// another form (a row's posting button) is no edit and marks nothing.
document.addEventListener("input", (event) => {
  const form = event.target.form;
  if (form?.querySelector(".save-bar")) form.dataset.changed = "";
}, true);

// A block meant to be pasted somewhere else: its button copies it. One
// listener for the page, so a block drawn later (a fragment, an opened row)
// copies the same way. The button (`data-copy`) copies the <pre> of the
// nearest box around it that holds one, which is plain selectable text too.
// A no-break space `|breakable` holds two words with is copied as the space
// it stands for, as a selection copies it: a shell or a parser reads only that.
document.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-copy]");
  if (!button) return;
  const source = button.closest(":has(> pre)")?.querySelector(":scope > pre");
  if (!source) return;
  try {
    await navigator.clipboard.writeText(source.textContent.trim().replaceAll("\u00a0", " "));
    button.textContent = "Copied";
  } catch {
    button.textContent = "Select it to copy";
  }
});

// What raised a card: Cmd- or Ctrl-click on its urgency opens the panel drawn
// beside it (partials/_urgency_pill.html). A queue row says its urgency aloud
// only when urgent, so the rest of its row stands in for the word it keeps
// for a screen reader; a link or button in it keeps its own Cmd-click. A
// plain click is left alone.
document.addEventListener("click", (event) => {
  if (!(event.metaKey || event.ctrlKey)) return;
  const pill =
    event.target.closest("[data-origin]") ||
    (!event.target.closest("a, button, input, select, label, [popover]") &&
      event.target.closest("[data-attention-item]")?.querySelector("[data-origin]"));
  const panel = pill && document.getElementById(pill.dataset.origin);
  if (!panel) return;
  event.preventDefault();
  panel.showPopover();
});

  // While Cmd or Ctrl is held, mark what a Cmd-click would open; clear it on
  // release or when the window loses focus.
const heldModifier = (event) => document.documentElement.classList.toggle("modifier-held", event.metaKey || event.ctrlKey);
document.addEventListener("keydown", heldModifier);
document.addEventListener("keyup", heldModifier);
// A key let go where the page could not hear it (a screenshot, another app)
// is caught by the next move of the pointer, which carries the keys' state.
document.addEventListener("pointermove", heldModifier, { passive: true });
window.addEventListener("blur", () => document.documentElement.classList.remove("modifier-held"));
