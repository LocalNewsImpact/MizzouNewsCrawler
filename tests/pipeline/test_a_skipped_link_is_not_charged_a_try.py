"""A link skipped in a batch is not charged a try; only a fetch is.

2026-12-07. Two News Tribune stories owed a re-fetch. One answers 500; each
time it was tried the host was put out of the batch, and the other -- which
answers 200 -- was charged a try on both batches without being requested,
then given up on at its third turn: "refetch: gave up on ... after the last
try", one request made for it in all, none.

The charge sat above the skips (host out of the batch, per-host limit,
backoff), so every `continue` between it and the fetch cost a try.
"""

from __future__ import annotations

import inspect

from src.cli.commands import extraction


def _loop() -> str:
    return inspect.getsource(extraction._process_batch)


def _first(source: str, needle: str) -> int:
    at = source.find(needle)
    assert at >= 0, needle
    return at


def test_the_refetch_charge_comes_after_every_skip():
    source = _loop()
    charge = _first(source, "spend_attempt(session, [str(url_id)])")
    for skip in (
        "if current_domain_count >= max_articles_per_domain:",
        "if domain in skipped_domains:",
        "if extractor._check_rate_limit(domain):",
    ):
        assert _first(source, skip) < charge, skip


def test_the_rework_charge_comes_after_every_skip():
    source = _loop()
    charge = _first(source, "_count_rework_attempt(session, [str(url_id)])")
    assert _first(source, "if domain in skipped_domains:") < charge
    assert _first(source, "if extractor._check_rate_limit(domain):") < charge


def test_both_charges_come_before_the_fetch():
    source = _loop()
    fetch = _first(source, "content = extractor.extract_content(url, metrics=metrics)")
    assert _first(source, "spend_attempt(session, [str(url_id)])") < fetch
    assert _first(source, "_count_rework_attempt(session, [str(url_id)])") < fetch
