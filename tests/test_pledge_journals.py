"""Pledge accounting: the pledge journal, the monthly discount unwind and the rate table."""

from __future__ import annotations

import os
import re
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import httpx
import psycopg
import pytest

from app import pledge_journals as pj
from app import pledge_rates, pledge_split
from app import pledges as pledge_math
from app.seed import seed

DB_URL = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
ROOT = Path(__file__).parent.parent
SCHEMA = (ROOT / "app" / "schema.sql").read_text()
ACCOUNTS = [{"id": 900 + i, "number": n} for i, n in enumerate(["12500", "12510", "41000"])]


class FakeClient:
    def __init__(self, status=201):
        self.status, self.posts = status, []

    def post(self, path, json=None):
        self.posts.append((path, json))
        return httpx.Response(self.status, json={"id": 777 + len(self.posts)})


@pytest.fixture
def conn():
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS pj_test CASCADE")
        c.execute("CREATE SCHEMA pj_test")
        c.execute("SET search_path TO pj_test")
        c.execute(SCHEMA)
        seed(c)
        yield c
        c.execute("DROP SCHEMA pj_test CASCADE")


def make_pledge(conn, total="100000.00", n=5, rate="0.05", made=date(2026, 1, 15), demo=False, customer=25372277):
    donor = conn.execute("INSERT INTO donor (name, campfire_customer_id, demo) VALUES ('Reyes', %s, %s) RETURNING id",
                         (customer, demo)).fetchone()[0]
    fund = conn.execute("SELECT id FROM fund ORDER BY number LIMIT 1").fetchone()[0]
    rows = pledge_math.schedule(D(total), n, "annual", made, made, D(rate))
    pv = pledge_math.present_value(rows)
    pid = conn.execute("""INSERT INTO pledge (donor_id, fund_id, pledge_date, total_amount, installments, frequency,
                          first_due, discount_rate, present_value) VALUES (%s,%s,%s,%s,%s,'annual',%s,%s,%s) RETURNING id""",
                       (donor, fund, made, total, n, made, rate, pv)).fetchone()[0]
    for r in rows:
        conn.execute("INSERT INTO pledge_installment (pledge_id, seq, due_date, amount) VALUES (%s,%s,%s,%s)",
                     (pid, r.seq, r.due_date, r.amount))
    return pid, pv


def test_templates_keep_their_title_blocks_plain():
    for t in (ROOT / "app" / "templates").glob("*.html"):
        m = re.search(r"{% block title %}(.*?){% endblock %}", t.read_text(), re.S)
        assert not m or "<" not in m.group(1), f"{t.name} has markup in its title block"


def test_rate_table_parse_and_lookup():
    rates = pledge_rates.parse([("3", "4.5"), ("", "6%"), ("5", "5.25"), ("", "")])
    assert rates == [(3, D("0.045")), (None, D("0.06")), (5, D("0.0525"))]
    table = [{"up_to_years": 3, "rate": D("0.045")}, {"up_to_years": 5, "rate": D("0.0525")},
             {"up_to_years": None, "rate": D("0.06")}]
    assert pledge_rates.rate_for(table, D("2.9")) == D("0.045")
    assert pledge_rates.rate_for(table, D("4")) == D("0.0525")
    assert pledge_rates.rate_for(table, D("12")) == D("0.06")
    assert pledge_rates.rate_for(table[:1], D("4")) is None
    for pairs, why in [([("3", "")], "needs a rate"), ([("x", "4")], "whole number"), ([("", "4"), ("", "5")], "Only one"),
                       ([("3", "101")], "between")]:
        with pytest.raises(ValueError, match=why):
            pledge_rates.parse(pairs)


@needs_db
def test_pledge_journal_books_face_discount_and_present_value(conn):
    pid, pv = make_pledge(conn)
    p = pj.load(conn, pid)
    assert pj.discount_at(p, p["schedule"], p["pledge_date"]) == D("100000.00") - pv
    assert pj.discount_at(p, p["schedule"], date(2030, 1, 15)) == 0
    e = pj.build_entry(conn, pid)
    by = {l.role: l for l in e.lines}
    assert by["pledges_receivable"].debit == D("100000.00")
    assert by["pledge_discount"].credit == D("100000.00") - pv
    assert by["contributions"].credit == pv
    assert sum(l.debit for l in e.lines) == sum(l.credit for l in e.lines)

    client = FakeClient()
    e = pj.post(conn, client, pid, ACCOUNTS, 66745)
    assert e.status == "posted" and e.campfire_je_id == 778
    body = client.posts[0][1]
    assert body["ref_number"] == f"LP{pid}" and body["custom_field_endowment_execution_id"] == f"pledge-{pid}"
    assert all(t["vendor"] == 25372277 and t["tags"] for t in body["transactions"])
    assert pj.post(conn, client, pid, ACCOUNTS, 66745).status == "posted" and len(client.posts) == 1


@needs_db
def test_split_pledge_journal_and_blockers(conn):
    pid, pv = make_pledge(conn)
    f1, f2 = [r[0] for r in conn.execute("SELECT id FROM fund ORDER BY number LIMIT 2").fetchall()]
    pledge_split.save(conn, pid, [(f1, D("60")), (f2, D("40"))], None)
    e = pj.build_entry(conn, pid)
    assert [(l.fund_id, l.role) for l in e.lines][:3] == [(f1, "pledges_receivable"), (f1, "pledge_discount"),
                                                          (f1, "contributions")]
    assert sum(l.debit for l in e.lines if l.fund_id == f2) == D("40000.00")
    assert sum(l.debit for l in e.lines) == sum(l.credit for l in e.lines)
    demo, _ = make_pledge(conn, demo=True)
    with pytest.raises(pj.NotPostable, match="Sample"):
        pj.post(conn, FakeClient(), demo, ACCOUNTS, 66745)
    unlinked, _ = make_pledge(conn, customer=None)
    with pytest.raises(pj.NotPostable, match="Link the donor"):
        pj.post(conn, FakeClient(), unlinked, ACCOUNTS, 66745)


@needs_db
def test_monthly_unwind_adds_up_to_the_whole_discount(conn):
    pid, pv = make_pledge(conn)
    short, _ = make_pledge(conn, total="1200.00", n=1)  # due within a year: no discount, never unwinds
    for x in (pid, short):
        pj.post(conn, FakeClient(), x, ACCOUNTS, 66745)
    client = FakeClient()
    with pytest.raises(pj.NotPostable, match="has started"):
        pj.post_unwind(conn, client, date(2027, 1, 31), ACCOUNTS, 66745, today=date(2026, 12, 27))
    e = pj.post_unwind(conn, client, date(2026, 1, 31), ACCOUNTS, 66745, today=date(2026, 12, 27))
    assert e.status == "posted"
    first = sum(l.credit for l in e.lines)
    assert first > 0 and {l.role for l in e.lines} == {"pledge_discount", "contributions"}
    with pytest.raises(pj.NotPostable, match="already unwound"):
        pj.post_unwind(conn, client, date(2026, 1, 31), ACCOUNTS, 66745, today=date(2026, 12, 27))
    total = first
    for y, m in [(2026, 12), (2028, 6), (2030, 1)]:
        end = pj.month_end(date(y, m, 1))
        total += sum(l.credit for l in pj.post_unwind(conn, client, end, ACCOUNTS, 66745, today=end).lines)
    assert total == D("100000.00") - pv  # all of it, to the cent, once
    rows = conn.execute("SELECT pledge_id FROM pledge_unwind_line").fetchall()
    assert {r[0] for r in rows} == {pid}


def _fund(conn, number):
    return conn.execute("SELECT id FROM fund WHERE number = %s", (number,)).fetchone()[0]


def _restriction_tags(lines):
    return {t for l in lines for t in l.tags} & {1492601, 1492602, 1492603}


@needs_db
def test_unrestricted_fund_pledge_is_time_restricted_until_released(conn):
    pid, pv = make_pledge(conn)
    operating, scholarship = _fund(conn, "106"), _fund(conn, "101")
    pledge_split.save(conn, pid, [(operating, D("50")), (scholarship, D("50"))], None)
    e = pj.build_entry(conn, pid)
    assert _restriction_tags([l for l in e.lines if l.fund_id == operating]) == {1492602}  # temporary, not without
    assert _restriction_tags([l for l in e.lines if l.fund_id == scholarship]) == {1492603}  # its own: perpetual
    pj.post(conn, FakeClient(), pid, ACCOUNTS, 66745)
    u, _, _ = pj.build_unwind(conn, date(2026, 6, 30))
    assert _restriction_tags([l for l in u.lines if l.fund_id == operating]) == {1492602}

    donor = conn.execute("SELECT donor_id FROM pledge WHERE id = %s", (pid,)).fetchone()[0]
    gifts = [conn.execute("INSERT INTO gift (donor_id, fund_id, pledge_id, gift_date, amount, method) "
                          "VALUES (%s,%s,%s,%s,%s,'check') RETURNING id", (donor, f, pid, date(2026, 1, 20), a)).fetchone()[0]
             for f, a in ((operating, "10000.00"), (scholarship, "10000.00"))]
    accounts = ACCOUNTS + [{"id": 950, "number": "49000"}]
    r, _, parts = pj.build_release(conn, date(2026, 1, 31))
    assert [x["gift_id"] for x in parts] == gifts[:1]  # the restricted fund's payment isn't released
    dr, cr = r.lines
    assert (dr.role, dr.debit, cr.credit) == ("releases", D("10000.00"), D("10000.00"))
    assert _restriction_tags([dr]) == {1492602} and _restriction_tags([cr]) == {1492601}
    client = FakeClient()
    assert pj.post_release(conn, client, date(2026, 1, 31), accounts, 66745, today=date(2026, 12, 27)).status == "posted"
    assert client.posts[0][1]["ref_number"] == "LPR202601"
    with pytest.raises(pj.NotPostable, match="already released"):
        pj.post_release(conn, client, date(2026, 1, 31), accounts, 66745, today=date(2026, 12, 27))
    with pytest.raises(pj.NotPostable, match="waiting to be released"):
        pj.post_release(conn, client, date(2026, 2, 28), accounts, 66745, today=date(2026, 12, 27))
