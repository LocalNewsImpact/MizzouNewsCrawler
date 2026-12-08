"""`apply_manual_geography` without a database.

The integration tests that exercise this against real PostgreSQL are
skipped wherever one is not configured -- which is the default run, and
so the run the coverage floor measures. These cover the logic itself:
which articles are asked for, and what is written for each.
"""

from src.enrichment.repository import apply_manual_geography


class _Row:
    def __init__(self, article_id, geoid, level, is_point, already_primary):
        self.article_id = article_id
        self.geoid = geoid
        self.geoid_level = level
        self.is_point = is_point
        self.already_primary = already_primary


class _Result:
    def __init__(self, rows=(), rowcount=1):
        self._rows = list(rows)
        self.rowcount = rowcount

    def fetchall(self):
        return self._rows


class _Session:
    """Records the SQL it is given and answers the first query."""

    def __init__(self, rows=(), rowcount=1):
        self.rows = list(rows)
        self.rowcount = rowcount
        self.statements = []
        self.params = []
        self.committed = False

    def execute(self, statement, params=None):
        self.statements.append(str(statement))
        self.params.append(params)
        if "FROM article_places_manual m" in str(
            statement
        ) and "SELECT m.article_id" in str(statement):
            return _Result(self.rows)
        return _Result(rowcount=self.rowcount)

    def commit(self):
        self.committed = True


def _select(session):
    return next(x for x in session.statements if "SELECT m.article_id" in x)


def _select_params(session):
    return next(
        p
        for x, p in zip(session.statements, session.params, strict=True)
        if "SELECT m.article_id" in x
    )


def _insert_params(session):
    return next(
        p
        for x, p in zip(session.statements, session.params, strict=True)
        if "INSERT" in x
    )


def test_a_place_taken_back_is_removed_before_any_is_written():
    """A reverted manual place (Grandview on a Greenview story, 2026-12-07)
    left its human row primary; removed first, the place set in its stead
    can be primary."""
    session = _Session(rows=[_Row("a1", "29029", "county", True, False)])
    apply_manual_geography(session)
    first_delete = next(i for i, x in enumerate(session.statements) if "DELETE" in x)
    first_insert = next(i for i, x in enumerate(session.statements) if "INSERT" in x)
    assert first_delete < first_insert


def test_a_dry_run_removes_nothing():
    session = _Session(rows=[_Row("a1", "29029", "county", True, False)])
    result = apply_manual_geography(session, dry_run=True)
    assert not any("DELETE" in x for x in session.statements)
    assert result["removed"] == 0


def test_it_writes_one_row_per_contribution():
    session = _Session(
        rows=[
            _Row("a1", "2943238", "place", True, False),
            _Row("a1", "2978910", "place", False, False),
        ]
    )
    result = apply_manual_geography(session)
    assert result == {"contributions": 2, "articles": 1, "written": 2, "removed": 1}
    assert session.committed


def test_every_row_is_marked_human():
    """`source` is what keeps this honest: an analysis that wants to
    exclude human contributions can, and one that wants to count them
    can."""
    session = _Session(rows=[_Row("a1", "2943238", "place", True, False)])
    apply_manual_geography(session)
    insert = next(x for x in session.statements if "INSERT" in x)
    assert "'human'" in insert
    # Additive: it runs outside enrichment and must not clear the set
    # `persist_outcome` wrote.
    assert "ON CONFLICT DO NOTHING" in insert
    assert "DELETE" not in insert.upper()
    # The one removal is of human rows whose manual row is gone, never
    # what enrichment wrote.
    delete = next(x for x in session.statements if "DELETE" in x)
    assert "g.source = 'human'" in delete and "NOT EXISTS" in delete


def test_a_human_centre_is_primary_only_where_nothing_else_claims_to_be():
    """Two primaries for one article is a contradiction rather than a
    disagreement worth keeping."""
    session = _Session(rows=[_Row("a1", "2943238", "place", True, True)])
    apply_manual_geography(session)
    assert _insert_params(session)["p"] is False

    session = _Session(rows=[_Row("a1", "2943238", "place", True, False)])
    apply_manual_geography(session)
    assert _insert_params(session)["p"] is True


def test_a_mention_is_never_primary():
    session = _Session(rows=[_Row("a1", "2943238", "place", False, False)])
    apply_manual_geography(session)
    assert _insert_params(session)["p"] is False


def test_a_dry_run_writes_nothing_and_commits_nothing():
    session = _Session(rows=[_Row("a1", "2943238", "place", True, False)])
    result = apply_manual_geography(session, dry_run=True)
    assert result["contributions"] == 1
    assert result["written"] == 0
    assert len(session.statements) == 1
    assert not session.committed


def test_the_filters_narrow_the_selection():
    """The same two a reviewer worked the queue by, so what was reviewed
    is what can be applied."""
    session = _Session()
    apply_manual_geography(session, dataset="Mizzou-Missouri-State")
    assert "d.slug = :dataset" in _select(session)
    assert _select_params(session)["dataset"] == "Mizzou-Missouri-State"

    session = _Session()
    apply_manual_geography(session, since="2026-03-01")
    assert "a.publish_date >= :since" in _select(session)
    assert _select_params(session)["since"] == "2026-03-01"

    session = _Session()
    apply_manual_geography(session)
    assert ":dataset" not in _select(session)
    assert ":since" not in _select(session)


def test_a_contribution_without_a_code_is_not_selected():
    """A row whose name never resolved has nothing to write."""
    session = _Session()
    apply_manual_geography(session)
    assert "m.geoid IS NOT NULL" in _select(session)


def test_nothing_to_apply_is_not_an_error():
    session = _Session(rows=[], rowcount=0)
    assert apply_manual_geography(session) == {
        "contributions": 0,
        "articles": 0,
        "written": 0,
        "removed": 0,
    }


def test_a_row_already_there_counts_as_nothing_written():
    """`ON CONFLICT DO NOTHING` reports rowcount 0, which is what makes
    re-running free -- it runs on a schedule beside a queue people are
    still working."""
    session = _Session(rows=[_Row("a1", "2943238", "place", True, False)], rowcount=0)
    assert apply_manual_geography(session)["written"] == 0
