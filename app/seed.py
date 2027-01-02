"""Seed the funds and pools that match the tags already in the DS - Lantern workspace.

Runs on every start and only inserts what is missing, so staff edits are kept.
"""

from __future__ import annotations

from . import allocations

POOLS = [
    # name, unitized, Campfire tag id (Investment Pool group)
    ("Pool 1", True, 1489170),
    ("Pool 2", True, 1489171),
    ("Pool 3", False, 1489172),
]

# Restriction tag group (55949) in DS - Lantern, one tag per net asset class.
RESTRICTION_TAGS = [
    # restriction, Campfire tag id, tag name
    ("board", 1492601, "Without Donor Restrictions"),
    ("temporary", 1492602, "With Donor Restrictions - Temporary"),
    ("permanent", 1492603, "With Donor Restrictions - Perpetual"),
    ("pass_through", None, None),  # DAFs come later
]

# Endowment Activity tag group (55683): the tag for each valuation journal type.
ACTIVITY_TAGS = [
    ("contribution", "Contribution", 1489173),
    ("distribution", "Distribution", 1489181),
    ("income", "Income", 1489175),
    ("realized_gl", "Realized G/L", 1489176),
    ("unrealized_gl", "Unrealized G/L", 1489177),
    ("management_fee", "Management Fee", 1489178),
    ("other_fees", "Other Fees", 1492626),
]

# Settings that come from the connected Campfire workspace (DS - Lantern).
CAMPFIRE_SETTINGS = {"campfire_entity_id": "66745",
                     # product "Pledge installment" (invoice + rev rec account 12500 Pledges Receivable)
                     "campfire_pledge_product_id": "840507"}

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


ACCOUNT_ROLES = [
    # role, section, label, what posts here, Campfire account type, suggested number, suggested name
    ("cash", "Assets", "Endowment cash", "Gifts received and distributions paid", "Asset", "10100", "Cash - Endowment"),
    ("suspense", "Assets", "Gifts awaiting investment", "Gifts received and not yet moved into a pool (suspense)", "Asset", "10500", "Gifts Awaiting Investment"),
    ("pledge_receipts", "Assets", "Pledge receipts by fund", "Gives each pledge payment to its funds when it is invested, since Campfire books the payment without a fund. Always totals zero", "Asset", "12100", "Pledge Receipts by Fund"),
    ("pledges_receivable", "Assets", "Pledges receivable", "Pledge installments not yet paid (from the pledge contract's invoices)", "Asset", "12500", "Pledges Receivable"),
    ("pledge_discount", "Assets", "Discount on pledges", "Present-value discount on pledges due after one year (contra asset)", "Asset", "12510", "Discount on Pledges Receivable"),
    ("investments", "Assets", "Investments in pools", "Each fund's value in its pool: contributions, gains and losses, fees", "Asset", "14000", "Investments in Pools"),
    ("daf_payable", "Liabilities", "DAF payable", "Pass-through funds held for donor-advised funds", "Liability", "21500", "DAF Payable"),
    ("na_without", "Net assets", "Without donor restrictions", "Board-designated (quasi-endowment) funds", "Equity", "31000", "Net Assets Without Donor Restrictions"),
    ("na_temporary", "Net assets", "With donor restrictions - temporary", "Temporarily restricted funds", "Equity", "32000", "Net Assets With Donor Restrictions - Temporary"),
    ("na_perpetual", "Net assets", "With donor restrictions - perpetual", "Permanently restricted endowment corpus", "Equity", "33000", "Net Assets With Donor Restrictions - Perpetual"),
    ("contributions", "Revenue", "Contributions", "Gifts and the present value of new pledges", "Revenue", "41000", "Contributions"),
    ("releases", "Revenue", "Released from restriction", "Pledge payments moving from time-restricted to unrestricted, and gifts whose restriction was updated (a debit and a credit, told apart by the Restriction tag)", "Revenue", "49000", "Net Assets Released from Restrictions"),
    ("investment_income", "Revenue", "Investment income", "Interest and dividends allocated from pools", "Revenue", "42000", "Investment Income"),
    ("realized_gl", "Revenue", "Realized gain/loss", "Gains and losses on sales", "Revenue", "", "Realized Gain/Loss (existing account)"),
    ("unrealized_gl", "Revenue", "Unrealized gain/loss", "Change in pool value from each valuation", "Revenue", "", "Unrealized Gain/Loss (existing account)"),
    ("mgmt_fees", "Expenses", "Management fees", "Investment manager fees from each valuation", "Expense", "51000", "Management Fees"),
    ("other_fees", "Expenses", "Admin and other fees", "Custody, audit and admin fees, and the operating fund's admin fee", "Expense", "52000", "Admin Fees"),
    ("distributions", "Expenses", "Endowment distributions", "Approved spending from a fund", "Expense", "53000", "Endowment Distributions"),
]


# The first defaults had six digits. Move a role still on its old default to the new one.
OLD_DEFAULTS = {
    "cash": "101000", "pledges_receivable": "125000", "pledge_discount": "125100",
    "investments": "140000", "daf_payable": "215000", "na_without": "310000",
    "na_temporary": "320000", "na_perpetual": "330000", "contributions": "410000",
    "investment_income": "420000", "mgmt_fees": "510000", "other_fees": "520000",
    "distributions": "530000",
}


def seed(conn) -> None:
    for i, (role, section, label, desc, kind, number, name) in enumerate(ACCOUNT_ROLES):
        conn.execute(
            """
            INSERT INTO account_role (role, sort, section, label, description, account_type, number, name)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (role) DO UPDATE SET sort = EXCLUDED.sort, section = EXCLUDED.section,
                label = EXCLUDED.label, description = EXCLUDED.description,
                account_type = EXCLUDED.account_type
            """,
            (role, i, section, label, desc, kind, number or None, name),
        )
        if role in OLD_DEFAULTS:
            conn.execute(
                "UPDATE account_role SET number = %s, campfire_account_id = NULL, updated_at = now()"
                " WHERE role = %s AND number = %s",
                (number, role, OLD_DEFAULTS[role]),
            )
    for process, name, tag_id in ACTIVITY_TAGS:
        conn.execute(
            "INSERT INTO activity_tag (process, name, campfire_tag_id) VALUES (%s, %s, %s) "
            "ON CONFLICT (process) DO UPDATE SET campfire_tag_id = EXCLUDED.campfire_tag_id"
            " WHERE activity_tag.campfire_tag_id IS NULL",
            (process, name, tag_id),
        )
    for key, value in CAMPFIRE_SETTINGS.items():
        conn.execute("INSERT INTO app_setting (key, value) VALUES (%s, %s) ON CONFLICT (key) DO NOTHING",
                     (key, value))
    for restriction, tag_id, tag_name in RESTRICTION_TAGS:
        conn.execute(
            "INSERT INTO restriction_tag (restriction, campfire_tag_id, tag_name) VALUES (%s, %s, %s) "
            "ON CONFLICT (restriction) DO NOTHING",
            (restriction, tag_id, tag_name),
        )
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
    allocations.ensure_defaults(conn)
