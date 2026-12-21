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


_MODULE = []


def builder_module():
    if not _MODULE:
        spec = importlib.util.spec_from_file_location(
            "build_mo_outlet_registry", SCRIPT
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _MODULE.append(module)
    return _MODULE[0]


@pytest.fixture(scope="module")
def builder():
    return builder_module()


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


@pytest.mark.parametrize("order", [1, -1])
def test_a_source_is_its_own_row_not_a_nameplate_on_it(builder, tmp_path, order):
    rows = [
        {
            "outlet_id": "s-1",
            "source_id": "s-1",
            "outlet": "The Kansas City Star",
            "city": "Kansas City",
            "status": "active",
        },
        {
            "outlet_id": "u-2",
            "source_id": "s-1",
            "outlet": "Lee's Summit Journal",
            "city": "Lee's Summit",
            "status": "duplicate",
        },
    ][::order]
    by_source, _ = builder.load_previous(_build(tmp_path, *rows))
    assert by_source["s-1"]["outlet_id"] == "s-1"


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


def _datadesk(tmp_path, monkeypatch, rows):
    """A dd-prod whose export writes `rows` as the as-built file."""
    body = "outlet_id,source_id,outlet,city,lists\\n" + "".join(
        f"{','.join(r)}\\n" for r in rows
    )
    fake = tmp_path / "dd-prod"
    fake.write_text(
        "#!/bin/sh\n"
        '[ "$1" = export_newspaper_history_inputs ] || exit 9\n'
        f'printf "{body}" > "$2/outlet_registry_as_built.csv"\n'
    )
    fake.chmod(0o755)
    monkeypatch.setattr(builder_module(), "DD_PROD", str(fake))


def test_an_outlet_added_in_datadesk_keeps_its_id(builder, tmp_path, monkeypatch):
    """No build holds it; a directory that lists it later finds it."""
    build = _build(tmp_path, {"outlet_id": "u-1", "outlet": "KBIA", "city": "Columbia"})
    _datadesk(
        tmp_path,
        monkeypatch,
        [("u-9", "", "Carter County Courier", "Van Buren", "added")],
    )
    rows = builder.previous_rows(builder.FROM_DATADESK, build=build)
    assert [r["outlet_id"] for r in rows] == ["u-1", "u-9"]


def test_the_builds_name_is_the_one_looked_up(builder, tmp_path, monkeypatch):
    """Datadesk keeps the name an outlet we do not crawl was first imported
    under; the builder looks it up by the one it computes."""
    build = _build(
        tmp_path,
        {
            "outlet_id": "u-1",
            "outlet": "Nodaway News Leader, Maryville",
            "city": "Maryville",
        },
    )
    _datadesk(
        tmp_path, monkeypatch, [("u-1", "", "Nodaway News Leader", "Maryville", "")]
    )
    rows = builder.previous_rows(builder.FROM_DATADESK, build=build)
    assert [r["outlet"] for r in rows] == ["Nodaway News Leader, Maryville"]


def test_an_export_that_fails_stops_the_run(builder, tmp_path, monkeypatch):
    fake = tmp_path / "dd-prod"
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setattr(builder, "DD_PROD", str(fake))
    build = _build(tmp_path, {"outlet_id": "u-1", "outlet": "KBIA", "city": "Columbia"})
    with pytest.raises(subprocess.CalledProcessError):
        builder.previous_rows(builder.FROM_DATADESK, build=build)


def test_the_default_is_datadesk():
    assert "default=FROM_DATADESK" in SCRIPT.read_text()
