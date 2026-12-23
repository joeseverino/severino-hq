"""Work an extension needs to run for longer than a request will wait.

The extension owns the work and the host owns its running, so no extension
invents a thread of its own that leaves no record when the process restarts
under it. ``start(kind, label, work, principal=...)`` runs ``work(progress)``
and stores what it returns on the job; one job of a kind is live at a time, held
by the database, so a second start is refused as a conflict. The work starts once the call that
asked for it commits, and ``hq_call`` waits for it to end. A page asks for
the ``live`` job of its kind, or the ``latest``, never the model's rows.
"""

from hq.domains.jobs.models import Job, latest, live

# progress may be called as often as the work likes: it limits its own writes and
# is the heartbeat that says the process lives. start marks a stopped job of its
# kind lost before it records the next, and HQ marks the rest as they lapse, so
# an extension has nothing to settle: a page reads Job.seen_state, since a GET
# writes nothing.
from hq.domains.jobs.runner import Progress, start

__all__ = ["Job", "Progress", "latest", "live", "start"]
