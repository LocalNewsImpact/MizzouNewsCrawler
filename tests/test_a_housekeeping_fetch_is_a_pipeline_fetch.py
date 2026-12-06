"""The housekeeping extraction step can do what the pipeline's can.

2026-12-05: eighteen stories on four publishers we hold subscriptions to were
flagged for a housekeeping re-fetch. The step logged "chrome not reachable" and
"Auth secret ... configured but no GCP project env set", fetched nothing, and
succeeded. It ran `python -m src.cli.cli_modular extract` bare, with seventeen
of the settings the pipeline's extraction-step carries missing -- the browser
wrapper, the browser's proxy, the project the credentials live in, the pacing.

Housekeeping is "the same workers, the same queue ... with a narrower set of
records going in". This pins the first half of that sentence.
"""

from __future__ import annotations

from pathlib import Path

import yaml

ARGO = Path("k8s/argo")
TAGS = ("${CRAWLER_TAG}", "${PROCESSOR_TAG}", "${ENRICHMENT_TAG}")

#: Settings of the pipeline step that housekeeping deliberately does not carry.
#: The two URL forms are assembled by the database layer from the parts both
#: steps have; `LOG_LEVEL` is the housekeeping step's own.
NOT_NEEDED = {"DATABASE_URL", "TELEMETRY_DATABASE_URL"}


def _template(file: str, name: str) -> dict:
    text = (ARGO / file).read_text()
    for tag in TAGS:
        text = text.replace(tag, "x")
    spec = yaml.safe_load(text)["spec"]
    return next(t for t in spec["templates"] if t["name"] == name)


def _step(name: str) -> dict:
    spec = yaml.safe_load(
        (ARGO / "housekeeping-workflow.yaml")
        .read_text()
        .replace("${CRAWLER_TAG}", "x")
        .replace("${PROCESSOR_TAG}", "x")
        .replace("${ENRICHMENT_TAG}", "x")
    )["spec"]
    for template in spec["templates"]:
        for group in template.get("steps") or []:
            for step in group:
                if step["name"] == name:
                    return step
    raise AssertionError(name)


PIPELINE = _template("base-pipeline-workflow.yaml", "extraction-step")
HOUSEKEEPING = _template("housekeeping-workflow.yaml", "extraction-step")
SCRIPT = "\n".join(HOUSEKEEPING["container"].get("args") or [])


def test_every_setting_of_the_pipeline_fetch_reaches_the_housekeeping_fetch():
    wanted = {e["name"] for e in PIPELINE["container"]["env"]} - NOT_NEEDED
    in_env = {e["name"] for e in HOUSEKEEPING["container"]["env"]}
    exported = {name for name in wanted if f"export {name}=" in SCRIPT}
    assert wanted - in_env - exported == set()


def test_it_runs_under_the_browser_wrapper_as_the_pipeline_does():
    assert HOUSEKEEPING["container"]["command"] == ["/bin/bash", "-c"]
    assert (
        "/usr/local/bin/xvfb-wrapper.sh python -m src.cli.cli_modular extract" in SCRIPT
    )
    pipeline_script = "\n".join(PIPELINE["container"]["args"])
    assert (
        "/usr/local/bin/xvfb-wrapper.sh python -m src.cli.cli_modular extract"
        in pipeline_script
    )


def test_it_still_takes_only_the_flagged_records():
    assert "--rework" in SCRIPT


def test_the_credentials_can_be_found():
    env = {e["name"]: e for e in HOUSEKEEPING["container"]["env"]}
    assert env["GOOGLE_CLOUD_PROJECT"]["value"] == "mizzou-news-crawler"
    assert (
        env["SELENIUM_PROXY"]["valueFrom"]["secretKeyRef"]["key"]
        == "selenium-proxy-url"
    )
    assert env["SELENIUM_EXECUTION_MODE"]["value"] == "headful"


def test_nothing_in_the_shared_env_refers_to_a_parameter():
    """The env list is the anchor every other stage aliases; a parameter
    reference there makes the whole workflow unsubmittable."""
    for entry in HOUSEKEEPING["container"]["env"]:
        assert "{{" not in str(entry.get("value", "")), entry["name"]


def test_each_pass_states_its_pace_and_they_are_the_two_known_profiles():
    def pace(step_name):
        got = {
            p["name"]: p["value"] for p in _step(step_name)["arguments"]["parameters"]
        }
        return got["inter-request-min"], got["inter-request-max"], got["batch-sleep"]

    assert pace("extract") == ("5.0", "15.0", "30.0")
    assert pace("extract-credentialed") == ("90.0", "180.0", "420.0")


def test_every_declared_input_is_passed_by_both_passes():
    declared = {p["name"] for p in HOUSEKEEPING["inputs"]["parameters"]}
    for step_name in ("extract", "extract-credentialed"):
        passed = {p["name"] for p in _step(step_name)["arguments"]["parameters"]}
        assert declared - passed == set(), step_name


def _housekeeping_inputs() -> dict:
    template = _template("housekeeping-workflow.yaml", "housekeeping")
    return {p["name"]: p.get("value") for p in template["inputs"]["parameters"]}


def _batches(step_name: str) -> str:
    got = {p["name"]: p["value"] for p in _step(step_name)["arguments"]["parameters"]}
    return got["batches"]


def test_the_logged_in_pass_has_its_own_batch_count():
    """8 batches was 40 minutes and 14 stories of a 3-hour window
    (news-housekeeping-1796580000, 2026-12-06)."""
    assert _batches("extract") == "{{inputs.parameters.extract-batches}}"
    assert (
        _batches("extract-credentialed")
        == "{{inputs.parameters.extract-credentialed-batches}}"
    )


def test_the_logged_in_pass_fits_inside_the_runs_deadline():
    """Measured: 5 minutes a batch. With about 25 minutes of other steps the
    run must end before the cron's deadline, or classify and enrich are cut
    off and the re-fetched stories wait for the next run."""
    inputs = _housekeeping_inputs()
    batches = int(inputs["extract-credentialed-batches"])
    cron = yaml.safe_load((ARGO / "housekeeping-cronworkflow.yaml").read_text())
    deadline = cron["spec"]["workflowSpec"]["activeDeadlineSeconds"]
    assert batches > int(inputs["extract-batches"])
    assert batches * 5 * 60 + 25 * 60 <= deadline - 15 * 60
