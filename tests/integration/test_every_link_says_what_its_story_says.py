"""Every link says what its story says; a re-cleaned labeled story is owed.

V1 and B13 of the 2026-12-08 record-path review, against real PostgreSQL
(the selections are SQL, and a mock of them proves nothing):

- link `wire` with a `labeled` story (3,607), link `article` with a story
  (about 1,100), link `paused` with a finished story (about 820);
- a story cleaned again after a classification, with no rework row (152),
  which housekeeping's classify stage could never reach.
"""

import os

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker


def _pg_url():
    url = os.environ.get("ENRICHMENT_PG_URL") or os.environ.get("DATABASE_URL", "")
    return url if url.startswith(("postgresql://", "postgres://")) else None


pytestmark = pytest.mark.skipif(_pg_url() is None, reason="needs PostgreSQL")


@pytest.fixture()
def db():
    engine = sa.create_engine(_pg_url())
    factory = sessionmaker(bind=engine)
    with factory() as s:
        s.execute(
            sa.text(
                "INSERT INTO sources (id, host, host_norm, status) VALUES "
                "('ls-src', 'ls.example', 'ls.example', 'active') "
                "ON CONFLICT DO NOTHING"
            )
        )
        s.commit()
    yield factory
    with factory() as s:
        s.execute(sa.text("DELETE FROM pipeline_rework WHERE record_id LIKE 'ls-%'"))
        s.execute(sa.text("DELETE FROM article_labels WHERE article_id LIKE 'ls-%'"))
        s.execute(sa.text("DELETE FROM articles WHERE id LIKE 'ls-%'"))
        s.execute(sa.text("DELETE FROM candidate_links WHERE id LIKE 'ls-%'"))
        s.execute(sa.text("DELETE FROM sources WHERE id LIKE 'ls-%'"))
        s.commit()
    engine.dispose()


def _pair(s, n, link_status, story_status, *, owed=False):
    """One link and the story fetched from it. Returns the link id."""
    lid, aid = f"ls-l{n}", f"ls-a{n}"
    s.execute(
        sa.text(
            "INSERT INTO candidate_links (id, url, source, source_id, status, "
            "error_message, discovered_at, created_at) VALUES (:id, :url, 'ls', "
            "'ls-src', :status, 'old reason', now(), now())"
        ),
        {"id": lid, "url": f"https://ls.example/{n}", "status": link_status},
    )
    if story_status is not None:
        s.execute(
            sa.text(
                "INSERT INTO articles (id, candidate_link_id, url, status, text, "
                "created_at, extracted_at) VALUES (:id, :lid, :url, :status, "
                "'body', now(), now())"
            ),
            {
                "id": aid,
                "lid": lid,
                "url": f"https://ls.example/{n}",
                "status": story_status,
            },
        )
    if owed:
        s.execute(
            sa.text(
                "INSERT INTO pipeline_rework (record_type, record_id, stage, reason, "
                "requested_by) VALUES ('candidate_link', :id, 'extract', 'test', "
                "'test')"
            ),
            {"id": lid},
        )
    return lid


def _link(s, lid):
    return s.execute(
        sa.text("SELECT status, error_message FROM candidate_links WHERE id = :id"),
        {"id": lid},
    ).one()


def _story(s, aid):
    return s.execute(
        sa.text("SELECT status FROM articles WHERE id = :id"), {"id": aid}
    ).scalar()


# --- the link follows the story ---------------------------------------------


@pytest.mark.parametrize(
    "link_status, story_status, expected",
    [
        ("wire", "labeled", "extracted"),  # a reviewer restored the story
        ("article", "enriched", "extracted"),  # the fetch never moved the link
        ("paused", "cleaned", "extracted"),  # the old host pause
        ("extracted", "wire", "wire"),  # a verdict written on the story only
        ("obituary", "labeled", "extracted"),
    ],
)
def test_a_link_takes_its_storys_reading(db, link_status, story_status, expected):
    from src.cli.commands.link_status_repair import repair

    with db() as s:
        lid = _pair(s, 1, link_status, story_status)
        s.commit()
        repair(s)
        status, why = _link(s, lid)
        story = _story(s, "ls-a1")

    assert status == expected
    assert why is None, "the old reason described the old status"
    assert story == story_status, "the story is never written"


def test_a_rewind_in_flight_is_left_alone(db):
    from src.cli.commands.link_status_repair import repair

    with db() as s:
        lid = _pair(s, 2, "refetch", "labeled")
        s.commit()
        repair(s)
        assert _link(s, lid)[0] == "refetch"


def test_owed_work_is_left_alone(db):
    from src.cli.commands.link_status_repair import repair

    with db() as s:
        lid = _pair(s, 3, "article", "labeled", owed=True)
        s.commit()
        repair(s)
        assert _link(s, lid)[0] == "article"


def test_a_story_that_says_nothing_about_the_link_leaves_it(db):
    """`no_story_text`, `error` and refusals are not in the mapping."""
    from src.cli.commands.link_status_repair import repair

    with db() as s:
        lid = _pair(s, 4, "wire", "no_story_text")
        s.commit()
        repair(s)
        assert _link(s, lid)[0] == "wire"


def test_a_link_with_no_story_is_left_alone(db):
    from src.cli.commands.link_status_repair import repair

    with db() as s:
        lid = _pair(s, 5, "paused", None)
        s.commit()
        repair(s)
        assert _link(s, lid)[0] == "paused"


def test_a_second_run_counts_nothing_for_a_repaired_link(db):
    from src.cli.commands.link_status_repair import _TARGETS, _params, repair

    with db() as s:
        _pair(s, 6, "wire", "labeled")
        s.commit()
        repair(s)
        still = s.execute(
            sa.text(
                "SELECT count(*) FROM (" + _TARGETS + ") t "
                "WHERE t.id = 'ls-l6' AND t.was <> t.target"
            ),
            _params(),
        ).scalar()

    assert still == 0


# --- a re-cleaned labeled story is owed a classification --------------------


def _label(s, aid):
    s.execute(
        sa.text(
            "INSERT INTO article_labels (id, article_id, label_version, "
            "model_version, primary_label, applied_at) VALUES "
            "(:id, :aid, 'default', 'test', 'Civic', now() - interval '1 day')"
        ),
        {"id": f"ls-lab-{aid}", "aid": aid},
    )


def _rows(s, aid):
    return s.execute(
        sa.text(
            "SELECT stage, requested_by FROM pipeline_rework "
            "WHERE record_type = 'article' AND record_id = :id AND done_at IS NULL"
        ),
        {"id": aid},
    ).all()


def test_a_labeled_story_cleaned_again_gets_a_classify_row(db):
    from src.cli.commands.cleaning import RECLASSIFY_SQL
    from src.pipeline.rework import articles_in

    with db() as s:
        _pair(s, 7, "extracted", "cleaned")
        _label(s, "ls-a7")
        s.commit()
        s.execute(RECLASSIFY_SQL, {"id": "ls-a7"})
        s.execute(RECLASSIFY_SQL, {"id": "ls-a7"})
        s.commit()
        rows = _rows(s, "ls-a7")
        flagged = articles_in(s, ["cleaned", "local"])

    assert rows == [("classify", "cleaning")], "one row, however often it runs"
    assert "ls-a7" in flagged


def test_a_story_never_classified_gets_no_row(db):
    """The suspended pipeline's own classify stage is what reaches it."""
    from src.cli.commands.cleaning import RECLASSIFY_SQL

    with db() as s:
        _pair(s, 8, "extracted", "cleaned")
        s.commit()
        s.execute(RECLASSIFY_SQL, {"id": "ls-a8"})
        s.commit()
        assert _rows(s, "ls-a8") == []


def test_a_story_already_flagged_through_its_link_gets_no_second_row(db):
    from src.cli.commands.cleaning import RECLASSIFY_SQL

    with db() as s:
        _pair(s, 9, "extracted", "cleaned", owed=True)
        _label(s, "ls-a9")
        s.commit()
        s.execute(RECLASSIFY_SQL, {"id": "ls-a9"})
        s.commit()
        assert _rows(s, "ls-a9") == []


def test_a_story_cleaned_to_wire_gets_no_row(db):
    """Classification never reads `wire`."""
    from src.cli.commands.cleaning import RECLASSIFY_SQL

    with db() as s:
        _pair(s, 10, "extracted", "wire")
        _label(s, "ls-a10")
        s.commit()
        s.execute(RECLASSIFY_SQL, {"id": "ls-a10"})
        s.commit()
        assert _rows(s, "ls-a10") == []
