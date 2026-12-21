"""The registry's ids come from the last published build.

An outlet we do not crawl has a UUID the builder gave it once. It was read
back from a CSV in git, with a second, git-ignored CSV of corrections needed
to recognise a renamed outlet. The published build is both now: it holds the
names the builder computes, and a build that cannot read it stops rather than
giving every outlet a new id.
"""

import csv
import importlib.util
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "build_mo_outlet_registry.py"


@pytest.fixture(scope="module")
def builder():
    spec = importlib.util.spec_from_file_location("build_mo_outlet_registry", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _build(tmp_path, *rows):
    path = tmp_path / "build.csv"
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, ["outlet_id", "source_id", "outlet", "city", "status"])
        w.writeheader()
        w.writerows(rows)
    return path


def test_an_outlet_is_found_by_the_name_the_lists_give_it(builder, tmp_path):
    row = {
        "outlet_id": "u-1",
        "source_id": "",
        "outlet": "Newton County News, Neosho",
        "city": "Neosho",
        "status": "print",
    }
    by_source, by_name = builder.load_previous(_build(tmp_path, row))
    key = (builder.name_key(row["outlet"]), builder.city_key("Neosho"), "")
    assert by_source == {}
    assert by_name[key]["outlet_id"] == "u-1"


def test_an_outlet_we_crawl_is_found_by_its_source(builder, tmp_path):
    row = {"outlet_id": "s-1", "source_id": "s-1", "outlet": "KBIA", "city": "Columbia"}
    by_source, _ = builder.load_previous(_build(tmp_path, row))
    assert by_source["s-1"]["outlet"] == "KBIA"


def test_a_missing_build_stops_the_run(builder, tmp_path):
    with pytest.raises(FileNotFoundError):
        builder.load_previous(tmp_path / "gone.csv")


@pytest.mark.parametrize("text", ["", "outlet_id,outlet\n", "name\nKBIA\n"])
def test_a_file_that_is_not_a_build_stops_the_run(builder, tmp_path, text):
    path = tmp_path / "other.csv"
    path.write_text(text)
    with pytest.raises(SystemExit):
        builder.load_previous(path)


def test_the_registry_is_not_in_the_repository():
    tracked = subprocess.run(
        ["git", "ls-files", "src/lookups"], cwd=ROOT, capture_output=True, text=True
    )
    assert "mo_outlet" not in tracked.stdout
