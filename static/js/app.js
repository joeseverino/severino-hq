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

// A choice (a box or a select) marked `data-submit-on-change`, or in a form
// so marked, sends its form as it changes.
document.addEventListener("change", (event) => {
  const choice = event.target;
  if (!choice.matches?.("select, input[type=checkbox], input[type=radio]")) return;
  if (choice.closest("[data-submit-on-change]")) choice.form?.requestSubmit();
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
// platform's, and so is the focus (_modal.html), taken within the press, which
// a phone needs to raise its keyboard.
const showDialog = (event, dialog) => {
  event.preventDefault();
  dialog.showModal();
};
document.addEventListener("click", (event) => {
  const opener = event.target.closest("[data-modal-open]");
  const dialog = opener && document.getElementById(`modal-${opener.dataset.modalOpen}`);
  if (dialog instanceof HTMLDialogElement) showDialog(event, dialog);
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
// every record scope as usual. Its results are a region the input names
// (`data-fragment-search`), which fragment.js answers as the person types;
// the options in it are read as they stand, so an answer brings in options
// that work at once.
// eslint-disable-next-line no-restricted-syntax -- the frame's dialog, which no fragment holds
document.querySelectorAll("dialog [data-command-center-form]").forEach((form) => {
  const dialog = form.closest("dialog");
  const input = form.querySelector("[data-command-center-input]");
  const results = () => form.querySelector("[data-command-center-results]");
  const optionsOf = () => [...form.querySelectorAll("[data-command-center-option]")];
  let activeIndex = -1;

  const setActive = (index, { scroll = true } = {}) => {
    const options = optionsOf();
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

  // Movement, not merely appearing under a stationary pointer. Results are
  // replaced while the operator types, so `pointerenter` would promote
  // whatever new row lands under the cursor and make Enter navigate when
  // the operator intended the full search fallback.
  const choose = (event) => {
    const option = event.target.closest?.("[data-command-center-option]");
    if (option) setActive(optionsOf().indexOf(option), { scroll: false });
  };
  form.addEventListener("pointermove", choose);
  form.addEventListener("focusin", choose);
  form.addEventListener("hq:fragment", () => setActive(-1, { scroll: false }));

  const load = () => {
    const url = new URL(form.action, window.location.href);
    if (input.value.trim()) url.searchParams.set("q", input.value.trim());
    hqFragment.swap(results(), { url }).catch((error) => hqFragment.fail(results(), error));
  };

  document.addEventListener("keydown", (event) => {
    if (!(event.key?.toLowerCase() === "k" && (event.metaKey || event.ctrlKey))) return;
    // Pressed again, the key goes back to the box.
    if (dialog.open) input.focus();
    showDialog(event, dialog);
  });
  // The dialog says it opened, whichever opener showed it (_modal.html), so
  // none can show the palette without its choices.
  dialog.addEventListener("toggle", () => {
    input.setAttribute("aria-expanded", String(dialog.open));
    setActive(-1, { scroll: false });
    if (!dialog.open) return;
    input.select();
    load();
  });
  input.addEventListener("input", () => setActive(-1, { scroll: false }));
  input.addEventListener("keydown", (event) => {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      setActive(activeIndex + (event.key === "ArrowDown" ? 1 : -1));
    } else if (event.key === "Escape") {
      event.preventDefault();
      dialog.close();
    }
  });
  form.addEventListener("submit", (event) => {
    const active = optionsOf()[activeIndex];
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
// tracking the cursor, and beside an element that takes focus, as a key's
// step or a tap gives it.
(() => {
  // eslint-disable-next-line no-restricted-syntax -- the frame's tip (base.html), which no fragment holds
  const tip = document.getElementById("page-tip");
  if (!tip) return;
  // The mark whose tip is shown.
  let shown = null;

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

  // A notification row's mark says what a Cmd-click opens only where one can be made.
  const textOf = (mark) =>
    mark.matches("[data-origin] .is-mark") && window.matchMedia("(hover: hover)").matches
      ? `${mark.dataset.tip} ⌘-click for more.`
      : mark.dataset.tip;

  const hide = () => {
    shown?.removeAttribute("aria-describedby");
    shown = null;
    tip.togglePopover(false);
  };

  const show = (mark, at) => {
    if (shown !== mark) {
      hide();
      shown = mark;
      tip.textContent = textOf(mark);
      // One whose own words are its tip's says them once.
      if ((mark.ariaLabel ?? mark.textContent.trim()) !== mark.dataset.tip) mark.setAttribute("aria-describedby", tip.id);
      tip.togglePopover(true);
    }
    place(at);
  };

  // Delegated from the document rather than bound per chart: a calendar that
  // pages to another month is replaced in place, and per-element listeners
  // would have gone with the node it swapped out.
  document.addEventListener("pointermove", (event) => {
    // A finger dragging the page moves over marks it is not pointing at.
    if (event.pointerType === "touch") return;
    const mark = event.target.closest("[data-tip]");
    if (!mark) {
      if (shown && !document.activeElement?.matches("[data-tip]")) hide();
      return;
    }
    show(mark, event);
  });
  // A finger's drag scrolls the page out from under the tip its tap opened.
  for (const type of ["pointerleave", "pointercancel", "focusout"]) {
    document.addEventListener(type, hide);
  }
  // Escape closes the tip alone, and the next press what is behind it.
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !shown) return;
    event.preventDefault();
    hide();
  });
  document.addEventListener("focusin", (event) => {
    const mark = event.target.closest("[data-tip]");
    if (!mark) return;
    // eslint-disable-next-line no-restricted-syntax -- a focused mark stands where the pointer would, so the one placement serves both
    const box = mark.getBoundingClientRect();
    show(mark, { clientX: box.left, clientY: box.top });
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

// A key that works a control carrying data-hotkey while nothing is being
// typed: a link or button is clicked, a field is focused, its words selected.
document.addEventListener("keydown", (event) => {
  if (event.metaKey || event.ctrlKey || event.altKey || event.defaultPrevented) return;
  if (event.target.closest("input, textarea, select, [contenteditable], dialog[open]")) return;
  // An open menu has the keyboard first: Escape closes it, not what is behind it.
  if (document.querySelector(":popover-open:not([role=tooltip])")) return;
  const control = document.querySelector(`[data-hotkey="${CSS.escape(event.key)}"]`);
  if (!control) return;
  event.preventDefault();
  if (!control.matches("input")) return control.click();
  control.focus();
  control.select();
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
// copies the same way. The button copies the text it carries
// (`data-copy="<text>"`, a notification row's Copy command), else the <pre> of the
// nearest box around it that holds one, which is plain selectable text too.
// A no-break space between two words is copied as the space
// it stands for, as a selection copies it: a shell or a parser reads only that.
document.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-copy]");
  if (!button) return;
  const text = button.dataset.copy || button.closest(":has(> pre)")?.querySelector(":scope > pre").textContent;
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text.trim().replaceAll("\u00a0", " "));
    button.textContent = "Copied";
  } catch {
    button.textContent = "Select it to copy";
  }
});

// What raised a notification: a Cmd- or Ctrl-click on it opens the page's one
// panel (partials/_origin_panel.html), drawn anew for the row, so an answer
// still on its way to another row's lands nowhere. It is filled with what the
// row carries, else what the row's address answers while its title says it is
// asked, before it is shown, so nothing in it moves. A link or button in the
// row keeps its own Cmd-click, and a plain click is left alone.
document.addEventListener("click", async (event) => {
  if (!(event.metaKey || event.ctrlKey)) return;
  const pressed = event.target.closest("[data-origin], a, button, input, select, label, [popover]");
  const address = pressed?.dataset.origin;
  if (address === undefined) return;
  event.preventDefault();
  document.getElementById("modal-origin")?.remove();
  document.body.append(document.getElementById("origin-panel").content.cloneNode(true));
  const panel = document.getElementById("modal-origin");
  const body = panel.querySelector("[data-fragment-failure]");
  const title = pressed.querySelector("[data-notification-title]");
  panel.querySelector("h2").textContent = title.textContent;
  if (address) await hqFragment.swap(body, { url: address, inner: true, busy: title }).catch((error) => hqFragment.fail(body, error));
  else body.append(pressed.querySelector("template").content.cloneNode(true));
  if (panel.isConnected) panel.showPopover();
});

// A press whose passkey was used is sent on as its page is drawn (passkey_views.py).
hqFragment.each("form[data-passkey-used]", (form) => form.requestSubmit());

  // While Cmd or Ctrl is held, mark what a Cmd-click would open; clear it on
  // release or when the window loses focus.
const heldModifier = (event) => document.documentElement.classList.toggle("modifier-held", event.metaKey || event.ctrlKey);
document.addEventListener("keydown", heldModifier);
document.addEventListener("keyup", heldModifier);
// A key let go where the page could not hear it (a screenshot, another app)
// is caught by the next move of the pointer, which carries the keys' state.
document.addEventListener("pointermove", heldModifier, { passive: true });
window.addEventListener("blur", () => document.documentElement.classList.remove("modifier-held"));
