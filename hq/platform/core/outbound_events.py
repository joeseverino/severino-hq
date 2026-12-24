"""The audit event HQ's own HTTP read raises as it begins, held apart from the
guard that judges it (``outbound``), so the read imports nothing of the guard.

A read whose transport a test stands in for opens no socket, so it raises none
of the interpreter's events: by this one it is judged as the real read is.
"""

FETCH = "hq.fetch"
