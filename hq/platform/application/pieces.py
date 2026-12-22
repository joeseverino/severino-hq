"""The partials a table's cell draws as its value (`tables.Piece`), each named
once here and declared as a Part's partial in core (`included_parts`,
`included_queue`), so a table built in the application draws one without
importing the web half. A path here with no Part declaring it is refused by
the template contract, as every partial no Part declares is."""

from enum import StrEnum


class Partial(StrEnum):
    READING_AGE = "partials/_reading_age.html"
    METER = "partials/_meter.html"
    DOTS = "partials/_dots.html"
    CADENCE_MARK = "partials/_cadence_mark.html"
    CHANGE = "partials/_change.html"
    RUN_EVIDENCE = "partials/_run_evidence.html#shown"
    ORIGIN_PANEL = "partials/_origin_panel.html"
    INSIGHT_FACTS = "partials/_insight_facts.html"
    OPERATOR_STEPS = "partials/_operator_steps.html"
    ICON_LINKS = "partials/_icon_links.html"
    CARRIAGE = "partials/_connection_peering.html#carriage"
    ROUND_TRIP = "partials/_connection_loading.html#round-trip"
    EXAMPLE_CONNECTION = "partials/_example_connection.html"
    GLANCE_PANEL = "core/_glance_panel.html"
    RESPONSE_CHECK = "core/_response_check.html"
    POLICY_SETTING = "core/_policy_setting.html"
    CONNECTION_READ = "control_plane/_connection_read.html"
    CONNECTION_ABILITY = "control_plane/_connection_ability.html"
    CREDENTIAL_FIX = "control_plane/_credential_fix.html"
