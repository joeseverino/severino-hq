"""What dev:look reads from a page's tables, run in the page: what each
table shows a reader (`--rule tables`)."""

# Each table as a reader finds it: which columns show, which are gone and
# whether for being blank or for want of room, which rows offer to open and
# have the gutter for it, the sort controls, and what each open row lists.
TABLES = r"""() => {
  // A heading's words as a reader hears them, without the marks beside them.
  const name = (el) => {
    if (!el) return '';
    const copy = el.cloneNode(true);
    copy.querySelectorAll('[aria-hidden=true]').forEach((mark) => mark.remove());
    return copy.textContent.trim().replace(/\s+/g, ' ');
  };
  // What a table is called: its region's name, which only a region that
  // scrolls has, else its caption, else the heading of the part it is in.
  const labelOf = (table) => table.closest('.table-scroll')?.getAttribute('aria-label')
    || table.caption?.textContent.trim()
    || name(document.getElementById(table.closest('[aria-labelledby]')?.getAttribute('aria-labelledby') || ''));
  const blank = (cell) => !cell || (/^[\s\u2013\u2014-]*$/.test(cell.textContent)
    && !cell.querySelector(':not(.empty-value, .empty-value *, br)'));
  const seen = (el) => el.checkVisibility();
  const pad = (el) => Math.round(parseFloat(getComputedStyle(el).paddingInlineStart));
  const tally = (values) => {
    const counts = new Map();
    values.forEach((value) => counts.set(value, (counts.get(value) || 0) + 1));
    return [...counts].map(([value, count]) => (count > 1 ? `${value} x${count}` : value)).join('; ');
  };
  const out = [];
  document.querySelectorAll('main table').forEach((table, index) => {
    if (!seen(table)) return;
    const region = table.closest('.table-scroll');
    const label = labelOf(table);
    const rows = [...table.querySelectorAll(':scope > tbody > tr:not([data-row-detail])')].filter(seen);
    const records = rows.filter((row) => !row.classList.contains('row-group'));
    const headings = [...(table.tHead?.rows[table.tHead.rows.length - 1]?.cells || [])];
    const columns = headings.map((heading, column) => {
      const said = name(heading) || '(unnamed)';
      if (seen(heading)) return said;
      const full = records.filter((row) => row.cells.length === headings.length);
      return (full.length && full.every((row) => blank(row.cells[column])) ? '~' : '-') + said;
    });
    const toggles = records.filter((row) => [...row.querySelectorAll('[data-row-toggle]')].some(seen));
    // The column a shown toggle stands in, else the one that names the row:
    // the gutter is its inset.
    const shown = toggles.map((row) => [...row.querySelectorAll('[data-row-toggle]')].find(seen)?.closest('td, th')).find(Boolean);
    const column = shown ? shown.cellIndex
      : Math.max(0, headings.findIndex((heading) => !heading.classList.contains('select-column') && !heading.querySelector('input[type=checkbox]')));
    const gutter = records.map((row) => row.cells[column]).filter(Boolean).map(pad);
    const headingPad = headings[column] ? pad(headings[column]) : '-';
    const at = (rows) => (rows.length === records.length ? 'every row' : rows.length ? rows.map((row) => records.indexOf(row) + 1).join(',') : 'none');
    const open = [...table.querySelectorAll(':scope > tbody > tr[data-row-detail]')].filter(seen).map(
      (detail) => [...detail.querySelectorAll('.row-columns > dt')].filter(seen).map((term) => term.textContent.trim()).join(', ') || '(below only)',
    );
    const r = region?.getBoundingClientRect();
    const lines = [
      `[${index + 1}] ${label}${region ? ` region ${Math.round(r.width)}` : ''} table ${Math.round(table.getBoundingClientRect().width)}`
        + `${region?.classList.contains('is-pane') ? ' pane' : ''}`
        + ` cap ${getComputedStyle(table).getPropertyValue('--identifier-max').trim()}`,
      `  columns: ${columns.join(' | ') || '(no headings)'}`,
      `  widths: ${headings.filter(seen).map((heading) => Math.round(heading.getBoundingClientRect().width)).join(' ')}`,
      `  rows ${records.length}; toggles: ${at(toggles)}; sort ${[...table.querySelectorAll(':scope > thead .table-sort-link')].filter(seen).length}`,
      `  inset of the toggle column: heading ${headingPad}; cells ${tally(gutter) || '-'}`,
    ];
    if (open.length) lines.push(`  open: ${tally(open)}`);
    out.push(lines.join('\n'));
  });
  return out.join('\n');
}"""
