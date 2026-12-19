"""Seed the funds and pools that match the tags already in the DS - Lantern workspace.

Runs on every start and only inserts what is missing, so staff edits are kept.
"""

from __future__ import annotations

POOLS = [
    # name, unitized, Campfire tag id (Investment Pool group)
    ("Pool 1", True, 1489170),
    ("Pool 2", True, 1489171),
    ("Pool 3", False, 1489172),
]

FUNDS = [
    # number, name, restriction, operating, pool, Campfire tag id (Endowment Fund group)
    ("101", "Scholarship Fund", "permanent", False, "Pool 1", 1489182),
    ("102", "Faculty Chair Fund", "permanent", False, "Pool 1", 1489183),
    ("103", "Library Fund", "permanent", False, "Pool 1", 1489184),
    ("104", "Research Fund", "temporary", False, "Pool 1", 1489185),
    ("105", "Athletics Fund", "permanent", False, "Pool 2", 1489186),
    ("106", "Operating Fund", "board", True, "Pool 3", 1489187),
    ("107", "Arts Fund", "permanent", False, "Pool 2", 1489188),
    ("108", "Student Aid Fund", "permanent", False, "Pool 1", 1489189),
    ("109", "Quasi-Endowment Fund", "board", False, "Pool 2", 1489190),
    ("110", "Capital Projects Fund", "temporary", False, "Pool 2", 1489191),
    ("111", "Community Fund", "permanent", False, "Pool 1", 1489192),
    ("112", "DAF Pass-through Fund", "pass_through", False, "Pool 3", 1489193),
]


def seed(conn) -> None:
    for name, unitized, tag in POOLS:
        conn.execute(
            "INSERT INTO pool (name, unitized, campfire_tag_id) VALUES (%s, %s, %s) "
            "ON CONFLICT (name) DO NOTHING",
            (name, unitized, tag),
        )
    for number, name, restriction, operating, pool, tag in FUNDS:
        conn.execute(
            """
            INSERT INTO fund (number, name, restriction, is_operating, pool_id, campfire_tag_id)
            VALUES (%s, %s, %s, %s, (SELECT id FROM pool WHERE name = %s), %s)
            ON CONFLICT (number) DO NOTHING
            """,
            (number, name, restriction, operating, pool, tag),
        )
