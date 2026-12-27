"""All enrichment reads and writes. No backfield imports; plain SQLAlchemy.

Candidate selection follows §5.1: FOR UPDATE SKIP LOCKED so concurrent runs are
safe, following the direct extraction path's pattern. Writes follow §9's tables
and §7's rules: an outcome is committed per article, never per run, and a
'labeled' outcome (transient failure) increments attempts and writes nothing
else.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from src.enrichment import hold
from src.enrichment.fips import (
    GeoidResult,
    county_geoid,
    county_of_place,
    name_for,
    place_geoid,
    resolve_geoid,
    state_geoid,
)
from src.enrichment.grounding import grounded, support_for
from src.enrichment.profiles import POINT_SCOPES, Profile, parse_profile
from src.enrichment.reground import (
    VenueCounties,
    recounted_rollups,
    regrounded,
    rollup_counties,
)
from src.enrichment.resolve import norm, resolve_point, single_venue
from src.enrichment.types import ArticleInput, EnrichmentOutcome
from src.utils.boilerplate import strip_premium_notice

TERMINAL_STATUSES = ("enriched", "enrichment_skipped", "out_of_scope")
EXPORTABLE_STATUSES = ("enriched", "enrichment_skipped")

#: Enrichment refuses a kind a reviewer withheld.
#:
#: `obituary`, `opinion`, `weather` and `column` are terminal once
#: identified: the corpus keeps them and never spends CIN coding or model
#: budget on them. `wire`, `other` and `non_english` should never have been
#: fetched at all.
#:
#: The status is supposed to carry that, and the console's reconciler
#: writes it -- but only on its next nightly run, and only for records it
#: happens to look at. Between the verdict and that run the article sits at
#: `labeled`, which is exactly what the query below selects. 21 columns and
#: 17 obituaries were enriched that way, and four more obituaries went
#: through on 2026-09-13 while this was being investigated.
#:
#: So the refusal lives HERE, at the moment the money is spent, and reads
#: the reviewer's own verdict rather than trusting a status somebody else
#: is responsible for writing.
WITHHELD_BY_A_REVIEWER = """
      AND NOT EXISTS (
        SELECT 1 FROM candidate_links wcl
        WHERE wcl.id = a.candidate_link_id
          AND wcl.meta->'review_verdict'->>'kind' = ANY(:withheld_kinds)
      )
"""


def withheld_kinds() -> list[str]:
    """Every kind that must never reach enrichment, from the contract.

    Read rather than restated: a kind added to either set there has to take
    effect here without anybody remembering to edit a second list.
    """
    from lnic_contracts import discovery_verdict

    return sorted(
        set(discovery_verdict.UNENRICHED_TYPES) | set(discovery_verdict.UNFETCHED_TYPES)
    )


_CANDIDATE_SQL = text(
    """
    SELECT a.id, a.title, a.text, a.raw, a.metadata, a.enrichment_attempts,
           d.slug AS dataset_slug, s.city AS publication_city,
           coalesce(nullif(s.metadata::json->>'state',''), d.metadata::json->>'default_state') AS publication_state
    FROM articles a
    JOIN candidate_links cl ON cl.id = a.candidate_link_id
    JOIN dataset_sources ds ON ds.source_id = cl.source_id
    JOIN datasets d          ON d.id = ds.dataset_id
    LEFT JOIN sources s      ON s.id = cl.source_id
    WHERE d.slug = :dataset
      AND a.status = 'labeled'
      AND a.wire_check_status IN ('complete', 'local')
      -- An empty body is not a verdict: the model reads `text`, and an
      -- article with none comes back `not_news` about nothing. Not a
      -- candidate. See the same guard, by name, in `select_by_ids`.
      AND coalesce(a.text, '') <> ''
      AND a.enrichment_attempts < :max_attempts
      AND (CAST(:since AS date) IS NULL OR a.created_at >= CAST(:since AS date))"""
    + WITHHELD_BY_A_REVIEWER
    + """
    ORDER BY a.created_at
    LIMIT :batch
    FOR UPDATE OF a SKIP LOCKED
    """
)

# Reprocessing is keyed on status, and on nothing else.
#
# It used to also select every finished article whose recorded
# profile_version was lower than the dataset's -- so raising the version
# reprocessed the corpus. Against production on 2026-09-04 that was
# 19,238 already-finished articles for one dataset on the next bump,
# each one a model call, none of them asked for.
#
# A profile is not a reason to re-answer a question that was answered.
# The reason to reprocess an article is that its BODY changed: an
# extraction that failed and was fixed, a paywall stub that finally
# yielded text. That arrives as a status -- something rewinds the article
# to `labeled` -- and this selects it because it is `labeled`, the same
# as any other candidate.
#
# `enrichment_skipped` is not an unfinished state waiting for a better
# profile. It is a story that gave a headline, a byline and a CIN label
# and not enough body to extract entities from: counted as local, and
# deliberately never enriched.
#
# What still separates this from _CANDIDATE_SQL is the `since` floor:
# scheduled runs stop at the dataset's steady_state_since, and a
# reprocess reaches back past it.
_REPROCESS_SQL = text(
    """
    SELECT a.id, a.title, a.text, a.raw, a.metadata, a.enrichment_attempts,
           d.slug AS dataset_slug, s.city AS publication_city,
           coalesce(nullif(s.metadata::json->>'state',''), d.metadata::json->>'default_state') AS publication_state
    FROM articles a
    JOIN candidate_links cl ON cl.id = a.candidate_link_id
    JOIN dataset_sources ds ON ds.source_id = cl.source_id
    JOIN datasets d          ON d.id = ds.dataset_id
    LEFT JOIN sources s      ON s.id = cl.source_id
    WHERE d.slug = :dataset
      AND a.status = 'labeled'
      AND a.wire_check_status IN ('complete', 'local')
      -- An empty body is not a verdict: the model reads `text`, and an
      -- article with none comes back `not_news` about nothing. Not a
      -- candidate. See the same guard, by name, in `select_by_ids`.
      AND coalesce(a.text, '') <> ''
      AND a.enrichment_attempts < :max_attempts"""
    + WITHHELD_BY_A_REVIEWER
    + """
    ORDER BY a.created_at
    LIMIT :batch
    FOR UPDATE OF a SKIP LOCKED
    """
)


@dataclass(frozen=True)
class ListReport:
    """Backfill accounting (§5.1): every supplied id is accounted for.

    `rejected` names every id that is not enriched now, with its reason.
    Some of those reasons are final -- nothing a later run does will change
    them -- and those ids also appear in one of the two lists below, so the
    caller can END the record instead of leaving it at `labeled`:

    - `ended`: id -> (status, reason) to write. A refusal that left the
      story at `labeled` kept its rework row open (`settle` keeps a row
      while the record sits in a status a stage reads), so every
      housekeeping run took it, refused it and started again, and the
      owed-work gate never reached zero. Four March columns did exactly
      that on 2026-12-08 until they were moved by hand.
    - `exhausted`: articles that used every attempt. They end exactly as
      the orchestrator ends the attempt that reaches the limit,
      `enrichment_skipped` / `failed_max_attempts`, written through the
      same `persist_outcome`, so the record looks the same either way.

    A refusal that is not final (a wire check still running) is in
    `rejected` only, and the record stays owed.
    """

    candidates: list[ArticleInput]
    rejected: dict[str, str]  # id -> reason
    ended: dict[str, tuple[str, str]] = field(default_factory=dict)
    exhausted: list[ArticleInput] = field(default_factory=list)


def dataset_profile(session: Session, dataset_slug: str) -> Profile:
    row = session.execute(
        text("SELECT metadata FROM datasets WHERE slug = :slug"),
        {"slug": dataset_slug},
    ).first()
    if row is None:
        from src.enrichment.profiles import ConfigurationError

        raise ConfigurationError(f"unknown dataset: {dataset_slug}")
    meta = row[0]
    if isinstance(meta, str):
        meta = json.loads(meta) if meta else {}
    raw = (meta or {}).get("enrichment_profile")
    return parse_profile(raw)


def _rows_to_articles(rows) -> list[ArticleInput]:
    return [
        ArticleInput(
            id=r.id,
            title=r.title or "",
            content=strip_premium_notice(r.text) or "",
            dataset_slug=r.dataset_slug,
            publication_city=r.publication_city,
            publication_state=getattr(r, "publication_state", None),
            answered=hold.answered_claims(_as_dict(getattr(r, "metadata", None))),
            ruled_a_story=hold.ruled_a_story(_as_dict(getattr(r, "metadata", None))),
            capture=getattr(r, "raw", None),
            attempts=int(getattr(r, "enrichment_attempts", 0) or 0),
        )
        for r in rows
    ]


def _as_dict(value) -> dict:
    """`articles.metadata` is json; a driver may hand it back as text."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def select_candidates(
    session: Session,
    dataset_slug: str,
    batch: int,
    max_attempts: int,
    since: str | None = None,
) -> list[ArticleInput]:
    rows = session.execute(
        _CANDIDATE_SQL,
        {
            "dataset": dataset_slug,
            "batch": batch,
            "max_attempts": max_attempts,
            "since": since,
            "withheld_kinds": withheld_kinds(),
        },
    ).fetchall()
    return _rows_to_articles(rows)


def select_reprocess_candidates(
    session: Session,
    dataset_slug: str,
    batch: int,
    max_attempts: int,
) -> list[ArticleInput]:
    """Articles waiting to be enriched, ignoring the steady-state floor.

    Keyed on status. An article is reprocessed because something rewound
    it -- a review decision, a re-extraction that found the body a first
    attempt missed -- and never because a profile version rose.
    """
    rows = session.execute(
        _REPROCESS_SQL,
        {
            "dataset": dataset_slug,
            "batch": batch,
            "max_attempts": max_attempts,
            "withheld_kinds": withheld_kinds(),
        },
    ).fetchall()
    return _rows_to_articles(rows)


def select_by_ids(session: Session, ids: list[str], max_attempts: int) -> ListReport:
    """Backfill selection. Ids that are not candidates are reported with the
    predicate that excluded them, never silently dropped."""
    rejected: dict[str, str] = {}
    found = session.execute(
        text("""
            SELECT a.id, a.title, a.text, a.raw, a.metadata, a.status, a.wire_check_status,
                   a.enrichment_attempts,
                   d.slug AS dataset_slug, s.city AS publication_city,
           coalesce(nullif(s.metadata::json->>'state',''), d.metadata::json->>'default_state') AS publication_state,
                   cl.meta->'review_verdict'->>'kind' AS reviewed_kind,
                   cl.meta->'review_verdict'->>'decided_at' AS reviewed_at
            FROM articles a
            LEFT JOIN candidate_links cl ON cl.id = a.candidate_link_id
            LEFT JOIN dataset_sources ds ON ds.source_id = cl.source_id
            LEFT JOIN datasets d          ON d.id = ds.dataset_id
            LEFT JOIN sources s           ON s.id = cl.source_id
            WHERE a.id = ANY(:ids)
            """),
        {"ids": ids},
    ).fetchall()
    by_id = {r.id: r for r in found}

    candidates = []
    ended: dict[str, tuple[str, str]] = {}
    exhausted: list[ArticleInput] = []

    def article_input(row) -> ArticleInput:
        return ArticleInput(
            row.id,
            row.title or "",
            strip_premium_notice(row.text) or "",
            row.dataset_slug,
            row.publication_city,
            getattr(row, "publication_state", None),
            # This is the `--ids-file` path, which is the path
            # housekeeping runs and the ONLY path a released record
            # comes back through. Omit this and the gate never sees
            # the answer: the record is held, released by a
            # reviewer, and held again by the next run.
            answered=hold.answered_claims(_as_dict(getattr(row, "metadata", None))),
            ruled_a_story=hold.ruled_a_story(_as_dict(getattr(row, "metadata", None))),
            capture=row.raw,
            attempts=int(row.enrichment_attempts or 0),
        )

    for article_id in ids:
        row = by_id.get(article_id)
        if row is None:
            rejected[article_id] = "not found"
        elif row.status != "labeled":
            rejected[article_id] = f"status is {row.status!r}, not 'labeled'"
        elif row.wire_check_status not in ("complete", "local"):
            # Not final: the wire check is still the processor's to finish.
            rejected[article_id] = f"wire_check_status is {row.wire_check_status!r}"
        elif row.enrichment_attempts >= max_attempts and row.dataset_slug is not None:
            rejected[article_id] = f"attempts exhausted ({row.enrichment_attempts})"
            exhausted.append(article_input(row))
        elif row.enrichment_attempts >= max_attempts:
            rejected[article_id] = f"attempts exhausted ({row.enrichment_attempts})"
        elif row.dataset_slug is None:
            rejected[article_id] = "no dataset"
        elif not (row.text or "").strip():
            # AN EMPTY BODY IS NOT A VERDICT.
            #
            # The model reads `a.text`, the processed body. (The free paywall
            # pre-check alone reads `a.raw`, the capture its thresholds were
            # measured against.) An article whose `text` is empty is not
            # "not news"; there is simply nothing to read. Sent to the model anyway it comes back
            # `not_news`, no step runs, and the record is excluded for a
            # property of the row rather than anything about the story.
            #
            # 84 articles were in exactly that state on 2026-09-14, bodies
            # intact in `text` and `content` never written. 59 of one run's
            # 64 `not_news` refusals were these -- including a fatal crash in
            # Doolittle with 2,211 characters of story the gate never saw.
            #
            # Rejected by name here, where the reason is visible and costs
            # nothing, instead of being paid for and misread.
            rejected[article_id] = "no text to enrich (is the body only in `raw`?)"
            # Final for this stage: nothing the model is asked changes an
            # empty body. `no_story_text` is the status extraction already
            # writes for "the page held no story", and it takes the record
            # out of the owed set; a reviewer who knows the page has a story
            # sends it back with "Fetch again".
            ended[article_id] = (NO_TEXT, rejected[article_id])
        elif row.reviewed_kind in withheld_kinds() and not _decided_since(
            getattr(row, "metadata", None), row.reviewed_at
        ):
            # The backfill path takes an explicit id list, so this is the
            # one place a person can hand enrichment an article directly.
            # A reviewer has already said this kind is not enriched, and an
            # id list is not a reason to overrule them.
            rejected[article_id] = (
                f"a reviewer called this {row.reviewed_kind}, which is never enriched"
            )
            # The reviewer's ruling is the latest human word on this story,
            # so the story takes the status the ruling means -- the same
            # status the console's nightly reconcile writes for it (a column
            # is kept as an opinion). Waiting for that run left the story at
            # `labeled` with its rework row open, refused on every run in
            # between, and indefinitely where the reconcile reset the link
            # and skipped the story (2026-12-08, seven columns).
            ended[article_id] = (
                withheld_status(row.reviewed_kind),
                rejected[article_id],
            )
        else:
            # Enriched -- including a story with a withheld ruling that a
            # person answered LATER (a Restore in the extraction queue says
            # "this is a story, put it back"): the latest human decision
            # stands, as the reconcile's own `_answered_later` rule has it.
            candidates.append(article_input(row))
    return ListReport(
        candidates=candidates, rejected=rejected, ended=ended, exhausted=exhausted
    )


#: Where a story with an empty body ends: extraction's own status for "the
#: page held no story".
NO_TEXT = "no_story_text"


def withheld_status(kind: str) -> str:
    """The article status a reviewer's withheld kind means, from the contract.

    An unenriched kind lands in its own status (`column` in `opinion`, the
    one difference); an unfetched kind in its link status (`other` is not a
    story at all, so `not_article`). The same mapping the console's
    reconcile applies.
    """
    from lnic_contracts import discovery_verdict as verdict

    if kind in verdict.UNFETCHED_TYPES:
        return verdict.UNFETCHED_STATUS.get(kind, kind)
    return verdict.UNENRICHED_STATUS.get(kind, kind)


def _decided_since(metadata, verdict_at) -> bool:
    """Whether a person decided about this story after the discovery ruling.

    Each decision the console records on the story carries its time
    (`metadata.review_decided[*].at`, `lnic_contracts.review_note`); the
    ruling carries `decided_at`. Both are ISO-8601 UTC strings, so they
    compare as written. No time on the ruling means it cannot be shown to
    be older, and the ruling stands.
    """
    if not verdict_at:
        return False
    decided = _as_dict(metadata).get("review_decided") or {}
    return any(
        isinstance(entry, dict) and str(entry.get("at") or "") > str(verdict_at)
        for entry in decided.values()
    )


def end_refused(session: Session, ended: dict[str, tuple[str, str]]) -> int:
    """Write the status each final refusal means, and say why on the row.

    Only a story still at `labeled` is moved: anything else changed since it
    was read, and is not this run's to overwrite. The reason is kept on the
    article (`metadata.enrichment_refused`) with the status it left, so the
    move can be read back and undone. Commits.
    """
    moved = 0
    when = datetime.now(timezone.utc).isoformat()
    for article_id, (status, reason) in ended.items():
        note = json.dumps(
            {"from": "labeled", "to": status, "reason": reason, "at": when}
        )
        result = session.execute(
            text(
                "UPDATE articles SET status = :status, metadata = CAST("
                "COALESCE(CAST(metadata AS jsonb), '{}'::jsonb) "
                "|| jsonb_build_object('enrichment_refused', CAST(:note AS jsonb)) "
                "AS json) WHERE id = :id AND status = 'labeled'"
            ),
            {"status": status, "note": note, "id": article_id},
        )
        # `rowcount` is on the CursorResult an UPDATE returns, not on the
        # `Result` the session's signature promises (restore_points.py).
        moved += getattr(result, "rowcount", 0) or 0
    session.commit()
    return moved


# ---- writes -----------------------------------------------------------------


def _call_recorder(session):
    """The external-call telemetry writer for this session's database.

    It writes on its OWN connection rather than joining the caller's
    transaction. An enrichment that rolls back must not also erase the
    record that it called somebody else's service -- the call happened,
    and a rolled-back row would make an outage invisible precisely when
    it caused the rollback.
    """
    import logging

    try:
        from src.telemetry.external_calls import ExternalCallRecorder

        return ExternalCallRecorder(session.get_bind())
    except Exception:
        logging.getLogger(__name__).exception(
            "Could not build the external-call recorder"
        )
        return None


def _geoid_for(places_payload: dict, point, *, call_recorder=None, subject_id=None):
    """Run the FIPS ladder from the extracted components (§ fips.py)."""
    point_norm = norm(point[0]) if point else None
    state = county = street = street_city = None
    states, counties = {}, {}
    for location in places_payload.get("locations") or []:
        components = (location.get("location") or {}).get("components") or {}
        loc_state = components.get("state")
        if isinstance(loc_state, dict):
            loc_state = loc_state.get("abbr") or loc_state.get("name")
        city = components.get("city")
        if loc_state:
            states[loc_state] = states.get(loc_state, 0) + 1
        if components.get("county"):
            counties[components["county"]] = counties.get(components["county"], 0) + 1
        matches_point = bool(point_norm and city and norm(city) == point_norm)
        if matches_point:
            if loc_state:
                state = loc_state
            if components.get("county"):
                county = components["county"]
        address = (components.get("address") or "").strip()
        if address and street is None and (matches_point or not point_norm):
            street, street_city = address, city
    if state is None and states:
        state = max(states, key=lambda k: states[k])
    if county is None and counties:
        county = max(counties, key=lambda k: counties[k])
    return resolve_geoid(
        point_city=point[0] if point else None,
        state=state,
        county=county,
        street_address=street,
        address_city=street_city,
        census_lookup=True,
        # The Census geocoder is a third party, and its failures used to
        # be swallowed by a bare `except` with no log and no counter: an
        # outage there looked exactly like a run of hard addresses.
        call_recorder=call_recorder,
        subject_id=subject_id,
    )


def apply_manual_geography(session, dataset=None, since=None, dry_run=False) -> dict:
    """Put what a person contributed into `article_geoids`, so it reaches
    BigQuery.

    THE MERGE IN `persist_outcome` CANNOT REACH THESE ARTICLES. It is the
    only other caller of `manual_geoids()`, and the only route to it is
    `select_by_ids`, which rejects anything whose `status != 'labeled'`.
    Of the 1,266 March articles the review queue offers, ZERO are
    'labeled' -- 850 enrichment_skipped, 157 not_article, 150 enriched,
    65 cleaned, 44 other -- because the queue exists precisely for
    articles enrichment has already finished with. A contribution had
    nowhere to go.

    `article_geoids` is what BigQuery reads: the scheduled query "Sync
    Article Geoids from Cloud SQL" is `SELECT * FROM article_geoids`,
    daily at 07:00 UTC, with no filter of its own. So a row here is a row
    in BigQuery the next morning.

    ADDITIVE, never the DELETE-and-rewrite `persist_outcome` does. This
    runs outside enrichment and must not touch what enrichment wrote:
    `ON CONFLICT DO NOTHING` means re-running it is free, and a later
    re-enrichment rebuilds the same rows from the same source table
    rather than fighting with these.
    """
    # A PLACE TAKEN BACK LEAVES THE MAP (user, 2026-12-07). Datadesk can now
    # revert a manual place (a misclick set Grandview on a Greenview story);
    # its `human` row here, copied in by an earlier run, stayed -- primary,
    # and in BigQuery the next morning. A human row is a copy of a row in
    # `article_places_manual`; one whose source row is gone is removed,
    # first, so a place set in its stead can be the primary.
    removed = 0
    if not dry_run:
        removed = session.execute(_ORPHANED_HUMAN_GEOIDS).rowcount or 0

    where, params = ["m.geoid IS NOT NULL"], {}
    if dataset:
        where.append("d.slug = :dataset")
        params["dataset"] = dataset
    if since:
        where.append("a.publish_date >= :since")
        params["since"] = since

    rows = session.execute(
        text(f"""
            SELECT m.article_id, m.geoid, m.geoid_level, m.is_point,
                   EXISTS (
                       SELECT 1 FROM article_geoids g
                       WHERE g.article_id = m.article_id AND g.is_primary
                   ) AS already_primary
            FROM article_places_manual m
            JOIN articles a ON a.id = m.article_id
            LEFT JOIN candidate_links cl ON cl.id = a.candidate_link_id
            LEFT JOIN dataset_sources ds ON ds.source_id = cl.source_id
            LEFT JOIN datasets d ON d.id = ds.dataset_id
            WHERE {" AND ".join(where)}
            """),
        params,
    ).fetchall()

    written = 0
    for row in rows:
        if dry_run:
            continue
        # A human centre is primary only where nothing else claims to be,
        # which is the rule `persist_outcome` uses (`is_point and geoid is
        # None`). Two primaries for one article is a contradiction rather
        # than a disagreement worth keeping.
        primary = bool(row.is_point) and not row.already_primary
        result = session.execute(
            text(
                "INSERT INTO article_geoids "
                "(article_id, geoid, geoid_level, is_primary, source) "
                "VALUES (:a, :g, :l, :p, 'human') ON CONFLICT DO NOTHING"
            ),
            {
                "a": row.article_id,
                "g": row.geoid,
                "l": row.geoid_level,
                "p": primary,
            },
        )
        written += result.rowcount or 0
    if not dry_run:
        session.commit()
    return {
        "contributions": len(rows),
        "articles": len({r.article_id for r in rows}),
        "written": written,
        "removed": removed,
    }


_ORPHANED_HUMAN_GEOIDS = text("""
    DELETE FROM article_geoids g
     WHERE g.source = 'human'
       AND NOT EXISTS (
           SELECT 1 FROM article_places_manual m
            WHERE m.article_id = g.article_id AND m.geoid = g.geoid
       )
""")


def articles_owed_enrichment(session) -> list[str]:
    """Flagged articles that are ready to enrich -- `src.pipeline.rework`.

    Ready means `labeled`, which is what enrichment selects. An article
    reaches this set without anything writing a row for it: the flag is
    inherited from the article's own row or from the link a decision
    rewound, so a link fetched and classified earlier in the same run is
    enriched later in it.
    """
    from src.pipeline.rework import articles_in

    return articles_in(session, ["labeled"])


def settle_enrichment_rework(session, article_ids=None) -> int:
    """Close the rows of records with nothing left owing.

    Judged on the status: an article whose enrichment failed is still
    `labeled`, still owes the work, and tomorrow's run finds it. One that
    reached `enriched` or `enrichment_skipped` is in the export and is
    closed with that status as its outcome.
    """
    from src.pipeline.rework import settle

    return settle(session)


def manual_geoids(session, article_id) -> list[tuple[str, str, bool]]:
    """(geoid, level, is_point) a person contributed for this article.

    Read on every persist rather than trusted to survive one: the geoid
    set is DELETEd and rewritten each run, so a human row kept only there
    would be destroyed by the next re-enrichment -- including one that
    produced worse geography than the person did.

    See docs/MANUAL_GEOGRAPHY.md.
    """
    rows = session.execute(
        text(
            "SELECT geoid, geoid_level, is_point FROM article_places_manual "
            "WHERE article_id = :id AND geoid IS NOT NULL"
        ),
        {"id": article_id},
    ).fetchall()
    return [(r[0], r[1] or "place", bool(r[2])) for r in rows]


def build_story_geoids(
    point_geoid,  # GeoidResult | None
    place_rows: list[tuple[str | None, str | None]],  # (geoid, level) per mention
    scope_category: str | None,
    state_code: str | None,
    point_place_name: str | None = None,
    place_row_names: list[str | None] | None = None,
    venue_counties: VenueCounties | None = None,
) -> list[tuple[str, str, bool, str]]:
    """The distinct story-to-FIPS set: (geoid, level, is_primary, source).

    News geography is one-to-many. The point (when resolved) is primary;
    every distinct mention GEOID joins the set; a statewide story contributes
    its state code. Order: primary first, then mentions by first appearance.

    One rung per location (decided 2026-08-21): the Census hierarchy is
    already declared by the codes themselves, so ancestors of a more specific
    code are dropped. Only genuine prefix relations apply — state prefixes
    everything, county prefixes tract/block. Place codes do NOT nest by
    prefix, so a place is dropped only when the point resolved below place
    level at that same named place.
    """
    out: list[tuple[str, str, bool, str]] = []
    seen: set[str] = set()
    names = place_row_names or [None] * len(place_rows)
    if point_geoid is not None:
        out.append((point_geoid.geoid, point_geoid.level, True, "point"))
        seen.add(point_geoid.geoid)
    for (geoid, level), name in zip(place_rows, names, strict=False):
        if not geoid or geoid in seen:
            continue
        lvl = level or "place"
        if (
            point_geoid is not None
            and point_geoid.level in ("tract", "block")
            and lvl == "place"
            and point_place_name
            and name
            and norm(name) == norm(point_place_name)
        ):
            continue  # same place, point already carries the lower rung
        out.append((geoid, lvl, False, "mention"))
        seen.add(geoid)
    if scope_category == "statewide" and state_code and state_code not in seen:
        out.append(
            (state_code, "state", point_geoid is None and not out, "scope_state")
        )
        seen.add(state_code)
    # Drop hierarchy ancestors: a state code when anything longer shares its
    # 2-digit prefix; a county code when a tract/block carries its 5 digits.
    specific = [g for g, _, _, _ in out]
    kept = []
    for g, lvl, primary, src in out:
        if lvl == "state" and any(o != g and o.startswith(g) for o in specific):
            continue
        if lvl == "county" and any(
            len(o) in (11, 15) and o.startswith(g) for o in specific
        ):
            continue
        kept.append((g, lvl, primary, src))

    # THE COUNTY A PLACE SITS IN.
    #
    # Every other rung of the ladder can be read off the code: state
    # prefixes county, county prefixes tract and block. A place cannot --
    # 2942182 says state 29 and place 42182 and nothing about the county
    # -- so a story that mentioned a town contributed no county at all,
    # and a question as ordinary as "which counties does this story
    # touch" could not be answered from the set.
    #
    # Rolled up here rather than at read time, because the crawler is
    # where the codes are minted and every consumer -- datadesk, the
    # BigQuery export, the CIN work -- should get the same answer rather
    # than each carrying the crosswalk and making the call again.
    #
    # `source` is what keeps this honest: a rolled-up county was never
    # mentioned, and `county_rollup` says so. See `fips.county_of_place`
    # for the multi-county rule.
    #
    # A venue the story names in a place that spans counties is placed in
    # its own county (`reground.rollup_counties`).
    have = {g for g, _, _, _ in kept}
    for g, lvl, _primary, _src in list(kept):
        if lvl != "place":
            continue
        for county in rollup_counties(g, venue_counties):
            if county in have:
                continue
            # The same ancestor rule the rest of the set obeys: a county is
            # redundant where a tract or block already carries its digits.
            if any(len(o) in (11, 15) and o.startswith(county) for o in have):
                continue
            kept.append((county, "county", False, "county_rollup"))
            have.add(county)
    return kept


# THE COUNTY OF A VENUE IN A TOWN THAT SPANS COUNTIES.
#
# A mention stored as "Park Hill High School, Kansas City, MO" resolves to
# the place, Kansas City, and a place carries no county: the rollup gave it
# Kansas City's primary county, Jackson. The gazetteer knows the school is
# in Platte. 256 Missouri mentions in 236 stories named such a venue
# (2026-12-26), 169 of them in Kansas City.
#
# Only for a place spanning two or more counties -- in one county there is
# nothing to choose -- and only where every gazetteer feature of that name
# in that place sits in the same county. A county code outside the place's
# state is a gazetteer defect (512 Missouri rows carried "00051"-style
# codes), not an answer.
_VENUE_FEATURES = text("""
    SELECT DISTINCT name_norm, place_geoid, county_geoid
      FROM gazetteer_features
     WHERE place_geoid IN :places
       AND name_norm IN :names
       AND county_geoid IS NOT NULL
""").bindparams(bindparam("places", expanding=True), bindparam("names", expanding=True))


def location_full(location: dict) -> str | None:
    """A places-step location's full name: "venue, town, state"."""
    return (location.get("location") or {}).get("full")


def venue_name(full_name: str | None) -> str | None:
    """The venue a stored mention names: the part before its town, where
    the mention is "venue, town, state". None for a bare "town, state"."""
    parts = [p.strip() for p in (full_name or "").split(",")]
    return parts[0] if len(parts) >= 3 and parts[0] else None


def venue_counties_for(
    session: Session, mentions: list[tuple[str, str | None, str | None]]
) -> dict[str, VenueCounties]:
    """{key: {place: counties}} for (key, full name, place GEOID) mentions."""
    from src.utils.gazetteer_names import normalize_name

    wanted: list[tuple[str, str, str]] = []
    for key, full_name, place in mentions:
        if not place:
            continue
        hit = county_of_place(place)
        venue = venue_name(full_name)
        if hit is None or hit[1] < 2 or venue is None:
            continue
        wanted.append((key, normalize_name(venue), place))
    if not wanted:
        return {}
    found: dict[tuple[str, str], set[str]] = {}
    places = sorted({p for _k, _n, p in wanted})
    names = sorted({n for _k, n, _p in wanted})
    for start in range(0, len(names), 1000):
        rows = session.execute(
            _VENUE_FEATURES, {"places": places, "names": names[start : start + 1000]}
        )
        for name, place, county in rows:
            if county and len(county) == 5 and county[:2] == place[:2]:
                found.setdefault((name, place), set()).add(county)
    out: dict[str, VenueCounties] = {}
    for key, name, place in wanted:
        counties = found.get((name, place))
        if counties and len(counties) == 1:
            out.setdefault(key, {}).setdefault(place, set()).update(counties)
    return out


#: Cleared together when a point turns out to be unsupported; leaving any
#: one of them set would leave a dot on the map with nothing behind it.
_POINT_COLUMNS = (
    "point_place",
    "point_geoid",
    "point_geoid_level",
    "point_lat",
    "point_lon",
    "point_method",
    "point_gnis",
    "point_zcta",
)

_CANDIDATES = """
    SELECT a.id, COALESCE(a.text, a.raw, ''), a.title, s.city
      FROM article_enrichment e
      JOIN articles a ON a.id = e.article_id
      LEFT JOIN candidate_links cl ON cl.id = a.candidate_link_id
      LEFT JOIN sources s ON s.id = cl.source_id
     WHERE EXISTS (SELECT 1 FROM article_geoids g WHERE g.article_id = a.id)
"""

_DROP = text(
    "DELETE FROM article_geoids WHERE article_id = :id "
    "AND source <> 'human' AND geoid IN :codes"
).bindparams(bindparam("codes", expanding=True))


_POINT_SUPPORT_ROWS = text("""
    SELECT e.article_id, e.point_place,
           COALESCE(a.text, a.raw, ''), a.title, s.city
      FROM article_enrichment e
      JOIN articles a ON a.id = e.article_id
      LEFT JOIN candidate_links cl ON cl.id = a.candidate_link_id
      LEFT JOIN sources s ON s.id = cl.source_id
     WHERE e.point_place IS NOT NULL
       AND e.point_geoid_level IN ('place', 'county')
""")

_STORE_POINT_SUPPORT = text(
    "UPDATE article_enrichment SET point_support = :support WHERE article_id = :id"
)


def backfill_point_support(
    session: Session, *, dry_run: bool = True, on_batch=None
) -> dict[str, int]:
    """Record why each existing point survived the gate.

    New rows get this from `persist_outcome`. The corpus predates the
    column, and the reason cannot be recovered later: it is computed
    against the article text, and datadesk -- where review happens --
    has no access to the gate.

    State-level points are skipped. `name_for('29')` is "MO", which no
    story prints, so a state rung is exempt from grounding entirely and
    has no support to record.
    """
    rows = session.execute(_POINT_SUPPORT_ROWS).all()
    counts = {"read": len(rows), "named": 0, "institution": 0, "unsupported": 0}
    if not rows:
        return counts

    ids = [row[0] for row in rows]
    cities: dict[str, list[str]] = {article_id: [] for article_id in ids}
    for start in range(0, len(ids), 1000):
        chunk = ids[start : start + 1000]
        for article_id, city in session.execute(
            text(
                "SELECT DISTINCT ae.article_id, np.place_name "
                "FROM article_entities ae "
                "JOIN articles a ON a.id = ae.article_id "
                "JOIN candidate_links cl ON cl.id = a.candidate_link_id "
                "JOIN source_gazetteer_scope sc ON sc.source_id = cl.source_id "
                "JOIN gazetteer_name_places np "
                "  ON np.state = sc.state AND np.name_norm = ae.entity_norm "
                "WHERE ae.article_id IN :ids "
                "  AND np.place_count = 1 AND np.place_name IS NOT NULL"
            ).bindparams(bindparam("ids", expanding=True)),
            {"ids": chunk},
        ):
            cities[article_id].append(city)

    for index, (article_id, place, content, title, city) in enumerate(rows, start=1):
        support = support_for(
            place,
            content=content,
            title=title,
            publication_city=city,
            institution_places=cities.get(article_id),
        )
        counts[support or "unsupported"] += 1
        if not dry_run:
            session.execute(
                _STORE_POINT_SUPPORT, {"id": article_id, "support": support}
            )
            if index % 500 == 0:
                session.commit()
                if on_batch:
                    on_batch(index, counts)
    if not dry_run:
        session.commit()
    return counts


def reground_stored(
    session: Session,
    *,
    dataset: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int | None = None,
    dry_run: bool = True,
    on_batch=None,
) -> dict[str, int]:
    """Re-check stored geography against each article and remove what the
    article does not support. See `reground` for the rules.

    Returns counts. With `dry_run` nothing is written, which is the only
    honest way to approve a change to the authoritative March corpus
    before making it.
    """
    where, params = [], {}
    if dataset:
        where.append("e.dataset_id = (SELECT id FROM datasets WHERE slug = :slug)")
        params["slug"] = dataset
    if since:
        where.append("a.publish_date >= :since")
        params["since"] = since
    if until:
        where.append("a.publish_date < :until")
        params["until"] = until
    sql = _CANDIDATES + ("".join(f" AND {clause}" for clause in where))
    sql += " ORDER BY a.id"
    if limit:
        sql += f" LIMIT {int(limit)}"

    articles = session.execute(text(sql), params).all()
    counts = {
        "articles": len(articles),
        "articles_changed": 0,
        "places_dropped": 0,
        "counties_dropped": 0,
        "points_cleared": 0,
        "unverifiable": 0,
    }
    if not articles:
        return counts

    ids = [row[0] for row in articles]
    rows_by_article: dict[str, list] = {article_id: [] for article_id in ids}
    # The institutions each article names, as cities. Fetched in bulk
    # rather than per article: the join is over 2.9M entity rows and
    # 558k gazetteer rows, and one query per article is 14,000 of them.
    cities_by_article: dict[str, list[str]] = {article_id: [] for article_id in ids}
    venues_by_article: dict[str, VenueCounties] = {}
    for chunk_start in range(0, len(ids), 1000):
        chunk = ids[chunk_start : chunk_start + 1000]
        for article_id, geoid, level, primary, source in session.execute(
            text(
                "SELECT article_id, geoid, geoid_level, is_primary, source "
                "FROM article_geoids WHERE article_id IN :ids"
            ).bindparams(bindparam("ids", expanding=True)),
            {"ids": chunk},
        ):
            rows_by_article[article_id].append((geoid, level, primary, source))
        for article_id, city in session.execute(
            text(
                "SELECT DISTINCT ae.article_id, np.place_name "
                "FROM article_entities ae "
                "JOIN articles a ON a.id = ae.article_id "
                "JOIN candidate_links cl ON cl.id = a.candidate_link_id "
                "JOIN source_gazetteer_scope sc ON sc.source_id = cl.source_id "
                "JOIN gazetteer_name_places np "
                "  ON np.state = sc.state AND np.name_norm = ae.entity_norm "
                "WHERE ae.article_id IN :ids "
                "  AND np.place_count = 1 "
                "  AND np.place_name IS NOT NULL"
            ).bindparams(bindparam("ids", expanding=True)),
            {"ids": chunk},
        ):
            cities_by_article[article_id].append(city)
        # Venues in towns that span counties (`venue_counties_for`), so the
        # rebuilt rollup places them where the write path would.
        mentions: list[tuple[str, str | None, str | None]] = [
            (row[0], row[1], row[2])
            for row in session.execute(
                text(
                    "SELECT article_id, full_name, geoid FROM article_places "
                    "WHERE article_id IN :ids AND geoid_level = 'place'"
                ).bindparams(bindparam("ids", expanding=True)),
                {"ids": chunk},
            )
        ]
        venues_by_article.update(venue_counties_for(session, mentions))

    for index, (article_id, content, title, city) in enumerate(articles, start=1):
        stored = rows_by_article.get(article_id) or []
        if not stored:
            continue
        verdict = regrounded(
            stored,
            content=content,
            title=title,
            publication_city=city,
            institution_places=cities_by_article.get(article_id),
            venue_counties=venues_by_article.get(article_id),
        )
        counts["unverifiable"] += len(verdict.unverifiable)
        if not verdict.dropped:
            continue
        counts["articles_changed"] += 1
        counts["points_cleared"] += 1 if verdict.point_cleared else 0
        for _geoid, level, _primary, source in verdict.dropped:
            key = "counties_dropped" if source == "county_rollup" else "places_dropped"
            counts[key] += 1
        if dry_run:
            continue

        session.execute(
            _DROP, {"id": article_id, "codes": [g for g, _l, _p, _s in verdict.dropped]}
        )
        for geoid, level, primary, source in verdict.kept:
            session.execute(
                text(
                    "INSERT INTO article_geoids "
                    "(article_id, geoid, geoid_level, is_primary, source) "
                    "VALUES (:a, :g, :l, :p, :s) ON CONFLICT DO NOTHING"
                ),
                {"a": article_id, "g": geoid, "l": level, "p": primary, "s": source},
            )
        assignments = ["geoids = :geoids"]
        update = {"id": article_id, "geoids": json.dumps(verdict.mention_codes)}
        if verdict.point_cleared:
            assignments += [f"{column} = NULL" for column in _POINT_COLUMNS]
            assignments.append("geo_skip_reason = :reason")
            update["reason"] = "point_ungrounded"
        session.execute(
            text(
                f"UPDATE article_enrichment SET {', '.join(assignments)} "
                "WHERE article_id = :id"
            ),
            update,
        )
        if index % 500 == 0:
            session.commit()
            if on_batch:
                on_batch(index, counts)
    if not dry_run:
        session.commit()
    return counts


def recount_rollups(
    session: Session,
    *,
    dataset: str,
    since: str | None = None,
    until: str | None = None,
    limit: int | None = None,
    dry_run: bool = True,
) -> dict[str, int]:
    """Recompute each stored story's rolled-up counties, and only those.

    For a change to the rollup rule -- a venue in a town spanning counties
    now takes its own county -- applied to stories already enriched. It is
    not `reground_stored`: that re-decides every stored place against the
    current grounding rules, and on the March Missouri corpus (2026-12-26)
    would have removed 492 points, most of a 15-story sample wrongly. This
    re-decides nothing; it moves counties. See `reground.recounted_rollups`.
    """
    where = ["e.dataset_id = (SELECT id FROM datasets WHERE slug = :slug)"]
    params: dict = {"slug": dataset}
    if since:
        where.append("a.publish_date >= :since")
        params["since"] = since
    if until:
        where.append("a.publish_date < :until")
        params["until"] = until
    sql = _CANDIDATES + "".join(f" AND {clause}" for clause in where) + " ORDER BY a.id"
    if limit:
        sql += f" LIMIT {int(limit)}"
    ids = [row[0] for row in session.execute(text(sql), params).all()]
    counts = {"articles": len(ids), "articles_changed": 0, "dropped": 0, "added": 0}

    for start in range(0, len(ids), 1000):
        chunk = ids[start : start + 1000]
        rows_by_article: dict[str, list] = {i: [] for i in chunk}
        for article_id, geoid, level, primary, source in session.execute(
            text(
                "SELECT article_id, geoid, geoid_level, is_primary, source "
                "FROM article_geoids WHERE article_id IN :ids"
            ).bindparams(bindparam("ids", expanding=True)),
            {"ids": chunk},
        ):
            rows_by_article[article_id].append((geoid, level, primary, source))
        mentions: list[tuple[str, str | None, str | None]] = [
            (row[0], row[1], row[2])
            for row in session.execute(
                text(
                    "SELECT article_id, full_name, geoid FROM article_places "
                    "WHERE article_id IN :ids AND geoid_level = 'place'"
                ).bindparams(bindparam("ids", expanding=True)),
                {"ids": chunk},
            )
        ]
        venues = venue_counties_for(session, mentions)
        for article_id in chunk:
            rows = rows_by_article[article_id]
            change = recounted_rollups(rows, venues.get(article_id))
            if not change.changed:
                continue
            counts["articles_changed"] += 1
            counts["dropped"] += len(change.dropped)
            counts["added"] += len(change.added)
            if dry_run:
                continue
            if change.dropped:
                session.execute(
                    text(
                        "DELETE FROM article_geoids WHERE article_id = :id "
                        "AND source = 'county_rollup' AND geoid IN :codes"
                    ).bindparams(bindparam("codes", expanding=True)),
                    {"id": article_id, "codes": [r[0] for r in change.dropped]},
                )
            for geoid, level, primary, source in change.added:
                session.execute(
                    text(
                        "INSERT INTO article_geoids "
                        "(article_id, geoid, geoid_level, is_primary, source) "
                        "VALUES (:a, :g, :l, :p, :s) ON CONFLICT DO NOTHING"
                    ),
                    {
                        "a": article_id,
                        "g": geoid,
                        "l": level,
                        "p": primary,
                        "s": source,
                    },
                )
            # The flat column carries every non-primary code (2026-08-21).
            gone = {r[0] for r in change.dropped}
            flat: list[str] = []
            for geoid, _l, primary, _s in [*rows, *change.added]:
                if not primary and geoid not in gone and geoid not in flat:
                    flat.append(geoid)
            session.execute(
                text(
                    "UPDATE article_enrichment SET geoids = :g WHERE article_id = :id"
                ),
                {"id": article_id, "g": json.dumps(flat)},
            )
        if not dry_run:
            session.commit()
    return counts


def _confidence(meta: dict) -> float | None:
    value = meta.get("confidence")
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


#: The institutions an article names, as the cities they sit in. Read
#: from entity extraction's own output joined to the gazetteer -- the
#: model's induction from a school or a hospital is evidence, and
#: refusing it deleted 70 correct points in the first backfill.
#: The institutions an article names, as the Census places they sit in.
#:
#: THREE THINGS CHANGED HERE, all from docs/STATEWIDE_GAZETTEER.md §8.
#:
#: It no longer filters on `entity_label`. That is spaCy's statistical
#: guess, and across 2.9M rows en_core_web_sm files `Columbia` as ORG
#: 3,047 times, `story` as ORG 2,999, `REWRITTEN` as ORG 1,726 and `Mo.`
#: as GPE 19,206. Filtering on the unreliable field is weak protection.
#:
#: It no longer reads the per-source gazetteer. Every row there sits
#: within 22.2 miles of one publisher, so a match resolved near that
#: publisher whatever the story said -- chain evidence laundering the
#: publisher-city bias this gate exists to stop.
#:
#: And it requires `place_count = 1`. A name occurring in more than one
#: Census place locates nothing: walmart supercenter occurs in 149,
#: pizza hut in 140, aldi in 72. That rule retires the chain problem with
#: no brand list to maintain, and it is why the label filter is not
#: needed -- "Cracker Barrel" fails on ambiguity rather than on its type.
#:
#: Scoped to the states the source actually reaches, so a Washington
#: publisher never reads Missouri's gazetteer.
_INSTITUTION_CITIES = text("""
    SELECT DISTINCT np.place_name
      FROM article_entities ae
      JOIN articles a ON a.id = ae.article_id
      JOIN candidate_links cl ON cl.id = a.candidate_link_id
      JOIN source_gazetteer_scope sc ON sc.source_id = cl.source_id
      JOIN gazetteer_name_places np
        ON np.state = sc.state AND np.name_norm = ae.entity_norm
     WHERE ae.article_id = :id
       AND np.place_count = 1
       AND np.place_name IS NOT NULL
""")


def story_state(
    places_payload: dict | None, publication_state: str | None
) -> str | None:
    """The state a statewide story is about: the state the most of its places
    are in. A Kansas City station's story on a Kansas bill names Topeka and
    Kansas; recording the publication's state filed it under Missouri. The
    publication's state is used only on a tie or when no place carries one."""
    from collections import Counter

    from src.enrichment.fips import _usps

    counts: Counter[str] = Counter()
    for location in (places_payload or {}).get("locations") or []:
        components = (location.get("location") or {}).get("components") or {}
        state = components.get("state")
        if isinstance(state, dict):
            state = state.get("abbr") or state.get("name")
        usps = _usps(state)
        if usps and state_geoid(usps) is not None:
            counts[usps] += 1
    home = _usps(publication_state)
    if not counts:
        return home or publication_state
    top = max(counts.values())
    leaders = [s for s, n in counts.items() if n == top]
    return home if home in leaders else leaders[0]


def settlement_county(
    session: Session, article: ArticleInput, name: str | None, state: str | None
) -> GeoidResult | None:
    """The county of an unincorporated settlement the story names.

    Greenview is no Census place, so a story set there resolved to nothing:
    `place_geoid` has no row for it. Missouri has two (a Camden County
    village, a Pulaski County hamlet). One county is the answer; two or
    more, and the answer is the one county the story itself names -- in
    its reporting, by the same test as every other claim (user,
    2026-12-07: "resolve Greenview when the county is named"). None
    named, or more than one, is no answer.
    """
    from src.pipeline.statewide_gazetteer import settlement_counties

    # No session is the ladder run as a pure function (tests, a dry check):
    # the settlements are in the database, so there is no answer to give.
    if session is None or not name or not state:
        return None
    counties = settlement_counties(session, name, state)
    if len(counties) > 1:
        counties = [
            c
            for c in counties
            if grounded(
                _county_label(c),
                content=article.content,
                title=article.title,
                publication_city=article.publication_city,
            )
        ]
    if len(counties) != 1:
        return None
    return county_geoid(_county_label(counties[0]) or "", state)


def _county_label(geoid: str) -> str | None:
    """`29029` -> "Camden County"."""
    full = name_for(geoid)
    return full.rsplit(",", 1)[0].strip() if full else None


def institution_places(session: Session, article_id: str) -> list[str]:
    """Cities of the institutions this article names."""
    return [row[0] for row in session.execute(_INSTITUTION_CITIES, {"id": article_id})]


def _says(
    article: ArticleInput, name: str | None, places: list[str] | None = None
) -> bool:
    """Does this article's own reporting get you to this place?

    The one reading of `grounding.grounded` on the write path, so the
    point claim and the mention set cannot drift apart on what counts.
    """
    return grounded(
        name,
        content=article.content,
        title=article.title,
        publication_city=article.publication_city,
        institution_places=places,
    )


def story_point(
    session: Session,
    article: ArticleInput,
    scope_category: str | None,
    places_payload: dict | None,
    focus_payload: dict | None,
    named_places: list[str],
):
    """A story's central point and why it has none: (point, geoid, skip reason).

    Shared by enrichment and `rescope`, so a scope answered again is placed
    by exactly the rules that placed it the first time.
    """
    point = None
    geoid = None
    if places_payload:
        # A point is resolved at point scope, and for a regional story that
        # names one specific venue (below). Any other regional story keeps
        # its places rows (each with a per-place GEOID) and no story-level
        # point.
        #
        # A COUNTY EVENT HELD AT ONE ADDRESS HAS A LOCATION (2026-12-06).
        #
        # "100th annual Audrain County Soils and Crop Conference set for
        # March 2" opens: "...will be held ... at the top floor of the Hart
        # Career Center at 905 Wade St., Mexico." The scope is regional --
        # the conference is the county's -- and the 2026-08-21 rule gave
        # every regional story no point, so the venue was extracted,
        # stored, and not used. The scope label is unchanged; the story is
        # placed at the venue's town, by the same gazetteer and the same
        # "the article says so" test as any other point. A venue with no
        # town falls to its county.
        if scope_category == "regional":
            venue = single_venue(places_payload)
            if venue is not None:
                v_state = venue.get("state")
                if isinstance(v_state, dict):
                    v_state = v_state.get("abbr") or v_state.get("name")
                v_state = v_state or article.publication_state
                v_city = (venue.get("city") or "").strip()
                v_county = (venue.get("county") or "").strip()
                if v_city and v_state and _says(article, v_city, named_places):
                    hit = place_geoid(v_city, v_state) or settlement_county(
                        session, article, v_city, v_state
                    )
                    if hit is not None and hit.level != "state":
                        point = (v_city, "single_venue")
                        geoid = hit
                if (
                    geoid is None
                    and v_county
                    and v_state
                    and _says(article, v_county, named_places)
                ):
                    hit = county_geoid(v_county, v_state)
                    if hit is not None:
                        point = (v_county, "single_venue_county")
                        geoid = hit
        if scope_category in POINT_SCOPES:
            # The claim chain (decided 2026-08-21): the model's central-
            # geography designation first, the name-match heuristic second,
            # the publication place (below) last. point_method records which
            # rung made the claim.
            focus = focus_payload or {}
            central = focus.get("central") or {}
            # A CLAIM THE ARTICLE DOES NOT SUPPORT IS NOT MADE (2026-09-15).
            #
            # Measured over 20,521 rows, 9.7% of points named a place the
            # article never names in reporting -- 7.5% absent from body
            # and title alike, 2.2% present only in the publisher's own
            # dateline. The ladder then carried each one up to a county,
            # which is how a Mexico graduation story and a Rolla arrest
            # came to be filed under Boone.
            if central.get("city") and _says(article, central["city"], named_places):
                c_state = central.get("state") or article.publication_state
                hit = place_geoid(central["city"], c_state) if c_state else None
                if hit is None and c_state:
                    hit = county_geoid(central["city"], c_state)
                if hit is None and c_state:
                    hit = settlement_county(session, article, central["city"], c_state)
                if hit is not None and hit.level != "state":
                    point = (central["city"], "focus_model")
                    geoid = hit
            # A COUNTY-ONLY CENTRE (focus-v2).
            #
            # v1 could only answer with a city, so a story centred on a
            # county reached for the county seat: "Jackson County
            # Detention Center" came back as Kansas City, and 24.1% of
            # fabricated points were that shape. v2 gives the county and
            # leaves the city empty. Dropping that answer here would
            # throw away the fix and leave those stories with no
            # geography at all.
            if geoid is None and central.get("county"):
                c_state = central.get("state") or article.publication_state
                if c_state and _says(article, central["county"], named_places):
                    hit = county_geoid(central["county"], c_state)
                    if hit is not None:
                        point = (central["county"], "focus_model_county")
                        geoid = hit
            if geoid is None:
                point = resolve_point(places_payload, article.publication_city)
                if point and not _says(article, point[0], named_places):
                    point = None
                geoid = _geoid_for(
                    places_payload,
                    point,
                    call_recorder=_call_recorder(session),
                    subject_id=article.id,
                )
                # A point-scope story must never take the ladder's state rung —
                # that rung exists for statewide scope. A state-level result
                # here means the point city missed the gazetteer (e.g.
                # "Webster" for Webster Groves): treat as unresolved so the
                # publication-place fallback below applies instead of coding
                # the whole state.
                if geoid is not None and geoid.level == "state":
                    geoid = None
                    point = None
    # Story-level fallbacks (decided 2026-08-21). regional gets NO fallback
    # code: its geography is the per-place GEOIDs on its mentions — a state
    # championship matters to the two teams' cities, not to the state. (A
    # regional story naming one addressed venue was placed above.)
    # statewide keeps the state code (legislation genuinely is statewide).
    # Unresolved city/neighborhood stories take the publication's own city as
    # an assumed place. national/international/other stay null.
    geo_skip_reason = None
    if geoid is None:
        category = scope_category
        if category == "statewide":
            state = story_state(places_payload, article.publication_state)
            geoid = state_geoid(state) if state else None
        elif (
            category in POINT_SCOPES
            and article.publication_city
            and article.publication_state
        ):
            geoid = place_geoid(article.publication_city, article.publication_state)
            if geoid is not None and point is None:
                point = (article.publication_city, "publication_place_assumed")

    # An absent point code must carry its cause (decided 2026-08-21).
    if geoid is None:
        if scope_category == "regional":
            geo_skip_reason = "regional_uses_place_set"
        elif scope_category in ("national", "international", "other"):
            geo_skip_reason = "no_codeable_geography"
        elif scope_category is None:
            geo_skip_reason = "not_scoped"
        elif scope_category in POINT_SCOPES:
            if not article.publication_state:
                geo_skip_reason = "publication_state_unknown"
            elif point is not None:
                geo_skip_reason = "city_not_in_census_gazetteer"
            else:
                geo_skip_reason = "publication_city_not_in_census_gazetteer"
        elif scope_category == "statewide":
            geo_skip_reason = "publication_state_unknown"
    return point, geoid, geo_skip_reason


def write_story_geoids(
    session: Session,
    article: ArticleInput,
    *,
    geoid,
    point,
    scope_category: str | None,
    places_payload: dict | None,
    named_places: list[str],
    geo_skip_reason: str | None,
) -> str | None:
    """Rebuild the story-to-FIPS set and the flat `geoids` column.

    Returns the skip reason as written, which the set can sharpen.
    """
    # The story-to-FIPS set (one row per distinct GEOID; news geography is
    # one-to-many). Rebuilt whole on every persist.
    mention_geoids: list[tuple[str | None, str | None]] = []
    mention_names: list[str | None] = []
    #: (article, the mention's full name, its place) for `venue_counties_for`.
    mention_venues: list[tuple[str, str | None, str | None]] = []
    if places_payload:
        for location in places_payload.get("locations") or []:
            components = (location.get("location") or {}).get("components") or {}
            loc_state = components.get("state")
            if isinstance(loc_state, dict):
                loc_state = loc_state.get("abbr") or loc_state.get("name")
            loc_state = loc_state or article.publication_state
            city = components.get("city")
            # Same gate, same reason: 17.2% of mentions named a place the
            # article does not name in reporting. A location is kept on
            # whichever of its own names the article actually uses.
            if not any(
                _says(article, name, named_places)
                for name in (city, components.get("county"))
                if name
            ):
                continue
            g = place_geoid(city, loc_state) if (city and loc_state) else None
            if g is None and city and loc_state:
                g = settlement_county(session, article, city, loc_state)
            if g is None and components.get("county") and loc_state:
                g = county_geoid(components["county"], loc_state)
            mention_geoids.append((g.geoid if g else None, g.level if g else None))
            mention_names.append(city)
            if g is not None and g.level == "place":
                mention_venues.append((article.id, location_full(location), g.geoid))
    state_code = None
    if article.publication_state:
        sg = state_geoid(article.publication_state)
        state_code = sg.geoid if sg else None
    story_geoids = build_story_geoids(
        geoid,
        mention_geoids,
        scope_category,
        state_code,
        point_place_name=point[0] if point else None,
        place_row_names=mention_names,
        venue_counties=venue_counties_for(session, mention_venues).get(article.id),
    )
    # WHAT A PERSON PUT IN.
    #
    # Rebuilt into the set rather than left to survive in it, because the
    # set is deleted and rewritten on every run. `source = 'human'` is
    # what keeps this honest: every consumer -- the story map, the
    # BigQuery export, any query against article_geoids -- reads a human
    # contribution in exactly the same shape as an extracted one, on the
    # same ladder, resolved by the same crosswalk, and an analysis that
    # wants to tell them apart still can.
    #
    # Neither outranks the other. Where the pipeline also found the
    # place, both rows stand: one is what was extracted and one is what a
    # person said, and neither is evidence the other is wrong.
    claimed = {g for g, _lvl, _p, _src in story_geoids}
    for code, level, is_point in manual_geoids(session, article.id):
        if code in claimed:
            continue
        story_geoids.append((code, level, is_point and geoid is None, "human"))
        claimed.add(code)
    # Two columns (decided 2026-08-21): point_geoid is the central-location
    # claim; the flat geoids column carries ONLY the mentioned FIPS — the
    # claim is never repeated there. article_geoids keeps the superset with
    # is_primary flags.
    mention_set = [g for g, _lvl, primary, _src in story_geoids if not primary]
    geoids_json = json.dumps(mention_set) if mention_set else json.dumps([])
    session.execute(
        text("DELETE FROM article_geoids WHERE article_id = :id"), {"id": article.id}
    )
    for g_code, g_level, g_primary, g_source in story_geoids:
        session.execute(
            text(
                "INSERT INTO article_geoids "
                "(article_id, geoid, geoid_level, is_primary, source) "
                "VALUES (:a, :g, :l, :p, :s) ON CONFLICT DO NOTHING"
            ),
            {"a": article.id, "g": g_code, "l": g_level, "p": g_primary, "s": g_source},
        )

    # A SKIP REASON MUST AGREE WITH WHAT WAS WRITTEN (§5.4b).
    #
    # `regional_uses_place_set` asserts a story's geography lives in its
    # place set rather than in a point. Chosen up at the point-resolution
    # step, which is 200 lines before the set exists, so it was asserted
    # for six March stories whose set came out EMPTY -- four having
    # extracted real places that failed to resolve, two having extracted
    # none at all. From the outside those were indistinguishable from a
    # working regional story, which is why they had to be found by
    # querying the database rather than by reading a status.
    #
    # Now that the set is known, the reason says which happened.
    if not mention_set and geo_skip_reason == "regional_uses_place_set":
        geo_skip_reason = "places_unresolved" if mention_geoids else "no_places_found"

    session.execute(
        text(
            "UPDATE article_enrichment SET geoids = :g, geo_skip_reason = :r "
            "WHERE article_id = :id"
        ),
        {"g": geoids_json, "r": geo_skip_reason, "id": article.id},
    )
    return geo_skip_reason


def persist_outcome(
    session: Session,
    article: ArticleInput,
    outcome: EnrichmentOutcome,
    *,
    profile: Profile,
    model: str,
    backfield_commit: str,
    prompt_versions: dict[str, str],
    dataset_id: str | None = None,
) -> None:
    """Write one article's outcome and commit. §5.2: a 'labeled' outcome writes
    nothing but the attempt counter; partial results are discarded."""
    now = datetime.now(timezone.utc)

    if outcome.status == "labeled":
        session.execute(
            text(
                "UPDATE articles SET enrichment_attempts = enrichment_attempts + 1 "
                "WHERE id = :id"
            ),
            {"id": article.id},
        )
        session.commit()
        return

    step_payloads = {r.step: r.payload for r in outcome.results if r.ok and r.payload}
    presets = {
        "scope": step_payloads.get("scope"),
        "subject": step_payloads.get("subject"),
        "topic": step_payloads.get("topic"),
        "format": step_payloads.get("format"),
        "timeframe": step_payloads.get("temporal_orientation"),
        "user_need": step_payloads.get("user_need"),
    }
    columns: dict[str, object] = {}
    rationales: dict[str, str] = {}
    for column, payload in presets.items():
        meta = (payload or {}).get("article_metadata") or {}
        columns[column] = meta.get("category")
        columns[f"{column}_confidence"] = _confidence(meta)
        if meta.get("rationale"):
            rationales[column] = meta["rationale"]

    gate = step_payloads.get("content_gate") or {}
    named_places = institution_places(session, article.id)
    places_payload = step_payloads.get("places")
    scope_meta = (step_payloads.get("scope") or {}).get("article_metadata") or {}
    scope_category = scope_meta.get("category")
    point, geoid, geo_skip_reason = story_point(
        session,
        article,
        scope_category,
        places_payload,
        step_payloads.get("focus"),
        named_places,
    )

    session.execute(
        text("""
            INSERT INTO article_enrichment (
              article_id, profile_version, steps_applied, skip_reason,
              backfield_commit, model, prompt_versions, cost_usd, enriched_at,
              is_news_content, content_gate_reason, content_gate_verdict,
              scope, scope_confidence, subject, subject_confidence,
              topic, topic_confidence, format, format_confidence,
              timeframe, timeframe_confidence, user_need, user_need_confidence,
              rationales, point_place, point_method, point_support,
              point_geoid, point_geoid_level, point_lat, point_lon, point_zcta,
              geoids, geo_skip_reason, dataset_id
            ) VALUES (
              :article_id, :profile_version, :steps_applied, :skip_reason,
              :backfield_commit, :model, :prompt_versions, :cost_usd, :enriched_at,
              :is_news_content, :content_gate_reason, :content_gate_verdict,
              :scope, :scope_confidence, :subject, :subject_confidence,
              :topic, :topic_confidence, :format, :format_confidence,
              :timeframe, :timeframe_confidence, :user_need, :user_need_confidence,
              :rationales, :point_place, :point_method, :point_support,
              :point_geoid, :point_geoid_level, :point_lat, :point_lon, :point_zcta,
              :geoids, :geo_skip_reason, :dataset_id
            )
            ON CONFLICT (article_id) DO UPDATE SET
              profile_version = EXCLUDED.profile_version,
              steps_applied = EXCLUDED.steps_applied,
              skip_reason = EXCLUDED.skip_reason,
              backfield_commit = EXCLUDED.backfield_commit,
              model = EXCLUDED.model,
              prompt_versions = EXCLUDED.prompt_versions,
              cost_usd = EXCLUDED.cost_usd,
              enriched_at = EXCLUDED.enriched_at,
              is_news_content = EXCLUDED.is_news_content,
              content_gate_reason = EXCLUDED.content_gate_reason,
              content_gate_verdict = EXCLUDED.content_gate_verdict,
              scope = COALESCE(EXCLUDED.scope, article_enrichment.scope),
              scope_confidence = COALESCE(EXCLUDED.scope_confidence, article_enrichment.scope_confidence),
              subject = COALESCE(EXCLUDED.subject, article_enrichment.subject),
              subject_confidence = COALESCE(EXCLUDED.subject_confidence, article_enrichment.subject_confidence),
              topic = COALESCE(EXCLUDED.topic, article_enrichment.topic),
              topic_confidence = COALESCE(EXCLUDED.topic_confidence, article_enrichment.topic_confidence),
              format = COALESCE(EXCLUDED.format, article_enrichment.format),
              format_confidence = COALESCE(EXCLUDED.format_confidence, article_enrichment.format_confidence),
              timeframe = COALESCE(EXCLUDED.timeframe, article_enrichment.timeframe),
              timeframe_confidence = COALESCE(EXCLUDED.timeframe_confidence, article_enrichment.timeframe_confidence),
              user_need = COALESCE(EXCLUDED.user_need, article_enrichment.user_need),
              user_need_confidence = COALESCE(EXCLUDED.user_need_confidence, article_enrichment.user_need_confidence),
              rationales = COALESCE(EXCLUDED.rationales, article_enrichment.rationales),
              point_place = COALESCE(EXCLUDED.point_place, article_enrichment.point_place),
              point_support = EXCLUDED.point_support,
              point_method = COALESCE(EXCLUDED.point_method, article_enrichment.point_method),
              point_geoid = COALESCE(EXCLUDED.point_geoid, article_enrichment.point_geoid),
              point_geoid_level = COALESCE(EXCLUDED.point_geoid_level, article_enrichment.point_geoid_level),
              point_lat = COALESCE(EXCLUDED.point_lat, article_enrichment.point_lat),
              point_zcta = COALESCE(EXCLUDED.point_zcta, article_enrichment.point_zcta),
              point_lon = COALESCE(EXCLUDED.point_lon, article_enrichment.point_lon),
              geoids = COALESCE(EXCLUDED.geoids, article_enrichment.geoids),
              geo_skip_reason = EXCLUDED.geo_skip_reason,
              -- COALESCE so a re-enrichment that was not given a dataset
              -- does not erase one an earlier run recorded.
              dataset_id = COALESCE(EXCLUDED.dataset_id, article_enrichment.dataset_id)
            """),
        {
            "article_id": article.id,
            "profile_version": profile.version,
            "steps_applied": outcome.steps_applied,
            "skip_reason": outcome.skip_reason,
            "backfield_commit": backfield_commit,
            "model": model,
            "prompt_versions": json.dumps(prompt_versions),
            "cost_usd": outcome.total_cost_usd,
            "enriched_at": now,
            "is_news_content": outcome.status == "enriched" or None,
            "content_gate_reason": gate.get("reason"),
            # The verdict, not only the sentence about it. The gate answers
            # from a fixed set and validates against it; storing the prose
            # alone left the countable half on the floor, and 6,280
            # distinct reasons is what a model writing each one produces.
            "content_gate_verdict": gate.get("verdict"),
            "rationales": json.dumps(rationales) if rationales else None,
            "point_place": point[0] if point else None,
            "point_method": point[1] if point else None,
            # WHY the point survived, recorded where it is known. The
            # gate accepts a place because the article names it, or
            # because the article names an institution there; both are
            # defensible and they are not equally strong. datadesk does
            # the reviewing and cannot recompute this -- it has no
            # access to the gate and no reason to.
            "point_support": (
                support_for(
                    point[0],
                    content=article.content,
                    title=article.title,
                    publication_city=article.publication_city,
                    institution_places=named_places,
                )
                if point
                else None
            ),
            "point_geoid": geoid.geoid if geoid else None,
            "point_geoid_level": geoid.level if geoid else None,
            "point_lat": geoid.lat if geoid else None,
            "point_lon": geoid.lon if geoid else None,
            "point_zcta": getattr(geoid, "zcta", None) if geoid else None,
            "geoids": None,  # filled below once the story set is built
            "geo_skip_reason": geo_skip_reason,
            "dataset_id": dataset_id,
            **columns,
        },
    )

    if places_payload:
        point_norm = norm(point[0]) if point else None
        session.execute(
            text("DELETE FROM article_places WHERE article_id = :id"),
            {"id": article.id},
        )
        for location in places_payload.get("locations") or []:
            loc = location.get("location") or {}
            components = loc.get("components") or {}
            state = components.get("state")
            if isinstance(state, dict):
                state = state.get("abbr") or state.get("name")
            city = components.get("city")
            row_state = state or article.publication_state
            # The ladder, deepest rung first (§5.4b). The state rung was
            # missing: a mention whose type is `state` carries no city
            # and no county, so neither branch below fired and the row
            # resolved to nothing -- while `state_geoid("MO")` returns 29
            # and was simply never called. "Missouri" and "Illinois" were
            # extracted, recorded, and dropped.
            #
            # Nothing beneath a state is a gap rather than a failure: a
            # river, a mountain range, a region, a foreign city are real
            # geography with no Census code at the rung they name. The
            # place row still carries the name and the mention text.
            row_geoid = None
            if city and row_state:
                row_geoid = place_geoid(city, row_state) or settlement_county(
                    session, article, city, row_state
                )
            if row_geoid is None and components.get("county") and row_state:
                row_geoid = county_geoid(components["county"], row_state)
            if row_geoid is None and row_state and not city:
                row_geoid = state_geoid(row_state)
            session.execute(
                text("""
                    INSERT INTO article_places
                      (article_id, full_name, place_type, city, county, state,
                       address, description, mention_text, is_point,
                       geoid, geoid_level)
                    VALUES
                      (:article_id, :full_name, :place_type, :city, :county, :state,
                       :address, :description, :mention_text, :is_point,
                       :geoid, :geoid_level)
                    """),
                {
                    "geoid": row_geoid.geoid if row_geoid else None,
                    "geoid_level": row_geoid.level if row_geoid else None,
                    "article_id": article.id,
                    "full_name": loc.get("full"),
                    "place_type": loc.get("type"),
                    "city": city,
                    "county": components.get("county"),
                    "state": state,
                    "address": components.get("address"),
                    "description": location.get("description"),
                    "mention_text": location.get("original_text"),
                    "is_point": bool(point and city and norm(city) == point_norm),
                },
            )

    people_payload = step_payloads.get("people")
    if people_payload:
        session.execute(
            text("DELETE FROM article_people WHERE article_id = :id"),
            {"id": article.id},
        )
        for person in people_payload.get("people") or []:
            mentions = person.get("mentions") or []
            quotes = [m.get("text") for m in mentions if m.get("quote")]
            session.execute(
                text("""
                    INSERT INTO article_people
                      (article_id, name, sort_key, title, affiliation, person_type,
                       role_in_story, nature, public_figure, mention_count, quotes)
                    VALUES
                      (:article_id, :name, :sort_key, :title, :affiliation, :person_type,
                       :role_in_story, :nature, :public_figure, :mention_count, :quotes)
                    """),
                {
                    "article_id": article.id,
                    "name": person.get("name"),
                    "sort_key": person.get("sort_key"),
                    "title": person.get("title"),
                    "affiliation": person.get("affiliation"),
                    "person_type": person.get("type"),
                    "role_in_story": person.get("role_in_story"),
                    "nature": person.get("nature"),
                    "public_figure": person.get("public_figure"),
                    "mention_count": len(mentions),
                    "quotes": json.dumps(quotes) if quotes else None,
                },
            )

    organizations_payload = step_payloads.get("organizations")
    if organizations_payload:
        session.execute(
            text("DELETE FROM article_organizations WHERE article_id = :id"),
            {"id": article.id},
        )
        for organization in organizations_payload.get("organizations") or []:
            session.execute(
                text("""
                    INSERT INTO article_organizations
                      (article_id, name, org_type, boundary, role_in_story,
                       nature, mention_count)
                    VALUES
                      (:article_id, :name, :org_type, :boundary, :role_in_story,
                       :nature, :mention_count)
                    """),
                {
                    "article_id": article.id,
                    "name": organization.get("name"),
                    "org_type": organization.get("type"),
                    "boundary": organization.get("organization_boundary"),
                    "role_in_story": organization.get("role_in_story"),
                    "nature": organization.get("nature"),
                    "mention_count": len(organization.get("mentions") or []),
                },
            )

    write_story_geoids(
        session,
        article,
        geoid=geoid,
        point=point,
        scope_category=scope_category,
        places_payload=places_payload,
        named_places=named_places,
        geo_skip_reason=geo_skip_reason,
    )

    # AN EXCLUSION DECIDED HERE IS REVIEWED, NOT WRITTEN.
    #
    # Enrichment is the last step before export and the only one where a
    # model reads the body, so it finds what earlier stages missed -- and
    # is wrong often enough that acting unseen costs real stories. Any
    # outcome that would stop this record being exportable is held for a
    # person instead: `in_review`, with the claim, the stage and the status
    # to restore. The enrichment row above is still written, so the finding
    # is on record whichever way the reviewer rules.
    #
    # A paywall stub is not held: `enrichment_skipped` keeps the record
    # exportable with its CIN label, and nothing about it needs a person.
    if hold.should_hold(outcome.status):
        current = session.execute(
            text("SELECT metadata FROM articles WHERE id = :id"), {"id": article.id}
        ).scalar_one_or_none()
        status, metadata = hold.hold(
            _as_dict(current), outcome.skip_reason or outcome.status, outcome.status
        )
        session.execute(
            text(
                "UPDATE articles SET status = :status, metadata = CAST(:meta AS json), "
                "enriched_at = :now WHERE id = :id"
            ),
            {
                "status": status,
                "meta": json.dumps(metadata),
                "now": now,
                "id": article.id,
            },
        )
        session.commit()
        return

    session.execute(
        text("UPDATE articles SET status = :status, enriched_at = :now WHERE id = :id"),
        {"status": outcome.status, "now": now, "id": article.id},
    )
    session.commit()
