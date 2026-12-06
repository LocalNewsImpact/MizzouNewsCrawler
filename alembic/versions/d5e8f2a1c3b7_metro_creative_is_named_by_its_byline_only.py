"""Metro Creative is recognised by its byline only

Revision ID: d5e8f2a1c3b7
Revises: c4d7e1a9b2f6
Create Date: 2026-12-06

`c4d7e1a9b2f6` added Metro Creative as an `author` pattern and as a `footer`
(closing credit line) pattern. In the March 2026 dry run of
`recheck-content-type` the footer pattern matched one story: a Courier-Tribune
item on the lieutenant governor's senior awards whose closing "Metro Creative"
was a stock-photo credit, not the story's source. Metro Creative's syndicated
features carry its name as the byline, which the `author` pattern matches (four
News-Press Now recipes in the same run). The footer pattern is removed.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "d5e8f2a1c3b7"
down_revision: Union[str, Sequence[str], None] = "c4d7e1a9b2f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: (pattern, pattern_type) removed here, exactly as `c4d7e1a9b2f6` wrote it.
REMOVED = ((r"\bMetro Creative(\s+(Connection|Services|Graphics))?\b", "footer"),)


def upgrade() -> None:
    for pattern, kind in REMOVED:
        op.execute(
            "DELETE FROM wire_services WHERE service_name = 'Metro Creative' "
            f"AND pattern_type = '{kind}' AND pattern = '{pattern}'"
        )


def downgrade() -> None:
    for pattern, kind in REMOVED:
        op.execute(
            "INSERT INTO wire_services (pattern, service_name, pattern_type, "
            "case_sensitive, priority, active, notes, created_at, updated_at) "
            f"SELECT '{pattern}', 'Metro Creative', '{kind}', false, 100, true, "
            "'Feature syndicator credited at the end of the story', NOW(), NOW() "
            "WHERE NOT EXISTS (SELECT 1 FROM wire_services WHERE "
            f"pattern = '{pattern}' AND pattern_type = '{kind}')"
        )
