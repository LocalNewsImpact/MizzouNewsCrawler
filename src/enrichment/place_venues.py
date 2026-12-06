"""Regional stories already enriched that name one specific venue.

The rule in `repository.story_point` places a regional story at the town of
the one addressed venue it names. It runs when a story is enriched, so every
story enriched before it keeps no point: 252 of the 2,879 regional stories in
the March 2026 Missouri export, counted the day the rule was written.

This applies the same rule to those records. It asks the model nothing: the
places are already stored in `article_places`, and `story_point` is called
with them exactly as enrichment calls it, so a story is placed here if and
only if it would have been placed at enrichment. Only records that are
`regional` and have no point are read, and only the point is written.
"""

from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.orm import Session

from src.enrichment.grounding import support_for
from src.enrichment.repository import institution_places, story_point
from src.enrichment.rescope import places_payload
from src.enrichment.types import ArticleInput
from src.utils.boilerplate import strip_premium_notice

logger = logging.getLogger(__name__)

SCOPE = "regional"

_CANDIDATES = text("""
    SELECT a.id, a.title, a.text, d.slug AS dataset_slug,
           s.city AS publication_city,
           coalesce(nullif(s.metadata::json->>'state', ''),
                    d.metadata::json->>'default_state') AS publication_state
      FROM article_enrichment e
      JOIN articles a          ON a.id = e.article_id::text
      JOIN candidate_links cl  ON cl.id = a.candidate_link_id
      JOIN datasets d          ON d.id = a.dataset_id
      LEFT JOIN sources s      ON s.id = cl.source_id
     WHERE d.slug = :dataset
       AND e.scope = :scope
       AND e.point_geoid IS NULL
       AND (CAST(:since AS date) IS NULL OR a.publish_date >= CAST(:since AS date))
       AND (CAST(:until AS date) IS NULL OR a.publish_date < CAST(:until AS date))
       AND EXISTS (SELECT 1 FROM article_places p
                    WHERE p.article_id = a.id
                      AND p.place_type IN ('place', 'address')
                      AND btrim(coalesce(p.address, '')) <> '')
     ORDER BY a.id
""")

#: `point_geoid IS NULL` again in the WHERE: a record placed by anything else
#: between the read and the write is left as that placed it.
_WRITE = text("""
    UPDATE article_enrichment
       SET point_place = :place,
           point_method = :method,
           point_support = :support,
           point_geoid = :geoid,
           point_geoid_level = :level,
           point_lat = :lat,
           point_lon = :lon,
           point_zcta = :zcta,
           geo_skip_reason = NULL
     WHERE article_id::text = :id
       AND scope = :scope
       AND point_geoid IS NULL
""")


def placeable(
    session: Session,
    dataset: str,
    *,
    since: str | None = None,
    until: str | None = None,
    limit: int | None = None,
) -> tuple[int, list[dict]]:
    """(records read, the ones the rule places) for one dataset."""
    rows = session.execute(
        _CANDIDATES,
        {"dataset": dataset, "scope": SCOPE, "since": since, "until": until},
    ).fetchall()
    out: list[dict] = []
    for row in rows:
        article = ArticleInput(
            id=row.id,
            title=row.title or "",
            content=strip_premium_notice(row.text) or "",
            dataset_slug=row.dataset_slug,
            publication_city=row.publication_city,
            publication_state=row.publication_state,
        )
        payload, _rows = places_payload(session, article.id)
        named = institution_places(session, article.id)
        point, geoid, _skip = story_point(session, article, SCOPE, payload, None, named)
        if point is None or geoid is None:
            continue
        out.append(
            {
                "id": article.id,
                "place": point[0],
                "method": point[1],
                "support": support_for(
                    point[0],
                    content=article.content,
                    title=article.title,
                    publication_city=article.publication_city,
                    institution_places=named,
                ),
                "geoid": geoid.geoid,
                "level": geoid.level,
                "lat": geoid.lat,
                "lon": geoid.lon,
                "zcta": getattr(geoid, "zcta", None),
            }
        )
        if limit and len(out) >= limit:
            break
    return len(rows), out


def place(
    session: Session,
    dataset: str,
    *,
    since: str | None = None,
    until: str | None = None,
    limit: int | None = None,
    dry_run: bool = True,
) -> dict:
    """Write those points. `dry_run` reports and writes nothing."""
    read, found = placeable(session, dataset, since=since, until=until, limit=limit)
    counts: dict = {"read": read, "placeable": len(found), "written": 0}
    for row in found:
        counts[row["method"]] = counts.get(row["method"], 0) + 1
    if dry_run:
        counts["dry_run"] = 1
        return counts
    for row in found:
        result = session.execute(_WRITE, {**row, "scope": SCOPE})
        counts["written"] += getattr(result, "rowcount", 0) or 0
    session.commit()
    return counts
