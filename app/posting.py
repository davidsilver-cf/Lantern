"""What Lantern puts on each journal line it posts to Campfire.

Every line for a fund carries three tags: the fund (Endowment Fund group),
the investment pool the line is about (Investment Pool group; a fund can be in several) and its net asset class
(Restriction group: the gift's or pledge's own, otherwise the fund's). The journal builder uses
line_tags() for each fund line.
"""

from __future__ import annotations


def line_tags(conn, fund_id: int, pool_id: int | None = None, with_pool: bool = True,
              restriction: str | None = None) -> list[int]:
    """Campfire tag ids for a line posted for this fund in this pool (default: the
    fund's main pool), leaving out any not linked. with_pool=False leaves the pool
    tag off, for money that isn't in a pool yet. restriction tags the line with that
    net asset class instead of the fund's own."""
    row = conn.execute(
        """
        SELECT f.campfire_tag_id, p.campfire_tag_id, rt.campfire_tag_id
        FROM fund f
        LEFT JOIN pool p ON p.id = coalesce(%s, f.pool_id)
        LEFT JOIN restriction_tag rt ON rt.restriction = coalesce(%s, f.restriction)
        WHERE f.id = %s
        """,
        (pool_id, restriction, fund_id),
    ).fetchone()
    if row is None:
        raise ValueError(f"No fund {fund_id}")
    if not with_pool:
        row = (row[0], None, row[2])
    return [int(t) for t in row if t is not None]


TAG_KINDS = ("fund", "restriction", "pool", "activity")


def label_tags(conn, *entries) -> None:
    """Name the tags on each entry's lines, for the page: line.labels maps a TAG_KINDS kind to the
    name of the tag the line will carry, or to None where it should carry one that isn't linked."""
    names = {tag: (kind, name) for tag, kind, name in conn.execute("""
        SELECT campfire_tag_id, 'fund', number || ' ' || name FROM fund WHERE campfire_tag_id IS NOT NULL
        UNION ALL SELECT campfire_tag_id, 'restriction', coalesce(tag_name, restriction) FROM restriction_tag
            WHERE campfire_tag_id IS NOT NULL
        UNION ALL SELECT campfire_tag_id, 'pool', name FROM pool WHERE campfire_tag_id IS NOT NULL
        UNION ALL SELECT campfire_tag_id, 'activity', name FROM activity_tag WHERE campfire_tag_id IS NOT NULL
    """).fetchall()}
    for e in entries:
        for line in e.lines:
            expected = (["fund", "restriction"] + (["activity"] if e.process != "opening" else []) if line.fund_id else []) + (["pool"] if line.pool else [])
            line.labels = dict.fromkeys(expected) | dict(names[t] for t in line.tags if t in names)
