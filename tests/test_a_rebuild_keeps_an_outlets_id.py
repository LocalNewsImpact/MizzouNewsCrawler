"""The registry's ids come from datadesk.

An outlet we do not crawl has a UUID the builder gave it once. It was read
back from a CSV in git, then from the published build -- which has no outlet
added in datadesk, so a directory that listed one later gave it a second id.
Datadesk's export of each outlet as last imported, or as added there, holds
both, with the names the builder computes; a build that cannot read it stops
rather than giving every outlet a new id.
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


def test_the_ids_are_read_from_datadesks_export(builder, tmp_path, monkeypatch):
    """`--previous datadesk`, the default, runs the export and reads the
    as-built file from it -- an outlet added in datadesk included."""
    fake = tmp_path / "dd-prod"
    fake.write_text(
        "#!/bin/sh\n"
        '[ "$1" = export_newspaper_history_inputs ] || exit 9\n'
        'printf "outlet_id,source_id,outlet,city,lists\\n'
        'u-9,,Carter County Courier,Van Buren,added\\n" > "$2/outlet_registry_as_built.csv"\n'
    )
    fake.chmod(0o755)
    monkeypatch.setattr(builder, "DD_PROD", str(fake))
    _, by_name = builder.load_previous(builder.FROM_DATADESK)
    key = (builder.name_key("Carter County Courier"), builder.city_key("Van Buren"), "")
    assert by_name[key]["outlet_id"] == "u-9"


def test_an_export_that_fails_stops_the_run(builder, tmp_path, monkeypatch):
    fake = tmp_path / "dd-prod"
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setattr(builder, "DD_PROD", str(fake))
    with pytest.raises(subprocess.CalledProcessError):
        builder.load_previous(builder.FROM_DATADESK)


def test_the_default_is_datadesk():
    assert "default=FROM_DATADESK" in SCRIPT.read_text()
