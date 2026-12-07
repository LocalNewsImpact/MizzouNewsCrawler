"""A housekeeping pass counts the batches it was handed, not the polls it made.

Two defects, both seen in the 2026-12-06 21:00 UTC housekeeping run:

- The anonymous pass (`--batches 8`) spent two of its eight batches on polls
  answered "every domain is in cooldown", fetched nothing in them, and
  stopped 14 s before three owed ccheadliner.com stories came free.
- The credentialed pass gave up as "every domain is in cooldown" after three
  batches that WERE handed out and answered 404, with 880 links still owed.

A poll that is answered with nothing is a wait. A batch that is handed out is
a batch, whatever its fetches returned.
"""

from unittest.mock import MagicMock, patch

import pytest

from src.cli.commands import extraction

WAIT = {"processed": 0}


def _served(n, domain="a.example"):
    # As `_process_batch` returns it: a site enters `domains_processed` only
    # on a fetch that returned a title, so a batch that fetched nothing has
    # the list empty and only `handed_out` says it was served.
    return {"processed": n, "handed_out": 3, "domains_processed": [domain] if n else []}


def _run(results, *, batches, rework=True):
    """Run the extraction loop over scripted queue answers; return the calls."""
    calls = []

    def process(*args, **kwargs):
        calls.append(1)
        if len(calls) > len(results):
            return {"processed": 0, "nothing_owed": True}
        return results[len(calls) - 1]

    args = MagicMock()
    args.limit = 3
    args.batches = batches
    args.source = None
    args.dataset = None
    args.rework = rework
    args.exhaust_queue = True
    args.worker_pool = "anonymous"

    with (
        patch.object(extraction, "USE_WORK_QUEUE", True),
        patch.object(extraction, "DatabaseManager"),
        patch.object(extraction, "ContentExtractor"),
        patch.object(extraction, "BylineCleaner"),
        patch.object(extraction, "ComprehensiveExtractionTelemetry"),
        patch.object(extraction, "BalancedBoundaryContentCleaner"),
        patch.object(extraction, "_run_post_extraction_cleaning"),
        patch.object(
            extraction,
            "_analyze_dataset_domains",
            return_value={
                "is_single_domain": False,
                "unique_domains": 5,
                "sample_domains": ["a.example"],
            },
        ),
        patch.object(extraction, "_get_status_counts", return_value={}),
        patch.object(extraction, "_process_batch", side_effect=process),
        patch.object(extraction.time, "sleep"),
    ):
        extraction.handle_extraction_command(args)
    return len(calls)


@pytest.mark.unit
def test_waiting_out_a_cooldown_does_not_spend_a_batch():
    # served, served, wait, wait, served, served: four batches handed out.
    results = [_served(3), _served(1), WAIT, WAIT, _served(3), _served(2)]
    assert _run(results, batches=4) == 6


@pytest.mark.unit
def test_the_ceiling_still_holds_for_batches_handed_out():
    results = [_served(3)] * 10
    assert _run(results, batches=4) == 4


@pytest.mark.unit
def test_a_served_batch_that_fetched_nothing_is_not_an_empty_poll():
    # Three handed-out batches of 404s, then more work: the pass carries on.
    results = [_served(0, "x"), _served(0, "y"), _served(0, "z"), _served(3, "w")]
    assert _run(results, batches=24) == 5  # the fifth call finds nothing owed


@pytest.mark.unit
def test_the_batch_reports_how_many_links_it_was_handed():
    """2026-12-07 12:00 UTC: three served batches that fetched nothing still
    ended the credentialed pass, because the loop read `domains_processed`."""
    import inspect

    source = inspect.getsource(extraction._process_batch)
    assert '"handed_out": len(rows),' in source


@pytest.mark.unit
def test_a_set_nobody_can_serve_still_gives_up():
    results = [WAIT] * 20
    assert _run(results, batches=24) == extraction.REWORK_EMPTY_POLL_LIMIT


@pytest.mark.unit
def test_outside_rework_a_poll_is_still_a_batch():
    """The pipeline's own `--batches` keeps its meaning: a ceiling on loops."""
    results = [_served(3), WAIT, WAIT, _served(3), _served(3)]
    assert _run(results, batches=3, rework=False) == 3
