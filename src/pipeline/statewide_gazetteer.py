"""One gazetteer per state, loaded on demand from the POI extracts.

`docs/STATEWIDE_GAZETTEER.md` states why the per-publisher gazetteer
cannot verify induced geography: every candidate sits within 22.2 miles
of one publisher, so any match resolves near that publisher and chain
evidence launders the publisher-city bias the grounding gate exists to
stop. It also costs recall -- "Mizzou Arena" is in the gazetteer,
resolved to Columbia, and invisible to every publisher further out -- and
stores 83,325 distinct features as 558,540 rows.

THE DATA ALREADY EXISTS. `scripts/build_osm_poi_extract.py` filters a
Geofabrik state PBF down to the same 61 tag filters the Overpass path
queries and writes a CSV; those CSVs are in
`gs://mizzou-osm-extracts/poi/`. Missouri holds 32,925 POIs, Washington
50,481, Kansas 18,325, Vermont 6,763. So this module downloads and
installs, rather than crawling anything.

ON DEMAND, NOT AHEAD OF TIME. A state is loaded the first time a source
in that state is seen. `ensure_state` is the entry point and is a no-op
once the state is present; loads are idempotent on
`(state, osm_type, osm_id)`.

WHY MISSOURI STATEWIDE IS ONLY 19% MORE FEATURES than the current
per-publisher build's 27,729: 247 publishers' 20-mile radii already cover
most of the populated state. The gain here is not data. It is scope,
ambiguity detection, and one row per feature instead of 6.7.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from src.enrichment.fips import STATE_FIPS, STATE_NAME_TO_USPS, _usps
from src.utils.gazetteer_names import is_matchable_gazetteer_name, normalize_name

logger = logging.getLogger(__name__)

GCS_BUCKET = "mizzou-osm-extracts"
GCS_PREFIX = "poi"

#: USPS -> the lowercase state name the extracts are filed under.
USPS_TO_EXTRACT_NAME = {code: name for name, code in STATE_NAME_TO_USPS.items()}

#: Rows per INSERT. 50,481 (Washington) one statement at a time is a
#: round trip per POI; this is one per thousand.
BATCH = 1000


def state_code(state: str | None) -> str | None:
    """A real USPS code, or None.

    `fips._usps` accepts ANY two alphabetic characters -- it is parsing a
    component, not validating one -- so it answers "ZZ" for "ZZ". Every
    write here is keyed on the state, so an unvalidated code silently
    creates a gazetteer for a state that does not exist. Checked against
    `STATE_FIPS`, which is the list.
    """
    code = _usps(state)
    return code if code in STATE_FIPS else None


def extract_name(state: str | None) -> str | None:
    """ "MO" or "Missouri" -> "missouri", the name in the bucket."""
    code = state_code(state)
    return USPS_TO_EXTRACT_NAME.get(code) if code else None


def extract_uri(state: str) -> str | None:
    name = extract_name(state)
    return f"gs://{GCS_BUCKET}/{GCS_PREFIX}/{name}.csv" if name else None


def _category_index() -> dict[tuple[str, str], str]:
    """(tag key, tag value) -> category, inverted from the builder's map.

    Read from `scripts/populate_gazetteer.py` rather than copied, so a
    category added to the Overpass path is understood here without anyone
    remembering to mirror it. `"*"` as the value accepts any.
    """
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    if str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    from populate_gazetteer import CATEGORY_FILTER_MAP  # type: ignore

    index: dict[tuple[str, str], str] = {}
    for category, filters in CATEGORY_FILTER_MAP.items():
        for entry in filters:
            if "=" not in entry:
                continue
            key, value = entry.split("=", 1)
            index.setdefault((key.strip(), value.strip()), category)
    return index


def category_for(
    tags: dict, index: dict[tuple[str, str], str] | None = None
) -> str | None:
    """The gazetteer category a POI's tags put it in, or None.

    This is the field the grounding gate should read instead of spaCy's
    label: it comes from OSM's own tagging rather than from a statistical
    guess, and `en_core_web_sm` files `Columbia` as ORG 3,047 times and
    `story` as ORG 2,999.
    """
    if not isinstance(tags, dict):
        return None
    index = index if index is not None else _category_index()
    for key, value in tags.items():
        hit = index.get((key, str(value))) or index.get((key, "*"))
        if hit:
            return hit
    return None


def read_extract(handle: Iterable[str]) -> Iterator[dict]:
    """Rows of a POI extract, with tags decoded and the name normalised.

    Unmatchable names are dropped here rather than at match time, so the
    table never holds a pattern that would fire on every "a" in an
    article -- and so every consumer sees the same corpus.
    """
    index = _category_index()
    for row in csv.DictReader(handle):
        name = (row.get("name") or "").strip()
        if not is_matchable_gazetteer_name(name):
            continue
        try:
            tags = json.loads(row.get("tags") or "{}")
        except (TypeError, ValueError):
            tags = {}
        try:
            lat = float(row["lat"])
            lon = float(row["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        yield {
            "osm_type": row.get("osm_type") or "",
            "osm_id": str(row.get("osm_id") or ""),
            "name": name,
            "name_norm": normalize_name(name),
            "category": category_for(tags, index),
            "lat": lat,
            "lon": lon,
            "tags": json.dumps(tags),
        }


def _storage_client():
    """The GCS client, behind a seam.

    Tests patch THIS rather than `google.cloud.storage.Client`. Patching
    that by name imports the real module, which then binds as an
    attribute of the `google.cloud` package -- and from that point
    `from google.cloud import storage` returns the real module however
    `sys.modules` is patched. tests/utils/test_raw_html_archive.py
    injects a stub exactly that way and started failing when this module
    imported the real one first.
    """
    from google.cloud import storage  # type: ignore[attr-defined]

    return storage.Client()


def download_extract(state: str) -> str:
    """The extract's text, from the bucket."""
    name = extract_name(state)
    if not name:
        raise ValueError(f"no extract name for state {state!r}")
    client = _storage_client()
    blob = client.bucket(GCS_BUCKET).blob(f"{GCS_PREFIX}/{name}.csv")
    if not blob.exists():
        raise FileNotFoundError(
            f"{extract_uri(state)} is not in the bucket. Build it with "
            f"scripts/build_osm_poi_extract.py from the Geofabrik PBF and upload it."
        )
    return blob.download_as_text()


_INSERT = text("""
    INSERT INTO gazetteer_features
      (id, state, osm_type, osm_id, name, name_norm, category, lat, lon, tags)
    VALUES
      (:id, :state, :osm_type, :osm_id, :name, :name_norm, :category,
       :lat, :lon, CAST(:tags AS JSON))
    ON CONFLICT (state, osm_type, osm_id) DO NOTHING
""")


def loaded_states(session: Session) -> set[str]:
    return {
        row[0]
        for row in session.execute(
            text("SELECT DISTINCT state FROM gazetteer_features")
        )
    }


def state_is_loaded(session: Session, state: str) -> bool:
    code = state_code(state)
    if not code:
        return False
    found = session.execute(
        text("SELECT 1 FROM gazetteer_features WHERE state = :s LIMIT 1"), {"s": code}
    ).first()
    return found is not None


#: The federal surveys the school layer is built from. `osm_type` records
#: which source a feature came from, so these two values are what "this state
#: has its schools" means — OSM's own school POIs are nodes and ways and say
#: nothing about whether CCD and PSS were ever loaded.
_SCHOOL_SOURCES = ("ccd", "pss")


def schools_are_loaded(session: Session, state: str) -> bool:
    code = state_code(state)
    if not code:
        return False
    found = session.execute(
        text(
            "SELECT 1 FROM gazetteer_features "
            "WHERE state = :s AND osm_type = ANY(:sources) LIMIT 1"
        ),
        {"s": code, "sources": list(_SCHOOL_SOURCES)},
    ).first()
    return found is not None


def load_state(
    session: Session,
    state: str,
    *,
    path: str | None = None,
    dry_run: bool = False,
) -> dict[str, int]:
    """Install one state's features. Idempotent."""
    code = state_code(state)
    if not code:
        raise ValueError(f"unresolvable state {state!r}; it is never guessed")

    if path:
        handle: Iterable[str] = Path(path).read_text().splitlines()
    else:
        handle = io.StringIO(download_extract(code))

    counts = {"read": 0, "written": 0}
    batch: list[dict] = []
    for record in read_extract(handle):
        counts["read"] += 1
        if dry_run:
            continue
        batch.append({"id": str(uuid.uuid4()), "state": code, **record})
        if len(batch) >= BATCH:
            session.execute(_INSERT, batch)
            counts["written"] += len(batch)
            batch = []
    if batch and not dry_run:
        session.execute(_INSERT, batch)
        counts["written"] += len(batch)
    if not dry_run:
        session.commit()
    return counts


_REBUILD_INDEX = text("""
    INSERT INTO gazetteer_name_places
      (state, name_norm, place_count, place_geoid, place_name, updated_at)
    SELECT state, name_norm,
           -- AN UNPLACED FEATURE STILL COUNTS AGAINST THE NAME.
           --
           -- Filtering them out before counting made a name look
           -- unambiguous when it is not: `bethel church` has 52 features
           -- in Missouri, 51 of them without a place, and the index
           -- called it "unambiguously Wildwood". Every Missouri story
           -- naming a Bethel Church resolved there with total
           -- confidence -- the statewide collision §4e blamed for the
           -- Kennett church matching one at the other end of the state.
           --
           -- We do not know WHERE the unplaced ones are, only that they
           -- are other features wearing the same name, so they add one
           -- to the count rather than their own number: enough to deny
           -- the name a single answer, without inventing places.
           count(DISTINCT place_geoid)
             + CASE WHEN count(*) FILTER (WHERE place_geoid IS NULL) > 0
                    THEN 1 ELSE 0 END AS place_count,
           CASE WHEN count(DISTINCT place_geoid) = 1
                 AND count(*) FILTER (WHERE place_geoid IS NULL) = 0
                THEN min(place_geoid) END,
           CASE WHEN count(DISTINCT place_geoid) = 1
                 AND count(*) FILTER (WHERE place_geoid IS NULL) = 0
                THEN min(place_name) END,
           :now
      FROM gazetteer_features
     WHERE state = :state
     GROUP BY state, name_norm
    HAVING count(DISTINCT place_geoid) > 0
    ON CONFLICT (state, name_norm) DO UPDATE
       SET place_count = EXCLUDED.place_count,
           place_geoid = EXCLUDED.place_geoid,
           place_name = EXCLUDED.place_name,
           updated_at = EXCLUDED.updated_at
""")


#: The category OSM settlements load under (`place=village/hamlet/locality`,
#: scripts/populate_gazetteer.py CATEGORY_FILTER_MAP).
SETTLEMENT_CATEGORY = "settlements"

# AN UNINCORPORATED SETTLEMENT IS INDEXED BY ITS COUNTY (user, 2026-12-07).
#
# `_REBUILD_INDEX` keeps only names with a feature in an incorporated place,
# so a community that is in none -- Greenview, a Camden County village at the
# Lake of the Ozarks -- never reached the index, and a story set there could
# confirm nothing. A name whose features are ALL outside any place, at least
# one of them a settlement, is indexed here by the counties those features sit
# in: one county, and the name stands for it ("Camden County"); two or more,
# and it stands for none. Missouri has a second Greenview, a Pulaski County
# hamlet, so Greenview alone confirms nothing here. A story that names the
# county is placed in it by `settlement_counties` (below).
#
# A name that also has a feature in a place is left to `_REBUILD_INDEX`, which
# already counts the unplaced ones against it.
_SETTLEMENT_NAMES = text("""
    SELECT name_norm,
           array_remove(array_agg(DISTINCT county_geoid), NULL) AS counties,
           bool_or(county_geoid IS NULL) AS unplaced_anywhere
      FROM gazetteer_features
     WHERE state = :state
     GROUP BY name_norm
    HAVING count(place_geoid) = 0
       AND bool_or(category = :settlements)
""")

_INSERT_SETTLEMENT = text("""
    INSERT INTO gazetteer_name_places
      (state, name_norm, place_count, place_geoid, place_name, updated_at)
    VALUES (:state, :name_norm, :place_count, NULL, :place_name, :now)
    ON CONFLICT (state, name_norm) DO NOTHING
""")


# A SHARED SETTLEMENT NAME IS RESOLVED BY THE COUNTY THE STORY NAMES (user,
# 2026-12-07). The index above cannot say which Greenview a story means; the
# story can. `settlement_counties` returns every county the name's
# unincorporated settlements sit in, and the enrichment write path
# (`repository.settlement_county`) keeps the one county the story names.
_SETTLEMENT_COUNTIES = text("""
    SELECT DISTINCT county_geoid
      FROM gazetteer_features
     WHERE state = :state
       AND name_norm = :name_norm
       AND category = :settlements
       AND place_geoid IS NULL
       AND county_geoid IS NOT NULL
     ORDER BY county_geoid
""")


def settlement_counties(session: Session, name: str, state: str) -> list[str]:
    """County GEOIDs of the unincorporated settlements called `name`."""
    code = state_code(state)
    if not code or not name or not name.strip():
        return []
    return [
        row[0]
        for row in session.execute(
            _SETTLEMENT_COUNTIES,
            {
                "state": code,
                "name_norm": normalize_name(name),
                "settlements": SETTLEMENT_CATEGORY,
            },
        )
    ]


def _county_name(geoid: str) -> str | None:
    """`29029` -> "Camden County": the form a county claim is compared in."""
    from src.enrichment.fips import name_for

    full = name_for(geoid)
    return full.rsplit(",", 1)[0].strip() if full else None


def index_settlements(session: Session, code: str, now: datetime) -> dict[str, int]:
    """Add the names only unincorporated settlements carry, by county."""
    rows = session.execute(
        _SETTLEMENT_NAMES, {"state": code, "settlements": SETTLEMENT_CATEGORY}
    )
    batch, by_county = [], 0
    for name_norm, counties, unplaced_anywhere in rows:
        counties = sorted(c for c in (counties or []) if c)
        # A feature with no county is one more somewhere, as an unplaced
        # feature is one more in `_REBUILD_INDEX`.
        count = len(counties) + (1 if unplaced_anywhere else 0)
        name = _county_name(counties[0]) if count == 1 and counties else None
        by_county += name is not None
        batch.append(
            {
                "state": code,
                "name_norm": name_norm,
                # No county known is no answer: recorded as more than one.
                "place_count": 1 if name else max(count, 2),
                "place_name": name,
                "now": now,
            }
        )
    for i in range(0, len(batch), BATCH):
        session.execute(_INSERT_SETTLEMENT, batch[i : i + BATCH])
    return {"settlement_names": len(batch), "settlement_names_by_county": by_county}


def rebuild_name_index(session: Session, state: str) -> dict[str, int]:
    """Recount how many places each name occurs in, for §3.1.

    Runs after geocoding, because it counts `place_geoid`. A name with no
    geocoded feature contributes nothing and is absent from the index,
    which reads the same as ambiguous to a caller: no evidence.
    """
    code = state_code(state)
    if not code:
        raise ValueError(f"unresolvable state {state!r}")
    session.execute(
        text("DELETE FROM gazetteer_name_places WHERE state = :s"), {"s": code}
    )
    now = datetime.now(timezone.utc)
    session.execute(_REBUILD_INDEX, {"state": code, "now": now})
    settled = index_settlements(session, code, now)
    logger.info("%s: settlement names indexed %s", code, settled)
    dropped = _drop_unmatchable(session, code)
    session.commit()
    row = session.execute(
        text(
            "SELECT count(*), count(*) FILTER (WHERE place_count = 1) "
            "FROM gazetteer_name_places WHERE state = :s"
        ),
        {"s": code},
    ).first()
    if row is None:
        return {"names": 0, "unambiguous": 0, "dropped": dropped}
    return {
        "names": row[0] or 0,
        "unambiguous": row[1] or 0,
        "dropped": dropped,
    }


def _drop_unmatchable(session: Session, code: str) -> int:
    """Names the guard refuses, out of the INDEX rather than the features.

    `read_extract` applies `is_matchable_gazetteer_name` when a state is
    loaded, so junk never enters. Missouri was loaded before the sports
    vocabulary was added to that guard, and 48 of its names are things
    like `Basketball`, `Locker Rooms`, `The Track` and `High School
    football field` -- each one an EntityRuler pattern that proposes a
    city whenever its words appear in prose.

    THE FEATURES STAY. `article_entities.matched_feature_id` has a
    foreign key onto them, so deleting one erases the record of what an
    article actually matched; the delete is refused outright, which is
    the constraint doing its job. Dropping the INDEX row stops the name
    answering without losing the history.

    It runs on every rebuild, so a state loaded under an older guard is
    corrected the next time its index is built rather than staying wrong
    until somebody remembers.
    """
    refused = [
        row[0]
        for row in session.execute(
            text("SELECT name_norm FROM gazetteer_name_places WHERE state = :s"),
            {"s": code},
        )
        if not is_matchable_gazetteer_name(row[0])
    ]
    if not refused:
        return 0
    session.execute(
        text(
            "DELETE FROM gazetteer_name_places "
            "WHERE state = :s AND name_norm IN :names"
        ).bindparams(bindparam("names", expanding=True)),
        {"s": code, "names": refused},
    )
    logger.info("%s: dropped %d unmatchable names from the index", code, len(refused))
    return len(refused)


def ensure_state(
    session: Session, state: str, *, dry_run: bool = False
) -> dict[str, int]:
    """Install every layer a state is missing. The on-demand entry.

    The layers are installed independently because they were built at
    different times. Washington's OSM layer was loaded before the school
    layer existed, so a single "is the state present?" gate over the whole
    install answered yes and returned, and WA could never acquire schools on
    demand however many times this ran: 49,584 OSM features and 0 school
    records. Each layer therefore checks for itself, and each is idempotent,
    so the cost of a state that is fully installed is three counts.
    """
    code = state_code(state)
    if not code:
        return {"read": 0, "written": 0, "skipped": 1}

    if state_is_loaded(session, code):
        result: dict[str, int] = {"read": 0, "written": 0, "already": 1}
    else:
        logger.info("installing the %s gazetteer from %s", code, extract_uri(code))
        result = load_state(session, code, dry_run=dry_run)

    # SCHOOLS COME FROM THE FEDERAL SURVEYS, NOT FROM WHOEVER MAPPED THEM.
    #
    # OSM school coverage is whatever volunteers happened to enter, and
    # what they did not enter is what local stories are about: Missouri's
    # OSM index held 3,759 school names and none of Battle High School,
    # Smith-Cotton, Warrior Ridge, Hickman or Rock Bridge. A missing
    # school is a refused point, because the gate admits an unnamed place
    # only when a named institution resolves there.
    #
    # A state without an extract is not a failure of the state: the OSM
    # gazetteer is installed either way, and the school file is built by
    # `scripts/build_school_extract.py` when somebody gets to it.
    try:
        from src.pipeline import school_gazetteer

        if schools_are_loaded(session, code):
            result["schools"] = 0
            result["schools_already"] = 1
        else:
            schools = school_gazetteer.load_schools(session, code, dry_run=dry_run)
            result["schools"] = schools.get("written", 0)

        # Stemming is part of installing a state, not a one-off. It is what
        # lets "Tolton" match Tolton Catholic High School, and it has to run
        # after the schools it stems are present. Missouri's 114 stems were
        # produced by hand because this was never wired in, which meant a
        # second state would have silently had none.
        stems = school_gazetteer.stem_features(session, code, dry_run=dry_run)
        result["stems"] = stems.get("written", 0)
    except Exception as exc:  # noqa: BLE001 - see below
        # BROAD ON PURPOSE. The OSM gazetteer is installed by the time we
        # get here, and the state is usable without its schools. A missing
        # extract, a bucket that will not answer, a credential that has
        # expired -- none of them is a reason to report the install as
        # failed and leave the caller with no gazetteer at all.
        logger.warning("%s: schools not installed (%s)", code, exc)
        result.setdefault("schools", 0)
        result.setdefault("stems", 0)
    return result


#: A secondary state needs this share of a source's own POIs to count as
#: within reach. The distribution chose it: 23 secondary states are at
#: 20% or more (Dos Mundos is 45% Kansas, Fox4KC 40%), 7 more at 10-20%,
#: then one in the 5-10% band and 17 below 5% -- several at a single POI.
#: Opening Kansas's 17,997 features to a Missouri paper on one spillover
#: POI is the error this guards.
BORDER_SHARE = 0.10

#: What a source's own 20-mile OSM build says it can reach. Joined to the
#: state-keyed features rather than modelled from boundaries: the build
#: already asked "what is within 20 miles of this newsroom", and the
#: answer carries a state now.
_REACH = text("""
    SELECT f.state, count(*) AS pois
      FROM gazetteer g
      JOIN gazetteer_features f
        ON f.osm_type = g.osm_type AND f.osm_id = g.osm_id
     WHERE g.source_id = :source_id
     GROUP BY f.state
""")


def reachable_states(
    session: Session, source_id: str, *, home: str | None = None
) -> list[dict]:
    """Which states a source may match against, and why.

    The home state is always in scope, even when the OSM build says
    nothing -- a source with no gazetteer yet still belongs somewhere.
    A state that is not home needs `BORDER_SHARE` of the build to join it.
    """
    rows = [(r[0], r[1]) for r in session.execute(_REACH, {"source_id": source_id})]
    total = sum(count for _state, count in rows) or 0
    home_code = state_code(home)

    scope: list[dict] = []
    for state, count in rows:
        share = (count / total) if total else 0.0
        if state == home_code or share >= BORDER_SHARE:
            scope.append(
                {
                    "state": state,
                    "is_home": state == home_code,
                    "pois": count,
                    "share": round(share, 4),
                }
            )
    if home_code and not any(entry["state"] == home_code for entry in scope):
        scope.append({"state": home_code, "is_home": True, "pois": 0, "share": 0.0})
    return sorted(scope, key=lambda entry: (not entry["is_home"], -entry["pois"]))


_STORE_SCOPE = text("""
    INSERT INTO source_gazetteer_scope
      (source_id, state, is_home, pois, share, computed_at)
    VALUES (:source_id, :state, :is_home, :pois, :share, :now)
    ON CONFLICT (source_id, state) DO UPDATE
       SET is_home = EXCLUDED.is_home,
           pois = EXCLUDED.pois,
           share = EXCLUDED.share,
           computed_at = EXCLUDED.computed_at
""")


def store_scope(session: Session, source_id: str, scope: list[dict]) -> int:
    """Record a source's scope, so a later question about why an article
    matched another state's place has a dated answer."""
    session.execute(
        text("DELETE FROM source_gazetteer_scope WHERE source_id = :s"),
        {"s": source_id},
    )
    now = datetime.now(timezone.utc)
    for entry in scope:
        session.execute(_STORE_SCOPE, {"source_id": source_id, "now": now, **entry})
    return len(scope)


def scope_for(session: Session, source_id: str) -> list[str]:
    """The states this source's entities may be matched against.

    Empty means no scope is recorded, and the caller must match nothing
    rather than everything: a source whose state could not be resolved is
    skipped with a reason, never given the whole country.
    """
    return [
        row[0]
        for row in session.execute(
            text(
                "SELECT state FROM source_gazetteer_scope "
                "WHERE source_id = :s ORDER BY is_home DESC, pois DESC"
            ),
            {"s": source_id},
        )
    ]
