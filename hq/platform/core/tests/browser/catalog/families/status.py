"""The catalog's statuses: a status in each form it takes."""

from hq.platform.application.display_words import Code
from hq.platform.application.tone import Phrase
from hq.platform.core.template_parts import Example

ENTRIES = {
    # A status as its words in its tone, among figures, as a change is drawn.
    "status/toned": Example(
        '{% section "Example changes" %}<p>{% status "+$120.00" tone="good" %}'
        ' {% status "−$40.00" tone="attention" %} {% status "−$900.00" tone="serious" %}'
        ' {% status "$0.00" tone="neutral" %}</p>{% endsection %}'
    ),
    # A standing state after its dot: its words in its tone, then a heading's
    # own words in the ink around them, the dot alone toned.
    "status/dot": Example(
        '{% section "Example states" %}<p>{% status "Allowed" tone="good" dot=True %}'
        ' {% status "Paused" tone="attention" dot=True %} {% status "Refused" tone="serious" dot=True %}'
        ' {% status "Not tested" tone="neutral" dot=True %}</p>'
        '<p><strong>{% status "Example" tone="good" dot=True ink="context" %}</strong>'
        ' {% status "Examples" tone="attention" dot=True ink="context" %}</p>{% endsection %}'
    ),
    # A state led by its mark, as a container's standing is: its words in its
    # tone, a version said as written, and words in the ink around them with
    # only the mark toned.
    "status/icon": Example(
        '{% section "Example standings" %}'
        '<p>{% status "1 serious" tone="serious" icon="shield" tip="An example advisory" %}</p>'
        '<p>{% status version icon="deploy" %}</p>'
        '<p>{% status "Up to date" tone="good" icon="check-circle" ink="context" %}</p>'
        "{% endsection %}",
        context=lambda: {"version": Phrase(Code("v2.10.0-example-build-with-a-long-name"), "attention")},
    ),
    # A mark alone after the name it stands for, its words said aloud, as a
    # hop's certificate is: confirmed, then only declared.
    "status/mark": Example(
        '{% section "Example hops" %}'
        '<p>example.com {% status "Example certificate, confirmed" tone="good" icon="check-circle"'
        ' shown=False tip="Confirmed" %}</p>'
        '<p>example.org {% status "Example certificate" tone="neutral" icon="check-circle"'
        ' shown=False tip="Not confirmed yet" %}</p>'
        "{% endsection %}"
    ),
    # The names a record carries, as chips beside its name: each as written,
    # a long name wrapped at its words and a digest at its seams inside its paint.
    "status/chip": Example(
        '{% section "Example project" %}<p><strong>example-app</strong> {% status "django" chip=True %}'
        '{% status "example.com" chip=True %}{% status "Reverse proxy" chip=True title="An example role" %}'
        '{% status "An example technology named at length, longer than a phone line" chip=True %}'
        '{% status "0123456789abcdef0123456789abcdef01234567" chip=True %}</p>'
        "{% endsection %}"
    ),
}
