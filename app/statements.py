"""Read a custodian or manager statement PDF and pull out the pool valuation fields.

Two readers:
- Claude (when ANTHROPIC_API_KEY is set): reads the PDF pages, so scanned statements
  and any layout work. The statement is sent to Anthropic's API.
- Text fallback: reads the PDF's text layer with pypdf and matches common labels.
  Works only on statements with selectable text, and only for familiar wording.

Neither reader saves anything. The result prefills the valuation form for review.
"""

from __future__ import annotations

import io
import os
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, Field

MODEL = "claude-opus-5-5"
MAX_BYTES = 20 * 1024 * 1024

# Fields that land on the valuation form, in display order.
FORM_FIELDS = ("period_end", "market_value", "income", "realized_gl", "management_fee", "other_fees")
LABELS = {
    "period_end": "Period end",
    "beginning_value": "Beginning value",
    "contributions": "Contributions / deposits",
    "withdrawals": "Withdrawals",
    "income": "Income (dividends + interest)",
    "realized_gl": "Realized gain/loss",
    "unrealized_gl": "Change in unrealized gain/loss",
    "management_fee": "Management fee",
    "other_fees": "Other fees",
    "market_value": "Ending valuation",
}


class StatementFields(BaseModel):
    """What Claude returns. Amounts are plain numbers in dollars; null when not on the statement."""

    account_name: str | None = Field(None, description="Account or portfolio name as printed")
    custodian: str | None = Field(None, description="Custodian, broker or manager name")
    period_start: str | None = Field(None, description="First day of the statement period, YYYY-MM-DD")
    period_end: str | None = Field(None, description="Last day of the statement period, YYYY-MM-DD")
    beginning_value: float | None = Field(None, description="Total account value at period start")
    contributions: float | None = Field(None, description="Deposits and contributions into the account in the period")
    withdrawals: float | None = Field(None, description="Withdrawals and distributions out of the account, as a positive number")
    income: float | None = Field(None, description="Dividends plus interest earned in the period")
    realized_gl: float | None = Field(None, description="Net realized gain (positive) or loss (negative) in the period")
    unrealized_gl: float | None = Field(None, description="Change in unrealized gain (positive) or loss (negative) in the period")
    management_fee: float | None = Field(None, description="Investment management or advisory fees, as a positive number")
    other_fees: float | None = Field(None, description="All other fees and expenses (custody, admin, audit, trading), as a positive number")
    market_value: float | None = Field(None, description="Total account value at period end, after fees")
    notes: list[str] = Field(default_factory=list, description="Short notes on anything ambiguous: which figure was used, fees netted, multiple accounts summed")


PROMPT = """This is an investment statement for an endowment's investment pool, from a custodian, broker or investment manager.

Read the statement and fill in the fields for the statement period. Use the account summary or change-in-value section when there is one.

- market_value is the total value of the account at period end. beginning_value is the total at period start.
- income is dividends plus interest for the period only, not year to date.
- realized_gl is net realized gain or loss for the period; unrealized_gl is the change in unrealized gain or loss for the period. Losses are negative.
- management_fee is investment management or advisory fees. other_fees is every other fee or expense. Give fees as positive numbers.
- If the statement covers several accounts, use the combined total and say so in notes.
- Leave a field null when the statement does not show it. Do not work a figure out from other figures unless the statement clearly implies it, and add a note when you do.
- Dates as YYYY-MM-DD."""


@dataclass
class Extraction:
    source: str  # "claude" or "text"
    values: dict[str, object] = field(default_factory=dict)  # field -> Decimal | date | str
    account_name: str | None = None
    custodian: str | None = None
    period_start: date | None = None
    notes: list[str] = field(default_factory=list)

    def form(self) -> dict[str, str]:
        """Strings for the valuation form inputs; blank when not found."""
        out = {}
        for key in FORM_FIELDS:
            value = self.values.get(key)
            out[key] = "" if value is None else (value.isoformat() if isinstance(value, date) else f"{value:.2f}")
        return out

    def guess_frequency(self) -> str | None:
        end = self.values.get("period_end")
        if not (self.period_start and isinstance(end, date)):
            return None
        days = (end - self.period_start).days
        if 25 <= days <= 35:
            return "monthly"
        if 85 <= days <= 95:
            return "quarterly"
        return None


class StatementError(ValueError):
    pass


def check_pdf(data: bytes) -> None:
    if not data:
        raise StatementError("Choose a PDF statement to import")
    if len(data) > MAX_BYTES:
        raise StatementError("That file is over 20 MB")
    if not data[:1024].lstrip().startswith(b"%PDF"):
        raise StatementError("That file is not a PDF")


def claude_available() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())


def extract(data: bytes, client=None) -> Extraction:
    """Read a statement. Uses Claude when a key is set (or a client is passed), else the text layer."""
    check_pdf(data)
    if client is not None or claude_available():
        return extract_with_claude(data, client)
    return extract_from_text(pdf_text(data))


# ---------- Claude ----------

def extract_with_claude(data: bytes, client=None) -> Extraction:
    import base64

    if client is None:
        import anthropic

        client = anthropic.Anthropic(timeout=180, max_retries=2)
    response = client.beta.messages.parse(
        model=MODEL,
        max_tokens=8000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": "medium"},
        output_format=StatementFields,
        messages=[{
            "role": "user",
            "content": [
                {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                "data": base64.standard_b64encode(data).decode()}},
                {"type": "text", "text": PROMPT},
            ],
        }],
    )
    if response.stop_reason == "refusal":
        raise StatementError("The statement reader declined this file. Enter the valuation by hand.")
    if response.stop_reason == "max_tokens" or response.parsed_output is None:
        raise StatementError("The statement reader did not finish. Try again or enter the valuation by hand.")
    return from_fields(response.parsed_output)


def _money(value) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def _date(value) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def from_fields(f: StatementFields) -> Extraction:
    ex = Extraction(source="claude", account_name=f.account_name, custodian=f.custodian,
                    period_start=_date(f.period_start), notes=list(f.notes))
    ex.values["period_end"] = _date(f.period_end)
    for key in ("beginning_value", "contributions", "withdrawals", "income", "realized_gl", "unrealized_gl",
                "management_fee", "other_fees", "market_value"):
        ex.values[key] = _money(getattr(f, key))
    for key in ("management_fee", "other_fees", "withdrawals"):
        if ex.values.get(key) is not None:
            ex.values[key] = abs(ex.values[key])
    return ex


# ---------- text fallback ----------

def pdf_text(data: bytes) -> str:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        return "\n".join((page.extract_text() or "") for page in reader.pages)
    except Exception as exc:  # pypdf raises many kinds on damaged files
        raise StatementError(f"Could not read that PDF ({exc.__class__.__name__})") from exc


AMOUNT = r"\(?-?\$?\s?-?[\d,]+\.\d{2}\)?"
# Label patterns, most specific first. The first amount after the label on the same line wins.
PATTERNS = {
    "beginning_value": [r"beginning (?:market |account |portfolio )?value", r"opening (?:market )?value",
                        r"beginning balance"],
    "market_value": [r"ending (?:market |account |portfolio )?value", r"closing (?:market )?value",
                     r"total (?:account|portfolio) value", r"ending balance", r"net asset value"],
    "contributions": [r"contributions?", r"deposits?(?: and contributions)?", r"additions"],
    "withdrawals": [r"withdrawals?", r"distributions?", r"disbursements"],
    "dividends": [r"dividends?(?: income)?"],
    "interest": [r"interest(?: income)?"],
    "income": [r"(?:total |investment |net )?income"],
    "realized_gl": [r"(?:net )?realized gains?(?:\s*/\s*|\s+and\s+|\s*\(?)?(?:losses?\)?)?"],
    "unrealized_gl": [r"(?:change in )?(?:net )?unrealized gains?(?:\s*/\s*|\s+and\s+|\s*\(?)?(?:losses?\)?)?"],
    "management_fee": [r"(?:investment )?management fees?", r"advisory fees?"],
    "other_fees": [r"custody fees?", r"custodian fees?", r"administrat\w* fees?", r"other fees(?: and expenses)?",
                   r"audit fees?"],
}
MONTHS = "january february march april may june july august september october november december".split()
DATE_PATTERNS = [
    r"(\d{1,2})/(\d{1,2})/(\d{4})",
    r"(" + "|".join(m[:3] for m in MONTHS) + r")[a-z]*\.?\s+(\d{1,2}),?\s+(\d{4})",
    r"(\d{4})-(\d{2})-(\d{2})",
]


def parse_amount(raw: str) -> Decimal | None:
    s = raw.strip()
    negative = s.startswith("(") or "-" in s
    digits = re.sub(r"[^\d.]", "", s)
    if not digits:
        return None
    value = Decimal(digits)
    return -value if negative else value


def find_dates(text: str) -> list[date]:
    found: list[tuple[int, date]] = []
    lowered = text.lower()
    for i, pattern in enumerate(DATE_PATTERNS):
        for m in re.finditer(pattern, lowered):
            try:
                if i == 0:
                    d = date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
                elif i == 1:
                    d = date(int(m.group(3)), MONTHS.index(next(x for x in MONTHS if x.startswith(m.group(1)))) + 1,
                             int(m.group(2)))
                else:
                    d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                continue
            found.append((m.start(), d))
    return [d for _, d in sorted(found)]


def statement_period(text: str) -> tuple[date | None, date | None]:
    lowered = text.lower()
    m = re.search(r"(?:statement period|period|for the (?:period|quarter|month))[^\n]{0,80}", lowered)
    if m:
        dates = find_dates(m.group(0))
        if len(dates) >= 2:
            return dates[0], dates[1]
        if len(dates) == 1:
            return None, dates[0]
    m = re.search(r"(?:as of|period ending|ending)[^\n]{0,40}", lowered)
    if m:
        dates = find_dates(m.group(0))
        if dates:
            return None, dates[0]
    return None, None


def first_amount(lines: list[str], patterns: list[str], used: set[int]) -> tuple[Decimal | None, int | None]:
    for pattern in patterns:
        rx = re.compile(r"(?<![a-z])" + pattern + r"(?![a-z])", re.I)
        for n, line in enumerate(lines):
            if n in used:
                continue
            m = rx.search(line)
            if not m:
                continue
            amounts = re.findall(AMOUNT, line[m.end():])
            if amounts:
                return parse_amount(amounts[0]), n
    return None, None


def extract_from_text(text: str) -> Extraction:
    if not text.strip():
        raise StatementError("This PDF has no readable text (it may be a scan). Scanned statements need the "
                             "Claude reader: add ANTHROPIC_API_KEY in Render.")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    ex = Extraction(source="text")
    start, end = statement_period(text)
    ex.period_start, ex.values["period_end"] = start, end
    used: set[int] = set()
    # Order matters: claim the specific labels (unrealized, realized, fees) before the generic ones.
    found: dict[str, Decimal | None] = {}
    for key in ("unrealized_gl", "realized_gl", "management_fee", "beginning_value", "market_value",
                "dividends", "interest", "contributions", "withdrawals"):
        value, line = first_amount(lines, PATTERNS[key], used)
        found[key] = value
        if line is not None:
            used.add(line)
    other = Decimal(0)
    other_hit = False
    for pattern in PATTERNS["other_fees"]:
        value, line = first_amount(lines, [pattern], used)
        if value is not None:
            other += abs(value)
            other_hit = True
            used.add(line)
    if found["dividends"] is not None or found["interest"] is not None:
        income = (found["dividends"] or Decimal(0)) + (found["interest"] or Decimal(0))
        ex.notes.append("Income is dividends plus interest as printed.")
    else:
        income, _ = first_amount(lines, PATTERNS["income"], used)
    ex.values.update({
        "beginning_value": found["beginning_value"],
        "contributions": found["contributions"],
        "withdrawals": abs(found["withdrawals"]) if found["withdrawals"] is not None else None,
        "income": income,
        "realized_gl": found["realized_gl"],
        "unrealized_gl": found["unrealized_gl"],
        "management_fee": abs(found["management_fee"]) if found["management_fee"] is not None else None,
        "other_fees": other if other_hit else None,
        "market_value": found["market_value"],
    })
    ex.notes.append("Read from the PDF's text by matching common labels. Check each figure against the statement.")
    return ex
