"""A gate test's result as the run hears it: a failed subtest shot as it fails,
its findings handed to the run, and what a parallel worker pickles beside
the test it carries."""

import io
import pickle
import re
from typing import override


def failure_name(params):
    """A failed subtest's screenshot name: its page, width and rule, then
    whatever else names it, as one file name."""

    first = [key for key in ("page", "width", "rule") if key in params]
    keys = [*first, *sorted(key for key in params if key not in first)]
    name = "-".join(str(params[key]) for key in keys)
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")[:150] or "subtest"


# What a running test holds that holds the test itself; the parent has no use
# for either, and Django sends them as None.
_HOLDS_THE_TEST = ("_outcome", "_subtest")


class _Beside(pickle.Pickler):
    """A pickler that writes ``test`` as a reference wherever it meets it."""

    def __init__(self, file, test):
        super().__init__(file)
        self.test = test

    @override
    def persistent_id(self, obj):
        return "test" if obj is self.test else None


class _Back(pickle.Unpickler):
    def __init__(self, file, test):
        super().__init__(file)
        self.test = test

    @override
    def persistent_load(self, pid):
        return self.test


def pickles_beside(test, value):
    """Whether ``value`` survives a pickle that carries ``test`` as well.

    In that pickle a reference back to the test is the test already written,
    so here it stands as one rather than pickling the test again.
    """

    sent = io.BytesIO()
    try:
        _Beside(sent, test).dump(value)
        _Back(io.BytesIO(sent.getvalue()), test).load()
    except Exception:  # noqa: BLE001  # any failure to pickle leaves the value out
        return False
    return True


class _Watched:
    """A test's result, marking the test ``failed`` when it fails outside a
    subtest, having a failed subtest's page shot as it fails, and handing a
    subtest's findings to the run, which fails once per defect
    (`run_report.Findings`), in place of the subtest's own failure.

    A parallel worker's result keeps no list of failures to look in: it
    sends each one to the parent as it happens. The mark is a plain flag on
    the test, which a worker pickles with a failed subtest.
    """

    def __init__(self, result, test):
        self.result = result
        self.test = test

    def __getattr__(self, name):
        return getattr(self.result, name)

    def addError(self, test, err):
        self.test.failed = True
        self.result.addError(test, err)

    def addFailure(self, test, err):
        self.test.failed = True
        self.result.addFailure(test, err)

    def addSubTest(self, test, subtest, err):
        # Shot as the subtest ends, so the page is still the one it failed on.
        found = self.test.recorded(subtest.params, err) if hasattr(self.result, "addFindings") else None
        if err is not None and (found is None or found[1]):
            self.test.subtest_failed(subtest.params)
        if found is not None:
            self.result.addFindings(test, found[0])
            err = None
        self.result.addSubTest(test, subtest, err)
