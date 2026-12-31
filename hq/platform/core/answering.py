"""When this process answers for HQ, for what must wait for that to begin or stop as it ends."""

from collections.abc import Callable


class Answering:
    """The moments this process begins and ends answering for HQ.

    It begins at once, or, handed HQ's port by its host, once it holds it, so
    one that fails before then has taken no work. What ``unix_server.serving``
    serves is at its path from then on. It ends as its server closes its
    listeners: a stream still open then ends, and so does one opened after.
    """

    def __init__(self) -> None:
        self._waiting: list[Callable[[], None]] | None = None
        self._ending: list[Callable[[], None]] = []
        self.ended = False

    def wait(self) -> None:
        self._waiting = []

    def then(self, publish: Callable[[], None]) -> None:
        if self._waiting is None:
            publish()
        else:
            self._waiting.append(publish)

    def begin(self) -> None:
        waiting, self._waiting = self._waiting or [], None
        for publish in waiting:
            publish()

    def at_end(self, end: Callable[[], None]) -> None:
        self._ending.append(end)

    def end(self) -> None:
        """Call each ``at_end``, on the loop the server runs on."""

        self.ended = True
        for end in self._ending:
            end()


ANSWERING = Answering()
