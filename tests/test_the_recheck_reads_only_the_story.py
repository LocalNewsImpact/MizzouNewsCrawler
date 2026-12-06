"""`recheck-content-type` asks what the story says, not what was said before.

The March 2026 dry run would have changed 24 stories; 14 only because the
stored `metadata.byline.is_wire_content` was already true, which the detector
reads as a byline-tier signal on its own.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.cli.commands import recheck_content_type as recheck
from src.utils.content_type_detector import ContentTypeResult


class _Detector:
    def __init__(self):
        self.metadata = None

    def detect(self, **kwargs):
        self.metadata = kwargs["metadata"]
        return None


def _row(metadata):
    return SimpleNamespace(
        id="a",
        url="https://paper.example/a",
        title="t",
        author="Staff",
        body="text",
        status="enriched",
        metadata=metadata,
        link_id="cl-a",
        publisher="The Paper",
    )


@pytest.mark.parametrize("key", recheck.STORED_VERDICTS)
def test_a_stored_verdict_is_not_handed_to_the_detector(key):
    detector = _Detector()
    recheck.verdict(
        detector, _row({key: {"is_wire_content": True}, "keywords": ["x"]}), ("wire",)
    )
    assert key not in detector.metadata
    assert detector.metadata["keywords"] == ["x"]


def test_the_old_byline_wire_mark_is_among_them():
    assert "byline" in recheck.STORED_VERDICTS


def _result(evidence):
    return ContentTypeResult(
        status="wire",
        confidence_score=0.5,
        confidence="medium",
        reason="wire_service_detected",
        evidence=evidence,
        detector_version="t",
    )


class TestTheEvidenceFilter:
    def test_nothing_asked_for_accepts_everything(self):
        assert recheck.evidence_names(_result({"x": ["y"]}), ())

    def test_it_matches_a_named_kind_case_insensitively(self):
        result = _result({"author": ["Metro Creative (author pattern)"]})
        assert recheck.evidence_names(result, ("Author Pattern",))
        assert not recheck.evidence_names(result, ("credit line",))

    def test_the_command_offers_it(self):
        import argparse

        parser = argparse.ArgumentParser()
        recheck.add_recheck_content_type_parser(parser.add_subparsers())
        args = parser.parse_args(
            ["recheck-content-type", "--dataset", "d", "--evidence", "credit line"]
        )
        assert args.evidence == ["credit line"]
