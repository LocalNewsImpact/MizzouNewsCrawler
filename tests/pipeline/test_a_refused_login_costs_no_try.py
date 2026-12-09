"""A refunded try, and what earns one.

Superseded in part on 2026-12-09: a declined login is now a try (see
`test_a_declined_login_is_a_try`); only a bot check gets its try back.

`spend_attempt` charges a rewound link before its fetch, and three charges
abandon it as `fetch_failed`. A credentialed fetch with no confirmed
session is declined before the page is requested, so charging it spent the
row's tries on the LOGIN: on 2026-10-14 a columbian.com row was charged while
its login hung and the host was refused. The login has its own budget.
"""

from __future__ import annotations

import inspect

from src.cli.commands import extraction
from src.crawler import ContentExtractor
from src.pipeline import refetch


class _Session:
    def __init__(self):
        self.statements: list[str] = []
        self.params: list[dict] = []

    def execute(self, statement, params=None):
        self.statements.append(" ".join(str(statement).split()))
        self.params.append(params)


class TestTheRefund:
    def test_it_gives_back_one_try_never_below_zero(self):
        session = _Session()
        refetch.refund_attempt(session, ["link-1"])
        sql = session.statements[0]
        assert "- 1" in sql and "greatest(" in sql
        assert session.params[0] == {"refetch": "refetch", "link_ids": ["link-1"]}

    def test_only_a_link_still_owed_a_fetch_is_refunded(self):
        session = _Session()
        refetch.refund_attempt(session, ["link-1"])
        assert "cl.status = :refetch" in session.statements[0]

    def test_nothing_to_refund_touches_nothing(self):
        session = _Session()
        refetch.refund_attempt(session, [])
        assert session.statements == []


class TestTheRefusalIsKnown:
    def test_the_flag_is_reset_for_every_article(self):
        source = inspect.getsource(ContentExtractor.extract_content)
        assert "self.refused_without_session = False" in source

    def test_it_is_set_where_the_fetch_is_declined(self):
        source = inspect.getsource(ContentExtractor._extract_with_selenium)
        declined = source.index("no confirmed subscriber session")
        assert source.index("self.refused_without_session = True") > declined

    def test_a_declined_login_is_a_try(self):
        """Rule, 2026-12-09: X tries, then the row gives up and a person
        retries or cancels it in datadesk. A refunded login was retried for
        ever and never reported (the Kansas City Globe's timed out every run).
        Only a bot check, which pauses the source, gets its try back."""
        source = " ".join(inspect.getsource(extraction).split())
        at = source.index("A FAILED LOGIN IS A TRY")
        block = source[at : at + 1200]
        assert "refused_without_session" not in block
        assert 'getattr(extractor, "challenged", False) is True' in block
