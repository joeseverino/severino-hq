"""The moment every example is drawn at, and its times are told from, so a time
a part counts from now draws the same between two renders. Imported lazily, so
it is read as the first example is drawn, on the clock that run holds, never as
Django loads the parts."""

from django.utils import timezone

DRAWN_AT = timezone.now()
