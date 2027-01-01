"""Emailing the gift acknowledgment (Dave, 2027-01-01): a template staff edit, sent from the receipt page.

The email is the staff message (the template with its fields filled in, editable for each gift)
followed by the receipt itself, so the donor always gets the tax wording whatever the message says.

Lantern sends through Resend's HTTPS API: Render's free web services block the SMTP ports. Set
RESEND_API_KEY in Render, and a From address on a domain verified in Resend on the template page.
Until both are set, the receipt page can still open the message in staff's own email app.

Each send is a gift_email row, written before Resend is called. The form's token is that row's
unique key and Resend's idempotency key, so one click never sends twice.
"""

from __future__ import annotations

import html
import os
import re
from datetime import date
from decimal import Decimal

import httpx

RESEND_URL = "https://api.resend.com/emails"
FIELDS = {
    "donor": "The donor's name",
    "amount": "The gift's total",
    "gift_date": "The date of the gift",
    "funds": "The fund or funds it supports",
    "receipt_number": "The receipt number",
    "organization": "Your organization, from the letterhead",
}
DEFAULTS = {
    "gift_email_subject": "Thank you for your gift to {organization}",
    "gift_email_body": ("Dear {donor},\n\nThank you for your gift of {amount}, received on {gift_date}. "
                        "It will support {funds}.\n\nYour gift acknowledgment is below. Please keep it for your tax "
                        "records.\n\nWith gratitude,\n{organization}"),
    "gift_email_from": "",
    "gift_email_reply_to": "",
}
ADDRESS = re.compile(r"[^@\s<>,;\"]+@[^@\s<>,;\"]+\.[^@\s<>,;\".]+")
FIELD = re.compile(r"\{([^{}\n]*)\}")


class EmailError(Exception):
    pass


def _rows(conn, sql, args=()):
    cur = conn.execute(sql, args)
    cols = [c.name for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def one_line(text: str) -> str:
    return " ".join(text.split())


def addresses(raw: str) -> list[str]:
    found = [a.strip() for a in re.split(r"[,;]", raw) if a.strip()]
    if not found:
        raise EmailError("Enter the donor's email address.")
    for a in found:
        if not ADDRESS.fullmatch(a):
            raise EmailError(f"{a} isn't an email address.")
    if len(found) > 5:
        raise EmailError("Send to five addresses at most.")
    return found


# ---------- the template ----------

def template(conn) -> dict:
    saved = {r["key"]: r["value"] for r in _rows(
        conn, "SELECT key, value FROM app_setting WHERE key = ANY(%s)", (list(DEFAULTS),))}
    return {k.removeprefix("gift_email_"): saved.get(k, v) for k, v in DEFAULTS.items()}


def check(t: dict) -> dict:
    """The template tidied for saving, or EmailError saying what to fix."""
    t = {"subject": one_line(t["subject"]), "body": t["body"].replace("\r\n", "\n").strip(),
         "from": one_line(t["from"]), "reply_to": one_line(t["reply_to"])}
    if not t["subject"] or not t["body"]:
        raise EmailError("The subject and the message can't be empty.")
    unknown = sorted({f for f in FIELD.findall(t["subject"] + "\n" + t["body"]) if f not in FIELDS})
    if unknown:
        raise EmailError("Lantern doesn't know " + ", ".join("{" + f + "}" for f in unknown)
                         + ". Use the fields listed below the message.")
    for key, label in (("from", "From"), ("reply_to", "Reply-to")):
        if t[key] and not ADDRESS.fullmatch(t[key]):
            raise EmailError(f"{label} needs one plain email address, like giving@example.org.")
    return t


def save(conn, t: dict) -> None:
    for key, value in check(t).items():
        conn.execute("INSERT INTO app_setting (key, value) VALUES (%s, %s) "
                     "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (f"gift_email_{key}", value))


# ---------- one gift's email ----------

def long_date(d: date) -> str:
    return f"{d:%B} {d.day}, {d.year}"


def usd(value) -> str:
    return f"${Decimal(value):,.2f}"


def fund_name(line: dict) -> str:
    return line["fund"].split(" ", 1)[-1]  # donors don't need the fund number


def fill(text: str, values: dict) -> str:
    return FIELD.sub(lambda m: values.get(m[1], m[0]), text)


def draft(t: dict, lines: list[dict], letterhead: dict) -> dict:
    """Subject and message for a donation. lines are gift_journals.donation_rows()."""
    lead, names = lines[0], [fund_name(l) for l in lines]
    values = {
        "donor": lead["donor"], "amount": usd(sum((l["amount"] for l in lines), Decimal(0))),
        "gift_date": long_date(lead["gift_date"]),
        "funds": "the " + (names[0] if len(names) == 1 else ", the ".join(names[:-1]) + " and the " + names[-1]),
        "receipt_number": lead["receipt_number"] or "", "organization": letterhead["org_name"],
    }
    return {"subject": one_line(fill(t["subject"], values)), "body": fill(t["body"], values)}


def receipt(lines: list[dict], letterhead: dict) -> dict:
    """What the printed acknowledgment says, for the end of the email."""
    lead = lines[0]
    notes = []
    if lead["method"] == "stock":
        notes.append(f"Gift of {lead['stock_shares']:,.4f} shares of {lead['stock_symbol']}. "
                     "The amount shown is the fair value on the date of the gift.")
    notes.append("No goods or services were provided in exchange for this contribution.")
    return {
        "org": letterhead["org_name"], "address": letterhead["org_address"].replace("\r\n", "\n"),
        "tax_id": letterhead["org_tax_id"],
        "facts": [("Receipt", lead["receipt_number"] or ""), ("Donor", lead["donor"]),
                  ("Date of gift", long_date(lead["gift_date"]))],
        "funds": [(fund_name(l), usd(l["amount"])) for l in lines],
        "total": usd(sum((l["amount"] for l in lines), Decimal(0))), "notes": notes,
    }


def receipt_text(r: dict) -> str:
    out = ["GIFT ACKNOWLEDGMENT", r["org"], *r["address"].splitlines()]
    if r["tax_id"]:
        out.append(f"Tax ID (EIN) {r['tax_id']}")
    out += ["", *(f"{k}: {v}" for k, v in r["facts"]), *(f"{f}: {a}" for f, a in r["funds"])]
    if len(r["funds"]) > 1:
        out.append(f"Total: {r['total']}")
    return "\n".join([*out, "", *r["notes"]])


def as_text(body: str, r: dict) -> str:
    return f"{body}\n\n----------\n\n{receipt_text(r)}"


def as_html(body: str, r: dict) -> str:
    e = html.escape
    cell = 'style="padding:6px 0;border-bottom:1px solid #e5e2da"'
    right = 'style="padding:6px 0;border-bottom:1px solid #e5e2da;text-align:right"'
    message = "".join(f'<p style="margin:0 0 16px">{e(p).replace(chr(10), "<br>")}</p>'
                      for p in re.split(r"\n{2,}", body.strip()))
    head = "<br>".join(e(x) for x in [*r["address"].splitlines(),
                                      *([f"Tax ID (EIN) {r['tax_id']}"] if r["tax_id"] else [])])
    rows = "".join(f"<tr><td {cell}>{e(a)}</td><td {right}>{e(b)}</td></tr>" for a, b in r["facts"] + r["funds"])
    if len(r["funds"]) > 1:
        rows += f"<tr><td {cell}><b>Total</b></td><td {right}><b>{e(r['total'])}</b></td></tr>"
    notes = "".join(f'<p style="margin:12px 0 0">{e(n)}</p>' for n in r["notes"])
    return ('<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.5;color:#1f1d1a;'
            f'max-width:600px">{message}<div style="margin-top:28px;padding:20px;border:1px solid #e5e2da;border-radius:8px">'
            f'<div style="font-size:18px;font-weight:bold">{e(r["org"])}</div>'
            f'<div style="color:#6b675f;font-size:13px">{head}</div>'
            '<h2 style="font-size:16px;margin:18px 0 6px">Gift acknowledgment</h2>'
            f'<table style="width:100%;border-collapse:collapse;font-size:14px">{rows}</table>{notes}</div></div>')


# ---------- sending ----------

def api_key() -> str:
    return os.environ.get("RESEND_API_KEY", "").strip()


def blocker(lines: list[dict], letterhead: dict) -> str | None:
    """Why this acknowledgment shouldn't be emailed at all, or None."""
    if lines[0]["demo"]:
        return "Sample gifts never send email."
    if not letterhead["org_name"]:
        return "Add your organization's name to the letterhead first, on Account setup."
    return None


def missing(t: dict) -> list[str]:
    """What Lantern still needs before it can send by itself."""
    return ([] if api_key() else ["a Resend API key (RESEND_API_KEY in Render)"]) \
        + ([] if t["from"] else ["a From address on the template page"])


def history(conn, donation_id: int) -> list[dict]:
    return _rows(conn, "SELECT * FROM gift_email WHERE donation_id = %s ORDER BY id DESC", (donation_id,))


def send(conn, client: httpx.Client, donation_id: int, lines: list[dict], letterhead: dict, *, to: str, subject: str,
         body: str, token: str) -> None:
    """Send the acknowledgment, once per token. Raises EmailError when it didn't (or may not have) gone."""
    t = template(conn)
    if why := blocker(lines, letterhead):
        raise EmailError(why)
    if need := missing(t):
        raise EmailError("Lantern can't send yet. It needs " + " and ".join(need) + ".")
    people = addresses(to)
    subject, body = one_line(subject), body.replace("\r\n", "\n").strip()
    if not subject or not body:
        raise EmailError("The subject and the message can't be empty.")
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise EmailError("Reload the page and try again.")
    row = conn.execute("""INSERT INTO gift_email (donation_id, token, to_address, subject, body) VALUES (%s, %s, %s, %s, %s)
                          ON CONFLICT (token) DO NOTHING RETURNING id""",
                       (donation_id, token, ", ".join(people), subject, body)).fetchone()
    if row is None:
        return  # the same click again
    conn.commit()  # keep the record even if this request dies
    r = receipt(lines, letterhead)
    name = one_line(re.sub(r'[<>"\\,;]', " ", letterhead["org_name"]))
    message = {"from": f'"{name}" <{t["from"]}>', "to": people, "subject": subject,
               "text": as_text(body, r), "html": as_html(body, r)}
    if t["reply_to"]:
        message["reply_to"] = t["reply_to"]

    def finish(status, error=None, provider_id=None):
        conn.execute("UPDATE gift_email SET status = %s, error = %s, provider_id = %s WHERE id = %s",
                     (status, error, provider_id, row[0]))
        conn.commit()

    try:
        resp = client.post(RESEND_URL, json=message, timeout=20,
                           headers={"Authorization": f"Bearer {api_key()}", "Idempotency-Key": f"lantern-{token}"})
    except httpx.ConnectError:
        finish("failed", "Lantern couldn't reach Resend.")
        raise EmailError("Lantern couldn't reach Resend, so nothing was sent. Try again.") from None
    except httpx.TransportError:
        finish("unknown", "Resend didn't answer.")
        raise EmailError("Resend didn't answer, so the email may or may not have gone. Check Resend's log "
                         "before sending again.") from None
    if resp.status_code not in (200, 201):
        try:
            why = str(resp.json().get("message") or resp.text)
        except ValueError:
            why = resp.text
        finish("failed", why[:300])
        raise EmailError(f"Resend refused it: {why[:300]}")
    finish("sent", provider_id=str(resp.json().get("id") or ""))
