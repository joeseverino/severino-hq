# Structural Gate

`mise run lint:structural` fails a near-duplicate pair of functions outside
tests that `tools/structural/baseline.txt` does not list.
`tools/structural/pairs.py` says what makes two functions near, and
`tools/structural/bar.py` how the gate reads them.

## Resolving a pair

Move the shape both repeat into one function they call. It is usually a call
with many arguments or a closure, since that holds most of the syntax: sharing
only the loop or the `try` around it leaves the pair near.

The baseline holds the pairs a review found to be two functions of one shape,
such as two domains' `resources`. It only shrinks: run the gate with `--record`
once a listed pair is gone.

A fragment inside larger functions, or an idiom of a line or two, is too small
for this gate. An architecture test that names the one home holds it.

## Asking the graph

Index the checkout you work in first; a worktree is its own checkout.

| Question | Ask |
| --- | --- |
| Hidden O(n²)? | `MATCH (f) WHERE (f:Function OR f:Method) AND f.linear_scan_in_loop >= 1 RETURN f.qualified_name, f.linear_scan_in_loop`: every hit is bounded by a small input |
| A new call cycle? | `get_architecture(aspects: ["cycles"])` |
| A new import cycle? | `mise run audit:cycle`, which reads grimp's graph |

| Trap | What to do |
| --- | --- |
| Each page of an answer runs the query again | ask for `max_output_tokens` large enough for one page |
| "What has no callers" comes back empty | compare the defined names with the referenced ones, with `rg` |
| `is_test` is false on test classes | filter on paths |
| `NOT <prop> CONTAINS "..."` returns no rows | filter positively |
| `INHERITS` stops at the repository's edge | `rg -o '^class \w+\(([A-Za-z_.]+)'` |
| `.get()` on a dict resolves to any method named `get`, and `trace_path` past its first hop does the same with other common names | read the function before believing a cycle or a caller |
| A `lazy` import reads as a parse error, so imports are missing | ask `mise run audit:cycle` |
