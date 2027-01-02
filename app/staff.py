"""Staff screens: funds, donors, gifts, pledges and distributions.

Server-rendered pages behind a staff sign-in (the ADMIN_TOKEN). Nothing here
posts to Campfire yet: each record shows "Not posted" until posting is built.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
from urllib.parse import quote
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from . import pledges as pledge_math
from . import allocations, batch_invest, charts
from . import customers as cust
from . import fund_allocations, gift_journals
from . import pledge_contracts, pledge_differences, pledge_edit, pledge_invoices, pledge_journals, pledge_payments, pledge_rates, pledge_split
from . import demo as demo_data
from . import demo_campfire
from . import pools as pool_math
from . import spending
from . import statements as stmt
from . import vendors as vendor_sync
from . import coa
from . import journals
from . import reports
from . import overview, posting, restrictions, rollforward

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
COOKIE = "lantern_staff"

RESTRICTIONS = {
    "permanent": "Permanently restricted",
    "temporary": "Temporarily restricted",
    "board": "Board-designated",
    "pass_through": "Pass-through",
}
METHODS = {"check": "Check", "wire": "Wire", "stock": "Stock", "cash": "Cash"}  # what the gift form offers
METHOD_LABELS = {**METHODS, "invoice": "Paid by invoice"}  # invoice: recorded from a Campfire invoice payment
FREQUENCIES = {"annual": "Annual", "quarterly": "Quarterly", "monthly": "Monthly"}
DONOR_KINDS = {"individual": "Individual", "household": "Household", "organization": "Organization"}
VALUATION_FREQ = {"monthly": "Monthly", "quarterly": "Quarterly"}
DIST_STATUS = {"draft": "Draft", "submitted": "Waiting for approval", "approved": "Approved", "rejected": "Rejected"}
STATEMENT_TARGET = {"period_end": "Period end", "income": "Income", "realized_gl": "Realized gain/loss",
                    "management_fee": "Management fee", "other_fees": "Other fees", "market_value": "Ending valuation"}


def money(value) -> str:
    if value is None:
        return ""
    return f"${Decimal(value):,.2f}"


def pct(value) -> str:
    return f"{Decimal(value) * 100:.2f}%"


def percent(value) -> str:
    """A number that is already a percent (60.5 -> 60.5%)."""
    return format(Decimal(value).normalize(), "f") + "%"


def signed_money(value) -> str:
    if value is None:
        return ""
    v = Decimal(value)
    return ("+" if v > 0 else "−" if v < 0 else "") + f"${abs(v):,.2f}"


def units_fmt(value) -> str:
    return "" if value is None else f"{Decimal(value):,.4f}"


TEMPLATES.env.filters["money"] = money
TEMPLATES.env.filters["pct"] = pct
TEMPLATES.env.filters["percent"] = percent
TEMPLATES.env.filters["signed"] = signed_money
TEMPLATES.env.filters["units"] = units_fmt


def ratio_fmt(x) -> str:
    """Expense ratio stored as a fraction: 0.00015 -> 0.015%, 0.0075 -> 0.75%."""
    if x is None:
        return "—"
    text = format((Decimal(x) * 100).quantize(Decimal("0.0001")).normalize(), "f")
    whole, _, frac = text.partition(".")
    return f"{whole}.{frac.ljust(2, '0')}%"


TEMPLATES.env.filters["ratio"] = ratio_fmt


def mixpct(value) -> str:
    """A pool percentage stored as a number of percent: 70 -> 70%, 33.3333 -> 33.33%."""
    if value is None:
        return ""
    v = Decimal(value).quantize(Decimal("0.01"))
    return f"{v.normalize():f}%"


TEMPLATES.env.filters["mixpct"] = mixpct
TEMPLATES.env.globals.update(
    invoice_url=pledge_invoices.invoice_url, contract_url=pledge_invoices.contract_url,
    RESTRICTIONS=RESTRICTIONS, DONOR_RESTRICTIONS=restrictions.CHOICES, GIFT_RESTRICTIONS=restrictions.LABELS, METHODS=METHODS, METHOD_LABELS=METHOD_LABELS, SPEND_UNITS=spending.UNITS, MONTHS=spending.MONTHS, UNDERWATER_RULES=spending.UNDERWATER_RULES,
    FEE_MODES=spending.FEE_MODES, UNDERWATER_RESTRICTIONS=spending.UNDERWATER_RESTRICTIONS,
    FREQUENCIES=FREQUENCIES, VALUATION_FREQ=VALUATION_FREQ, DONOR_KINDS=DONOR_KINDS, DIST_STATUS=DIST_STATUS,
    STATEMENT_LABELS=stmt.LABELS, STATEMENT_TARGET=STATEMENT_TARGET,
)


# ---------- sign-in ----------

def session_value(admin_token: str) -> str:
    return hmac.new(admin_token.encode(), b"lantern-staff-session", hashlib.sha256).hexdigest()


def is_staff(request: Request) -> bool:
    supplied = request.cookies.get(COOKIE, "")
    return hmac.compare_digest(supplied, session_value(request.app.state.settings.admin_token))


class NeedsLogin(Exception):
    pass


def require_staff(request: Request) -> None:
    if not is_staff(request):
        raise NeedsLogin()


router = APIRouter()
staff = APIRouter(dependencies=[Depends(require_staff)])


@lru_cache(maxsize=None)
def asset(name: str) -> str:
    """A static file's address with a fingerprint of its contents, so a browser fetches it again
    when a release changes it and never pairs new pages with old styles or scripts."""
    data = (Path(__file__).parent / "static" / name).read_bytes()
    return f"/static/{name}?v={hashlib.sha256(data).hexdigest()[:10]}"


TEMPLATES.env.globals["asset"] = asset


def render(request: Request, name: str, status_code: int = 200, **ctx) -> HTMLResponse:
    return TEMPLATES.TemplateResponse(request, name, ctx, status_code=status_code)


def rows(conn, sql: str, params=()) -> list[dict]:
    cur = conn.execute(sql, params)
    cols = [c.name for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def one(conn, sql: str, params=()) -> dict:
    found = rows(conn, sql, params)
    if not found:
        raise HTTPException(status_code=404, detail="Not found")
    return found[0]


def db(request: Request):
    return request.app.state.pool.connection()


def parse_amount(raw: str, label: str = "Amount") -> Decimal:
    try:
        value = Decimal(raw.replace(",", "").replace("$", "").strip())
    except InvalidOperation:
        raise ValueError(f"{label} must be a number") from None
    if value <= 0:
        raise ValueError(f"{label} must be more than zero")
    return value.quantize(Decimal("0.01"))


def parse_money(raw: str, label: str, allow_negative: bool = False) -> Decimal:
    """An amount; blank means zero. Negative only where allowed (a loss)."""
    cleaned = (raw or "").replace(",", "").replace("$", "").replace("−", "-").strip() or "0"
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = "-" + cleaned[1:-1]
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        raise ValueError(f"{label} must be a number") from None
    if value < 0 and not allow_negative:
        raise ValueError(f"{label} can't be negative")
    return value.quantize(Decimal("0.01"))


def parse_date(raw: str, label: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise ValueError(f"{label} must be a date") from None


def set_staff_cookie(resp, request: Request) -> None:
    resp.set_cookie(
        COOKIE, session_value(request.app.state.settings.admin_token), httponly=True,
        samesite="lax", secure=request.url.scheme == "https", max_age=12 * 3600,
    )


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    return render(request, "login.html", error=None)


@router.post("/login")
def login(request: Request, token: str = Form(...)):
    expected = request.app.state.settings.admin_token
    if not hmac.compare_digest(token.strip(), expected):
        return render(request, "login.html", status_code=401, error="That staff key is not right.")
    resp = RedirectResponse("/", status_code=303)
    set_staff_cookie(resp, request)
    return resp


@router.post("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE)
    return resp


# ---------- dashboard ----------

@staff.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    year_start = date(date.today().year, 1, 1)
    with db(request) as conn:
        stats = one(conn, """
            SELECT
              (SELECT count(*) FROM fund) AS funds,
              (SELECT count(*) FROM donor) AS donors,
              (SELECT coalesce(sum(amount), 0) FROM gift WHERE gift_date >= %s) AS gifts_ytd,
              (SELECT count(DISTINCT coalesce(donation_id, id)) FROM gift WHERE gift_date >= %s) AS gift_count_ytd,
              (SELECT coalesce(sum(p.total_amount), 0) - coalesce(sum(paid.amount), 0)
                 FROM pledge p
                 LEFT JOIN LATERAL (SELECT sum(amount) AS amount FROM gift g WHERE g.pledge_id = p.id) paid ON TRUE
                 WHERE p.status = 'active') AS pledges_open,
              (SELECT count(*) FROM distribution WHERE status = 'submitted') AS dist_waiting,
              (SELECT count(DISTINCT coalesce(donation_id, id)) FROM gift WHERE campfire_je_id IS NULL) AS unposted
        """, (year_start, year_start))
        recent = reports.donations(rows(conn, """
            SELECT g.id, g.donation_id, g.gift_date, g.amount, g.method, d.name AS donor, d.id AS donor_id,
                   f.number || ' ' || f.name AS fund, g.campfire_je_id
            FROM gift g JOIN donor d ON d.id = g.donor_id JOIN fund f ON f.id = g.fund_id
            WHERE coalesce(g.donation_id, g.id) IN (
                SELECT coalesce(donation_id, id) FROM gift GROUP BY 1 ORDER BY max(gift_date) DESC, max(id) DESC LIMIT 8)
            ORDER BY g.gift_date DESC, g.id DESC
        """))
        by_fund = rows(conn, """
            SELECT f.id, f.number, f.name, coalesce(sum(g.amount), 0) AS given
            FROM fund f LEFT JOIN gift g ON g.fund_id = f.id
            GROUP BY f.id ORDER BY given DESC, f.number LIMIT 6
        """)
        connected = rows(conn, "SELECT tenant_name FROM campfire_connection WHERE revoked_at IS NULL")
        pools = all_pools(conn)
        rf = rollforward_ctx(request, conn, "all", None, "/") if pools else None
    return render(request, "dashboard.html", nav="home", stats=stats, recent=recent,
                  by_fund=by_fund, connected=connected, pools=pools, rf=rf, year_start=year_start)


def all_pools(conn) -> dict | None:
    """Every pool together, for the Dashboard: the pool page's tiles and charts on combined valuations."""
    history = overview.combine(rows(conn, "SELECT * FROM pool_valuation ORDER BY period_end"))
    if not history:
        return None
    latest = rows(conn, """
        SELECT DISTINCT ON (pool_id) id, period_end FROM pool_valuation ORDER BY pool_id, period_end DESC
    """)
    holdings = rows(conn, """
        SELECT a.fund_id, f.number || ' ' || f.name AS fund, sum(a.closing_balance) AS closing_balance
        FROM pool_allocation a JOIN fund f ON f.id = a.fund_id
        WHERE a.valuation_id = ANY(%s) GROUP BY a.fund_id, f.number, f.name HAVING sum(a.closing_balance) > 0
        ORDER BY closing_balance DESC
    """, ([v["id"] for v in latest],))
    total = sum((h["closing_balance"] for h in holdings), Decimal(0))
    for h in holdings:
        h["ownership"] = h["closing_balance"] / total
    dates = [v["period_end"] for v in latest]
    return {"history": history, "latest": history[0], "funds": len(holdings),
            "label": period_label(history[0]["period_end"], history[0]["frequency"]),
            "from": min(dates), "to": max(dates), "period_start": overview.bucket_start(history[0]),
            "charts": pool_charts({"name": "All pools", "unitized": False}, history, holdings)}


# ---------- rollforward ----------

RF_SUB = {
    "all": "Every pool from one date to another.",
    "pool": "The pool from one date to another.",
    "fund": "The fund's position in each pool from one date to another.",
    "donor": "The donor's share of each fund they gave to, across the fund's pools, from one date to another.",
}
RF_LABEL = {"all": "Pool", "pool": "Pool", "fund": "Pool", "donor": "Fund"}
RF_EMPTY = {
    "all": "No valuations yet.",
    "pool": "No valuations yet.",
    "fund": "The fund isn't in a pool yet.",
    "donor": "No gifts yet.",
}


def rollforward_lines(conn, kind: str, key, start: date, end: date) -> list:
    if kind == "all":
        return rollforward.for_all_pools(conn, start, end)
    if kind == "pool":
        return rollforward.for_pool(conn, key, start, end)
    if kind == "fund":
        return rollforward.for_fund(conn, key, start, end)
    return rollforward.for_donor(conn, key, start, end)


def rollforward_ctx(request: Request, conn, kind: str, key, base: str, today: date | None = None) -> dict:
    """The rollforward panel for a pool, fund or donor page; dates come from ?rf_start= and ?rf_end=."""
    today = today or date.today()
    fy_month = fy_end_month(conn)
    start, end, error = rollforward.parse_range(request.query_params.get("rf_start"),
                                                request.query_params.get("rf_end"), today, fy_month)
    lines = rollforward_lines(conn, kind, key, start, end)
    ctx = rollforward.report(lines, start, end, None if kind == "pool" else "Total")
    if kind == "all":   # shares of different pools don't add up
        ctx["shares"] = False
    if kind in ("fund", "donor", "pool"):
        who = {"pool_id": key["id"]} if kind == "pool" else {f"{kind}_id": key}
        ctx["uninvested"] = sum((u["amount"] for u in allocations.uninvested(conn, **who) if u["gift_date"] <= end), Decimal(0))
    ctx.update(base=base, csv=f"{base.rstrip('/')}/rollforward.csv", presets=rollforward.presets(today, fy_month), error=error,
               label=RF_LABEL[kind], sub=RF_SUB[kind], empty=RF_EMPTY[kind])
    return ctx


def rollforward_csv(conn, kind: str, key, name: str, start: str | None, end: str | None) -> Response:
    import csv
    import io

    s, e, error = rollforward.parse_range(start, end, date.today(), fy_end_month(conn))
    if error:
        raise HTTPException(400, error)
    lines = rollforward_lines(conn, kind, key, s, e)
    total = rollforward.add_up("Total", lines) if kind != "pool" and len(lines) > 1 else None
    buf = io.StringIO()
    out = csv.writer(buf)
    out.writerow([RF_LABEL[kind]] + rollforward.CSV_HEADER[1:])
    out.writerows(rollforward.csv_rows(lines, total))
    slug = "".join(ch if ch.isalnum() else "-" for ch in name.lower()).strip("-")
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="rollforward-{slug}-{s}-{e}.csv"'})


@staff.get("/reports/rollforward", response_class=HTMLResponse)
def rollforward_page(request: Request):
    """Every pool's rollforward on a page of its own; the Dashboard shows the same panel."""
    with db(request) as conn:
        rf = rollforward_ctx(request, conn, "all", None, "/reports/rollforward")
    rf["csv"] = "/rollforward.csv"
    return render(request, "rollforward.html", nav="rollforward", rf=rf)


@staff.get("/rollforward.csv")
def all_pools_rollforward_csv(request: Request, start: str | None = None, end: str | None = None):
    with db(request) as conn:
        return rollforward_csv(conn, "all", None, "all pools", start, end)


@staff.get("/pools/{pool_id}/rollforward.csv")
def pool_rollforward_csv(request: Request, pool_id: int, start: str | None = None, end: str | None = None):
    with db(request) as conn:
        pool = one(conn, "SELECT * FROM pool WHERE id = %s", (pool_id,))
        return rollforward_csv(conn, "pool", pool, pool["name"], start, end)


@staff.get("/funds/{fund_id}/rollforward.csv")
def fund_rollforward_csv(request: Request, fund_id: int, start: str | None = None, end: str | None = None):
    with db(request) as conn:
        fund = one(conn, "SELECT * FROM fund WHERE id = %s", (fund_id,))
        return rollforward_csv(conn, "fund", fund_id, f'{fund["number"]} {fund["name"]}', start, end)


@staff.get("/donors/{donor_id}/rollforward.csv")
def donor_rollforward_csv(request: Request, donor_id: int, start: str | None = None, end: str | None = None):
    with db(request) as conn:
        donor = one(conn, "SELECT * FROM donor WHERE id = %s", (donor_id,))
        return rollforward_csv(conn, "donor", donor_id, donor["name"], start, end)


# ---------- funds ----------

def fy_end_month(conn) -> int:
    found = rows(conn, "SELECT value FROM app_setting WHERE key = 'fiscal_year_end_month'")
    return int(found[0]["value"]) if found else 6


def fund_policy(fund: dict) -> spending.Policy:
    return spending.Policy(fund["spend_rate"], fund["spend_periods"], fund["spend_unit"], fund["spend_lag_months"],
                           underwater=fund.get("underwater_rule") or "spend", underwater_rate=fund.get("underwater_rate"),
                           fee_rate=fund.get("admin_fee_rate") or Decimal(0),
                           fee_mode=fund.get("admin_fee_mode") or "included")


def fund_spending(conn, fund: dict, today: date | None = None) -> tuple[spending.Policy | None, spending.Result | None]:
    """This fiscal year's spendable amount for a fund, from its value at each valuation.

    An operating fund spends by budget, so it has no policy and no result.
    """
    if fund["is_operating"]:
        return None, None
    # Cash waiting to be invested is still the fund's: gifts count in corpus from their date, so leaving
    # it out of the value would make the fund look underwater.
    history = [(r["period_end"], r["total_value"]) for r in allocations.value_history(conn, fund["id"])]
    start, end = spending.fiscal_year(today or date.today(), fy_end_month(conn))
    gifts = [(r["gift_date"], r["amount"]) for r in rows(conn, "SELECT gift_date, amount FROM gift WHERE fund_id = %s",
                                                         (fund["id"],))]
    policy = fund_policy(fund)
    return policy, spending.compute(policy, history, start, end, gifts=gifts, restriction=fund["restriction"])


@staff.post("/settings/fiscal-year")
def fiscal_year_save(request: Request, month: int = Form(...)):
    if not 1 <= month <= 12:
        raise HTTPException(status_code=400, detail="Pick a month")
    with db(request) as conn:
        conn.execute("""
            INSERT INTO app_setting (key, value) VALUES ('fiscal_year_end_month', %s)
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
        """, (str(month),))
    return RedirectResponse("/funds", status_code=303)


@staff.get("/funds", response_class=HTMLResponse)
def funds(request: Request):
    with db(request) as conn:
        items = rows(conn, """
            SELECT f.*,
                   coalesce((SELECT sum(amount) FROM gift WHERE fund_id = f.id), 0) AS given,
                   coalesce((SELECT sum(amount) FROM distribution
                             WHERE fund_id = f.id AND status = 'approved'), 0) AS distributed
            FROM fund f ORDER BY f.number
        """)
        for f in items:
            f["pool"] = allocations.describe(allocations.fund_mix(conn, f["id"]))
        fy_month = fy_end_month(conn)
    return render(request, "funds.html", nav="funds", funds=items, fy_month=fy_month)


@staff.get("/funds/{fund_id}", response_class=HTMLResponse)
def fund_detail(request: Request, fund_id: int):
    with db(request) as conn:
        fund = one(conn, """
            SELECT f.*, rt.campfire_tag_id AS restriction_tag_id, rt.tag_name AS restriction_tag_name
            FROM fund f LEFT JOIN restriction_tag rt ON rt.restriction = f.restriction WHERE f.id = %s
        """, (fund_id,))
        gifts = rows(conn, """
            SELECT g.*, d.name AS donor FROM gift g JOIN donor d ON d.id = g.donor_id
            WHERE g.fund_id = %s ORDER BY g.gift_date DESC, g.id DESC
        """, (fund_id,))
        dists = rows(conn, "SELECT * FROM distribution WHERE fund_id = %s ORDER BY created_at DESC", (fund_id,))
        open_pledges = pledge_split.with_funds(conn, rows(conn, """
            SELECT p.*, d.name AS donor FROM pledge p JOIN donor d ON d.id = p.donor_id
            WHERE p.status = 'active' AND (
                EXISTS (SELECT 1 FROM pledge_fund pf WHERE pf.pledge_id = p.id AND pf.fund_id = %(f)s)
                OR (p.fund_id = %(f)s AND NOT EXISTS (SELECT 1 FROM pledge_fund pf WHERE pf.pledge_id = p.id)))
            ORDER BY p.pledge_date DESC
        """, {"f": fund_id}))
        for p in open_pledges:  # a split pledge counts here only for this fund's share
            p["share"] = next(f for f in p["funds"] if f["fund_id"] == fund_id)
        mix = allocations.fund_mix(conn, fund_id)
        positions = allocations.positions(conn, fund_id)
        periods = allocations.value_history(conn, fund_id)
        valued = [p for p in positions if p["period_end"]]
        value = {"closing_balance": sum((p["closing_balance"] for p in valued), Decimal(0)),
                 "period_end": max(p["period_end"] for p in valued), "pools": len(valued)} if valued else None
        tx = transactions(conn, fund_ids=[fund_id])
        policy, spend = fund_spending(conn, fund)
        fy_month = fy_end_month(conn)
        rf = rollforward_ctx(request, conn, "fund", fund_id, f"/funds/{fund_id}")
    s = charts.SERIES
    labels = [period_label(p["period_end"], p["frequency"]) for p in periods]
    by_donor: dict[int, dict] = {}
    for g in gifts:
        d = by_donor.setdefault(g["donor_id"], {"donor_id": g["donor_id"], "donor": g["donor"], "amount": Decimal(0), "gifts": 0})
        d["amount"] += g["amount"]
        d["gifts"] += 1
    donors = sorted(by_donor.values(), key=lambda d: -d["amount"])
    if len(donors) > 8:  # fold the tail so no color is reused
        tail = donors[7:]
        donors = donors[:7] + [{"donor_id": None, "donor": f"{len(tail)} other donors",
                                "amount": sum(d["amount"] for d in tail), "gifts": sum(d["gifts"] for d in tail)}]
    total_gifts = sum((g["amount"] for g in gifts), Decimal(0))
    for i, d in enumerate(donors):
        d["color"] = s[i]
        d["share"] = d["amount"] / total_gifts if total_gifts else Decimal(0)
    fund_charts = {
        "value": charts.line_chart(labels, [
            charts.Series("Fund value", s[0], [p["total_value"] for p in periods]),
            charts.Series("Gifts to date", s[1], [p["gifts_to_date"] for p in periods]),
        ], "Fund value over time", w=860, h=300) if periods else None,
        "change": charts.stacked_columns(labels, [
            charts.Series("Gifts", s[0], [p["contributions"] for p in periods]),
            charts.Series("Investment return", s[1], [p["gain"] for p in periods]),
            charts.Series("Distributions", s[2], [-p["distributions"] for p in periods]),
        ], "What changed the fund's value each period", total_name="Change in value", filterable=True, w=1280, h=260) if periods else None,
        "donors": charts.segmented_bar([(d["donor"], d["amount"]) for d in donors], "Gifts by donor", legend=False),
    }
    stats = {
        "total_gifts": total_gifts,
        "growth": sum((p["gain"] for p in periods), Decimal(0)),
        "uninvested": sum((p["uninvested"] for p in positions), Decimal(0)),
        "pledged": sum((p["share"]["amount"] for p in open_pledges), Decimal(0)),
        "spend": spend.amount if spend else None,
    }
    return render(request, "fund_detail.html", nav="funds", fund=fund, gifts=gifts,
                  dists=dists, pledges=open_pledges, value=value, mix=mix, positions=positions,
                  periods=periods, charts=fund_charts, donors=donors, stats=stats,
                  tx=tx, tx_scope="fund", policy=policy, spend=spend, rf=rf,
                  policy_text=policy.describe(fy_month) if policy else None)


@staff.get("/funds/{fund_id}/edit", response_class=HTMLResponse)
def fund_edit_form(request: Request, fund_id: int):
    with db(request) as conn:
        fund = one(conn, "SELECT * FROM fund WHERE id = %s", (fund_id,))
        pools = rows(conn, "SELECT * FROM pool ORDER BY name")
        fy_month = fy_end_month(conn)
        fund["mix"] = {m["pool_id"]: format(m["pct"].normalize(), "f") for m in allocations.fund_mix(conn, fund_id)}
    return render(request, "fund_form.html", nav="funds", fund=fund, pools=pools, error=None, fy_month=fy_month)


@staff.post("/funds/{fund_id}/edit")
async def fund_edit(request: Request, fund_id: int):
    form = dict(await request.form())
    return fund_save(request, fund_id, form, **{k: form.get(k, v) for k, v in {
        "name": "", "restriction": "", "spend_rate": "", "spend_periods": "", "spend_unit": "",
        "spend_lag_months": "0", "is_operating": None, "underwater_rule": "spend", "underwater_rate": "",
        "admin_fee_rate": "0", "admin_fee_mode": "included"}.items()})


def fund_save(
    request: Request, fund_id: int, raw: dict,
    name: str = Form(...), restriction: str = Form(...), spend_rate: str = Form(...),
    spend_periods: str = Form(...), spend_unit: str = Form(...), spend_lag_months: str = Form("0"),
    is_operating: str | None = Form(None),
    underwater_rule: str = Form("spend"), underwater_rate: str = Form(""),
    admin_fee_rate: str = Form("0"), admin_fee_mode: str = Form("included"),
):
    with db(request) as conn:
        pool_ids = [p["id"] for p in rows(conn, "SELECT id FROM pool ORDER BY name")]
    form = {"name": name, "restriction": restriction, "is_operating": bool(is_operating),
            "mix": {pid: raw.get(f"pct_{pid}", "") for pid in pool_ids}}

    def pct_field(raw: str, label: str, upper: str) -> Decimal:
        try:
            v = Decimal(raw.strip().rstrip("%").strip() or "0") / 100
        except InvalidOperation:
            raise ValueError(f"{label} must be a number, for example 0.5") from None
        if not Decimal(0) <= v <= Decimal(upper):
            raise ValueError(f"{label} must be between 0% and {Decimal(upper) * 100:g}%")
        return v

    try:
        if not name.strip():
            raise ValueError("Give the fund a name")
        if restriction not in RESTRICTIONS:
            raise ValueError("Pick a restriction from the list")
        mix = allocations.parse_mix(raw, pool_ids)
        policy = None
        if not is_operating:  # an operating fund spends by budget; its saved policy is left as it was
            if spend_unit not in spending.UNITS:
                raise ValueError("Pick quarters or months for the spend basis")
            try:
                rate = Decimal(spend_rate.strip().rstrip("%")) / 100
            except InvalidOperation:
                raise ValueError("Spend rate must be a number, for example 4.5")
            if not Decimal(0) <= rate <= Decimal("0.2"):
                raise ValueError("Spend rate must be between 0% and 20%")
            if not spend_periods.strip().isdigit() or not 1 <= int(spend_periods) <= 60:
                raise ValueError("The spend basis length must be a whole number from 1 to 60")
            if not spend_lag_months.strip().isdigit() or not 0 <= int(spend_lag_months) <= 24:
                raise ValueError("The delay must be a whole number of months from 0 to 24")
            if underwater_rule not in spending.UNDERWATER_RULES:
                raise ValueError("Pick what happens when the fund is underwater")
            uw_rate = None
            if underwater_rule == "reduce":
                if not underwater_rate.strip():
                    raise ValueError("Enter the lower spend rate to use when the fund is underwater")
                uw_rate = pct_field(underwater_rate, "The underwater spend rate", "0.2")
                if uw_rate >= rate:
                    raise ValueError("The underwater spend rate should be lower than the normal spend rate")
            if admin_fee_mode not in spending.FEE_MODES:
                raise ValueError("Pick whether the admin fee is included in or added to the spend rate")
            fee_rate = pct_field(admin_fee_rate, "The admin fee", "0.05")
            if admin_fee_mode == "included" and fee_rate > rate:
                raise ValueError("An admin fee included in the spend rate can't be more than the spend rate")
            policy = (rate, int(spend_periods), spend_unit, int(spend_lag_months), underwater_rule, uw_rate,
                      fee_rate, admin_fee_mode)
    except ValueError as exc:
        with db(request) as conn:
            fund = one(conn, "SELECT * FROM fund WHERE id = %s", (fund_id,))
            pools = rows(conn, "SELECT * FROM pool ORDER BY name")
            fy_month = fy_end_month(conn)
        fund.update(form)
        if not is_operating:
            fund.update(spend_unit=spend_unit, spend_periods=spend_periods, spend_lag_months=spend_lag_months,
                        spend_rate_raw=spend_rate, underwater_rule=underwater_rule, underwater_rate_raw=underwater_rate,
                        admin_fee_rate_raw=admin_fee_rate, admin_fee_mode=admin_fee_mode)
        return render(request, "fund_form.html", status_code=400, nav="funds", fund=fund, pools=pools,
                      error=str(exc), fy_month=fy_month)
    with db(request) as conn:
        conn.execute("UPDATE fund SET name = %s, restriction = %s, is_operating = %s WHERE id = %s",
                     (name.strip(), restriction, bool(is_operating), fund_id))
        if policy:
            conn.execute("""
                UPDATE fund SET spend_rate = %s, spend_periods = %s, spend_unit = %s, spend_lag_months = %s,
                       underwater_rule = %s, underwater_rate = %s, admin_fee_rate = %s, admin_fee_mode = %s
                WHERE id = %s
            """, (*policy, fund_id))
        allocations.set_fund_mix(conn, fund_id, mix)
    return RedirectResponse(f"/funds/{fund_id}", status_code=303)


# ---------- donors ----------

@staff.get("/donors", response_class=HTMLResponse)
def donors(request: Request, q: str = ""):
    with db(request) as conn:
        items = rows(conn, """
            SELECT d.*, coalesce(sum(g.amount), 0) AS given, max(g.gift_date) AS last_gift,
                   (SELECT count(*) FROM pledge p WHERE p.donor_id = d.id AND p.status = 'active') AS pledges
            FROM donor d LEFT JOIN gift g ON g.donor_id = d.id
            WHERE %s = '' OR d.name ILIKE '%%' || %s || '%%' OR d.email ILIKE '%%' || %s || '%%'
            GROUP BY d.id ORDER BY d.name
        """, (q, q, q))
    return render(request, "donors.html", nav="donors", donors=items, q=q)


def campfire_tenant(conn) -> int | None:
    row = rows(conn, "SELECT tenant_id FROM campfire_connection WHERE revoked_at IS NULL "
                     "ORDER BY connected_at DESC LIMIT 1")
    return row[0]["tenant_id"] if row else None


def sync_url(conn, donor: dict) -> str | None:
    """Where the donor's and pledges' pages ask for a fresh read of invoices, when there's one to make."""
    if donor["demo"] or not donor["campfire_customer_id"] or campfire_tenant(conn) is None:
        return None
    return f"/donors/{donor['id']}/campfire-sync"


def customer_choices(conn) -> dict:
    """What the donor form and donor page need to offer Campfire customers."""
    tenant = campfire_tenant(conn)
    items = rows(conn, """
        SELECT c.id, c.name, c.email, d.name AS linked_to FROM campfire_customer c
        LEFT JOIN donor d ON d.campfire_customer_id = c.id
        WHERE c.tenant_id = %s ORDER BY lower(c.name)
    """, (tenant,)) if tenant else []
    synced = rows(conn, "SELECT max(synced_at) AS at FROM campfire_customer WHERE tenant_id = %s",
                  (tenant,))[0]["at"] if tenant else None
    return {"cf_connected": tenant is not None, "cf_customers": items, "cf_synced": synced}


def parse_customer_choice(value: str) -> str | int | None:
    """'new' = create in Campfire, a number = link that customer, blank = not now."""
    value = (value or "").strip()
    if value == "new":
        return "new"
    if value.isdigit():
        return int(value)
    return None


def apply_customer_choice(conn, donor_id: int, choice) -> str | None:
    """Link or create the donor's Campfire customer. Returns an error to show, or None."""
    if choice is None:
        return None
    from .main import campfire_client  # main imports this module
    from . import oauth

    tenant = campfire_tenant(conn)
    if tenant is None:
        return "Connect a Campfire workspace before linking customers."
    donor = one(conn, "SELECT * FROM donor WHERE id = %s", (donor_id,))
    if choice == "new":
        try:
            c = cust.create_customer(campfire_client(tenant), donor)
        except (cust.CustomerError, oauth.OAuthError) as exc:
            return str(exc)
        cust.remember(conn, tenant, c)
        conn.execute("UPDATE donor SET campfire_customer_id = %s WHERE id = %s", (c["id"], donor_id))
        return None
    if not one(conn, "SELECT id FROM campfire_customer WHERE id = %s AND tenant_id = %s", (choice, tenant)):
        return "That customer isn't in Lantern's copy of the Campfire list. Refresh the list and try again."
    other = cust.linked_elsewhere(conn, choice, donor_id)
    if other:
        return f"That Campfire customer is already linked to {other}."
    conn.execute("UPDATE donor SET campfire_customer_id = %s WHERE id = %s", (choice, donor_id))
    return None


@staff.get("/donors/new", response_class=HTMLResponse)
def donor_new_form(request: Request):
    with db(request) as conn:
        cc = customer_choices(conn)
    return render(request, "donor_form.html", nav="donors", donor={}, error=None,
                  customer_choice="new" if cc["cf_connected"] else "", **cc)


@staff.post("/donors/new")
def donor_new(
    request: Request, name: str = Form(...), kind: str = Form("individual"),
    email: str = Form(""), phone: str = Form(""), address: str = Form(""), notes: str = Form(""),
    restriction: str = Form(""), restriction_note: str = Form(""),
    customer: str = Form(""),
):
    choice = parse_customer_choice(customer)
    if kind not in DONOR_KINDS or not name.strip() or (restriction and restriction not in restrictions.CHOICES):
        with db(request) as conn:
            cc = customer_choices(conn)
        return render(request, "donor_form.html", status_code=400, nav="donors",
                      donor={"name": name, "kind": kind, "email": email, "phone": phone,
                             "address": address, "notes": notes, "restriction": restriction,
                             "restriction_note": restriction_note},
                      customer_choice=customer, error="A donor needs a name and a type.", **cc)
    with db(request) as conn:
        if isinstance(choice, int):
            other = cust.linked_elsewhere(conn, choice, None)
            if other:
                cc = customer_choices(conn)
                return render(request, "donor_form.html", status_code=400, nav="donors",
                              donor={"name": name, "kind": kind, "email": email, "phone": phone,
                                     "address": address, "notes": notes, "restriction": restriction,
                             "restriction_note": restriction_note},
                              customer_choice=customer, error=f"That Campfire customer is already linked to {other}.",
                              **cc)
        donor_id = conn.execute("""
            INSERT INTO donor (kind, name, email, phone, address, notes, restriction, restriction_note)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
        """, (kind, name.strip(), email.strip() or None, phone.strip() or None,
              address.strip() or None, notes.strip() or None, restriction or None,
              restriction_note.strip() or None)).fetchone()[0]
    with db(request) as conn:
        err = apply_customer_choice(conn, donor_id, choice)
    if err:
        return RedirectResponse(f"/donors/{donor_id}?cf_error={quote(err)}", status_code=303)
    return RedirectResponse(f"/donors/{donor_id}", status_code=303)


@staff.get("/donors/{donor_id}/edit", response_class=HTMLResponse)
def donor_edit_form(request: Request, donor_id: int):
    with db(request) as conn:
        donor = one(conn, "SELECT * FROM donor WHERE id = %s", (donor_id,))
    return render(request, "donor_form.html", nav="donors", donor=donor, error=None,
                  customer_choice="", cf_connected=False, cf_customers=[], cf_synced=None)


@staff.post("/donors/{donor_id}/edit")
def donor_edit(
    request: Request, donor_id: int, name: str = Form(...), kind: str = Form("individual"),
    email: str = Form(""), phone: str = Form(""), address: str = Form(""), notes: str = Form(""),
    restriction: str = Form(""), restriction_note: str = Form(""),
):
    """The donor's details. The Campfire customer link is changed on the donor's page.
    A changed restriction applies to new gifts and pledges; older ones keep theirs."""
    if kind not in DONOR_KINDS or not name.strip() or (restriction and restriction not in restrictions.CHOICES):
        return render(request, "donor_form.html", status_code=400, nav="donors",
                      donor={"id": donor_id, "name": name, "kind": kind, "email": email, "phone": phone,
                             "address": address, "notes": notes, "restriction": restriction,
                             "restriction_note": restriction_note},
                      customer_choice="", cf_connected=False, cf_customers=[], cf_synced=None,
                      error="A donor needs a name and a type.")
    with db(request) as conn:
        conn.execute("""UPDATE donor SET kind = %s, name = %s, email = %s, phone = %s, address = %s, notes = %s,
                               restriction = %s, restriction_note = %s
                        WHERE id = %s""", (kind, name.strip(), email.strip() or None, phone.strip() or None,
                                           address.strip() or None, notes.strip() or None, restriction or None,
                                           restriction_note.strip() or None, donor_id))
        err = sync_customer(conn, donor_id)
    if err:
        return RedirectResponse(f"/donors/{donor_id}?cf_error={quote(err)}", status_code=303)
    return RedirectResponse(f"/donors/{donor_id}", status_code=303)


def sync_customer(conn, donor_id: int) -> str | None:
    """After an edit, send the donor's details to their linked Campfire customer. Returns an error to show."""
    from .main import campfire_client  # main imports this module
    from . import oauth

    donor = one(conn, "SELECT * FROM donor WHERE id = %s", (donor_id,))
    if not donor["campfire_customer_id"] or donor["demo"]:
        return None
    tenant = campfire_tenant(conn)
    if tenant is None:
        return "Saved in Lantern. Connect Campfire to update the donor's Campfire customer too."
    try:
        c = cust.update_customer(campfire_client(tenant), int(donor["campfire_customer_id"]), donor)
    except (cust.CustomerError, oauth.OAuthError) as exc:
        return f"Saved in Lantern, but the Campfire customer wasn't updated. {exc}"
    cust.remember(conn, tenant, c)
    return None


@staff.post("/donors/{donor_id}/customer")
def donor_customer(request: Request, donor_id: int, customer: str = Form(""), action: str = Form("link")):
    with db(request) as conn:
        one(conn, "SELECT id FROM donor WHERE id = %s", (donor_id,))
        if action == "unlink":
            conn.execute("UPDATE donor SET campfire_customer_id = NULL WHERE id = %s", (donor_id,))
            return RedirectResponse(f"/donors/{donor_id}", status_code=303)
        choice = "new" if action == "create" else parse_customer_choice(customer)
        if choice is None:
            return RedirectResponse(f"/donors/{donor_id}?cf_error={quote('Pick a customer to link.')}",
                                    status_code=303)
        if choice == "new" and one(conn, "SELECT campfire_customer_id FROM donor WHERE id = %s FOR UPDATE",
                                   (donor_id,))["campfire_customer_id"]:
            # A second click waited for the first, which has already created the customer.
            return RedirectResponse(f"/donors/{donor_id}", status_code=303)
        err = apply_customer_choice(conn, donor_id, choice)
    if err:
        return RedirectResponse(f"/donors/{donor_id}?cf_error={quote(err)}", status_code=303)
    return RedirectResponse(f"/donors/{donor_id}", status_code=303)


@staff.post("/campfire/customers/refresh")
def customers_refresh(request: Request, back: str = Form("/donors")):
    from .main import campfire_client  # main imports this module
    from . import oauth

    if not back.startswith("/") or back.startswith("//"):
        back = "/donors"
    sep = "&" if "?" in back else "?"
    with db(request) as conn:
        tenant = campfire_tenant(conn)
    if tenant is None:
        return RedirectResponse(f"{back}{sep}cf_error={quote('Connect a Campfire workspace first.')}",
                                status_code=303)
    try:
        found = cust.fetch_customers(campfire_client(tenant))
    except (cust.CustomerError, oauth.OAuthError) as exc:
        return RedirectResponse(f"{back}{sep}cf_error={quote(str(exc))}", status_code=303)
    with db(request) as conn:
        cust.save_customers(conn, tenant, found)
    return RedirectResponse(back, status_code=303)


@staff.get("/donors/{donor_id}", response_class=HTMLResponse)
def donor_detail(request: Request, donor_id: int, cf_error: str | None = None, cf_note: str | None = None):
    with db(request) as conn:
        donor = one(conn, "SELECT * FROM donor WHERE id = %s", (donor_id,))
        cc = customer_choices(conn)
        linked = rows(conn, "SELECT id, name, email FROM campfire_customer WHERE id = %s",
                      (donor["campfire_customer_id"],)) if donor["campfire_customer_id"] else []
        gifts = rows(conn, """
            SELECT g.*, f.number || ' ' || f.name AS fund FROM gift g JOIN fund f ON f.id = g.fund_id
            WHERE g.donor_id = %s ORDER BY g.gift_date DESC, g.id DESC
        """, (donor_id,))
        donor_pledges = rows(conn, """
            SELECT p.*, a.name AS allocation,
                   (SELECT count(*) FROM pledge_fund pf WHERE pf.pledge_id = p.id) AS fund_count,
                   coalesce((SELECT sum(amount) FROM gift g WHERE g.pledge_id = p.id), 0) AS paid
            FROM pledge p LEFT JOIN fund_allocation a ON a.id = p.allocation_id
            WHERE p.donor_id = %s ORDER BY p.pledge_date DESC, p.id DESC
        """, (donor_id,))
        for p in donor_pledges:
            p["remaining"] = reports.pledge_position(p["total_amount"], p["paid"])
        campfire = pledge_invoices.for_donor(conn, donor_id, donor["campfire_customer_id"])
        sync = sync_url(conn, donor)
        rf = rollforward_ctx(request, conn, "donor", donor_id, f"/donors/{donor_id}")
        allocs = [a for a in fund_allocations.records(conn, donor_id) if a["donor_id"] == donor_id]
    total = sum((g["amount"] for g in gifts), Decimal(0))
    years = reports.by_year(gifts, "calendar", 12)
    chart_years = list(reversed(years))[-10:]
    year_chart = charts.bar_columns([y["label"] for y in chart_years], [y["total"] for y in chart_years],
                                    "Given", h=200) if years else None
    return render(request, "donor_detail.html", nav="donors", donor=donor, gifts=reports.donations(gifts),
                  pledges=donor_pledges, active_pledges=[p for p in donor_pledges if p["status"] == "active"],
                  total=total, years=years, year_chart=year_chart, rf=rf,
                  cf_error=cf_error, cf_note=cf_note, campfire=campfire, sync=sync, cf_linked=linked[0] if linked else None,
                  allocs=allocs, **cc)


# ---------- gifts ----------

def alloc_choices(conn) -> list[dict]:
    """Allocation records for the forms' pickers, as plain JSON."""
    return [{"id": a["id"], "name": a["name"], "label": a["label"], "donor_id": a["donor_id"], "is_default": bool(a["is_default"]),
             "lines": [{"fund_id": l["fund_id"], "pct": float(l["pct"])} for l in a["lines"]]}
            for a in fund_allocations.records(conn)]


def gift_form_lists(conn) -> dict:
    return {
        "donors": rows(conn, "SELECT id, name, restriction, restriction_note FROM donor ORDER BY name"),
        "funds": rows(conn, "SELECT id, number, name FROM fund ORDER BY number"),
        "pools": rows(conn, "SELECT id, name, unitized FROM pool ORDER BY name"),
        "mixes": {f: {p: format(v.normalize(), "f") for p, v in m.items()} for f, m in allocations.all_mixes(conn).items()},
        "allocs": alloc_choices(conn),
        "pledges": rows(conn, """
            SELECT p.id, d.name AS donor, p.total_amount,
                   coalesce((SELECT string_agg(pfn.number, ', ' ORDER BY pf.pct DESC, pfn.number)
                             FROM pledge_fund pf JOIN fund pfn ON pfn.id = pf.fund_id
                             WHERE pf.pledge_id = p.id), f.number) AS fund
            FROM pledge p JOIN donor d ON d.id = p.donor_id JOIN fund f ON f.id = p.fund_id
            WHERE p.status = 'active' ORDER BY d.name
        """),
    }


@staff.get("/gifts", response_class=HTMLResponse)
def gifts(request: Request, posted: str = ""):
    """Every gift, or with ?posted=no the ones not in Campfire yet. ?from= and ?to= are read by static/tables.js."""
    unposted = posted == "no"
    with db(request) as conn:
        items = rows(conn, """
            SELECT g.*, d.name AS donor, f.number || ' ' || f.name AS fund
            FROM gift g JOIN donor d ON d.id = g.donor_id JOIN fund f ON f.id = g.fund_id
            WHERE NOT %s OR g.campfire_je_id IS NULL
            ORDER BY g.gift_date DESC, g.id DESC
        """, (unposted,))
    return render(request, "gifts.html", nav="gifts", gifts=reports.donations(items), unposted=unposted)


@staff.get("/gifts/new", response_class=HTMLResponse)
def gift_new_form(request: Request, donor_id: int | None = None, pledge_id: int | None = None):
    with db(request) as conn:
        lists = gift_form_lists(conn)
        gift = {"donor_id": donor_id, "pledge_id": pledge_id, "gift_date": date.today().isoformat(), "method": "check"}
        if pledge_id:
            p = one(conn, "SELECT donor_id, fund_id FROM pledge WHERE id = %s", (pledge_id,))
            # The pledge's own split (not the donor's default), for the next amount due.
            due = pledge_split.next_due(conn, pledge_id)
            gift.update(donor_id=p["donor_id"], fund_id=p["fund_id"], allocation_id="none",
                        lines=pledge_split.payment_lines(conn, pledge_id, due) if due else None)
            mix = pledge_split.pool_mix(conn, pledge_id)
            if mix:
                gift.update(custom_allocation=True, mix={k: format(v.normalize(), "f") for k, v in mix.items()})
    return render(request, "gift_form.html", nav="gifts", gift=gift, error=None, **lists)


@staff.post("/gifts/new")
async def gift_new_post(request: Request):
    form = await request.form()
    raw = dict(form)
    fields = {k: raw.get(k, "") for k in ("gift_date", "method", "reference", "stock_symbol",
                                           "stock_shares", "memo", "pledge_id", "allocation_id", "total",
                                           "restriction", "restriction_note")}
    try:
        donor_id = int(raw.get("donor_id", ""))
    except ValueError:
        raise HTTPException(status_code=400, detail="Pick a donor") from None
    # One line per fund: fund_id and amount repeat, in the same order.
    lines = [(f.strip(), a.strip()) for f, a in zip(form.getlist("fund_id"), form.getlist("amount"))
             if f.strip() or a.strip()]
    return gift_new(request, raw, donor_id=donor_id, lines=lines, **fields)


def parse_gift_lines(lines: list[tuple[str, str]]) -> list[tuple[int, Decimal]]:
    """[(fund_id, amount)] from the form's fund lines; one fund once."""
    out, seen = [], set()
    for f, a in lines:
        if not f.isdigit():
            raise ValueError("Pick a fund on every line")
        if not a:
            raise ValueError("Every fund line needs an amount")
        fund_id = int(f)
        if fund_id in seen:
            raise ValueError("Each fund can appear only once in a gift; put its amounts together")
        seen.add(fund_id)
        out.append((fund_id, parse_amount(a)))
    if not out:
        raise ValueError("Pick a fund and an amount")
    return out


def save_donation(conn, *, donor_id: int, lines: list[tuple[int, Decimal]], pledge_id: int | None, when: date,
                  method: str, reference: str | None, classes: dict[int, str], restriction_note: str | None,
                  mixes: dict[int, dict[int, Decimal]], custom: bool, stock_symbol: str | None = None,
                  shares: Decimal | None = None, memo: str | None = None, allocation_id: int | None = None) -> int:
    """Save one donation: a gift row per fund, one receipt, each split into its pools. Returns its id."""
    donation_id = None
    for fund_id, value in lines:
        gift_id = conn.execute("""
            INSERT INTO gift (donor_id, fund_id, pledge_id, gift_date, amount, method, reference,
                              stock_symbol, stock_shares, memo, donation_id, allocation_id,
                              restriction, restriction_note)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
        """, (donor_id, fund_id, pledge_id, when, value, method, reference, stock_symbol, shares, memo,
              donation_id, allocation_id, classes[fund_id], restriction_note)).fetchone()[0]
        if donation_id is None:
            donation_id = gift_id
            conn.execute("UPDATE gift SET donation_id = id, receipt_number = %s WHERE id = %s",
                         (f"R-{when.year}-{gift_id:05d}", gift_id))
        else:
            conn.execute("UPDATE gift SET receipt_number = (SELECT receipt_number FROM gift WHERE id = %s) "
                         "WHERE id = %s", (donation_id, gift_id))
        allocations.set_gift_slices(conn, gift_id, value, mixes[fund_id], custom)
    return donation_id


def gift_new(
    request: Request, raw: dict, donor_id: int, lines: list[tuple[str, str]],
    gift_date: str = "", method: str = "", reference: str = "", stock_symbol: str = "",
    stock_shares: str = "", memo: str = "", pledge_id: str = "", allocation_id: str = "", total: str = "",
    restriction: str = "", restriction_note: str = "",
):
    form = {k: v for k, v in locals().items() if k not in ("request", "raw", "lines")}
    form["lines"] = [{"fund_id": int(f) if f.isdigit() else None, "amount": a} for f, a in lines] or [{}]
    form["fund_id"] = form["lines"][0].get("fund_id")
    custom = bool(raw.get("custom_allocation"))
    form["custom_allocation"] = custom
    form["mix"] = {int(k[4:]): v for k, v in raw.items() if k.startswith("pct_") and k[4:].isdigit()}
    try:
        parsed = parse_gift_lines(lines)
        when = parse_date(gift_date, "Gift date")
        if method not in METHODS:
            raise ValueError("Pick a payment method")
        shares = None
        if method == "stock":
            if not stock_symbol.strip() or not stock_shares.strip():
                raise ValueError("A stock gift needs the symbol and the number of shares")
            try:
                shares = Decimal(stock_shares)
            except InvalidOperation:
                raise ValueError("Shares must be a number") from None
        pledge = int(pledge_id) if pledge_id else None
        if len(parsed) > 1:
            if custom:
                raise ValueError("A gift split across funds follows each fund's default pool mix. "
                                 "Untick its own allocation, or record the funds as separate gifts.")
        with db(request) as conn:
            mixes = allocations.all_mixes(conn)
            own = {f: restrictions.fund_class(conn, f) for f, _ in parsed}
            if pledge:  # a payment keeps its pledge's restriction
                pledged = {x["fund_id"]: x["restriction"] for x in pledge_split.funds(conn, pledge)}
                classes = {f: pledged.get(f, own[f]) for f in own}
                r_note = one(conn, "SELECT restriction_note FROM pledge WHERE id = %s", (pledge,))["restriction_note"]
            else:
                chosen, r_note = restrictions.for_new(conn, donor_id, restriction, restriction_note)
                classes = {f: restrictions.resolve(chosen, own[f]) for f in own}
            if custom:
                custom_mix = allocations.parse_mix(raw, [p["id"] for p in rows(conn, "SELECT id FROM pool")])
            for fund_id, _ in parsed:
                if not custom and not mixes.get(fund_id):
                    name = one(conn, "SELECT number || ' ' || name AS n FROM fund WHERE id = %s", (fund_id,))["n"]
                    raise ValueError(f"{name} has no default pool mix yet. Set one on the fund"
                                     + (", or give this gift its own." if len(parsed) == 1 else "."))
    except ValueError as exc:
        with db(request) as conn:
            lists = gift_form_lists(conn)
        return render(request, "gift_form.html", status_code=400, nav="gifts", gift=form,
                      error=str(exc), **lists)
    with db(request) as conn:
        # Remember which allocation record filled the lines, if it is one this donor can use.
        alloc = int(allocation_id) if allocation_id.isdigit() else None
        if alloc and not rows(conn, "SELECT 1 FROM fund_allocation WHERE id = %s AND (donor_id IS NULL OR donor_id = %s)",
                              (alloc, donor_id)):
            alloc = None
        donation_id = save_donation(
            conn, donor_id=donor_id, lines=parsed, pledge_id=pledge, when=when, method=method,
            reference=reference.strip() or None, stock_symbol=stock_symbol.strip().upper() or None, shares=shares,
            memo=memo.strip() or None, allocation_id=alloc, classes=classes, restriction_note=r_note,
            mixes={f: custom_mix if custom else mixes[f] for f, _ in parsed}, custom=custom)
    return RedirectResponse(f"/gifts/{donation_id}/receipt", status_code=303)


@staff.post("/gifts/{gift_id}/invest/retry")
def gift_invest_retry(request: Request, gift_id: int):
    """Campfire never answered and staff checked the entry isn't there, so offer the button again."""
    with db(request) as conn:
        donation_id = one(conn, "SELECT donation_id FROM gift WHERE id = %s", (gift_id,))["donation_id"] or gift_id
        gift_journals.retry_transfer(conn, donation_id)
    return RedirectResponse(f"/gifts/{donation_id}/receipt#transfer", status_code=303)


def connected_tenant_entity(conn):
    found = rows(conn, "SELECT tenant_id FROM campfire_connection WHERE revoked_at IS NULL "
                       "ORDER BY connected_at DESC LIMIT 1")
    setting = rows(conn, "SELECT value FROM app_setting WHERE key = 'campfire_entity_id'")
    return (found[0]["tenant_id"] if found else None), (int(setting[0]["value"]) if setting else None)


@staff.get("/gifts/{gift_id}/receipt", response_class=HTMLResponse)
def gift_receipt(request: Request, gift_id: int, post_error: str | None = None, posted: int = 0,
                 invest_error: str | None = None, invested: int = 0,
                 restrict_error: str | None = None, reclassed: int = 0):
    with db(request) as conn:
        lead = one(conn, "SELECT donation_id FROM gift WHERE id = %s", (gift_id,))
        donation_id = lead["donation_id"] or gift_id
        lines = gift_journals.donation_rows(conn, donation_id)
        gift = one(conn, """
            SELECT g.*, d.name AS donor, d.address, f.name AS fund
            FROM gift g JOIN donor d ON d.id = g.donor_id JOIN fund f ON f.id = g.fund_id
            WHERE g.id = %s
        """, (donation_id,))
        gift["total"] = sum((l["amount"] for l in lines), Decimal(0))
        head = letterhead(conn)
        entry = gift_journals.build_entry(conn, donation_id)
        why = gift_journals.blocker(lines)
        transfer = gift_journals.build_transfer(conn, donation_id)
        transfer_why = gift_journals.transfer_blocker(conn, lines, entry)
        payment = pledge_payments.campfire_payment(conn, donation_id) if gift["pledge_id"] else None
        valued = pledge_payments.valued_pools(conn, donation_id, gift["gift_date"])
        differs = pledge_differences.for_payment(conn, donation_id) if gift["pledge_id"] else []
        tenant, _ = connected_tenant_entity(conn)
        reclass = [{"gift": l, "blocked": restrictions.reclass_blocker(conn, l),
                    "entry": restrictions.build_reclass(conn, l, date.today())}
                   for l in lines if restrictions.pending(l)]
        posting.label_tags(conn, entry, transfer, *(x["entry"] for x in reclass))
        ids = [l["id"] for l in lines]
        changes = rows(conn, """SELECT c.*, f.number || ' ' || f.name AS fund FROM gift_restriction_change c
                                JOIN gift g ON g.id = c.gift_id JOIN fund f ON f.id = g.fund_id
                                WHERE c.gift_id = ANY(%s) ORDER BY c.id DESC""", (ids,))
        reclasses = rows(conn, """SELECT r.*, f.number || ' ' || f.name AS fund FROM gift_reclass r
                                  JOIN gift g ON g.id = r.gift_id JOIN fund f ON f.id = g.fund_id
                                  WHERE r.gift_id = ANY(%s) AND r.status = 'posted' ORDER BY r.id DESC""", (ids,))
    return render(request, "receipt.html", nav="gifts", gift=gift, lines=lines, letterhead=head,
                  entry=entry, blocked=why, connected=tenant is not None, post_error=post_error, posted=posted,
                  transfer=transfer, transfer_blocked=transfer_why, invest_error=invest_error, invested=invested,
                  today=date.today(), reclass=reclass, changes=changes, reclasses=reclasses,
                  restrict_error=restrict_error, reclassed=reclassed, payment=payment, valued=valued, differs=differs)


@staff.post("/gifts/{gift_id}/restriction")
def gift_restriction(request: Request, gift_id: int, restriction: str = Form(""), restriction_note: str = Form(""),
                     reason: str = Form("")):
    """Update one contribution's restriction. A posted gift then needs a reclassifying entry."""
    try:
        with db(request) as conn:
            one(conn, "SELECT id FROM gift WHERE id = %s", (gift_id,))
            restrictions.change_gift(conn, gift_id, restriction, restriction_note, reason)
    except ValueError as exc:
        return gift_receipt(request, gift_id, restrict_error=str(exc))
    return RedirectResponse(f"/gifts/{gift_id}/receipt#restriction", status_code=303)


@staff.post("/gifts/{gift_id}/reclass")
def gift_reclass(request: Request, gift_id: int, entry_date: str = Form("")):
    """Post the entry that moves a posted gift into its updated net asset class."""
    from .main import campfire_client  # main imports this module
    from . import oauth

    with db(request) as conn:
        donation_id = one(conn, "SELECT donation_id FROM gift WHERE id = %s", (gift_id,))["donation_id"] or gift_id
        gift = next(g for g in gift_journals.donation_rows(conn, donation_id) if g["id"] == gift_id)
        tenant, entity = connected_tenant_entity(conn)
        if tenant is None or entity is None:
            return gift_receipt(request, gift_id, restrict_error="Connect a Campfire workspace first.")
        client = campfire_client(tenant)
        try:
            when = parse_date(entry_date, "Entry date")
            e = restrictions.post_reclass(conn, client, gift, coa.fetch_all(client), entity, when)
        except (ValueError, journals.JournalError, coa.CoaError, oauth.OAuthError) as exc:
            return gift_receipt(request, gift_id, restrict_error=str(exc))
    if e.status != "posted":
        return gift_receipt(request, gift_id, restrict_error=e.error or "Posting started; check Campfire before trying again.")
    return RedirectResponse(f"/gifts/{gift_id}/receipt?reclassed=1#restriction", status_code=303)


@staff.post("/gifts/{gift_id}/post")
def gift_post(request: Request, gift_id: int):
    """Post the donation's journal to Campfire. A posted donation is never posted again."""
    from .main import campfire_client  # main imports this module
    from . import oauth

    with db(request) as conn:
        donation_id = one(conn, "SELECT donation_id FROM gift WHERE id = %s", (gift_id,))["donation_id"] or gift_id
        tenant, entity = connected_tenant_entity(conn)
        if tenant is None or entity is None:
            return gift_receipt(request, donation_id, post_error="Connect a Campfire workspace first.")
        client = campfire_client(tenant)
        try:
            accounts = coa.fetch_all(client)
            e = gift_journals.post(conn, client, donation_id, accounts, entity)
        except (journals.JournalError, coa.CoaError, oauth.OAuthError) as exc:
            return gift_receipt(request, donation_id, post_error=str(exc))
    if e.status == "failed":
        return gift_receipt(request, donation_id, post_error=e.error)
    return RedirectResponse(f"/gifts/{donation_id}/receipt?posted=1#journal", status_code=303)


@staff.post("/gifts/{gift_id}/invest")
async def gift_invest(request: Request, gift_id: int):
    """Post the entry that moves the donation from Gifts awaiting investment into its pools."""
    from .main import campfire_client  # main imports this module
    from . import oauth

    form = await request.form()
    with db(request) as conn:
        donation_id = one(conn, "SELECT donation_id FROM gift WHERE id = %s", (gift_id,))["donation_id"] or gift_id
        try:
            invested_on = date.fromisoformat(str(form.get("invested_on") or ""))
        except ValueError:
            return gift_receipt(request, donation_id, invest_error="Enter the date the money was invested.")
        tenant, entity = connected_tenant_entity(conn)
        if tenant is None or entity is None:
            return gift_receipt(request, donation_id, invest_error="Connect a Campfire workspace first.")
        client = campfire_client(tenant)
        try:
            accounts = coa.fetch_all(client)
            e = gift_journals.post_transfer(conn, client, donation_id, accounts, entity, invested_on)
        except (journals.JournalError, coa.CoaError, oauth.OAuthError) as exc:
            return gift_receipt(request, donation_id, invest_error=str(exc))
    if e.status == "failed":
        return gift_receipt(request, donation_id, invest_error=e.error)
    return RedirectResponse(f"/gifts/{donation_id}/receipt?invested=1#transfer", status_code=303)


@staff.get("/invest", response_class=HTMLResponse)
def ready_to_invest(request: Request, posted: str = "", problems: list[str] | None = None, ticked: list[int] | None = None,
                    invested_on: str = "", started: bool = False, done: list[int] | None = None):
    """Every gift and pledge payment waiting to go into the pools, to post together."""
    done = done or [int(x) for x in posted.split(",") if x.isdigit()]
    with db(request) as conn:
        items = batch_invest.waiting(conn)
        tenant, _ = connected_tenant_entity(conn)
        just = rows(conn, """SELECT t.donation_id AS id, t.invested_on, t.campfire_je_id, d.name AS donor, g.receipt_number,
                                    (SELECT sum(x.amount) FROM gift x WHERE coalesce(x.donation_id, x.id) = t.donation_id) AS amount
                             FROM gift_transfer t JOIN gift g ON g.id = t.donation_id JOIN donor d ON d.id = g.donor_id
                             WHERE t.donation_id = ANY(%s) AND t.status = 'posted' ORDER BY g.gift_date, g.id""", (done,))
    return render(request, "invest.html", status_code=400 if problems and not started else 200, nav="invest",
                  ready=[w for w in items if not w["blocked"]], not_ready=[w for w in items if w["blocked"]],
                  connected=tenant is not None, just=just, problems=problems or [], started=started,
                  ticked=ticked or [], invested_on=invested_on or date.today().isoformat())


@staff.post("/invest", response_class=HTMLResponse)
def invest_together(request: Request, donation: list[int] = Form(default=[]), invested_on: str = Form("")):
    """Post the investment entry of every ticked gift, one entry each, with one invested date."""
    from .main import campfire_client  # main imports this module
    from . import oauth

    def again(*why: str):
        return ready_to_invest(request, problems=list(why), ticked=donation, invested_on=invested_on)

    if not donation:
        return again("Tick at least one gift.")
    if len(set(donation)) > batch_invest.MOST:
        return again(f"Post up to {batch_invest.MOST} at a time.")
    try:
        when = date.fromisoformat(invested_on)
    except ValueError:
        return again("Enter the date the money was invested.")
    with db(request) as conn:
        tenant, entity = connected_tenant_entity(conn)
        if tenant is None or entity is None:
            return again("Connect a Campfire workspace first.")
        client = campfire_client(tenant)
        try:
            out = batch_invest.post_all(conn, client, donation, coa.fetch_all(client), entity, when)
        except (coa.CoaError, oauth.OAuthError) as exc:
            return again(str(exc))
    if not out.problems:
        return RedirectResponse(f"/invest?posted={','.join(map(str, out.posted))}", status_code=303)
    return ready_to_invest(request, problems=out.problems, started=out.started, done=out.posted, invested_on=invested_on,
                           ticked=[i for i in donation if i not in out.posted])


# ---------- pledges ----------

def pledge_form_lists(conn) -> dict:
    return {
        "donors": rows(conn, "SELECT id, name, restriction, restriction_note FROM donor ORDER BY name"),
        "funds": rows(conn, "SELECT id, number, name FROM fund ORDER BY number"),
        "pools": rows(conn, "SELECT id, name, unitized FROM pool ORDER BY name"),
        "mixes": {f: {p: format(v.normalize(), "f") for p, v in m.items()} for f, m in allocations.all_mixes(conn).items()},
        "allocs": alloc_choices(conn),
        "rate_table": [{"up_to": r["up_to_years"], "pct": float(r["rate"] * 100)} for r in pledge_rates.table(conn)],
    }


@staff.get("/pledges", response_class=HTMLResponse)
def pledges(request: Request, status: str = ""):
    """Every pledge, or with ?status=open the active ones that aren't paid in full."""
    open_only = status == "open"
    with db(request) as conn:
        items = rows(conn, """
            SELECT p.*, d.name AS donor,
                   CASE WHEN (SELECT count(*) FROM pledge_fund pf WHERE pf.pledge_id = p.id) > 1
                        THEN 'Split across ' || (SELECT count(*) FROM pledge_fund pf WHERE pf.pledge_id = p.id) || ' funds'
                        ELSE f.number || ' ' || f.name END AS fund,
                   coalesce((SELECT sum(amount) FROM gift WHERE pledge_id = p.id), 0) AS paid
            FROM pledge p JOIN donor d ON d.id = p.donor_id JOIN fund f ON f.id = p.fund_id
            ORDER BY p.pledge_date DESC, p.id DESC
        """)
        for p in items:
            p["differs"] = bool(pledge_differences.find(conn, p["id"]))
    for p in items:
        p["due"] = p["total_amount"] - p["paid"] if p["status"] == "active" else Decimal(0)
    if open_only:
        items = [p for p in items if p["due"]]
    return render(request, "pledges.html", nav="pledges", pledges=items, open_only=open_only,
                  cf_note=request.query_params.get("cf_note"))


@staff.get("/pledges/new", response_class=HTMLResponse)
def pledge_new_form(request: Request, donor_id: int | None = None):
    today = date.today().isoformat()
    form = {"donor_id": donor_id, "pledge_date": today, "first_due": today, "installments": "5",
            "frequency": "annual", "discount_rate": ""}
    return pledge_form_page(request, form, None)


@staff.post("/pledges/new")
async def pledge_new_post(request: Request):
    form = await request.form()
    raw = dict(form)
    return pledge_new(request, raw)


def pledge_split_choice(conn, raw: dict, pledge: dict | None = None) -> tuple[list[tuple[int, Decimal]], int | None, dict | None]:
    """The fund percents, the allocation record used (if any) and a pool mix of its own (if any)."""
    donor_id = int(raw.get("donor_id") or 0)
    alloc = str(raw.get("allocation_id", "")).strip()
    if alloc == "keep" and pledge:
        pcts = [(f["fund_id"], f["pct"]) for f in pledge_split.funds(conn, pledge["id"])]
        alloc_id = pledge["allocation_id"]
    elif alloc.isdigit():
        if not rows(conn, "SELECT 1 FROM fund_allocation WHERE id = %s AND (donor_id IS NULL OR donor_id = %s)",
                    (int(alloc), donor_id)):
            raise ValueError("Pick one of this donor's allocations, or one fund")
        pcts = [(l["fund_id"], l["pct"]) for l in fund_allocations.lines(conn, int(alloc))]
        if not pcts:
            raise ValueError("That allocation has no funds yet")
        alloc_id = int(alloc)
    else:
        fund = str(raw.get("fund_id", "")).strip()
        if not fund.isdigit():
            raise ValueError("Pick a fund, or an allocation that splits the pledge")
        pcts, alloc_id = [(int(fund), Decimal(100))], None
    mix = None
    if raw.get("custom_allocation"):
        if len(pcts) > 1:
            raise ValueError("A pledge split across funds follows each fund's default pool mix. "
                             "Untick its own allocation, or pledge to one fund.")
        mix = allocations.parse_mix(raw, [p["id"] for p in rows(conn, "SELECT id FROM pool")])
    else:
        mixes = allocations.all_mixes(conn)
        for fund_id, _ in pcts:
            if not mixes.get(fund_id):
                name = one(conn, "SELECT number || ' ' || name AS n FROM fund WHERE id = %s", (fund_id,))["n"]
                raise ValueError(f"{name} has no default pool mix yet. Set one on the fund"
                                 + (", or give this pledge its own." if len(pcts) == 1 else "."))
    return sorted(pcts, key=lambda x: -x[1]), alloc_id, mix


def pledge_form_page(request: Request, form: dict, pledge: dict | None, status_code: int = 200, preview=None, error=None):
    with db(request) as conn:
        lists = pledge_form_lists(conn)
        info = None
        if pledge:
            lists["donors"] = [d for d in lists["donors"] if d["id"] == pledge["donor_id"]]
            lists["allocs"].append(pledge_edit.kept_split(conn, pledge["id"]))
            info = pledge_contracts.load(conn, pledge["id"])
    return render(request, "pledge_form.html", status_code=status_code, nav="pledges", form=form, preview=preview,
                  error=error, pledge=pledge, linked=pledge_contracts.linked(info) if info else [], **lists)


@staff.get("/pledges/{pledge_id}/edit", response_class=HTMLResponse)
def pledge_edit_form(request: Request, pledge_id: int):
    with db(request) as conn:
        pledge = one(conn, "SELECT * FROM pledge WHERE id = %s", (pledge_id,))
        why = pledge_edit.edit_blocker(conn, pledge_id)
        form = pledge_edit.form(conn, pledge)
    if why:
        return RedirectResponse(f"/pledges/{pledge_id}?cf_error={quote(why)}", status_code=303)
    return pledge_form_page(request, form, pledge)


@staff.post("/pledges/{pledge_id}/edit")
async def pledge_edit_post(request: Request, pledge_id: int):
    raw = dict(await request.form())
    with db(request) as conn:
        pledge = one(conn, "SELECT * FROM pledge WHERE id = %s", (pledge_id,))
    raw["donor_id"] = str(pledge["donor_id"])  # A pledge under the wrong donor is deleted and entered again.
    return pledge_new(request, raw, pledge)


@staff.post("/pledges/{pledge_id}/delete")
def pledge_delete(request: Request, pledge_id: int):
    try:
        with db(request) as conn:
            one(conn, "SELECT id FROM pledge WHERE id = %s", (pledge_id,))
            note = pledge_edit.delete(conn, pledge_id)
    except ValueError as exc:
        return RedirectResponse(f"/pledges/{pledge_id}?cf_error={quote(str(exc))}", status_code=303)
    return RedirectResponse(f"/pledges?cf_note={quote(note)}", status_code=303)


def pledge_new(request: Request, raw: dict, pledge: dict | None = None):
    """Preview or save the pledge form: a new pledge, or changes to a saved one."""
    keys = ("donor_id", "fund_id", "allocation_id", "pledge_date", "total_amount", "installments", "frequency",
            "first_due", "discount_rate", "rate_note", "restriction", "restriction_note", "contract_name")
    form = {k: str(raw.get(k, "") or "") for k in keys}
    for k in ("donor_id", "fund_id"):
        form[k] = int(form[k]) if form[k].isdigit() else None
    form["custom_allocation"] = bool(raw.get("custom_allocation"))
    form["mix"] = {int(k[4:]): v for k, v in raw.items() if k.startswith("pct_") and k[4:].isdigit()}
    action = raw.get("action", "preview")
    try:
        if not form["donor_id"]:
            raise ValueError("Pick a donor")
        contract_name = pledge_contracts.clean_name(form["contract_name"])
        total = parse_amount(form["total_amount"], "Pledge amount")
        made = parse_date(form["pledge_date"], "Pledge date")
        first = parse_date(form["first_due"], "First payment date")
        if first < made:
            raise ValueError("The first payment can't be before the pledge date")
        try:
            installments = int(form["installments"])
        except ValueError:
            raise ValueError("Installments must be a whole number") from None
        if form["frequency"] not in pledge_math.MONTHS or installments < 1:
            raise ValueError("Pick how often the pledge is paid, and at least one installment")
        last_due = pledge_math.add_months(first, (installments - 1) * pledge_math.MONTHS[form["frequency"]])
        with db(request) as conn:
            table_rate = pledge_rates.rate_for(pledge_rates.table(conn), pledge_rates.term_years(made, last_due))
        typed = form["discount_rate"].strip().rstrip("%").strip()
        if typed:
            try:
                rate = Decimal(typed) / 100
            except InvalidOperation:
                raise ValueError("Discount rate must be a number") from None
            if rate < 0:
                raise ValueError("The discount rate cannot be negative")
        elif table_rate is not None:
            rate = table_rate
        elif (last_due - made).days > 365:
            raise ValueError("Enter a discount rate, or set pledge discount rates on Account setup")
        else:
            rate = Decimal(0)  # nothing is due after a year, so nothing is discounted
        source = "table" if table_rate is not None and rate == table_rate else "typed"
        # An edit that leaves the length alone keeps the rate fixed when the pledge was made, even if the table moved.
        kept = bool(pledge) and rate == pledge["discount_rate"] and made == pledge["pledge_date"] and last_due == \
            pledge_math.add_months(pledge["first_due"],
                                   (pledge["installments"] - 1) * pledge_math.MONTHS[pledge["frequency"]])
        if kept:
            source = pledge["rate_source"]
        form["rate_auto"] = source == "table"
        if not kept and table_rate is not None and rate != table_rate and not form["rate_note"].strip() \
                and (last_due - made).days > 365:
            raise ValueError(f"The rate table gives {table_rate * 100:.2f}% for a pledge this long. "
                             "Say why this pledge uses a different rate.")
        sched = pledge_math.schedule(total, installments, form["frequency"], first, made, rate)
        with db(request) as conn:
            pcts, alloc_id, mix = pledge_split_choice(conn, raw, pledge)
            if pledge and form["restriction"] == "keep":
                r_note = form["restriction_note"].strip() or None
                classes = pledge_edit.kept_classes(conn, pledge["id"], [f for f, _ in pcts])
            else:
                chosen, r_note = restrictions.for_new(conn, form["donor_id"], form["restriction"], form["restriction_note"])
                classes = {f: restrictions.resolve(chosen, restrictions.fund_class(conn, f)) for f, _ in pcts}
            names = {f["id"]: f"{f['number']} {f['name']}" for f in rows(conn, "SELECT id, number, name FROM fund")}
        pv = pledge_math.present_value(sched)
        if pledge and action == "save":
            with db(request) as conn:
                pledge_edit.save(conn, pledge["id"], {
                    "fund_id": pcts[0][0], "pledge_date": made, "total_amount": total, "installments": installments,
                    "frequency": form["frequency"], "first_due": first, "discount_rate": rate, "present_value": pv,
                    "allocation_id": alloc_id, "rate_source": source, "rate_note": form["rate_note"].strip() or None,
                    "restriction_note": r_note, "contract_name": contract_name}, sched, pcts, mix, classes)
            return RedirectResponse(f"/pledges/{pledge['id']}?cf_note={quote('Pledge updated.')}", status_code=303)
    except ValueError as exc:
        return pledge_form_page(request, form, pledge, status_code=400, error=str(exc))
    split = [{"fund": names[f], "pct": p, "amount": a, "restriction": classes[f]}
             for (f, p), (_, a) in zip(pcts, fund_allocations.split(total, pcts))]
    if action != "save":
        return pledge_form_page(request, form, pledge, preview={
            "rows": sched, "pv": pv, "total": total, "discount": total - pv, "split": split})
    with db(request) as conn:
        pledge_id = conn.execute("""
            INSERT INTO pledge (donor_id, fund_id, pledge_date, total_amount, installments, frequency,
                                first_due, discount_rate, present_value, allocation_id, rate_source, rate_note,
                                restriction_note, contract_name)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
        """, (form["donor_id"], pcts[0][0], made, total, installments, form["frequency"], first, rate, pv,
              alloc_id, source, form["rate_note"].strip() or None, r_note, contract_name)).fetchone()[0]
        for r in sched:
            conn.execute(
                "INSERT INTO pledge_installment (pledge_id, seq, due_date, amount) VALUES (%s, %s, %s, %s)",
                (pledge_id, r.seq, r.due_date, r.amount),
            )
        pledge_split.save(conn, pledge_id, pcts, mix, classes)
    return RedirectResponse(f"/pledges/{pledge_id}", status_code=303)


def last_month_end(today: date) -> date:
    return date(today.year, today.month, 1) - timedelta(days=1)


@staff.get("/pledges/unwind", response_class=HTMLResponse)
def pledge_unwind_page(request: Request, through: str | None = None, cf_error: str | None = None,
                       cf_note: str | None = None):
    today = date.today()
    try:
        when = pledge_journals.month_end(date.fromisoformat(through + "-01" if len(through) == 7 else through)) \
            if through else last_month_end(today)
    except ValueError:
        when = last_month_end(today)
    with db(request) as conn:
        entry, _, parts = pledge_journals.build_unwind(conn, when)
        why = pledge_journals.unwind_blocker(conn, when, today)
        past = pledge_journals.history(conn)
        release, _, released = pledge_journals.build_release(conn, when)
        release_why = pledge_journals.release_blocker(conn, when, today)
        posting.label_tags(conn, entry, release)
        release_past = pledge_journals.release_history(conn)
        tenant, _ = connected_tenant_entity(conn)
    return render(request, "pledge_unwind.html", nav="pledges", through=when, entry=entry, parts=parts, blocked=why,
                  history=past, release=release, released=released, release_blocked=release_why,
                  release_history=release_past, connected=tenant is not None, cf_error=cf_error, cf_note=cf_note)


@staff.post("/pledges/unwind")
def pledge_unwind_post(request: Request, through: str = Form(...)):
    from .main import campfire_client  # main imports this module
    from . import oauth

    when = pledge_journals.month_end(date.fromisoformat(through))
    back = f"/pledges/unwind?through={when.isoformat()}"
    with db(request) as conn:
        tenant, entity = connected_tenant_entity(conn)
        if tenant is None or entity is None:
            return RedirectResponse(f"{back}&cf_error={quote('Connect a Campfire workspace first.')}", status_code=303)
        client = campfire_client(tenant)
        try:
            e = pledge_journals.post_unwind(conn, client, when, coa.fetch_all(client), entity, date.today())
        except (journals.JournalError, coa.CoaError, oauth.OAuthError) as exc:
            return RedirectResponse(f"{back}&cf_error={quote(str(exc))}", status_code=303)
    if e.status == "failed":
        return RedirectResponse(f"{back}&cf_error={quote(e.error)}", status_code=303)
    return RedirectResponse(f"{back}&cf_note={quote('Posted the discount unwind to Campfire.')}", status_code=303)


@staff.post("/pledges/release")
def pledge_release_post(request: Request, through: str = Form(...)):
    from .main import campfire_client  # main imports this module
    from . import oauth

    when = pledge_journals.month_end(date.fromisoformat(through))
    back = f"/pledges/unwind?through={when.isoformat()}"
    with db(request) as conn:
        tenant, entity = connected_tenant_entity(conn)
        if tenant is None or entity is None:
            return RedirectResponse(f"{back}&cf_error={quote('Connect a Campfire workspace first.')}", status_code=303)
        client = campfire_client(tenant)
        try:
            e = pledge_journals.post_release(conn, client, when, coa.fetch_all(client), entity, date.today())
        except (journals.JournalError, coa.CoaError, oauth.OAuthError) as exc:
            return RedirectResponse(f"{back}&cf_error={quote(str(exc))}", status_code=303)
    if e.status == "failed":
        return RedirectResponse(f"{back}&cf_error={quote(e.error)}", status_code=303)
    return RedirectResponse(f"{back}&cf_note={quote('Posted the release from restriction to Campfire.')}#release",
                            status_code=303)


@staff.get("/pledges/{pledge_id}", response_class=HTMLResponse)
def pledge_detail(request: Request, pledge_id: int):
    with db(request) as conn:
        pledge = one(conn, """
            SELECT p.*, d.name AS donor, f.number || ' ' || f.name AS fund
            FROM pledge p JOIN donor d ON d.id = p.donor_id JOIN fund f ON f.id = p.fund_id
            WHERE p.id = %s
        """, (pledge_id,))
        sched = rows(conn, "SELECT * FROM pledge_installment WHERE pledge_id = %s ORDER BY seq", (pledge_id,))
        payments = pledge_payments.recorded(conn, pledge_id)
        received = pledge_payments.received(conn, pledge_id)
        donor = one(conn, "SELECT id, campfire_customer_id, demo FROM donor WHERE id = %s", (pledge["donor_id"],))
        sync = sync_url(conn, donor)
        customer_id = donor["campfire_customer_id"]
        contracts = pledge_invoices.contracts_for(conn, int(customer_id)) if customer_id else []
        contract_ids = [r["campfire_contract_id"] for r in rows(
            conn, "SELECT campfire_contract_id FROM pledge_contract WHERE pledge_id = %s ORDER BY fund_id", (pledge_id,))]
        if pledge["campfire_contract_id"] and pledge["campfire_contract_id"] not in contract_ids:
            contract_ids.append(pledge["campfire_contract_id"])
        billed = pledge_invoices.for_contract(conn, contract_ids) if contract_ids else None
        matched, unmatched = pledge_invoices.match_schedule(sched, billed["invoices"] if billed else [])
        contract_ids = list(dict.fromkeys(contract_ids))
        differs = [d for d in pledge_differences.find(conn, pledge_id) if d["kind"] != "schedule"]  # the schedule says that
        lines_unread = pledge_differences.unread(conn, pledge_id)
        pc_info = pledge_contracts.load(conn, pledge_id)
        contract_blocker = pledge_contracts.blocker(pc_info)
        old_contracts = pledge_contracts.old_contracts(pc_info)
        retired_contracts = pledge_contracts.retired(conn, pledge_id)
        sheet = pledge_contracts.setup_sheet(conn, pledge_id) \
            if customer_id and not contract_ids and not pledge["campfire_contract_number"] else None
        split = pledge_split.funds(conn, pledge_id)
        journal = pledge_journals.build_entry(conn, pledge_id)
        posting.label_tags(conn, journal)
        journal_blocked = pledge_journals.blocker(pledge_journals.load(conn, pledge_id))
        restriction_locked = restrictions.pledge_locked(conn, pledge_id)
        edit_blocker = pledge_edit.edit_blocker(conn, pledge_id)
        delete_blocker = pledge_edit.delete_blocker(conn, pledge_id)
        tenant_id, _ = connected_tenant_entity(conn)
        unwound = rows(conn, "SELECT coalesce(sum(amount), 0) AS s FROM pledge_unwind_line WHERE pledge_id = %s",
                       (pledge_id,))[0]["s"]
        own_mix = pledge_split.pool_mix(conn, pledge_id)
        pool_names = {r["id"]: r["name"] for r in rows(conn, "SELECT id, name FROM pool")}
        alloc_name = one(conn, "SELECT name FROM fund_allocation WHERE id = %s", (pledge["allocation_id"],))["name"] \
            if pledge["allocation_id"] else None
    paid = sum((g["amount"] for g in payments), Decimal(0))
    return render(request, "pledge_detail.html", nav="pledges", pledge=pledge, restriction_locked=restriction_locked, schedule=sched,
                  time_restricted=any(f["restriction"] == pledge_journals.UNRESTRICTED for f in split),
                  payments=payments, received={p["id"]: p for p in received},
                  to_record=[p for p in received if not p["donation_id"]], paid=paid, customer_id=customer_id, contracts=contracts, billed=billed,
                  sync=sync, matched=matched, unmatched=unmatched, differs=differs, lines_unread=lines_unread, contract_ids=contract_ids,
                  contract_blocker=contract_blocker, split=split,
                  contract_name=pledge_contracts.contract_name(pc_info), default_name=pledge_contracts.default_name(pc_info),
                  can_rename=pledge_contracts.can_rename(pc_info), old_contracts=old_contracts,
                  retired_contracts=retired_contracts, linked=pledge_contracts.linked(pc_info),
                  edit_blocker=edit_blocker, delete_blocker=delete_blocker, sheet=sheet, alloc_name=alloc_name,
                  journal=journal, journal_blocked=journal_blocked, connected=tenant_id is not None, unwound=unwound,
                  own_mix=[{"pool": pool_names[k], "pct": v} for k, v in own_mix.items()],
                  cf_error=request.query_params.get("cf_error"), cf_note=request.query_params.get("cf_note"))


@staff.post("/pledges/{pledge_id}/restriction")
def pledge_restriction_save(request: Request, pledge_id: int, restriction: str = Form(""),
                            restriction_note: str = Form("")):
    try:
        with db(request) as conn:
            one(conn, "SELECT id FROM pledge WHERE id = %s", (pledge_id,))
            restrictions.change_pledge(conn, pledge_id, restriction, restriction_note)
    except ValueError as exc:
        return RedirectResponse(f"/pledges/{pledge_id}?cf_error={quote(str(exc))}", status_code=303)
    return RedirectResponse(f"/pledges/{pledge_id}", status_code=303)


@staff.post("/pledges/{pledge_id}/contract-name")
def pledge_contract_name_save(request: Request, pledge_id: int, contract_name: str = Form("")):
    back = f"/pledges/{pledge_id}"
    try:
        with db(request) as conn:
            one(conn, "SELECT id FROM pledge WHERE id = %s", (pledge_id,))
            pledge_contracts.rename(conn, pledge_id, contract_name)
    except ValueError as exc:
        return RedirectResponse(f"{back}?cf_error={quote(str(exc))}", status_code=303)
    return RedirectResponse(f"{back}#contract-name", status_code=303)


@staff.post("/pledges/{pledge_id}/post")
def pledge_post(request: Request, pledge_id: int):
    """Post the journal that books the pledge: receivable, discount and contribution revenue."""
    from .main import campfire_client  # main imports this module
    from . import oauth

    back = f"/pledges/{pledge_id}"
    with db(request) as conn:
        tenant, entity = connected_tenant_entity(conn)
        if tenant is None or entity is None:
            return RedirectResponse(f"{back}?cf_error={quote('Connect a Campfire workspace first.')}#journal", status_code=303)
        client = campfire_client(tenant)
        try:
            e = pledge_journals.post(conn, client, pledge_id, coa.fetch_all(client), entity)
        except (journals.JournalError, coa.CoaError, oauth.OAuthError) as exc:
            return RedirectResponse(f"{back}?cf_error={quote(str(exc))}#journal", status_code=303)
    if e.status == "failed":
        return RedirectResponse(f"{back}?cf_error={quote(e.error)}#journal", status_code=303)
    return RedirectResponse(f"{back}?cf_note={quote('Posted the pledge journal to Campfire.')}#journal", status_code=303)


def read_donor_invoices(conn, donor_id: int, back: str) -> RedirectResponse:
    """Read the donor's contract-linked invoices and payments from Campfire. Never writes there."""
    from .main import campfire_client  # main imports this module
    from . import oauth

    donor = one(conn, "SELECT campfire_customer_id FROM donor WHERE id = %s", (donor_id,))
    if not donor["campfire_customer_id"]:
        return RedirectResponse(f"{back}?cf_error={quote('Link the donor to a Campfire customer first.')}",
                                status_code=303)
    tenant = campfire_tenant(conn)
    if tenant is None:
        return RedirectResponse(f"{back}?cf_error={quote('Connect Campfire first.')}", status_code=303)
    try:
        n = pledge_invoices.refresh(conn, campfire_client(tenant), tenant, int(donor["campfire_customer_id"]))
        pledge_contracts.resolve_numbers(conn)
    except (pledge_invoices.InvoiceError, oauth.OAuthError) as exc:
        return RedirectResponse(f"{back}?cf_error={quote(str(exc))}", status_code=303)
    note = f"Read {n} contract invoice{'s' if n != 1 else ''} from Campfire."
    return RedirectResponse(f"{back}?cf_note={quote(note)}", status_code=303)


@staff.post("/pledges/{pledge_id}/payments/{payment_id}")
def pledge_record_payment(request: Request, pledge_id: int, payment_id: int, match: str = Form(""), another: str = Form("")):
    """Record a payment Campfire received on the pledge's invoice, or match it to one typed in by hand."""
    try:
        with db(request) as conn:
            one(conn, "SELECT id FROM pledge WHERE id = %s", (pledge_id,))
            if match:
                donation_id = int(match) if match.isdigit() else 0
                pledge_payments.match(conn, pledge_id, payment_id, donation_id)
            else:
                donation_id = pledge_payments.record(conn, pledge_id, payment_id, bool(another))
    except ValueError as exc:
        return RedirectResponse(f"/pledges/{pledge_id}?cf_error={quote(str(exc))}", status_code=303)
    return RedirectResponse(f"/gifts/{donation_id}/receipt#transfer", status_code=303)


@staff.post("/pledges/{pledge_id}/campfire-refresh")
def pledge_campfire_refresh(request: Request, pledge_id: int):
    with db(request) as conn:
        pledge = one(conn, "SELECT donor_id FROM pledge WHERE id = %s", (pledge_id,))
        return read_donor_invoices(conn, pledge["donor_id"], f"/pledges/{pledge_id}")


@staff.post("/donors/{donor_id}/campfire-refresh")
def donor_campfire_refresh(request: Request, donor_id: int):
    with db(request) as conn:
        return read_donor_invoices(conn, donor_id, f"/donors/{donor_id}")


@staff.post("/donors/{donor_id}/campfire-sync")
def donor_campfire_sync(request: Request, donor_id: int):
    """The read a pledge or donor page makes each time it opens (Dave, 2026-12-31). The page shows
    what's saved while this runs (static/live.js), so no database connection is held for Campfire."""
    from .main import campfire_client  # main imports this module
    from . import oauth

    with db(request) as conn:
        donor = one(conn, "SELECT campfire_customer_id, demo FROM donor WHERE id = %s", (donor_id,))
        tenant, customer = campfire_tenant(conn), donor["campfire_customer_id"]
        if tenant is None or not customer or donor["demo"]:
            return JSONResponse({"ok": False, "error": "This donor isn't connected to Campfire."})
        customer = int(customer)
        before = pledge_invoices.known(conn, tenant, customer)
    try:
        found = pledge_invoices.fetch(campfire_client(tenant), customer, before)
    except httpx.TransportError:
        return JSONResponse({"ok": False, "error": "Campfire didn't answer."})
    except (pledge_invoices.InvoiceError, oauth.OAuthError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)})
    with db(request) as conn:
        waiting = "SELECT count(*) FROM pledge WHERE campfire_contract_number IS NOT NULL AND campfire_contract_id IS NULL"
        unresolved = conn.execute(waiting).fetchone()[0]
        pledge_invoices.save(conn, tenant, customer, *found)
        pledge_contracts.resolve_numbers(conn)
        changed = (pledge_invoices.known(conn, tenant, customer) != before or bool(found[1])
                   or conn.execute(waiting).fetchone()[0] != unresolved)
    return JSONResponse({"ok": True, "changed": changed})


@staff.post("/pledges/{pledge_id}/campfire-contract")
def pledge_create_contract(request: Request, pledge_id: int, contract_name: str | None = Form(None)):
    """Start the pledge's Revenue 2.0 contract in Campfire, as Pending review. A name typed on the
    page but not saved yet comes along, so it isn't lost."""
    from .main import campfire_client  # main imports this module
    from . import oauth

    back = f"/pledges/{pledge_id}"
    with db(request) as conn:
        tenant, entity = connected_tenant_entity(conn)
        if tenant is None or entity is None:
            return RedirectResponse(f"{back}?cf_error={quote('Connect Campfire first.')}", status_code=303)
        try:
            if contract_name is not None and pledge_contracts.can_rename(pledge_contracts.load(conn, pledge_id)):
                pledge_contracts.rename(conn, pledge_id, contract_name)
            made = pledge_contracts.create(conn, campfire_client(tenant), pledge_id, entity)
        except (pledge_contracts.ContractError, oauth.OAuthError, ValueError) as exc:
            return RedirectResponse(f"{back}?cf_error={quote(str(exc))}", status_code=303)
    note = (f"Created Campfire contract {made} as Pending review, with a line per fund. Check it in Campfire "
            "under Revenue, then make it active to start billing.")
    return RedirectResponse(f"{back}?cf_note={quote(note)}", status_code=303)


@staff.post("/pledges/{pledge_id}/campfire-contract/combine")
def pledge_combine_contracts(request: Request, pledge_id: int):
    """Replace a pledge's per-fund contracts with one contract. Reads the donor's invoices first,
    so a contract Campfire has already billed is never replaced."""
    from .main import campfire_client  # main imports this module
    from . import oauth

    back = f"/pledges/{pledge_id}"
    with db(request) as conn:
        tenant, entity = connected_tenant_entity(conn)
        if tenant is None or entity is None:
            return RedirectResponse(f"{back}?cf_error={quote('Connect Campfire first.')}", status_code=303)
        client = campfire_client(tenant)
        donor = one(conn, "SELECT d.campfire_customer_id FROM pledge p JOIN donor d ON d.id = p.donor_id "
                          "WHERE p.id = %s", (pledge_id,))
        try:
            if donor["campfire_customer_id"]:
                pledge_invoices.refresh(conn, client, tenant, int(donor["campfire_customer_id"]))
            new, old = pledge_contracts.combine(conn, client, pledge_id, entity)
        except (pledge_contracts.ContractError, pledge_invoices.InvoiceError, oauth.OAuthError) as exc:
            return RedirectResponse(f"{back}?cf_error={quote(str(exc))}", status_code=303)
    note = (f"Created Campfire contract {new} as Pending review, with a line per fund. Now delete the old "
            f"contract{'s' if len(old) != 1 else ''} {', '.join(map(str, old))} in Campfire under Revenue "
            "(they're Pending review and haven't billed), then make the new one active.")
    return RedirectResponse(f"{back}?cf_note={quote(note)}", status_code=303)


@staff.post("/pledges/{pledge_id}/contract")
def pledge_link_contract(request: Request, pledge_id: int, contract: str = Form("")):
    """Tie the pledge to the Campfire contract that bills it: picked from the contracts seen on invoices,
    or pasted (its id, its link from Campfire, or its number like CTR-0000002)."""
    with db(request) as conn:
        one(conn, "SELECT id FROM pledge WHERE id = %s", (pledge_id,))
        try:
            note = f"cf_note={quote(pledge_contracts.link(conn, pledge_id, contract))}"
        except ValueError as exc:
            note = f"cf_error={quote(str(exc))}"
    return RedirectResponse(f"/pledges/{pledge_id}?{note}", status_code=303)


@staff.post("/pledges/{pledge_id}/contract/remove")
def pledge_unlink_contract(request: Request, pledge_id: int):
    """Take the contract off the pledge. Nothing changes in Campfire."""
    with db(request) as conn:
        one(conn, "SELECT id FROM pledge WHERE id = %s", (pledge_id,))
        try:
            note = f"cf_note={quote(pledge_contracts.unlink(conn, pledge_id))}"
        except ValueError as exc:
            note = f"cf_error={quote(str(exc))}"
    return RedirectResponse(f"/pledges/{pledge_id}?{note}", status_code=303)


# ---------- allocation records ----------

def allocation_form_lists(conn) -> dict:
    return {"donors": rows(conn, "SELECT id, name, restriction, restriction_note FROM donor ORDER BY name"),
            "funds": rows(conn, "SELECT id, number, name FROM fund ORDER BY number")}


@staff.get("/allocations", response_class=HTMLResponse)
def allocation_list(request: Request):
    with db(request) as conn:
        items = fund_allocations.records(conn)
    return render(request, "allocations.html", nav="allocations", items=items)


@staff.get("/allocations/new", response_class=HTMLResponse)
def allocation_new_form(request: Request, donor_id: int | None = None):
    with db(request) as conn:
        lists = allocation_form_lists(conn)
        first = not donor_id or not rows(conn, "SELECT 1 FROM fund_allocation WHERE donor_id = %s", (donor_id,))
    return render(request, "allocation_form.html", nav="allocations", error=None, **lists,
                  form={"donor_id": donor_id, "lines": [{}, {}], "make_default": bool(donor_id) and first})


@staff.get("/allocations/{allocation_id}", response_class=HTMLResponse)
def allocation_edit_form(request: Request, allocation_id: int):
    with db(request) as conn:
        a = one(conn, """SELECT a.*, (d.default_allocation_id = a.id) IS TRUE AS make_default
                         FROM fund_allocation a LEFT JOIN donor d ON d.id = a.donor_id WHERE a.id = %s""", (allocation_id,))
        a["lines"] = [{"fund_id": l["fund_id"], "pct": format(l["pct"].normalize(), "f")}
                      for l in fund_allocations.lines(conn, allocation_id)]
        lists = allocation_form_lists(conn)
    return render(request, "allocation_form.html", nav="allocations", error=None, form=a, **lists)


async def allocation_save(request: Request, allocation_id: int | None):
    form = await request.form()
    pairs = [(f, p) for f, p in zip(form.getlist("fund_id"), form.getlist("pct"))]
    donor = str(form.get("donor_id") or "")
    donor_id = int(donor) if donor.isdigit() else None
    data = {"id": allocation_id, "name": form.get("name", ""), "donor_id": donor_id,
            "make_default": bool(form.get("make_default")),
            "lines": [{"fund_id": int(f) if f.isdigit() else None, "pct": p} for f, p in pairs] or [{}]}
    try:
        parsed = fund_allocations.parse_lines(pairs)
        with db(request) as conn:
            if allocation_id is not None:
                donor_id = data["donor_id"] = one(conn, "SELECT donor_id FROM fund_allocation WHERE id = %s",
                                                  (allocation_id,))["donor_id"]
            saved = fund_allocations.save(conn, allocation_id, data["name"], donor_id, parsed, data["make_default"])
            if allocation_id is not None and donor_id and not data["make_default"]:
                conn.execute("UPDATE donor SET default_allocation_id = NULL WHERE id = %s AND default_allocation_id = %s",
                             (donor_id, saved))
    except ValueError as exc:
        with db(request) as conn:
            lists = allocation_form_lists(conn)
        return render(request, "allocation_form.html", status_code=400, nav="allocations", error=str(exc),
                      form=data, **lists)
    return RedirectResponse(f"/donors/{donor_id}" if donor_id else "/allocations", status_code=303)


@staff.post("/allocations/new")
async def allocation_new(request: Request):
    return await allocation_save(request, None)


@staff.post("/allocations/{allocation_id}")
async def allocation_update(request: Request, allocation_id: int):
    return await allocation_save(request, allocation_id)


@staff.post("/donors/{donor_id}/default-allocation")
def donor_default_allocation(request: Request, donor_id: int, allocation_id: int = Form(...)):
    with db(request) as conn:
        conn.execute("""UPDATE donor SET default_allocation_id = a.id FROM fund_allocation a
                        WHERE donor.id = %s AND a.id = %s AND a.donor_id = donor.id""", (donor_id, allocation_id))
    return RedirectResponse(f"/donors/{donor_id}", status_code=303)


@staff.post("/allocations/{allocation_id}/delete")
def allocation_delete(request: Request, allocation_id: int):
    """Gifts and distributions keep their funds and amounts; they only lose the link to the record."""
    with db(request) as conn:
        a = one(conn, "SELECT donor_id FROM fund_allocation WHERE id = %s", (allocation_id,))
        conn.execute("DELETE FROM fund_allocation WHERE id = %s", (allocation_id,))
    return RedirectResponse(f"/donors/{a['donor_id']}" if a["donor_id"] else "/allocations", status_code=303)


# ---------- distributions ----------

@staff.get("/distributions", response_class=HTMLResponse)
def distributions(request: Request, status: str = ""):
    status = status if status in DIST_STATUS else ""
    with db(request) as conn:
        items = rows(conn, """
            SELECT x.*, f.number || ' ' || f.name AS fund,
                   coalesce((SELECT string_agg(p.name, ', ' ORDER BY p.name) FROM distribution_pool dp
                             JOIN pool p ON p.id = dp.pool_id WHERE dp.distribution_id = x.id), '') AS pools,
                   (SELECT count(*) FROM distribution y WHERE y.request_id = x.request_id) AS parts,
                   a.name AS allocation
            FROM distribution x JOIN fund f ON f.id = x.fund_id LEFT JOIN fund_allocation a ON a.id = x.allocation_id
            WHERE %s = '' OR x.status = %s
            ORDER BY x.created_at DESC, x.id
        """, (status, status))
    return render(request, "distributions.html", nav="distributions", items=items, status=status)


def distribution_form_lists(conn) -> dict:
    mixes = {f: [{"pool": p["pool"], "pct": format(p["pct"].normalize(), "f")} for p in allocations.fund_mix(conn, f)]
             for f in allocations.all_mixes(conn)}
    return {"funds": rows(conn, "SELECT id, number, name FROM fund ORDER BY number"),
            "pools": rows(conn, "SELECT id, name FROM pool ORDER BY name"), "mixes": mixes,
            "allocs": alloc_choices(conn)}


@staff.get("/distributions/new", response_class=HTMLResponse)
def distribution_new_form(request: Request):
    with db(request) as conn:
        lists = distribution_form_lists(conn)
    return render(request, "distribution_form.html", nav="distributions", form={}, error=None, **lists)


@staff.post("/distributions/new")
def distribution_new(
    request: Request, fund_id: str = Form(""), amount: str = Form(...), purpose: str = Form(...),
    payee: str = Form(""), requested_by: str = Form(...), needed_by: str = Form(""),
    action: str = Form("draft"), source_pool: str = Form(""), allocation_id: str = Form(""),
):
    form = locals().copy()
    form.pop("request")
    form["fund_id"] = int(fund_id) if fund_id.isdigit() else None
    try:
        value = parse_amount(amount)
        needed = parse_date(needed_by, "Needed by") if needed_by else None
        if not purpose.strip() or not requested_by.strip():
            raise ValueError("Say what the money is for and who is asking")
        with db(request) as conn:
            if allocation_id:
                # A saved allocation splits the request across its funds (Dave, 2026-12-21).
                if not allocation_id.isdigit() or not rows(conn, "SELECT 1 FROM fund_allocation WHERE id = %s",
                                                           (int(allocation_id),)):
                    raise ValueError("Pick an allocation from the list")
                pcts = [(l["fund_id"], l["pct"]) for l in fund_allocations.lines(conn, int(allocation_id))]
                parts = [(f, a) for f, a in fund_allocations.split(value, pcts) if a > 0]
            else:
                if form["fund_id"] is None:
                    raise ValueError("Pick a fund")
                parts = [(form["fund_id"], value)]
            if source_pool:
                if not source_pool.isdigit() or not rows(conn, "SELECT 1 FROM pool WHERE id = %s", (int(source_pool),)):
                    raise ValueError("Pick a pool from the list")
                mixes = {f: {int(source_pool): Decimal(100)} for f, _ in parts}
            else:
                every = allocations.all_mixes(conn)
                mixes = {f: every.get(f) for f, _ in parts}
                missing = [f for f, m in mixes.items() if not m]
                if missing:
                    name = one(conn, "SELECT number || ' ' || name AS n FROM fund WHERE id = %s", (missing[0],))["n"]
                    raise ValueError(f"{name} has no default pool mix. Set one on the fund, or pick the pool to take the money from.")
    except ValueError as exc:
        with db(request) as conn:
            lists = distribution_form_lists(conn)
        return render(request, "distribution_form.html", status_code=400, nav="distributions",
                      form=form, error=str(exc), **lists)
    status = "submitted" if action == "submit" else "draft"
    with db(request) as conn:
        request_id = None
        for f, part in parts:
            dist_id = conn.execute("""
                INSERT INTO distribution (fund_id, amount, purpose, payee, requested_by, needed_by, status,
                                          submitted_at, source_pool_id, request_id, allocation_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, CASE WHEN %s = 'submitted' THEN now() END, %s, %s, %s) RETURNING id
            """, (f, part, purpose.strip(), payee.strip() or None, requested_by.strip(), needed,
                  status, status, int(source_pool) if source_pool else None, request_id,
                  int(allocation_id) if allocation_id else None)).fetchone()[0]
            if request_id is None:
                request_id = dist_id
                conn.execute("UPDATE distribution SET request_id = id WHERE id = %s", (dist_id,))
            allocations.set_distribution_slices(conn, dist_id, part, mixes[f])
    return RedirectResponse("/distributions", status_code=303)


@staff.post("/distributions/{dist_id}/submit")
def distribution_submit(request: Request, dist_id: int):
    with db(request) as conn:
        conn.execute("""
            UPDATE distribution SET status = 'submitted', submitted_at = now()
            WHERE coalesce(request_id, id) = (SELECT coalesce(request_id, id) FROM distribution WHERE id = %s)
              AND status = 'draft'
        """, (dist_id,))
    return RedirectResponse("/distributions", status_code=303)


# ---------- pools ----------

def latest_valuation(conn, pool_id: int, before: date | None = None) -> dict | None:
    found = rows(conn, """
        SELECT * FROM pool_valuation WHERE pool_id = %s AND (%s::date IS NULL OR period_end < %s::date)
        ORDER BY period_end DESC LIMIT 1
    """, (pool_id, before, before))
    return found[0] if found else None


def compute_valuation(conn, pool: dict, period_end: date, market_value: Decimal,
                      management_fee: Decimal = Decimal(0), other_fees: Decimal = Decimal(0),
                      realized: Decimal = Decimal(0), income: Decimal = Decimal(0), frequency: str = "monthly"):
    prior = latest_valuation(conn, pool["id"], before=period_end)
    after = rows(conn, "SELECT 1 FROM pool_valuation WHERE pool_id = %s AND period_end >= %s",
                 (pool["id"], period_end))
    if after:
        raise ValueError("This pool already has a valuation on or after that date. Delete the later one first.")
    opening = {}
    if prior:
        for a in rows(conn, "SELECT fund_id, closing_balance, units FROM pool_allocation WHERE valuation_id = %s",
                      (prior["id"],)):
            opening[a["fund_id"]] = pool_math.Holding(a["closing_balance"], a["units"])
    start = prior["period_end"] if prior else None
    allocations.ensure_defaults(conn)
    dated: dict[int, list] = {}
    # Each gift's slice for this pool buys in once its money is invested; each distribution draws its slice from this pool.
    for r in rows(conn, """
        SELECT g.fund_id, g.entered_on AS on_date, g.amount, 'Gift ' || g.gift_id || ' from ' || d.name AS label
        FROM gift_slice g JOIN donor d ON d.id = g.donor_id
        WHERE g.pool_id = %s AND (%s::date IS NULL OR g.entered_on > %s::date) AND g.entered_on <= %s
        UNION ALL
        SELECT x.fund_id, x.created_at::date, -dp.amount, 'Distribution ' || x.id
        FROM distribution x JOIN distribution_pool dp ON dp.distribution_id = x.id
        WHERE dp.pool_id = %s AND x.status = 'approved'
          AND (%s::date IS NULL OR x.created_at::date > %s::date) AND x.created_at::date <= %s
    """, (pool["id"], start, start, period_end, pool["id"], start, start, period_end)):
        dated.setdefault(r["fund_id"], []).append(
            pool_math.DatedFlow(r["on_date"], r["amount"], f'{r["label"]}: {money(abs(r["amount"]))}'))
    flows = {}
    for f, fl in dated.items():
        c = sum((x.amount for x in fl if x.amount > 0), Decimal(0))
        d = -sum((x.amount for x in fl if x.amount < 0), Decimal(0))
        if c or d:
            flows[f] = pool_math.Flow(c, d)
    first_day = pool_math.period_start(start, period_end, frequency)
    daily = None
    if not pool["unitized"] and pool.get("share_method", "adb") == "adb":
        daily = {f: pool_math.average_daily_balance(opening.get(f, pool_math.Holding()).balance, dated.get(f, []),
                                                    first_day, period_end)
                 for f in sorted(set(opening) | set(flows))}
    result = pool_math.allocate(opening, flows, market_value, pool["unitized"], management_fee, other_fees,
                                realized, income, adb={f: v.adb for f, v in daily.items()} if daily else None)
    return dataclasses.replace(result, period_start=first_day, daily=daily), prior


def fund_names(conn) -> dict[int, str]:
    return {r["id"]: f'{r["number"]} {r["name"]}' for r in rows(conn, "SELECT id, number, name FROM fund")}


@staff.get("/pools", response_class=HTMLResponse)
def pools(request: Request, demo: str = "", demo_error: str | None = None, status_code: int = 200):
    with db(request) as conn:
        demo_status = demo_data.status(conn)
        items = rows(conn, """
            SELECT p.*, v.period_end, v.market_value, v.unit_value, v.gain, v.opening_value, v.net_flows,
                   (SELECT count(DISTINCT fund_id) FROM (
                        SELECT fund_id FROM fund_pool WHERE pool_id = p.id
                        UNION SELECT g.fund_id FROM gift_pool gp JOIN gift g ON g.id = gp.gift_id
                        WHERE gp.pool_id = p.id) x) AS funds,
                   (SELECT count(*) FROM pool_valuation x WHERE x.pool_id = p.id) AS valuations
            FROM pool p
            LEFT JOIN LATERAL (SELECT * FROM pool_valuation v WHERE v.pool_id = p.id
                               ORDER BY period_end DESC LIMIT 1) v ON TRUE
            ORDER BY p.name
        """)
    total = sum((i["market_value"] or Decimal(0) for i in items), Decimal(0))
    return render(request, "pools.html", status_code=status_code, nav="pools", pools=items, total=total,
                  demo=demo_status, demo_done=demo, demo_error=demo_error, demo_pool=demo_data.POOL_NAME)


@staff.post("/demo/load")
def demo_load(request: Request):
    """Fill Pool 1 with demo data. Nothing is sent to Campfire."""
    try:
        with db(request) as conn:
            demo_data.load(conn)
    except demo_data.DemoError as exc:
        return pools(request, demo_error=str(exc), status_code=400)
    return RedirectResponse("/pools?demo=loaded", status_code=303)


@staff.post("/demo/clear")
def demo_clear(request: Request):
    try:
        with db(request) as conn:
            demo_data.clear(conn)
    except demo_data.DemoError as exc:
        return pools(request, demo_error=str(exc), status_code=400)
    return RedirectResponse("/pools?demo=cleared", status_code=303)


@staff.get("/demo/campfire", response_class=HTMLResponse)
def demo_campfire_page(request: Request, going: str = "", finished: str = "", cf_error: str = ""):
    with db(request) as conn:
        found = demo_campfire.months(conn)
        donors = rows(conn, "SELECT count(*) AS n, count(campfire_customer_id) AS linked FROM donor WHERE demo")[0]
        connected = None not in connected_tenant_entity(conn)
    return render(request, "demo_campfire.html", nav="pools", found=found, donors=donors, s=demo_campfire.summary(found),
                  connected=connected, going=going, finished=finished, error=cf_error, demo_pool=demo_data.POOL_NAME)


@staff.post("/demo/campfire/{job}")
def demo_campfire_run(request: Request, job: str):
    """Post the demo entries, or take them out. Works for a while, then the page asks for the next part."""
    from .main import campfire_client  # main imports this module
    from . import oauth

    if job not in ("post", "remove"):
        raise HTTPException(status_code=404)
    with db(request) as conn:
        tenant, entity = connected_tenant_entity(conn)
        if tenant is None or entity is None:
            return RedirectResponse(f"/demo/campfire?cf_error={quote('Connect a Campfire workspace first.')}", status_code=303)
        client = campfire_client(tenant)
        try:
            if job == "post":
                problem, more = demo_campfire.post(conn, client, coa.fetch_all(client), tenant, entity)
            else:
                problem, more = demo_campfire.remove(conn, client)
        except (journals.JournalError, cust.CustomerError, coa.CoaError, oauth.OAuthError) as exc:
            problem, more = str(exc), True
        except httpx.TransportError:  # while reading; nothing was being posted
            problem, more = "Lantern couldn't reach Campfire. Try again.", True
    query = f"{'going' if more else 'finished'}={job}" + (f"&cf_error={quote(problem)}" if problem else "")
    return RedirectResponse(f"/demo/campfire?{query}", status_code=303)


def pool_contributions(conn, fund_ids: list[int] | None = None, pool_id: int | None = None) -> list[dict]:
    """Each gift's money in a pool, on the day it went in, with the valuation that counts it.

    valuation_id is None while it waits for the next valuation. left_out marks a gift recorded
    after the valuation it falls in was saved: that valuation never saw it.

    In a unitized pool it buys shares that day at the NAV per share of the last valuation before
    it (Dave, 2027-01-01), so every contribution in a month pays the same price and none moves it.
    """
    where, who = ("g.pool_id = %s", pool_id) if pool_id else ("g.fund_id = ANY(%s)", fund_ids or [])
    out = rows(conn, f"""
        SELECT g.gift_id, g.entered_on AS date, g.amount AS contributions, d.id AS donor_id, d.name AS donor,
               f.id AS fund_id, f.number || ' ' || f.name AS fund, p.id AS pool_id, p.name AS pool, p.unitized,
               v.id AS valuation_id, v.period_end,
               CASE WHEN p.unitized THEN coalesce(v.unit_value_begin, last.nav, %s) END AS unit_value_begin,
               coalesce(v.created_at < gi.created_at, FALSE) AS left_out
        FROM gift_slice g JOIN gift gi ON gi.id = g.gift_id JOIN donor d ON d.id = g.donor_id
        JOIN fund f ON f.id = g.fund_id JOIN pool p ON p.id = g.pool_id
        LEFT JOIN LATERAL (SELECT * FROM pool_valuation v WHERE v.pool_id = g.pool_id AND v.period_end >= g.entered_on
                           ORDER BY v.period_end LIMIT 1) v ON TRUE
        LEFT JOIN LATERAL (SELECT market_value / nullif(total_units, 0) AS nav FROM pool_valuation x
                           WHERE x.pool_id = g.pool_id AND x.period_end < g.entered_on
                           ORDER BY x.period_end DESC LIMIT 1) last ON TRUE
        WHERE {where} AND g.entered_on IS NOT NULL
        ORDER BY g.entered_on DESC, f.number, g.gift_id DESC
    """, (pool_math.INITIAL_NAV, who))
    for c in out:
        c["distributions"] = Decimal(0)
        c["units"] = c["contributions"] / c["unit_value_begin"] \
            if c["unitized"] and c["unit_value_begin"] and not c["left_out"] else None
    return out


def current_holdings(holdings: list[dict], next_in: list[dict]) -> list[dict]:
    """Who owns the pool now: the last valuation plus what has been sent since, at that valuation's price."""
    now = {h["fund_id"]: {"fund_id": h["fund_id"], "fund": h["fund"], "units": h["units"] or Decimal(0),
                          "closing_balance": h["closing_balance"]} for h in holdings}
    for c in next_in:
        row = now.setdefault(c["fund_id"], {"fund_id": c["fund_id"], "fund": c["fund"], "units": Decimal(0),
                                            "closing_balance": Decimal(0)})
        row["units"] += c["units"] or Decimal(0)
        row["closing_balance"] += c["contributions"]
    total = sum((r["closing_balance"] for r in now.values()), Decimal(0))
    for r in now.values():
        r["ownership"] = r["closing_balance"] / total if total else Decimal(0)
    return sorted(now.values(), key=lambda r: -r["closing_balance"])


def transactions(conn, fund_ids: list[int] | None = None, pool_id: int | None = None) -> dict:
    """Donations, contributions to pools and allocations of pool results, for a fund or a pool.

    A donation is dated by the gift. A contribution is the same money going into a pool, dated by
    the day it was sent to the custodian (Dave, 2027-01-01), and it keeps that date once a valuation
    counts it. Withdrawals and allocations come from valuations. For a fund, everything is that fund's.
    """
    fund_ids = fund_ids or []
    if pool_id:
        # For a pool, each gift shows only its slice for this pool.
        donations = rows(conn, """
            SELECT g.id, g.gift_date, gp.amount, g.method, g.receipt_number, g.campfire_je_id,
                   d.id AS donor_id, d.name AS donor, f.id AS fund_id, f.number || ' ' || f.name AS fund
            FROM gift g JOIN gift_pool gp ON gp.gift_id = g.id AND gp.pool_id = %s
            JOIN donor d ON d.id = g.donor_id JOIN fund f ON f.id = g.fund_id
            ORDER BY g.gift_date DESC, g.id DESC
        """, (pool_id,))
    else:
        donations = rows(conn, """
            SELECT g.id, g.gift_date, g.amount, g.method, g.receipt_number, g.campfire_je_id,
                   d.id AS donor_id, d.name AS donor, f.id AS fund_id, f.number || ' ' || f.name AS fund
            FROM gift g JOIN donor d ON d.id = g.donor_id JOIN fund f ON f.id = g.fund_id
            WHERE g.fund_id = ANY(%s) ORDER BY g.gift_date DESC, g.id DESC
        """, (fund_ids,))
    where, params = ("v.pool_id = %s", (pool_id,)) if pool_id else ("a.fund_id = ANY(%s)", (fund_ids,))
    allocs = rows(conn, f"""
        SELECT v.id AS valuation_id, v.pool_id, p.name AS pool, p.unitized, v.period_end, v.unit_value_begin,
               v.unit_value, v.campfire_je_id, f.id AS fund_id, f.number || ' ' || f.name AS fund,
               a.opening_balance, a.contributions, a.distributions, a.income, a.realized_gl, a.unrealized_gl,
               a.management_fee, a.other_fees, a.gain, a.units_new, a.units, a.ownership, a.result_share, a.adb, a.closing_balance
        FROM pool_allocation a JOIN pool_valuation v ON v.id = a.valuation_id
        JOIN pool p ON p.id = v.pool_id JOIN fund f ON f.id = a.fund_id
        WHERE {where} ORDER BY v.period_end DESC, f.number
    """, params)
    contributions = pool_contributions(conn, fund_ids, pool_id)
    contributions += [{**a, "date": a["period_end"], "contributions": Decimal(0), "donor": None, "left_out": False,
                       "units": -(a["distributions"] / a["unit_value_begin"]) if a["unit_value_begin"] else None}
                      for a in allocs if a["distributions"]]
    contributions.sort(key=lambda c: (c["date"], c["fund"]), reverse=True)
    ledger = []
    for g in donations:
        ledger.append({"date": g["gift_date"], "kind": "Donation", "fund": g["fund"], "fund_id": g["fund_id"],
                       "detail": f'{g["donor"]} · {METHOD_LABELS[g["method"]].lower()} · receipt {g["receipt_number"]}',
                       "amount": g["amount"]})
    for a in contributions:
        pool_link = (a["pool_id"], a["valuation_id"]) if a["valuation_id"] else None
        if a["contributions"]:
            detail = f'{a["donor"]} · into {a["pool"]}' + (
                f' · {units_fmt(a["units"])} shares at ${a["unit_value_begin"]:,.4f}' if a["units"] else "")
            ledger.append({"date": a["date"], "kind": "Contribution", "fund": a["fund"], "fund_id": a["fund_id"],
                           "detail": detail, "amount": a["contributions"], "valuation": pool_link,
                           "waiting": not a["valuation_id"]})
        else:
            ledger.append({"date": a["date"], "kind": "Withdrawal", "fund": a["fund"], "fund_id": a["fund_id"],
                           "detail": f'Out of {a["pool"]} for distributions', "amount": -a["distributions"],
                           "valuation": pool_link})
    for a in allocs:
        ledger.append({"date": a["period_end"], "kind": "Allocation", "fund": a["fund"], "fund_id": a["fund_id"],
                       "detail": f'{a["pool"]} result at {a["ownership"] * 100:.2f}% ownership',
                       "amount": a["gain"], "valuation": (a["pool_id"], a["valuation_id"])})
    order = {"Donation": 0, "Contribution": 1, "Withdrawal": 2, "Allocation": 3}
    # Newest first; within a day the result comes after the money that moved in, so it lists above it.
    ledger.sort(key=lambda t: (t["date"], order[t["kind"]]), reverse=True)
    return {"all": ledger, "donations": donations, "contributions": contributions, "allocations": allocs}


def period_label(d: date, frequency: str = "quarterly") -> str:
    return f"Q{(d.month - 1) // 3 + 1} {d.year % 100:02d}" if frequency == "quarterly" and d.month % 3 == 0 \
        else d.strftime("%b %y")


def pool_charts(pool: dict, history: list[dict], holdings: list[dict]) -> dict:
    """Charts for a pool page. history is newest first; holdings is the latest allocation."""
    hist = list(reversed(history))
    labels = [period_label(v["period_end"], v["frequency"]) for v in hist]
    invested, running = [], Decimal(0)
    for v in hist:
        running += v["net_flows"]
        invested.append(running)
    s = charts.SERIES
    mix = [(h["fund"], h["closing_balance"]) for h in sorted(holdings, key=lambda h: h["fund"])]
    by_name = {h["fund"]: h for h in holdings}
    mix_rows = [dict(by_name[name], color=color) if name in by_name else
                {"fund": name, "fund_id": None, "closing_balance": value, "color": color}
                for name, value, color in charts.fold(mix)]
    total = sum((v for _, v in mix), Decimal(0))
    for row in mix_rows:
        row.setdefault("ownership", row["closing_balance"] / total)
    out = {
        "value": charts.line_chart(labels, [
            charts.Series("Ending valuation", s[0], [v["market_value"] for v in hist]),
            charts.Series("Net contributions to date", s[1], invested),
        ], f'{pool["name"]} value over time', w=860, h=300),
        "change": charts.stacked_columns(labels, [
            charts.Series("Contributions", s[0], [v["net_flows"] for v in hist]),
            charts.Series("Income", s[1], [v["income"] for v in hist]),
            charts.Series("Realized G/L", s[2], [v["realized_gl"] for v in hist]),
            charts.Series("Unrealized G/L", s[3], [v["unrealized_gl"] for v in hist]),
            charts.Series("Fees", s[4], [-(v["management_fee"] + v["other_fees"]) for v in hist]),
        ], "What changed the pool's value each period", total_name="Change in value", filterable=True),
        # The table under the bar names each fund beside its color, so the bar needs no separate legend.
        "mix": charts.segmented_bar(mix, "Fund ownership", legend=False),
        "mix_rows": mix_rows,
    }
    if pool["unitized"]:
        out["nav"] = charts.line_chart(labels, [charts.Series("NAV per share", s[0], [v["unit_value"] for v in hist])],
                                       "NAV per share", per_share=True)
    else:
        returns = [(v["gain"] / (v["opening_value"] + v["net_flows"])) if (v["opening_value"] + v["net_flows"]) > 0
                   else Decimal(0) for v in hist]
        out["returns"] = charts.bar_columns(labels, returns, "Return for the period", pct=True)
    return out


def pool_page(request: Request, conn, pool_id: int, form: dict, preview=None, error=None, status_code=200,
              imported=None, import_error=None):
    pool = one(conn, "SELECT * FROM pool WHERE id = %s", (pool_id,))
    history = rows(conn, "SELECT * FROM pool_valuation WHERE pool_id = %s ORDER BY period_end DESC", (pool_id,))
    latest = history[0] if history else None
    holdings = []
    if latest:
        holdings = rows(conn, """
            SELECT a.*, f.number || ' ' || f.name AS fund FROM pool_allocation a JOIN fund f ON f.id = a.fund_id
            WHERE a.valuation_id = %s ORDER BY a.closing_balance DESC
        """, (latest["id"],))
    funds_in = rows(conn, """
        SELECT f.id, f.number, f.name, fp.pct AS target FROM fund f
        LEFT JOIN fund_pool fp ON fp.fund_id = f.id AND fp.pool_id = %(p)s
        WHERE fp.pool_id IS NOT NULL
           OR EXISTS (SELECT 1 FROM gift_pool gp JOIN gift g ON g.id = gp.gift_id
                      WHERE g.fund_id = f.id AND gp.pool_id = %(p)s)
        ORDER BY f.number
    """, {"p": pool_id})
    tx = transactions(conn, fund_ids=[f["id"] for f in funds_in], pool_id=pool_id)
    next_in = [c for c in tx["contributions"] if not c["valuation_id"]]
    return render(request, "pool_detail.html", status_code=status_code, nav="pools", pool=pool,
                  history=history, latest=latest, holdings=holdings, funds_in=funds_in, form=form,
                  preview=preview, error=error, names=fund_names(conn), imported=imported,
                  trail_from_result=trail_from_result,
                  preview_end=parse_date(form["period_end"], "Period end") if preview else None,
                  import_error=import_error, claude_reader=stmt.claude_available(),
                  charts=pool_charts(pool, history, holdings) if history else None,
                  tx=tx, tx_scope="pool",
                  next_in=next_in,
                  owners=current_holdings(holdings, next_in),
                  nav_now=(latest["unit_value"] if latest else None) or pool_math.INITIAL_NAV,
                  accounts=pool_accounts(conn, pool_id), uninvested=allocations.uninvested(conn, pool_id=pool_id),
                  rf=rollforward_ctx(request, conn, "pool", pool, f"/pools/{pool_id}"))


@staff.get("/pools/{pool_id}", response_class=HTMLResponse)
def pool_detail(request: Request, pool_id: int):
    with db(request) as conn:
        return pool_page(request, conn, pool_id, form={"frequency": "quarterly"})


POOL_CATEGORIES = [
    "Large Blend", "Large Growth", "Large Value", "Mid-Cap Blend", "Small Blend", "Foreign Large Blend",
    "Diversified Emerging Mkts", "World Large-Stock Blend", "Intermediate Core Bond",
    "Intermediate Core-Plus Bond", "Short-Term Bond", "Inflation-Protected Bond", "High Yield Bond",
    "Global Bond", "Real Estate", "Commodities Broad Basket", "Moderate Allocation",
    "Global Allocation", "Multistrategy", "Money Market - Taxable",
]
POOL_RISKS = {
    "low": "Low", "below_average": "Below average", "average": "Average",
    "above_average": "Above average", "high": "High",
}
# Morningstar style boxes. Stock funds: size down the side, style across the top.
# Bond funds: credit quality down the side, interest-rate sensitivity across the top.
STYLE_BOX_AXES = {
    "stock": {"rows": ["Large", "Mid", "Small"], "cols": ["Value", "Blend", "Growth"]},
    "bond": {"rows": ["High", "Medium", "Low"], "cols": ["Limited", "Moderate", "Extensive"]},
}
STYLE_BOXES: dict[str, dict] = {}
for _kind, _ax in STYLE_BOX_AXES.items():
    for _r, _row in enumerate(_ax["rows"]):
        for _c, _col in enumerate(_ax["cols"]):
            STYLE_BOXES[f"{_row}_{_col}".lower()] = {
                "kind": _kind, "row": _r, "col": _c,
                "label": f"{_row} {_col}" if _kind == "stock"
                else f"{_row} quality, {_col.lower()} rate sensitivity"}
TEMPLATES.env.globals.update(POOL_RISKS=POOL_RISKS, STYLE_BOXES=STYLE_BOXES, STYLE_BOX_AXES=STYLE_BOX_AXES)
POOL_DETAIL_FIELDS = ["category", "risk", "style_box", "fund_inception", "share_class_inception", "expense_gross",
                      "expense_gross_asof", "expense_net", "expense_net_asof", "manager_vendor_id", "share_method"]
SHARE_METHODS = {
    "adb": "Average daily balance: money counts from the day it arrives",
    "start": "Start of period: money that arrives buys in at the previous valuation and counts for the whole period",
}
TEMPLATES.env.globals["SHARE_METHODS"] = SHARE_METHODS


def vendor_options(conn) -> tuple[list[dict], dict | None]:
    vendors = rows(conn, "SELECT id, name, status FROM campfire_vendor ORDER BY lower(name)")
    synced = rows(conn, "SELECT max(synced_at) AS at, count(*) AS n FROM campfire_vendor")[0]
    return vendors, synced if synced["n"] else None


POOL_ACCOUNT_ROLES = ["investments", "investment_income", "realized_gl", "unrealized_gl", "mgmt_fees", "other_fees"]


def pool_accounts(conn, pool_id: int) -> list[dict]:
    """The account each pool posting role uses: the pool's own, or the setup page default."""
    defaults = {r["role"]: r for r in rows(conn, "SELECT * FROM account_role WHERE role = ANY(%s)",
                                            (POOL_ACCOUNT_ROLES,))}
    own = {r["role"]: r for r in rows(conn, "SELECT * FROM pool_account WHERE pool_id = %s", (pool_id,))}
    out = []
    for role in POOL_ACCOUNT_ROLES:
        d = defaults.get(role)
        if not d:
            continue
        o = own.get(role)
        out.append({"role": role, "label": d["label"], "description": d["description"],
                    "account_type": d["account_type"], "default_number": d["number"], "default_name": d["name"],
                    "number": o["number"] if o else d["number"], "name": o["name"] if o else d["name"],
                    "override": bool(o), "own_number": o["number"] if o else "", "own_name": o["name"] if o else ""})
    return out


def parse_pool_accounts(form: dict, conn, pool_id: int) -> dict[str, tuple[str, str]]:
    """role -> (number, name) for the overrides entered. Both blank = use the default."""
    out = {}
    taken = {r["number"]: r for r in rows(conn, "SELECT number, label, role FROM account_role "
                                                "WHERE number IS NOT NULL AND number <> ''")}
    labels = {r["role"]: r["label"] for r in rows(conn, "SELECT role, label FROM account_role")}
    for role in POOL_ACCOUNT_ROLES:
        number = form.get(f"acct_number_{role}", "").strip()
        name = form.get(f"acct_name_{role}", "").strip()
        if not number and not name:
            continue
        if not number or not number.isdigit():
            raise ValueError(f"{labels.get(role, role)}: enter the account number (digits only), or clear both fields "
                             "to use the default")
        if not name:
            raise ValueError(f"{labels.get(role, role)}: enter the account name, or clear both fields to use the default")
        if number in taken and taken[number]["role"] != role:
            raise ValueError(f"{labels.get(role, role)}: account {number} is already the "
                             f"{taken[number]['label']} account. Pick another account.")
        out[role] = (number, name)
    nums = [n for n, _ in out.values()]
    if len(nums) != len(set(nums)):
        raise ValueError("Two roles on this pool use the same account number. Each role needs its own account.")
    return out


def pool_form_page(request: Request, conn, pool_id: int, form: dict, error=None, notice=None, status_code=200):
    pool = one(conn, "SELECT * FROM pool WHERE id = %s", (pool_id,))
    vendors, synced = vendor_options(conn)
    connected = rows(conn, "SELECT tenant_id, tenant_name FROM campfire_connection WHERE revoked_at IS NULL "
                           "ORDER BY connected_at DESC")
    accounts = pool_accounts(conn, pool_id)
    for a in accounts:
        if f"acct_number_{a['role']}" in form:
            a["own_number"] = form.get(f"acct_number_{a['role']}", "")
            a["own_name"] = form.get(f"acct_name_{a['role']}", "")
    return render(request, "pool_form.html", status_code=status_code, nav="pools", pool=pool, form=form,
                  accounts=accounts,
                  vendors=vendors, synced=synced, connected=connected, categories=POOL_CATEGORIES,
                  error=error, notice=notice)


def pool_form_values(pool: dict) -> dict:
    f = {k: pool.get(k) for k in POOL_DETAIL_FIELDS}
    for k in ("expense_gross", "expense_net"):
        f[k] = "" if f[k] is None else format((f[k] * 100).normalize(), "f")
    return {k: ("" if v is None else str(v)) for k, v in f.items()}


def parse_pool_details(form: dict, vendor_names: dict[int, str]) -> dict:
    out: dict = {"category": form.get("category", "").strip() or None}
    risk = form.get("risk", "").strip()
    if risk and risk not in POOL_RISKS:
        raise ValueError("Pick the Morningstar risk from the list")
    out["risk"] = risk or None
    box = form.get("style_box", "").strip()
    if box and box not in STYLE_BOXES:
        raise ValueError("Pick the style box from the list")
    out["style_box"] = box or None
    for k in ("fund_inception", "share_class_inception", "expense_gross_asof", "expense_net_asof"):
        v = form.get(k, "").strip()
        try:
            out[k] = date.fromisoformat(v) if v else None
        except ValueError:
            raise ValueError("Dates must be real dates (YYYY-MM-DD)") from None
    for k, label in (("expense_gross", "gross"), ("expense_net", "net")):
        v = form.get(k, "").strip().rstrip("%").strip()
        if not v:
            out[k] = None
            continue
        try:
            pct = Decimal(v)
        except InvalidOperation:
            raise ValueError(f"The {label} expense ratio must be a percent, like 0.015") from None
        if not Decimal(0) <= pct <= Decimal(10):
            raise ValueError(f"The {label} expense ratio must be between 0% and 10%")
        out[k] = pct / 100
    if out["expense_gross"] is not None and out["expense_net"] is not None and out["expense_net"] > out["expense_gross"]:
        raise ValueError("The net expense ratio can't be more than the gross ratio (net is after fee waivers)")
    if out["share_class_inception"] and out["fund_inception"] and out["share_class_inception"] < out["fund_inception"]:
        raise ValueError("The share class can't start before the fund")
    method = form.get("share_method", "adb") or "adb"
    if method not in SHARE_METHODS:
        raise ValueError("Pick how the pool shares its results")
    out["share_method"] = method
    vid = form.get("manager_vendor_id", "").strip()
    if vid:
        if not vid.isdigit() or int(vid) not in vendor_names:
            raise ValueError("Pick the fund manager from the Campfire vendor list")
        out["manager_vendor_id"], out["manager_name"] = int(vid), vendor_names[int(vid)]
    else:
        out["manager_vendor_id"], out["manager_name"] = None, None
    return out


@staff.get("/pools/{pool_id}/edit", response_class=HTMLResponse)
def pool_edit_form(request: Request, pool_id: int, synced: int | None = None):
    with db(request) as conn:
        pool = one(conn, "SELECT * FROM pool WHERE id = %s", (pool_id,))
        notice = f"Copied {synced} vendors from Campfire." if synced is not None else None
        return pool_form_page(request, conn, pool_id, pool_form_values(pool), notice=notice)


@staff.post("/pools/{pool_id}/edit")
async def pool_edit(request: Request, pool_id: int):
    form = {k: str(v) for k, v in (await request.form()).items()}
    with db(request) as conn:
        one(conn, "SELECT id FROM pool WHERE id = %s", (pool_id,))
        names = {v["id"]: v["name"] for v in rows(conn, "SELECT id, name FROM campfire_vendor")}
        try:
            d = parse_pool_details(form, names)
            accts = parse_pool_accounts(form, conn, pool_id)
        except ValueError as exc:
            return pool_form_page(request, conn, pool_id, form, error=str(exc), status_code=400)
        conn.execute("DELETE FROM pool_account WHERE pool_id = %s", (pool_id,))
        for role, (number, name) in accts.items():
            conn.execute("INSERT INTO pool_account (pool_id, role, number, name) VALUES (%s, %s, %s, %s)",
                         (pool_id, role, number, name))
        conn.execute("""
            UPDATE pool SET category = %(category)s, risk = %(risk)s, style_box = %(style_box)s,
                   fund_inception = %(fund_inception)s,
                   share_class_inception = %(share_class_inception)s, expense_gross = %(expense_gross)s,
                   expense_gross_asof = %(expense_gross_asof)s, expense_net = %(expense_net)s,
                   expense_net_asof = %(expense_net_asof)s, manager_vendor_id = %(manager_vendor_id)s,
                   manager_name = %(manager_name)s, share_method = %(share_method)s
            WHERE id = %(id)s
        """, {**d, "id": pool_id})
    return RedirectResponse(f"/pools/{pool_id}", status_code=303)


@staff.post("/pools/{pool_id}/vendors/refresh")
def pool_vendor_refresh(request: Request, pool_id: int):
    from .main import campfire_client  # main imports this module
    from . import oauth

    with db(request) as conn:
        pool = one(conn, "SELECT * FROM pool WHERE id = %s", (pool_id,))
        conn_row = rows(conn, "SELECT tenant_id FROM campfire_connection WHERE revoked_at IS NULL "
                              "ORDER BY connected_at DESC LIMIT 1")
        if not conn_row:
            return pool_form_page(request, conn, pool_id, pool_form_values(pool), status_code=409,
                                  error="Connect a Campfire workspace first, on the Campfire connection page.")
    tenant_id = conn_row[0]["tenant_id"]
    try:
        vendors = vendor_sync.fetch_vendors(campfire_client(tenant_id))
    except (vendor_sync.VendorSyncError, oauth.OAuthError) as exc:
        with db(request) as conn:
            return pool_form_page(request, conn, pool_id, pool_form_values(pool), error=str(exc), status_code=502)
    with db(request) as conn:
        n = vendor_sync.save_vendors(conn, tenant_id, vendors)
    return RedirectResponse(f"/pools/{pool_id}/edit?synced={n}", status_code=303)


def save_valuation(conn, pool_id: int, end: date, frequency: str, mv: Decimal, result, notes: str | None,
                   sid: int | None = None, demo: bool = False) -> int:
    """Store a computed valuation with its fund allocations and daily-balance trail."""
    vid = conn.execute("""
        INSERT INTO pool_valuation (pool_id, period_end, frequency, market_value, opening_value,
            contributions, distributions, net_flows, income, realized_gl, unrealized_gl, management_fee, other_fees,
            gain, units_begin, units_new, total_units, unit_value_begin, unit_value, notes, statement_id, demo)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
    """, (pool_id, end, frequency, mv, result.opening_value, result.contributions, result.distributions,
          result.net_flows, result.income, result.realized, result.unrealized, result.management_fee, result.other_fees, result.gain,
          result.units_begin, result.units_new, result.total_units, result.unit_value_open,
          result.unit_value_close, notes, sid, demo)).fetchone()[0]
    for a in result.allocations:
        conn.execute("""
            INSERT INTO pool_allocation (valuation_id, fund_id, opening_balance, contributions, distributions,
                income, realized_gl, unrealized_gl, management_fee, other_fees, units_begin, units_new, units,
                ownership, gain, closing_balance, adb, result_share)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (vid, a.fund_id, a.opening_balance, a.contributions, a.distributions, a.income, a.realized, a.unrealized,
              a.management_fee, a.other_fees, a.units_begin, a.units_new, a.units, a.ownership, a.gain,
              a.closing_balance, a.adb, a.result_share))
    conn.execute("UPDATE pool_valuation SET period_start = %s, period_days = %s, share_method = %s WHERE id = %s",
                 (result.period_start, (end - result.period_start).days + 1,
                  None if result.total_units is not None else ("adb" if result.daily else "start"), vid))
    for fund_id, db_ in (result.daily or {}).items():
        for seq, st in enumerate(db_.stretches, 1):
            conn.execute("""
                INSERT INTO pool_adb_stretch (valuation_id, fund_id, seq, start_date, end_date, days, balance,
                    balance_days, event)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (vid, fund_id, seq, st.start, st.end, st.days, st.balance, st.balance_days, st.event))
    return vid


@staff.post("/pools/{pool_id}/valuations")
def pool_valuation_new(
    request: Request, pool_id: int, period_end: str = Form(...), frequency: str = Form(...),
    market_value: str = Form(...), income: str = Form("0"), realized_gl: str = Form("0"), management_fee: str = Form("0"),
    other_fees: str = Form("0"), notes: str = Form(""), action: str = Form("preview"), statement_id: str = Form(""),
):
    form = {"period_end": period_end, "frequency": frequency, "market_value": market_value,
            "income": income, "realized_gl": realized_gl, "management_fee": management_fee, "other_fees": other_fees,
            "notes": notes, "statement_id": statement_id}
    with db(request) as conn:
        pool = one(conn, "SELECT * FROM pool WHERE id = %s", (pool_id,))
        try:
            if frequency not in VALUATION_FREQ:
                raise ValueError("Pick monthly or quarterly")
            end = parse_date(period_end, "Period end")
            mv = parse_money(market_value, "Ending valuation")
            mfee = parse_money(management_fee, "Management fee")
            ofee = parse_money(other_fees, "Other fees")
            realized = parse_money(realized_gl, "Realized gain/loss", allow_negative=True)
            inc = parse_money(income, "Income", allow_negative=True)
            result, prior = compute_valuation(conn, pool, end, mv, mfee, ofee, realized, inc, frequency)
        except ValueError as exc:
            return pool_page(request, conn, pool_id, form, error=str(exc), status_code=400,
                             imported=load_import(conn, pool_id, statement_id))
        if action != "save":
            imported = load_import(conn, pool_id, statement_id)
            if imported:
                imported["checks"] = statement_checks(imported["ex"], prior, result)
            return pool_page(request, conn, pool_id, form, preview={"result": result, "prior": prior},
                             imported=imported)
        sid = int(statement_id) if statement_id.isdigit() and load_import(conn, pool_id, statement_id) else None
        vid = save_valuation(conn, pool_id, end, frequency, mv, result, notes.strip() or None, sid)
    return RedirectResponse(f"/pools/{pool_id}/valuations/{vid}", status_code=303)


def adb_trail(conn, vid: int) -> list[dict]:
    out: dict[int, dict] = {}
    for r in rows(conn, """
        SELECT s.*, f.number || ' ' || f.name AS fund, a.adb FROM pool_adb_stretch s
        JOIN fund f ON f.id = s.fund_id
        JOIN pool_allocation a ON a.valuation_id = s.valuation_id AND a.fund_id = s.fund_id
        WHERE s.valuation_id = %s ORDER BY f.number, s.seq
    """, (vid,)):
        t = out.setdefault(r["fund_id"], {"fund": r["fund"], "adb": r["adb"], "total": Decimal(0), "stretches": []})
        t["stretches"].append({**r, "start": r["start_date"], "end": r["end_date"]})
        t["total"] += r["balance_days"]
    return list(out.values())


def trail_from_result(result, names: dict[int, str]) -> list[dict]:
    return [{"fund": names.get(f, str(f)), "adb": d.adb, "stretches": d.stretches,
             "total": sum((s.balance_days for s in d.stretches), Decimal(0))}
            for f, d in sorted((result.daily or {}).items(), key=lambda kv: names.get(kv[0], ""))]


@staff.get("/pools/{pool_id}/valuations/{vid}/adb.csv")
def pool_valuation_adb_csv(request: Request, pool_id: int, vid: int):
    import csv
    import io

    with db(request) as conn:
        pool = one(conn, "SELECT * FROM pool WHERE id = %s", (pool_id,))
        val = one(conn, "SELECT * FROM pool_valuation WHERE id = %s AND pool_id = %s", (vid, pool_id))
        trail = adb_trail(conn, vid)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Pool", "Period start", "Period end", "Period days", "Fund", "From", "To", "Days", "Balance",
                "Balance x days", "What changed the balance", "Fund average daily balance"])
    for t in trail:
        for st in t["stretches"]:
            w.writerow([pool["name"], val["period_start"], val["period_end"], val["period_days"], t["fund"],
                        st["start_date"], st["end_date"], st["days"], st["balance"], st["balance_days"],
                        st["event"], t["adb"]])
    name = f'adb-{pool["name"].replace(" ", "-").lower()}-{val["period_end"]}.csv'
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@staff.get("/pools/{pool_id}/valuations/{vid}", response_class=HTMLResponse)
def pool_valuation_page(request: Request, pool_id: int, vid: int, posted: int = 0):
    return pool_valuation_detail(request, pool_id, vid, posted=bool(posted))


def pool_valuation_detail(request: Request, pool_id: int, vid: int, posted: bool = False, post_error: str | None = None):
    with db(request) as conn:
        pool = one(conn, "SELECT * FROM pool WHERE id = %s", (pool_id,))
        val = one(conn, "SELECT * FROM pool_valuation WHERE id = %s AND pool_id = %s", (vid, pool_id))
        prior = latest_valuation(conn, pool_id, before=val["period_end"])
        is_latest = latest_valuation(conn, pool_id)["id"] == vid
        allocs = rows(conn, """
            SELECT a.*, f.number || ' ' || f.name AS fund FROM pool_allocation a JOIN fund f ON f.id = a.fund_id
            WHERE a.valuation_id = %s ORDER BY f.number
        """, (vid,))
        fund_ids = [a["fund_id"] for a in allocs]
        if pool["unitized"]:
            # Each gift bought shares at the beginning NAV of the period it entered the pool.
            gifts = rows(conn, """
                SELECT g.fund_id, g.donor_id, d.name AS donor, v.id AS valuation_id,
                       sum(g.amount / v.unit_value_begin) AS units
                FROM gift_slice g JOIN donor d ON d.id = g.donor_id
                JOIN LATERAL (SELECT id, unit_value_begin FROM pool_valuation v
                              WHERE v.pool_id = %s AND v.period_end >= g.entered_on
                              ORDER BY v.period_end LIMIT 1) v ON TRUE
                WHERE g.pool_id = %s AND g.entered_on <= %s AND g.fund_id = ANY(%s)
                GROUP BY g.fund_id, g.donor_id, d.name, v.id
            """, (pool_id, pool_id, val["period_end"], fund_ids))
        else:
            # Each gift belongs to the first valuation on or after the day it was invested.
            gifts = rows(conn, """
                SELECT g.fund_id, g.donor_id, d.name AS donor, v.id AS valuation_id, g.entered_on,
                       sum(g.amount) AS amount
                FROM gift_slice g JOIN donor d ON d.id = g.donor_id
                JOIN LATERAL (SELECT id FROM pool_valuation v
                              WHERE v.pool_id = %s AND v.period_end >= g.entered_on
                              ORDER BY v.period_end LIMIT 1) v ON TRUE
                WHERE g.pool_id = %s AND g.entered_on <= %s AND g.fund_id = ANY(%s)
                GROUP BY g.fund_id, g.donor_id, d.name, v.id, g.entered_on
            """, (pool_id, pool_id, val["period_end"], fund_ids))
        history = rows(conn, """
            SELECT a.*, v.id AS valuation_id, v.period_start, v.period_end, v.share_method AS method, v.unit_value_begin
            FROM pool_allocation a JOIN pool_valuation v ON v.id = a.valuation_id
            WHERE v.pool_id = %s AND v.period_end <= %s ORDER BY v.period_end
        """, (pool_id, val["period_end"]))
    donor_rows = []
    total_units = val["total_units"] or Decimal(0)
    for a in allocs:
        names = {g["donor_id"]: g["donor"] for g in gifts if g["fund_id"] == a["fund_id"]}
        if pool["unitized"]:
            # Percent of shares owned: a donor holds what their gifts bought, less their part of the spending since.
            held = pool_math.donor_units([h for h in history if h["fund_id"] == a["fund_id"]],
                                         [g for g in gifts if g["fund_id"] == a["fund_id"]])
            shares = pool_math.donor_shares(a["closing_balance"], a["gain"], held[-1])
        else:
            # Percent ownership of the fund, rolled forward valuation by valuation. In a pool that
            # shares by average daily balance, donors share each period's result the same way.
            periods = []
            for h in (h for h in history if h["fund_id"] == a["fund_id"]):
                mine = [g for g in gifts if g["fund_id"] == a["fund_id"] and g["valuation_id"] == h["valuation_id"]]
                totals: dict[int, Decimal] = {}
                dated: dict[int, list] = {}
                for g in mine:
                    totals[g["donor_id"]] = totals.get(g["donor_id"], Decimal(0)) + g["amount"]
                    dated.setdefault(g["donor_id"], []).append((g["entered_on"], g["amount"]))
                by_adb = h["method"] != "start" and h["period_start"] is not None
                periods.append(pool_math.FundPeriod(
                    h["opening_balance"], h["contributions"], h["distributions"], h["closing_balance"], h["gain"],
                    totals, dated if by_adb else None, h["period_start"], h["period_end"]))
            shares = pool_math.fund_ownership(periods)
        for d, (share, gain, value) in sorted(shares.items(), key=lambda kv: -kv[1][2]):
            row = {"fund": a["fund"], "donor_id": d, "donor": names[d], "share": share, "gain": gain, "value": value}
            if pool["unitized"]:
                row["units"] = a["units"] * share
                row["pct"] = row["units"] / total_units if total_units else Decimal(0)
            else:
                row["pct"] = share
            donor_rows.append(row)
    base = val["opening_value"] + val["net_flows"]
    summary = SimpleNamespace(
        opening_value=val["opening_value"], contributions=val["contributions"],
        distributions=val["distributions"], income=val["income"], realized=val["realized_gl"], unrealized=val["unrealized_gl"],
        management_fee=val["management_fee"], other_fees=val["other_fees"], market_value=val["market_value"],
        gain=val["gain"], units_begin=val["units_begin"], units_new=val["units_new"],
        total_units=val["total_units"], unit_value_open=val["unit_value_begin"],
        unit_value_close=val["unit_value"], period_return=(val["gain"] / base) if base > 0 else None,
    )
    for a in allocs:
        a["unrealized"] = a["unrealized_gl"]
        a["realized"] = a["realized_gl"]
        trail = adb_trail(conn, vid)
        entries = journals.build_entries(conn, vid)
        posting.label_tags(conn, *entries)
        connected = bool(rows(conn, "SELECT 1 FROM campfire_connection WHERE revoked_at IS NULL"))
    return render(request, "pool_valuation.html", nav="pools", pool=pool, val=val, prior=prior, trail=trail,
                  summary_=summary, allocs=allocs, donor_rows=donor_rows, is_latest=is_latest,
                  entries=entries, connected=connected, post_error=post_error, posted=posted)


@staff.post("/pools/{pool_id}/valuations/{vid}/post")
def pool_valuation_post(request: Request, pool_id: int, vid: int):
    """Post the valuation's journals to Campfire, one per type. Types already posted are skipped."""
    from .main import campfire_client  # main imports this module
    from . import oauth

    with db(request) as conn:
        val = one(conn, "SELECT id, demo FROM pool_valuation WHERE id = %s AND pool_id = %s", (vid, pool_id))
        if val["demo"]:
            return pool_valuation_detail(request, pool_id, vid, post_error="Demo months post together: Pools, then Demo data in Campfire.")
        if why := demo_campfire.waiting(conn, pool_id):
            return pool_valuation_detail(request, pool_id, vid, post_error=why)
        found = rows(conn, "SELECT tenant_id FROM campfire_connection WHERE revoked_at IS NULL "
                           "ORDER BY connected_at DESC LIMIT 1")
        setting = rows(conn, "SELECT value FROM app_setting WHERE key = 'campfire_entity_id'")
        if not found:
            return pool_valuation_detail(request, pool_id, vid, post_error="Connect a Campfire workspace first.")
        client = campfire_client(found[0]["tenant_id"])
        try:
            accounts = coa.fetch_all(client)
            entries = journals.post(conn, client, vid, accounts, int(setting[0]["value"]))
        except (journals.JournalError, coa.CoaError, oauth.OAuthError) as exc:
            return pool_valuation_detail(request, pool_id, vid, post_error=str(exc))
    failed = [e for e in entries if e.status == "failed"]
    if failed:
        return pool_valuation_detail(request, pool_id, vid, post_error="; ".join(
            f"{e.name}: {e.error}" for e in failed))
    return RedirectResponse(f"/pools/{pool_id}/valuations/{vid}?posted=1#journals", status_code=303)


def _json_value(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    return value


def load_import(conn, pool_id: int, statement_id) -> dict | None:
    """The stored extraction for a statement imported to this pool, rebuilt for display."""
    if not str(statement_id or "").isdigit():
        return None
    found = rows(conn, "SELECT id, filename, reader, extracted, uploaded_at FROM statement_import "
                       "WHERE id = %s AND pool_id = %s", (int(statement_id), pool_id))
    if not found:
        return None
    row = found[0]
    data = row["extracted"]
    ex = stmt.Extraction(source=row["reader"], account_name=data.get("account_name"), custodian=data.get("custodian"),
                         period_start=stmt._date(data.get("period_start")), notes=data.get("notes", []))
    for key in stmt.LABELS:
        raw = data.get("values", {}).get(key)
        ex.values[key] = stmt._date(raw) if key == "period_end" else (Decimal(raw) if raw is not None else None)
    return {"id": row["id"], "filename": row["filename"], "ex": ex, "checks": []}


def statement_checks(ex: "stmt.Extraction", prior: dict | None, result) -> list[dict]:
    """Compare what the statement says with what Lantern already knows. Differences are flags, not errors."""
    v = ex.values
    checks = []

    def add(label, statement_value, lantern_value, note):
        if statement_value is None:
            return
        diff = (statement_value - lantern_value) if lantern_value is not None else None
        checks.append({"label": label, "statement": statement_value, "lantern": lantern_value,
                       "ok": diff is not None and abs(diff) < Decimal("1.00"), "note": note})

    add("Beginning value", v.get("beginning_value"), prior["market_value"] if prior else None,
        "Lantern's last ending valuation" if prior else "No earlier valuation in Lantern")
    if v.get("contributions") is not None:
        add("Contributions", v["contributions"], result.contributions, "Gifts to this pool's funds in the period")
    if v.get("withdrawals") is not None:
        add("Withdrawals", v["withdrawals"], result.distributions, "Approved distributions in the period")
    if v.get("unrealized_gl") is not None:
        add("Unrealized gain/loss", v["unrealized_gl"], result.unrealized,
            "Lantern's balancing figure (ending minus everything else)")
    parts = [v.get(k) for k in ("beginning_value", "market_value")]
    if all(p is not None for p in parts):
        z = Decimal(0)
        rolled = (v["beginning_value"] + (v.get("contributions") or z) - (v.get("withdrawals") or z)
                  + (v.get("income") or z) + (v.get("realized_gl") or z) + (v.get("unrealized_gl") or z)
                  - (v.get("management_fee") or z) - (v.get("other_fees") or z))
        checks.append({"label": "Statement adds up", "statement": v["market_value"], "lantern": rolled,
                       "ok": abs(v["market_value"] - rolled) < Decimal("1.00"),
                       "note": "Beginning plus flows, income, gains and fees, as read from the statement"})
    return checks


@staff.post("/pools/{pool_id}/statements")
async def pool_statement_import(request: Request, pool_id: int, statement: UploadFile = File(...)):
    data = await statement.read(stmt.MAX_BYTES + 1)
    filename = (statement.filename or "statement.pdf")[:200]
    with db(request) as conn:
        pool = one(conn, "SELECT * FROM pool WHERE id = %s", (pool_id,))
        try:
            ex = stmt.extract(data)
        except stmt.StatementError as exc:
            return pool_page(request, conn, pool_id, {"frequency": "quarterly"}, import_error=str(exc),
                             status_code=400)
        except Exception as exc:  # network or API trouble: keep the page usable
            return pool_page(request, conn, pool_id, {"frequency": "quarterly"}, status_code=502,
                             import_error=f"The statement reader failed ({exc.__class__.__name__}). "
                                          "Try again or enter the valuation by hand.")
        extracted = {"account_name": ex.account_name, "custodian": ex.custodian,
                     "period_start": _json_value(ex.period_start), "notes": ex.notes,
                     "values": {k: _json_value(val) for k, val in ex.values.items()}}
        sid = conn.execute("""
            INSERT INTO statement_import (pool_id, filename, sha256, size_bytes, reader, extracted, pdf)
            VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id
        """, (pool_id, filename, hashlib.sha256(data).hexdigest(), len(data), ex.source,
              json.dumps(extracted), data)).fetchone()[0]
        form = ex.form()
        form.update(frequency=ex.guess_frequency() or "quarterly", statement_id=str(sid),
                    notes=f"Imported from {filename}")
        imported = load_import(conn, pool_id, sid)
        preview = None
        try:
            end = parse_date(form["period_end"], "Period end")
            mv = parse_money(form["market_value"], "Ending valuation")
            result, prior = compute_valuation(
                conn, pool, end, mv, parse_money(form["management_fee"], "Management fee"),
                parse_money(form["other_fees"], "Other fees"),
                parse_money(form["realized_gl"], "Realized gain/loss", allow_negative=True),
                parse_money(form["income"], "Income", allow_negative=True), form["frequency"])
            preview = {"result": result, "prior": prior}
            imported["checks"] = statement_checks(ex, prior, result)
            error = None
        except ValueError as exc:
            error = f"Check the imported figures: {exc}"
        return pool_page(request, conn, pool_id, form, preview=preview, error=error, imported=imported)


@staff.get("/pools/{pool_id}/statements/{sid}")
def pool_statement_pdf(request: Request, pool_id: int, sid: int):
    with db(request) as conn:
        row = one(conn, "SELECT filename, pdf FROM statement_import WHERE id = %s AND pool_id = %s", (sid, pool_id))
    safe = "".join(c for c in row["filename"] if c.isalnum() or c in "._- ") or "statement.pdf"
    return Response(bytes(row["pdf"]), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{safe}"',
                             "X-Content-Type-Options": "nosniff"})


@staff.post("/pools/{pool_id}/valuations/{vid}/delete")
def pool_valuation_delete(request: Request, pool_id: int, vid: int):
    with db(request) as conn:
        latest = latest_valuation(conn, pool_id)
        if not latest or latest["id"] != vid:
            raise HTTPException(status_code=400, detail="Only the latest valuation can be deleted")
        if rows(conn, "SELECT 1 FROM valuation_journal WHERE valuation_id = %s", (vid,)):
            raise HTTPException(status_code=400, detail="This valuation has journals in Campfire, so it can't be deleted")
        conn.execute("DELETE FROM pool_valuation WHERE id = %s", (vid,))
        allocations.release_counted(conn, pool_id)
    return RedirectResponse(f"/pools/{pool_id}", status_code=303)


# ---------- account setup ----------

NET_ASSET_ROLE = {"permanent": "na_perpetual", "temporary": "na_temporary", "board": "na_without",
                  "pass_through": "daf_payable"}


def account_page(request: Request, conn, error=None, saved=False, status_code=200, overrides=None, pushed=None,
                 letterhead_saved=False, rates_saved=False, rates_error=None, rate_rows=None):
    roles = rows(conn, "SELECT * FROM account_role ORDER BY sort")
    connected = rows(conn, "SELECT tenant_id, tenant_name, scopes FROM campfire_connection "
                           "WHERE revoked_at IS NULL ORDER BY connected_at DESC LIMIT 1")
    if overrides:
        for r in roles:
            r["number"], r["name"] = overrides.get(r["role"], (r["number"], r["name"]))
    by_role = {r["role"]: r for r in roles}
    tags = {r["restriction"]: r for r in rows(conn, "SELECT * FROM restriction_tag")}
    restrictions = [(RESTRICTIONS[k], by_role[v], tags.get(k)) for k, v in NET_ASSET_ROLE.items()]
    overrides_list = rows(conn, """
        SELECT pa.*, p.name AS pool, r.label FROM pool_account pa JOIN pool p ON p.id = pa.pool_id
        JOIN account_role r ON r.role = pa.role ORDER BY p.name, r.sort
    """)
    return render(request, "accounts.html", status_code=status_code, nav="accounts", roles=roles,
                  pool_overrides=overrides_list, connected=connected[0] if connected else None,
                  restrictions=restrictions, error=error, saved=saved, pushed=pushed,
                  letterhead=letterhead(conn), letterhead_saved=letterhead_saved,
                  pledge_rates=(rate_rows if rate_rows is not None else pledge_rates.table(conn))
                  + [{"up_to_years": None, "rate": None}] * 2,
                  rate_settings=pledge_rates.settings(conn), rates_saved=rates_saved, rates_error=rates_error)


@staff.post("/setup/accounts/push")
def accounts_push(request: Request):
    """Create Lantern's accounts in the connected Campfire workspace (asks nothing to be deleted)."""
    from .main import campfire_client  # main imports this module
    from . import oauth

    with db(request) as conn:
        found = rows(conn, "SELECT tenant_id, scopes FROM campfire_connection WHERE revoked_at IS NULL "
                           "ORDER BY connected_at DESC LIMIT 1")
        if not found:
            return account_page(request, conn, status_code=409,
                                error="Connect a Campfire workspace first, on the Campfire connection page.")
        if "accounts:write" not in found[0]["scopes"].split():
            return account_page(request, conn, status_code=409, error=(
                "Lantern's Campfire connection can't create accounts yet. In Campfire, add the Accounts "
                "write permission to the Lantern app (and promote the draft), then log in with Campfire "
                "or reconnect so Lantern gets it."))
        # A second click waits for the first, then finds the accounts already there.
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('lantern-accounts-push'))")
        try:
            pushed = coa.push(conn, campfire_client(found[0]["tenant_id"]))
        except (coa.CoaError, oauth.OAuthError) as exc:
            return account_page(request, conn, status_code=502, error=str(exc))
        return account_page(request, conn, pushed=pushed)


@staff.get("/setup/accounts", response_class=HTMLResponse)
def accounts(request: Request, saved: int = 0, letterhead: int = 0, rates: int = 0):
    with db(request) as conn:
        return account_page(request, conn, saved=bool(saved), letterhead_saved=bool(letterhead),
                            rates_saved=bool(rates))


@staff.post("/setup/accounts")
async def accounts_save(request: Request):
    form = await request.form()
    with db(request) as conn:
        roles = [r["role"] for r in rows(conn, "SELECT role FROM account_role ORDER BY sort")]
        values = {r: (str(form.get(f"number_{r}", "")).strip(), str(form.get(f"name_{r}", "")).strip()) for r in roles}
        numbers = [n for n, _ in values.values() if n]
        error = None
        if any(not n.isdigit() for n in numbers):
            error = "Account numbers can only contain digits."
        elif len(numbers) != len(set(numbers)):
            error = "Two roles use the same account number. Each role needs its own account."
        elif any(not name for _, name in values.values()):
            error = "Every role needs an account name."
        else:
            pool_nums = {r["number"]: r for r in rows(conn, """
                SELECT pa.number, pa.role, p.name AS pool FROM pool_account pa JOIN pool p ON p.id = pa.pool_id""")}
            for role, (n, _) in values.items():
                hit = pool_nums.get(n)
                if n and hit and (role not in POOL_ACCOUNT_ROLES or hit["role"] != role):
                    error = f"Account {n} is already used by {hit['pool']} for another role. Pick another account."
                    break
        if error:
            return account_page(request, conn, error=error, status_code=400, overrides=values)
        for role, (number, name) in values.items():
            conn.execute(
                "UPDATE account_role SET number = %s, name = %s, updated_at = now(),"
                " campfire_account_id = CASE WHEN number IS NOT DISTINCT FROM %s THEN campfire_account_id END"
                " WHERE role = %s",
                (number or None, name, number or None, role),
            )
    return RedirectResponse("/setup/accounts?saved=1", status_code=303)


@staff.get("/setup/accounts.csv")
def accounts_csv(request: Request):
    import csv
    import io
    from fastapi.responses import Response

    with db(request) as conn:
        roles = rows(conn, "SELECT * FROM account_role WHERE number IS NOT NULL ORDER BY number")
    buf = io.StringIO()
    out = csv.writer(buf)
    out.writerow(["Account number", "Account name", "Account type", "Used for"])
    for r in roles:
        out.writerow([r["number"], r["name"], r["account_type"], r["description"]])
    with db(request) as conn:
        pool_rows = rows(conn, """
            SELECT pa.number, pa.name, r.account_type, r.label, p.name AS pool FROM pool_account pa
            JOIN account_role r ON r.role = pa.role JOIN pool p ON p.id = pa.pool_id ORDER BY pa.number
        """)
    seen = {r["number"] for r in roles}
    for r in pool_rows:
        if r["number"] not in seen:
            seen.add(r["number"])
            out.writerow([r["number"], r["name"], r["account_type"], f'{r["label"]} for {r["pool"]}'])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="lantern-accounts.csv"'})


# ---------- reports ----------

LETTERHEAD_KEYS = ("org_name", "org_address", "org_tax_id")


def letterhead(conn) -> dict:
    found = {r["key"]: r["value"] for r in rows(
        conn, "SELECT key, value FROM app_setting WHERE key = ANY(%s)", (list(LETTERHEAD_KEYS),))}
    return {k: found.get(k, "") for k in LETTERHEAD_KEYS}


def report_gifts(conn, start: date | None = None, end: date | None = None, donor_id: int | None = None) -> list[dict]:
    return rows(conn, """
        SELECT g.id, g.donation_id, g.gift_date, g.amount, g.method, g.stock_symbol, g.stock_shares, g.receipt_number,
               g.pledge_id, g.donor_id, d.name AS donor, g.fund_id, f.number || ' ' || f.name AS fund
        FROM gift g JOIN donor d ON d.id = g.donor_id JOIN fund f ON f.id = g.fund_id
        WHERE (%(start)s::date IS NULL OR g.gift_date >= %(start)s)
          AND (%(end)s::date IS NULL OR g.gift_date <= %(end)s)
          AND (%(donor)s::int IS NULL OR g.donor_id = %(donor)s)
        ORDER BY g.gift_date, g.id
    """, {"start": start, "end": end, "donor": donor_id})


def statement_for(conn, donor: dict, year: int) -> dict:
    """A donor's year-end giving statement: calendar-year gifts, fund totals, open pledges."""
    start, end = reports.year_bounds(year, "calendar", 12)
    gifts = report_gifts(conn, start, end, donor["id"])
    funds: dict[str, Decimal] = {}
    for g in gifts:
        funds[g["fund"]] = funds.get(g["fund"], Decimal(0)) + g["amount"]
    open_pledges = []
    for p in pledge_split.with_funds(conn, rows(conn, """
        SELECT p.id, p.pledge_date, p.total_amount,
               coalesce((SELECT sum(amount) FROM gift g WHERE g.pledge_id = p.id AND g.gift_date <= %s), 0) AS paid
        FROM pledge p
        WHERE p.donor_id = %s AND p.pledge_date <= %s AND p.status <> 'cancelled'
        ORDER BY p.pledge_date
    """, (end, donor["id"], end))):
        balance = reports.pledge_position(p["total_amount"], p["paid"])
        if balance > 0:
            open_pledges.append({**p, "balance": balance})
    return {"donor": donor, "year": year, "start": start, "end": end, "gifts": reports.donations(gifts),
            "total": sum((g["amount"] for g in gifts), Decimal(0)),
            "funds": sorted(funds.items(), key=lambda kv: (-kv[1], kv[0])), "pledges": open_pledges}


def statement_years(conn, donor_id: int | None = None) -> list[int]:
    found = [r["y"] for r in rows(conn, """
        SELECT DISTINCT extract(year FROM gift_date)::int AS y FROM gift
        WHERE %s::int IS NULL OR donor_id = %s ORDER BY y DESC
    """, (donor_id, donor_id))]
    return found or [date.today().year]


@staff.get("/donors/{donor_id}/statement", response_class=HTMLResponse)
def donor_statement(request: Request, donor_id: int, year: int | None = None):
    with db(request) as conn:
        donor = one(conn, "SELECT * FROM donor WHERE id = %s", (donor_id,))
        years = statement_years(conn, donor_id)
        chosen = year or years[0]
        statement = statement_for(conn, donor, chosen)
        head = letterhead(conn)
    return render(request, "statement.html", nav="donors", statements=[statement], year=chosen,
                  years=sorted(set(years) | {chosen}, reverse=True), letterhead=head, donor=donor,
                  issued=date.today())


@staff.get("/reports/statements", response_class=HTMLResponse)
def statements_batch(request: Request, year: int | None = None):
    with db(request) as conn:
        years = statement_years(conn)
        chosen = year or years[0]
        start, end = reports.year_bounds(chosen, "calendar", 12)
        donors_in_year = rows(conn, """
            SELECT DISTINCT d.* FROM donor d JOIN gift g ON g.donor_id = d.id
            WHERE g.gift_date BETWEEN %s AND %s ORDER BY d.name
        """, (start, end))
        statements = [statement_for(conn, d, chosen) for d in donors_in_year]
        head = letterhead(conn)
    return render(request, "statement.html", nav="statements", statements=statements, year=chosen,
                  years=sorted(set(years) | {chosen}, reverse=True), letterhead=head, donor=None,
                  issued=date.today())


def giving_summary(conn, basis: str, span: int, today: date | None = None) -> dict:
    fy_end = fy_end_month(conn)
    years = reports.recent_years(today or date.today(), basis, fy_end, span)
    start, _ = reports.year_bounds(years[0], basis, fy_end)
    _, end = reports.year_bounds(years[-1], basis, fy_end)
    gifts = report_gifts(conn, start, end)
    donors_grid = reports.grid(gifts, years, basis, fy_end, "donor_id", "donor")
    funds_grid = reports.grid(gifts, years, basis, fy_end, "fund_id", "fund")
    return {"basis": basis, "span": span, "fy_end": fy_end, "years": years, "start": start, "end": end,
            "labels": {y: reports.year_label(y, basis, fy_end) for y in years},
            "donors": donors_grid, "funds": funds_grid,
            "donor_count": len(donors_grid.rows)}


def summary_args(basis: str, years: int) -> tuple[str, int]:
    return (basis if basis in reports.BASES else "calendar"), (years if years in (3, 5, 10) else 5)


@staff.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request, basis: str = "calendar", years: int = 5):
    basis, span = summary_args(basis, years)
    with db(request) as conn:
        summary = giving_summary(conn, basis, span)
        stmt_years = statement_years(conn)
    fg = summary["funds"]
    top = fg.rows[:7]
    series = [charts.Series(r["name"], charts.SERIES[i], [r["by_year"][y] for y in summary["years"]])
              for i, r in enumerate(top)]
    rest = fg.rows[7:]
    if rest:
        series.append(charts.Series("Other funds", charts.OTHER,
                                    [sum((r["by_year"][y] for r in rest), Decimal(0)) for y in summary["years"]]))
    chart = charts.stacked_columns([summary["labels"][y] for y in summary["years"]], series,
                                   "Gifts by fund", total_name="Total given")
    last_year = reports.year_bounds(summary["years"][-1], basis, summary["fy_end"])
    return render(request, "reports.html", nav="reports", s=summary, chart=chart, last_year=last_year,
                  stmt_years=stmt_years, BASES=reports.BASES)


@staff.get("/reports/giving.csv")
def reports_csv(request: Request, basis: str = "calendar", years: int = 5, by: str = "donor"):
    import csv
    import io

    basis, span = summary_args(basis, years)
    with db(request) as conn:
        summary = giving_summary(conn, basis, span)
    g = summary["funds"] if by == "fund" else summary["donors"]
    buf = io.StringIO()
    out = csv.writer(buf)
    out.writerow(["Fund" if by == "fund" else "Donor"] + [summary["labels"][y] for y in summary["years"]]
                 + ["Total", "Gifts"])
    for r in g.rows:
        out.writerow([r["name"]] + [f'{r["by_year"][y]:.2f}' for y in summary["years"]]
                     + [f'{r["total"]:.2f}', r["count"]])
    out.writerow(["Total"] + [f"{g.col_totals[y]:.2f}" for y in summary["years"]] + [f"{g.total:.2f}", g.count])
    name = f'giving-by-{"fund" if by == "fund" else "donor"}-{basis}-{summary["labels"][summary["years"][0]]}' \
           f'-{summary["labels"][summary["years"][-1]]}.csv'
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@staff.post("/setup/letterhead")
def letterhead_save(request: Request, org_name: str = Form(""), org_address: str = Form(""),
                    org_tax_id: str = Form("")):
    values = {"org_name": org_name.strip(), "org_address": org_address.strip(), "org_tax_id": org_tax_id.strip()}
    with db(request) as conn:
        for key, value in values.items():
            conn.execute("""
                INSERT INTO app_setting (key, value) VALUES (%s, %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """, (key, value))
    return RedirectResponse("/setup/accounts?letterhead=1#letterhead", status_code=303)


@staff.post("/setup/pledge-rates")
async def pledge_rates_save(request: Request):
    form = await request.form()
    pairs = list(zip(form.getlist("up_to"), form.getlist("rate")))
    with db(request) as conn:
        try:
            parsed = pledge_rates.parse(pairs)
        except ValueError as exc:
            kept = [{"up_to_years": u or None, "rate": None} for u, _ in pairs if u.strip()]
            return account_page(request, conn, status_code=400, rates_error=str(exc), rate_rows=kept or None)
        pledge_rates.save(conn, parsed, str(form.get("as_of", "")), str(form.get("basis", "")))
    return RedirectResponse("/setup/accounts?rates=1#pledge-rates", status_code=303)


# ---------- Campfire connection ----------

@staff.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    with db(request) as conn:
        conns = rows(conn, """
            SELECT tenant_id, tenant_name, connected_at, refreshed_at, revoked_at, last_error
            FROM campfire_connection ORDER BY connected_at
        """)
    return render(request, "settings.html", nav="settings", connections=conns,
                  configured=request.app.state.settings.campfire_configured,
                  callback=request.app.state.settings.redirect_uri)


router.include_router(staff)
