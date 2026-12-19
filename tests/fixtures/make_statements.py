"""Make the sample statement PDFs used by the tests (needs reportlab: pip install reportlab).

python tests/fixtures/make_statements.py
"""

from pathlib import Path

from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

HERE = Path(__file__).parent


def statement(path, title, lines, header):
    c = canvas.Canvas(str(path), pagesize=letter)
    c.setTitle(title)
    y = 740
    c.setFont("Helvetica-Bold", 16)
    c.drawString(60, y, title)
    c.setFont("Helvetica", 10)
    for h in header:
        y -= 16
        c.drawString(60, y, h)
    y -= 30
    for label, amount in lines:
        if label is None:
            y -= 10
            continue
        bold = label.isupper()
        c.setFont("Helvetica-Bold" if bold else "Helvetica", 10)
        c.drawString(60, y, label.title() if bold else label)
        if amount:
            c.drawRightString(540, y, amount)
        y -= 16
    c.showPage()
    c.save()


statement(HERE / "custodian_quarterly.pdf", "Northbridge Trust Company - Custody Statement", [
    ("ACCOUNT SUMMARY", ""),
    ("Beginning Market Value", "$306,500.00"),
    ("Contributions", "$0.00"),
    ("Withdrawals", "$0.00"),
    ("Dividends", "1,612.30"),
    ("Interest", "528.25"),
    ("Realized Gain/Loss", "3,205.10"),
    ("Change in Unrealized Gain/Loss", "4,870.40"),
    ("Investment Management Fee", "(766.25)"),
    ("Custody Fee", "(125.00)"),
    ("Ending Market Value", "$315,824.80"),
], ["Account: Lantern Endowment Pool 1  (No. XXXX-4821)", "Statement Period: 04/01/2027 - 06/30/2027"])

statement(HERE / "manager_monthly.pdf", "Halsey Capital Advisors - Monthly Report", [
    ("PORTFOLIO ACTIVITY", ""),
    ("Opening Market Value", "130,000.00"),
    ("Dividend Income", "210.00"),
    ("Interest Income", "95.50"),
    ("Net Realized Gain/(Loss)", "(1,250.00)"),
    ("Change in Unrealized Gain/(Loss)", "2,310.75"),
    ("Advisory Fee", "108.33"),
    ("Administrative Fees", "40.00"),
    ("Closing Market Value", "131,217.92"),
], ["Portfolio: Lantern Pool 3", "For the period July 1, 2026 through July 31, 2026"])

# An image-only page, like a scan: no text layer at all.
c = canvas.Canvas(str(HERE / "scanned.pdf"), pagesize=letter)
c.rect(60, 600, 480, 120, fill=1)
c.showPage()
c.save()
