"""credit lines for in-state syndication and Metro Creative

Revision ID: c4d7e1a9b2f6
Revises: a7b8c9d0e1f2
Create Date: 2026-12-06

The wire check now reads the end of a story against `footer` patterns
(`ContentTypeDetector._detect_wire_service`). These are the credit lines it
needs to recognise. Each is the sentence the syndicator itself prints, so a
local story that merely cites one of them does not match.

Missouri dataset, 2026-12-06: 433 stories carrying a Missouri Independent or
Missouri News Network credit were not `wire`; Metro Creative had no pattern of
any kind, and 29 of 37 stories bylined "Metro Creative" were `not_article`.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "c4d7e1a9b2f6"
down_revision: Union[str, Sequence[str], None] = "a7b8c9d0e1f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

MNN_OWN = "komu.com,kbia.org,columbiamissourian.com,missouribusinessalert.com"
MI_OWN = "missouriindependent.org,missouriindependent.com"

#: (pattern, service_name, pattern_type, priority, notes, exclude_domains)
PATTERNS = [
    (
        r"work of the Missouri News Network is written by",
        "Missouri News Network",
        "footer",
        100,
        "Credit line printed under every MNN story on member papers",
        MNN_OWN,
    ),
    (
        r"Missouri Independent is part of States Newsroom",
        "The Missouri Independent",
        "footer",
        100,
        "Republication credit paragraph",
        MI_OWN,
    ),
    (
        r"States Newsroom,? a nonprofit news network[^.]{0,80}Missouri Independent",
        "The Missouri Independent",
        "footer",
        100,
        "Republication credit paragraph, States Newsroom wording",
        MI_OWN,
    ),
    (
        r"(originally|first) (published|appeared) (by|in|on|at) (the )?"
        r"Missouri Independent",
        "The Missouri Independent",
        "footer",
        100,
        "Republication statement",
        MI_OWN,
    ),
    (
        r"\bMetro Creative(\s+(Connection|Services|Graphics))?\b",
        "Metro Creative",
        "author",
        100,
        "Feature syndicator named as the byline",
        None,
    ),
    (
        r"\bMetro Creative(\s+(Connection|Services|Graphics))?\b",
        "Metro Creative",
        "footer",
        100,
        "Feature syndicator credited at the end of the story",
        None,
    ),
]


def upgrade() -> None:
    for pattern, service, kind, priority, notes, exclude in PATTERNS:
        op.execute(f"""
            INSERT INTO wire_services
              (pattern, service_name, pattern_type, case_sensitive, priority,
               active, notes, exclude_domains, created_at, updated_at)
            SELECT {_q(pattern)}, {_q(service)}, {_q(kind)}, false, {priority},
                   true, {_q(notes)}, {_q(exclude)}, NOW(), NOW()
            WHERE NOT EXISTS (
                SELECT 1 FROM wire_services ws
                 WHERE ws.pattern = {_q(pattern)} AND ws.pattern_type = {_q(kind)}
            )
            """)


def downgrade() -> None:
    for pattern, _service, kind, _priority, _notes, _exclude in PATTERNS:
        op.execute(
            f"DELETE FROM wire_services "
            f"WHERE pattern = {_q(pattern)} AND pattern_type = {_q(kind)}"
        )


def _q(value) -> str:
    """A SQL string literal, or NULL."""
    if value is None:
        return "NULL"
    return "'" + str(value).replace("'", "''") + "'"
