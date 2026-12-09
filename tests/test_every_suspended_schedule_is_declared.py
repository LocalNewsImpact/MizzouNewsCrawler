"""Every schedule says in its YAML whether it runs (plan item V4).

The pipeline is suspended unless it is reactivated for one dataset, one
project and a set time. On 2026-12-09 every CronJob and the pipeline
CronWorkflow were suspended in the cluster, and not one of their files said
so: `suspend` was patched onto the live objects, so the next `kubectl apply`
of any of them would have resumed it.

A reactivation is a change to this file's list, made on purpose, in a PR.
"""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1] / "k8s"

#: The only schedules that run. `news-housekeeping` serves rework rows and
#: nothing else; it is not the pipeline.
RUNNING = {"news-housekeeping"}

#: A template to copy and a staging patch are not schedules.
NOT_SCHEDULES = ("dataset-pipeline-template.yaml", "overlays/")


def _schedules():
    for path in sorted(ROOT.rglob("*.yaml")):
        rel = str(path.relative_to(ROOT))
        if any(skip in rel for skip in NOT_SCHEDULES):
            continue
        for doc in yaml.safe_load_all(path.read_text()):
            if isinstance(doc, dict) and doc.get("kind") in ("CronJob", "CronWorkflow"):
                yield rel, doc["metadata"]["name"], doc.get("spec") or {}


def test_there_are_schedules_to_check():
    assert len(list(_schedules())) >= 8


def test_every_schedule_declares_whether_it_runs():
    undeclared = [
        f"{rel}: {name}" for rel, name, spec in _schedules() if "suspend" not in spec
    ]
    assert undeclared == [], "declare the state; do not patch the cluster"


def test_only_the_named_schedules_run():
    running = {name for _, name, spec in _schedules() if spec.get("suspend") is False}
    assert running == RUNNING
