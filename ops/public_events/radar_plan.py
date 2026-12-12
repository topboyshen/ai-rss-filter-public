"""Local SQLite join-order hints for the pinned public radar reader only."""
import sqlite3

# The stock reader has the same pattern. With no planner statistics the default
# inner join may scan every mapping or outcome before testing group membership.
# SQLite keeps the left side of CROSS JOIN outermost, and still evaluates ON.
_OUTCOMES = "FROM event_outcomes AS outcome JOIN event_group "
_OUTCOMES_BY_EVENT = "FROM event_group CROSS JOIN event_outcomes AS outcome "
_REFERENCES = "FROM event_group AS grouped JOIN event_securities AS mapping "
_REFERENCES_BY_EVENT = "FROM event_group AS grouped CROSS JOIN event_securities AS mapping "


def event_first(sql: str) -> str:
    """Constrain the two outcome reads and the index-reference read only.

    Match the literal joins from the pinned image, never user input or bound
    parameters. Leave unfamiliar statements unchanged on an image update.
    """
    if not sql.startswith("WITH RECURSIVE event_group(event_id) AS ("):
        return sql
    if (
        _OUTCOMES in sql
        and "ON event_group.event_id = outcome.event_id " in sql
        and "WHERE outcome.is_current = 1 " in sql
    ):
        return sql.replace(_OUTCOMES, _OUTCOMES_BY_EVENT, 1)
    if (
        _REFERENCES in sql
        and "ON mapping.event_id = grouped.event_id " in sql
        and "lower(mapping.relation_type) = 'market_reference'" in sql
    ):
        return sql.replace(_REFERENCES, _REFERENCES_BY_EVENT, 1)
    return sql


class RadarConnection(sqlite3.Connection):
    def execute(self, sql, parameters=(), /):
        return super().execute(event_first(sql), parameters)
