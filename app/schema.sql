-- OAuth state for the Campfire connection. Safe to run on every start.

CREATE TABLE IF NOT EXISTS oauth_pending (
    state          TEXT PRIMARY KEY,
    code_verifier  TEXT NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- "connect" (staff links a workspace) or "login" ("Log in with Campfire").
ALTER TABLE oauth_pending ADD COLUMN IF NOT EXISTS purpose TEXT NOT NULL DEFAULT 'connect';

-- One row per Campfire workspace (tenant) this engine is connected to.
CREATE TABLE IF NOT EXISTS campfire_connection (
    tenant_id          BIGINT PRIMARY KEY,
    tenant_name        TEXT NOT NULL,
    scopes             TEXT NOT NULL,
    access_token_enc   TEXT NOT NULL,
    refresh_token_enc  TEXT NOT NULL,
    access_expires_at  TIMESTAMPTZ NOT NULL,
    refresh_expires_at TIMESTAMPTZ NOT NULL,
    connected_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    refreshed_at       TIMESTAMPTZ,
    revoked_at         TIMESTAMPTZ,
    last_error         TEXT
);

-- Staff data: funds, pools, donors, gifts, pledges, distributions.
-- Campfire stays the ledger; these tables hold what Campfire has no place for.
-- The campfire_* columns stay empty until posting to Campfire is built.

CREATE TABLE IF NOT EXISTS pool (
    id               SERIAL PRIMARY KEY,
    name             TEXT NOT NULL UNIQUE,
    unitized         BOOLEAN NOT NULL DEFAULT TRUE,
    campfire_tag_id  BIGINT
);

CREATE TABLE IF NOT EXISTS fund (
    id               SERIAL PRIMARY KEY,
    number           TEXT NOT NULL UNIQUE,
    name             TEXT NOT NULL,
    restriction      TEXT NOT NULL,   -- permanent | temporary | board | pass_through
    spend_basis      TEXT NOT NULL DEFAULT 'trailing_12q',
    spend_rate       NUMERIC(6,4) NOT NULL DEFAULT 0.0450,
    is_operating     BOOLEAN NOT NULL DEFAULT FALSE,
    pool_id          INTEGER REFERENCES pool(id),
    campfire_tag_id  BIGINT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS donor (
    id                    SERIAL PRIMARY KEY,
    kind                  TEXT NOT NULL DEFAULT 'individual',  -- individual | household | organization
    name                  TEXT NOT NULL,
    email                 TEXT,
    phone                 TEXT,
    address               TEXT,
    notes                 TEXT,
    campfire_customer_id  BIGINT,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS pledge (
    id                    SERIAL PRIMARY KEY,
    donor_id              INTEGER NOT NULL REFERENCES donor(id),
    fund_id               INTEGER NOT NULL REFERENCES fund(id),
    pledge_date           DATE NOT NULL,
    total_amount          NUMERIC(14,2) NOT NULL CHECK (total_amount > 0),
    installments          INTEGER NOT NULL CHECK (installments BETWEEN 1 AND 120),
    frequency             TEXT NOT NULL,   -- monthly | quarterly | annual
    first_due             DATE NOT NULL,
    discount_rate         NUMERIC(6,4) NOT NULL DEFAULT 0,
    present_value         NUMERIC(14,2) NOT NULL,
    status                TEXT NOT NULL DEFAULT 'active',
    campfire_contract_id  BIGINT,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS pledge_installment (
    id          SERIAL PRIMARY KEY,
    pledge_id   INTEGER NOT NULL REFERENCES pledge(id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    due_date    DATE NOT NULL,
    amount      NUMERIC(14,2) NOT NULL,
    UNIQUE (pledge_id, seq)
);

CREATE TABLE IF NOT EXISTS gift (
    id               SERIAL PRIMARY KEY,
    donor_id         INTEGER NOT NULL REFERENCES donor(id),
    fund_id          INTEGER NOT NULL REFERENCES fund(id),
    pledge_id        INTEGER REFERENCES pledge(id),
    gift_date        DATE NOT NULL,
    amount           NUMERIC(14,2) NOT NULL CHECK (amount > 0),
    method           TEXT NOT NULL,   -- check | wire | stock | cash
    reference        TEXT,
    stock_symbol     TEXT,
    stock_shares     NUMERIC(14,4),
    memo             TEXT,
    receipt_number   TEXT UNIQUE,
    campfire_je_id   BIGINT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS distribution (
    id               SERIAL PRIMARY KEY,
    fund_id          INTEGER NOT NULL REFERENCES fund(id),
    amount           NUMERIC(14,2) NOT NULL CHECK (amount > 0),
    purpose          TEXT NOT NULL,
    payee            TEXT,
    requested_by     TEXT NOT NULL,
    needed_by        DATE,
    status           TEXT NOT NULL DEFAULT 'draft',  -- draft | submitted | approved | rejected
    campfire_je_id   BIGINT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    submitted_at     TIMESTAMPTZ
);

-- Pool valuations (monthly or quarterly) and how each was allocated to funds.
CREATE TABLE IF NOT EXISTS pool_valuation (
    id             SERIAL PRIMARY KEY,
    pool_id        INTEGER NOT NULL REFERENCES pool(id),
    period_end     DATE NOT NULL,
    frequency      TEXT NOT NULL,   -- monthly | quarterly
    market_value   NUMERIC(16,2) NOT NULL CHECK (market_value >= 0),  -- ending valuation
    opening_value  NUMERIC(16,2) NOT NULL,
    contributions  NUMERIC(16,2) NOT NULL,
    distributions  NUMERIC(16,2) NOT NULL,
    net_flows      NUMERIC(16,2) NOT NULL,
    unrealized_gl  NUMERIC(16,2) NOT NULL,
    management_fee NUMERIC(16,2) NOT NULL DEFAULT 0,
    other_fees     NUMERIC(16,2) NOT NULL DEFAULT 0,
    gain           NUMERIC(16,2) NOT NULL,          -- unrealized_gl - fees
    units_begin    NUMERIC(20,6),
    units_new      NUMERIC(20,6),
    total_units    NUMERIC(20,6),                    -- ending shares
    unit_value_begin NUMERIC(18,6),                  -- beginning NAV per share
    unit_value     NUMERIC(18,6),                    -- ending NAV per share
    notes          TEXT,
    campfire_je_id BIGINT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (pool_id, period_end)
);

CREATE TABLE IF NOT EXISTS pool_allocation (
    id               SERIAL PRIMARY KEY,
    valuation_id     INTEGER NOT NULL REFERENCES pool_valuation(id) ON DELETE CASCADE,
    fund_id          INTEGER NOT NULL REFERENCES fund(id),
    opening_balance  NUMERIC(16,2) NOT NULL,
    contributions    NUMERIC(16,2) NOT NULL,
    distributions    NUMERIC(16,2) NOT NULL,
    unrealized_gl    NUMERIC(16,2) NOT NULL,
    management_fee   NUMERIC(16,2) NOT NULL,
    other_fees       NUMERIC(16,2) NOT NULL,
    units_begin      NUMERIC(20,6) NOT NULL,
    units_new        NUMERIC(20,6) NOT NULL,
    units            NUMERIC(20,6) NOT NULL,
    ownership        NUMERIC(12,10) NOT NULL,
    gain             NUMERIC(16,2) NOT NULL,
    closing_balance  NUMERIC(16,2) NOT NULL,
    UNIQUE (valuation_id, fund_id)
);

-- Account setup: which Campfire GL account each kind of posting uses.
CREATE TABLE IF NOT EXISTS account_role (
    role                 TEXT PRIMARY KEY,
    sort                 INTEGER NOT NULL,
    section              TEXT NOT NULL,
    label                TEXT NOT NULL,
    description          TEXT NOT NULL,
    account_type         TEXT NOT NULL,
    number               TEXT,
    name                 TEXT,
    campfire_account_id  BIGINT,
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Added after the first deploy: income and realized gain/loss entered per valuation.
ALTER TABLE pool_valuation ADD COLUMN IF NOT EXISTS realized_gl NUMERIC(16,2) NOT NULL DEFAULT 0;
ALTER TABLE pool_allocation ADD COLUMN IF NOT EXISTS realized_gl NUMERIC(16,2) NOT NULL DEFAULT 0;
ALTER TABLE pool_valuation ADD COLUMN IF NOT EXISTS income NUMERIC(16,2) NOT NULL DEFAULT 0;
ALTER TABLE pool_allocation ADD COLUMN IF NOT EXISTS income NUMERIC(16,2) NOT NULL DEFAULT 0;

-- Statement PDFs imported to prefill a valuation. Kept so each valuation links to its source.
CREATE TABLE IF NOT EXISTS statement_import (
    id            BIGSERIAL PRIMARY KEY,
    pool_id       INTEGER NOT NULL REFERENCES pool(id),
    filename      TEXT NOT NULL,
    sha256        TEXT NOT NULL,
    size_bytes    INTEGER NOT NULL,
    reader        TEXT NOT NULL,          -- claude or text
    extracted     JSONB NOT NULL,
    pdf           BYTEA NOT NULL,
    uploaded_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE pool_valuation ADD COLUMN IF NOT EXISTS statement_id BIGINT REFERENCES statement_import(id);

-- Spending policy: rate x average of the last N quarter-ends or month-ends, with an optional delay.
ALTER TABLE fund ADD COLUMN IF NOT EXISTS spend_periods INTEGER;
ALTER TABLE fund ADD COLUMN IF NOT EXISTS spend_unit TEXT NOT NULL DEFAULT 'quarter';
ALTER TABLE fund ADD COLUMN IF NOT EXISTS spend_lag_months INTEGER NOT NULL DEFAULT 0;
UPDATE fund SET spend_periods = CASE spend_basis WHEN 'trailing_20q' THEN 20 WHEN 'prior_year_end' THEN 1 ELSE 12 END
WHERE spend_periods IS NULL;
ALTER TABLE fund ALTER COLUMN spend_periods SET DEFAULT 12;
ALTER TABLE fund ALTER COLUMN spend_periods SET NOT NULL;

-- Organization settings.
CREATE TABLE IF NOT EXISTS app_setting (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);
INSERT INTO app_setting (key, value) VALUES ('fiscal_year_end_month', '6') ON CONFLICT (key) DO NOTHING;

-- Pool details (Dave, 2026-12-19): descriptors shown on the pool page.
ALTER TABLE pool ADD COLUMN IF NOT EXISTS category               TEXT;
ALTER TABLE pool ADD COLUMN IF NOT EXISTS fund_inception         DATE;
ALTER TABLE pool ADD COLUMN IF NOT EXISTS share_class_inception  DATE;
ALTER TABLE pool ADD COLUMN IF NOT EXISTS expense_gross          NUMERIC(8,6);   -- 0.00015 = 0.015%
ALTER TABLE pool ADD COLUMN IF NOT EXISTS expense_gross_asof     DATE;
ALTER TABLE pool ADD COLUMN IF NOT EXISTS expense_net            NUMERIC(8,6);
ALTER TABLE pool ADD COLUMN IF NOT EXISTS expense_net_asof       DATE;
ALTER TABLE pool ADD COLUMN IF NOT EXISTS manager_vendor_id      BIGINT;         -- Campfire vendor id
ALTER TABLE pool ADD COLUMN IF NOT EXISTS manager_name           TEXT;           -- vendor name when picked

-- Campfire vendors, copied from the connected workspace for the fund manager picker.
CREATE TABLE IF NOT EXISTS campfire_vendor (
    id          BIGINT PRIMARY KEY,
    tenant_id   BIGINT NOT NULL,
    name        TEXT NOT NULL,
    status      TEXT,
    synced_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Average daily balance (Dave, 2026-12-19): non-unitized pools share each period's
-- results by ADB. Each stretch of days at one balance is kept as the audit trail.
ALTER TABLE pool_valuation ADD COLUMN IF NOT EXISTS period_start DATE;
ALTER TABLE pool_valuation ADD COLUMN IF NOT EXISTS period_days INTEGER;
ALTER TABLE pool_allocation ADD COLUMN IF NOT EXISTS adb NUMERIC(16,2);
ALTER TABLE pool_allocation ADD COLUMN IF NOT EXISTS result_share NUMERIC(12,10);
CREATE TABLE IF NOT EXISTS pool_adb_stretch (
    id            BIGSERIAL PRIMARY KEY,
    valuation_id  INTEGER NOT NULL REFERENCES pool_valuation(id) ON DELETE CASCADE,
    fund_id       INTEGER NOT NULL REFERENCES fund(id),
    seq           INTEGER NOT NULL,
    start_date    DATE NOT NULL,
    end_date      DATE NOT NULL,
    days          INTEGER NOT NULL,
    balance       NUMERIC(16,2) NOT NULL,
    balance_days  NUMERIC(22,2) NOT NULL,
    event         TEXT NOT NULL,
    UNIQUE (valuation_id, fund_id, seq)
);

-- Spending policy additions (Dave, 2026-12-19): underwater rule and admin fee.
ALTER TABLE fund ADD COLUMN IF NOT EXISTS underwater_rule TEXT NOT NULL DEFAULT 'spend';
ALTER TABLE fund ADD COLUMN IF NOT EXISTS underwater_rate NUMERIC(6,4);
ALTER TABLE fund ADD COLUMN IF NOT EXISTS admin_fee_rate NUMERIC(6,4) NOT NULL DEFAULT 0;
ALTER TABLE fund ADD COLUMN IF NOT EXISTS admin_fee_mode TEXT NOT NULL DEFAULT 'included';

-- Per-pool GL accounts (Dave, 2026-12-19). A pool can post its investments, income,
-- gains/losses and fees to its own accounts; a role left out uses the setup page default.
CREATE TABLE IF NOT EXISTS pool_account (
    pool_id     INTEGER NOT NULL REFERENCES pool(id) ON DELETE CASCADE,
    role        TEXT NOT NULL REFERENCES account_role(role),
    number      TEXT NOT NULL,
    name        TEXT NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (pool_id, role)
);

-- Campfire context tokens (cf_ctx) already used to sign in, so none is used twice.
CREATE TABLE IF NOT EXISTS cf_ctx_seen (
    jti        TEXT PRIMARY KEY,
    expires_at TIMESTAMPTZ NOT NULL
);

-- Restriction tag group in Campfire: the tag each fund restriction puts on posted lines.
CREATE TABLE IF NOT EXISTS restriction_tag (
    restriction     TEXT PRIMARY KEY,
    campfire_tag_id BIGINT,
    tag_name        TEXT
);

-- Endowment Activity tags in Campfire, one per journal type.
CREATE TABLE IF NOT EXISTS activity_tag (
    process         TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    campfire_tag_id BIGINT
);

-- Journal entries posted to Campfire for a pool valuation: one per type, never twice.
CREATE TABLE IF NOT EXISTS valuation_journal (
    valuation_id    INTEGER NOT NULL REFERENCES pool_valuation(id),
    process         TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'posting',  -- posting, posted, failed
    campfire_je_id  BIGINT,
    error           TEXT,
    posted_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (valuation_id, process)
);

-- Funds in several pools (Dave, 2026-12-19). A fund's default mix across pools; each
-- gift copies it or gets its own, and is split into one slice per pool. Distributions
-- are split by the fund's mix when created. fund.pool_id stays as the fund's main pool.
CREATE TABLE IF NOT EXISTS fund_pool (
    fund_id  INTEGER NOT NULL REFERENCES fund(id) ON DELETE CASCADE,
    pool_id  INTEGER NOT NULL REFERENCES pool(id),
    pct      NUMERIC(8,4) NOT NULL CHECK (pct > 0 AND pct <= 100),
    PRIMARY KEY (fund_id, pool_id)
);
ALTER TABLE gift ADD COLUMN IF NOT EXISTS custom_allocation BOOLEAN NOT NULL DEFAULT FALSE;
CREATE TABLE IF NOT EXISTS gift_pool (
    gift_id  INTEGER NOT NULL REFERENCES gift(id) ON DELETE CASCADE,
    pool_id  INTEGER NOT NULL REFERENCES pool(id),
    pct      NUMERIC(8,4) NOT NULL,
    amount   NUMERIC(14,2) NOT NULL,
    PRIMARY KEY (gift_id, pool_id)
);
CREATE TABLE IF NOT EXISTS distribution_pool (
    distribution_id  INTEGER NOT NULL REFERENCES distribution(id) ON DELETE CASCADE,
    pool_id          INTEGER NOT NULL REFERENCES pool(id),
    amount           NUMERIC(14,2) NOT NULL,
    PRIMARY KEY (distribution_id, pool_id)
);

-- Demo data (Dave, 2026-12-19): rows made by "Load demo data" are marked so
-- "Clear demo data" removes only them. Demo rows never post to Campfire.
ALTER TABLE donor ADD COLUMN IF NOT EXISTS demo BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE gift ADD COLUMN IF NOT EXISTS demo BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE distribution ADD COLUMN IF NOT EXISTS demo BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE pool_valuation ADD COLUMN IF NOT EXISTS demo BOOLEAN NOT NULL DEFAULT FALSE;

-- A distribution can come from one pool instead of the fund's default mix (Dave, 2026-12-19).
ALTER TABLE distribution ADD COLUMN IF NOT EXISTS source_pool_id INTEGER REFERENCES pool(id);

-- How a non-unitized pool shares each period's results among its funds (Dave, 2026-12-19):
-- adb = average daily balance (money counts from the day it arrives);
-- start = money that arrives in the period buys in at the previous valuation and counts for the whole period.
ALTER TABLE pool ADD COLUMN IF NOT EXISTS share_method TEXT NOT NULL DEFAULT 'adb';
ALTER TABLE pool_valuation ADD COLUMN IF NOT EXISTS share_method TEXT;

-- Campfire customers (Dave, 2026-12-20): a donor links to one Campfire customer,
-- created from Lantern or picked from this copy of the workspace's customer list.
CREATE TABLE IF NOT EXISTS campfire_customer (
    id          BIGINT PRIMARY KEY,
    tenant_id   BIGINT NOT NULL,
    name        TEXT NOT NULL,
    email       TEXT,
    status      TEXT,
    synced_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One gift can be split across several funds (Dave, 2026-12-20): the rows entered
-- together share donation_id (the first row's id), one receipt number and one
-- Campfire journal. A gift entered alone is its own donation.
ALTER TABLE gift ADD COLUMN IF NOT EXISTS donation_id INTEGER;
UPDATE gift SET donation_id = id WHERE donation_id IS NULL;
ALTER TABLE gift DROP CONSTRAINT IF EXISTS gift_receipt_number_key;
CREATE UNIQUE INDEX IF NOT EXISTS gift_receipt_per_donation ON gift (receipt_number) WHERE id = donation_id;

-- The Campfire journal for each donation, claimed before posting so it never posts twice.
CREATE TABLE IF NOT EXISTS gift_journal (
    donation_id     INTEGER PRIMARY KEY,
    status          TEXT NOT NULL DEFAULT 'posting',  -- posting, posted
    campfire_je_id  BIGINT,
    error           TEXT,
    posted_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The entry that moves a donation from Gifts awaiting investment into its pools,
-- posted with a button once the money is invested (Dave, 2026-12-20). Claimed
-- before posting so it never posts twice.
CREATE TABLE IF NOT EXISTS gift_transfer (
    donation_id     INTEGER PRIMARY KEY,
    invested_on     DATE NOT NULL,
    status          TEXT NOT NULL DEFAULT 'posting',  -- posting, posted
    campfire_je_id  BIGINT,
    error           TEXT,
    posted_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- A gift counts in a pool only from the day its money is invested (Dave, 2026-12-31): until
-- then the cash isn't in the pool's valuation, and counting it would show a false loss.
-- counted_from_gift_date keeps slices that a valuation saved before this rule already counted;
-- it is set once, when the column is added, and cleared if that valuation is deleted.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'gift_pool' AND column_name = 'counted_from_gift_date') THEN
        ALTER TABLE gift_pool ADD COLUMN counted_from_gift_date BOOLEAN NOT NULL DEFAULT FALSE;
        UPDATE gift_pool gp SET counted_from_gift_date = TRUE FROM gift g
        WHERE g.id = gp.gift_id AND EXISTS (
            SELECT 1 FROM pool_valuation v WHERE v.pool_id = gp.pool_id
            AND v.period_end >= g.gift_date AND v.created_at >= g.created_at);
    END IF;
END $$;
-- Each gift's slice in each pool, and the day it went in (entered_on, NULL while the money
-- waits). Stock is an investment the day it arrives; sample gifts never post, so they count
-- from their gift date; everything else goes in on the date of its posted investment entry.
CREATE OR REPLACE VIEW gift_slice AS
SELECT g.id AS gift_id, coalesce(g.donation_id, g.id) AS donation_id, g.donor_id, g.fund_id, g.gift_date,
       gp.pool_id, gp.amount,
       CASE WHEN g.method = 'stock' OR g.demo OR gp.counted_from_gift_date THEN g.gift_date
            WHEN t.status = 'posted' THEN t.invested_on END AS entered_on
FROM gift_pool gp JOIN gift g ON g.id = gp.gift_id
LEFT JOIN gift_transfer t ON t.donation_id = coalesce(g.donation_id, g.id);

-- Allocation records (Dave, 2026-12-21): a named split across funds, in percents
-- that add to 100, so staff don't list the funds on every gift or distribution.
-- A record can belong to a donor; each donor can mark one as their default.
CREATE TABLE IF NOT EXISTS fund_allocation (
    id          SERIAL PRIMARY KEY,
    name        TEXT NOT NULL,
    donor_id    INTEGER REFERENCES donor(id) ON DELETE CASCADE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS fund_allocation_line (
    allocation_id  INTEGER NOT NULL REFERENCES fund_allocation(id) ON DELETE CASCADE,
    fund_id        INTEGER NOT NULL REFERENCES fund(id),
    pct            NUMERIC(7,4) NOT NULL CHECK (pct > 0 AND pct <= 100),
    PRIMARY KEY (allocation_id, fund_id)
);
ALTER TABLE donor ADD COLUMN IF NOT EXISTS default_allocation_id INTEGER REFERENCES fund_allocation(id) ON DELETE SET NULL;
ALTER TABLE gift ADD COLUMN IF NOT EXISTS allocation_id INTEGER REFERENCES fund_allocation(id) ON DELETE SET NULL;
-- A distribution split by an allocation is one request: the rows share request_id
-- (the first row's id), like a split gift's donation_id.
ALTER TABLE distribution ADD COLUMN IF NOT EXISTS request_id INTEGER;
ALTER TABLE distribution ADD COLUMN IF NOT EXISTS allocation_id INTEGER REFERENCES fund_allocation(id) ON DELETE SET NULL;

-- Morningstar risk and style box (Dave, 2026-12-21), shown in the pool's Details panel.
-- risk: low | below_average | average | above_average | high (Morningstar Risk, vs. the category).
-- style_box: stock box as size_style (large_blend) or bond box as quality_sensitivity
-- (high_moderate); see STYLE_BOXES in staff.py.
ALTER TABLE pool ADD COLUMN IF NOT EXISTS risk       TEXT;
ALTER TABLE pool ADD COLUMN IF NOT EXISTS style_box  TEXT;

-- Pledge installments are billed by the pledge's Campfire (Revenue 2.0) contract and
-- collected there (Dave, 2026-12-20): Lantern never posts them, it reads them back.
-- A copy of the donor's contract-linked invoices and their payments, refreshed on demand.
CREATE TABLE IF NOT EXISTS campfire_invoice (
    id               BIGINT PRIMARY KEY,
    tenant_id        BIGINT NOT NULL,
    client_id        BIGINT NOT NULL,
    revenue_contract BIGINT,
    contract_label   TEXT,
    invoice_number   TEXT,
    invoice_date     DATE,
    due_date         DATE,
    total_amount     NUMERIC(14,2) NOT NULL DEFAULT 0,
    amount_paid      NUMERIC(14,2) NOT NULL DEFAULT 0,
    amount_due       NUMERIC(14,2) NOT NULL DEFAULT 0,
    status           TEXT,
    paid_date        DATE,
    synced_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS campfire_invoice_payment (
    id            BIGINT PRIMARY KEY,
    invoice_id    BIGINT NOT NULL,
    amount        NUMERIC(14,2) NOT NULL,
    payment_date  DATE,
    payment_type  TEXT,
    voided_date   DATE,
    synced_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Pledge -> Campfire Revenue 2.0 contract (Dave, 2026-12-22): Lantern starts the contract,
-- created as PENDING_REVIEW so staff check it in Campfire before it goes active and bills.
ALTER TABLE pledge ADD COLUMN IF NOT EXISTS campfire_contract_error TEXT;
INSERT INTO app_setting (key, value) VALUES ('campfire_pledge_product_id', '840507') ON CONFLICT (key) DO NOTHING;

-- Where a pledge's money goes (Dave, 2026-12-22): the same choices as a gift. The fund split is
-- kept as percents on the pledge (filled from an allocation record or one fund), so editing the
-- record later doesn't move a pledge already made. pledge.fund_id stays the largest fund.
-- An optional pool mix of its own applies only to a one-fund pledge.
ALTER TABLE pledge ADD COLUMN IF NOT EXISTS allocation_id INTEGER REFERENCES fund_allocation(id) ON DELETE SET NULL;
CREATE TABLE IF NOT EXISTS pledge_fund (
    pledge_id  INTEGER NOT NULL REFERENCES pledge(id) ON DELETE CASCADE,
    fund_id    INTEGER NOT NULL REFERENCES fund(id),
    pct        NUMERIC(9,4) NOT NULL CHECK (pct > 0 AND pct <= 100),
    PRIMARY KEY (pledge_id, fund_id)
);
INSERT INTO pledge_fund (pledge_id, fund_id, pct)
    SELECT p.id, p.fund_id, 100 FROM pledge p
    WHERE NOT EXISTS (SELECT 1 FROM pledge_fund pf WHERE pf.pledge_id = p.id);
CREATE TABLE IF NOT EXISTS pledge_pool_mix (
    pledge_id  INTEGER NOT NULL REFERENCES pledge(id) ON DELETE CASCADE,
    pool_id    INTEGER NOT NULL REFERENCES pool(id),
    pct        NUMERIC(9,4) NOT NULL,
    PRIMARY KEY (pledge_id, pool_id)
);

-- Campfire carries tags only on the whole contract, not on its lines (Revenue 2.0 docs,
-- 2026-12-22). A pledge split across funds therefore becomes one contract per fund, each
-- tagged with its fund, restriction and Contribution activity.
CREATE TABLE IF NOT EXISTS pledge_contract (
    pledge_id             INTEGER NOT NULL REFERENCES pledge(id) ON DELETE CASCADE,
    fund_id               INTEGER NOT NULL REFERENCES fund(id),
    campfire_contract_id  BIGINT NOT NULL,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (pledge_id, fund_id)
);

-- Pledge accounting (Dave, 2026-12-27). The pledge journal books the promise when it is
-- made; Campfire's contract invoices then move each installment out of Pledges Receivable
-- (the product's invoice and revenue accounts are both 12500), so the receivable is
-- counted once. The discount unwinds into contributions by a monthly entry.
CREATE TABLE IF NOT EXISTS pledge_journal (
    pledge_id       INTEGER PRIMARY KEY REFERENCES pledge(id) ON DELETE CASCADE,
    status          TEXT NOT NULL DEFAULT 'posting',
    campfire_je_id  BIGINT,
    error           TEXT,
    posted_at       TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS pledge_unwind (
    id              SERIAL PRIMARY KEY,
    through_date    DATE NOT NULL UNIQUE,
    status          TEXT NOT NULL DEFAULT 'posting',
    campfire_je_id  BIGINT,
    error           TEXT,
    posted_at       TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS pledge_unwind_line (
    unwind_id    INTEGER NOT NULL REFERENCES pledge_unwind(id) ON DELETE CASCADE,
    pledge_id    INTEGER NOT NULL REFERENCES pledge(id) ON DELETE CASCADE,
    from_date    DATE NOT NULL,
    through_date DATE NOT NULL,
    amount       NUMERIC(14,2) NOT NULL,
    PRIMARY KEY (unwind_id, pledge_id)
);

-- Pledge discount rates by pledge length (Dave, 2026-12-27). New pledges take the rate for
-- their length; staff can type another with a reason. A pledge keeps the rate it was made
-- with: changing the table only affects pledges made afterwards.
CREATE TABLE IF NOT EXISTS pledge_rate (
    up_to_years  INTEGER UNIQUE CHECK (up_to_years IS NULL OR up_to_years > 0),  -- NULL = longer than every other row
    rate         NUMERIC(6,4) NOT NULL CHECK (rate >= 0 AND rate < 1)
);
ALTER TABLE pledge ADD COLUMN IF NOT EXISTS rate_source TEXT;   -- table | typed
ALTER TABLE pledge ADD COLUMN IF NOT EXISTS rate_note TEXT;     -- why a typed rate differs from the table

-- Time restriction on pledges (Dave, 2026-12-27): a pledge to a fund without donor
-- restrictions is booked as time-restricted; each recorded payment is released to
-- unrestricted by a monthly entry, once.
CREATE TABLE IF NOT EXISTS pledge_release (
    id              SERIAL PRIMARY KEY,
    through_date    DATE NOT NULL UNIQUE,
    status          TEXT NOT NULL DEFAULT 'posting',
    campfire_je_id  BIGINT,
    error           TEXT,
    posted_at       TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS pledge_release_line (
    release_id  INTEGER NOT NULL REFERENCES pledge_release(id) ON DELETE CASCADE,
    gift_id     INTEGER NOT NULL UNIQUE REFERENCES gift(id) ON DELETE CASCADE,
    pledge_id   INTEGER NOT NULL REFERENCES pledge(id) ON DELETE CASCADE,
    amount      NUMERIC(14,2) NOT NULL,
    PRIMARY KEY (release_id, gift_id)
);

-- One contract per pledge (Dave, 2026-12-30). Per-fund contracts made before this and
-- replaced by one contract are kept here, so staff know which to delete in Campfire.
CREATE TABLE IF NOT EXISTS pledge_contract_retired (
    pledge_id             INTEGER NOT NULL REFERENCES pledge(id) ON DELETE CASCADE,
    campfire_contract_id  BIGINT NOT NULL,
    retired_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (pledge_id, campfire_contract_id)
);

-- Donor restrictions (Dave, 2026-12-30). The donor record holds the restriction on what they
-- give (NULL = each fund's own). Every gift and pledge copies the class it falls in when it is
-- recorded and keeps it: changing the donor or the fund later leaves older gifts unchanged.
ALTER TABLE donor ADD COLUMN IF NOT EXISTS restriction TEXT;             -- permanent | temporary | board
ALTER TABLE donor ADD COLUMN IF NOT EXISTS restriction_note TEXT;        -- what the donor asked for
ALTER TABLE gift ADD COLUMN IF NOT EXISTS restriction TEXT;
ALTER TABLE gift ADD COLUMN IF NOT EXISTS restriction_note TEXT;
ALTER TABLE gift ADD COLUMN IF NOT EXISTS posted_restriction TEXT;       -- the class its gift journal was tagged with
ALTER TABLE pledge ADD COLUMN IF NOT EXISTS restriction_note TEXT;
ALTER TABLE pledge_fund ADD COLUMN IF NOT EXISTS restriction TEXT;
UPDATE pledge_fund pf SET restriction = f.restriction FROM fund f WHERE f.id = pf.fund_id AND pf.restriction IS NULL;
UPDATE gift g SET restriction = f.restriction FROM fund f WHERE f.id = g.fund_id AND g.restriction IS NULL;
UPDATE gift g SET posted_restriction = f.restriction FROM fund f, gift_journal j
    WHERE f.id = g.fund_id AND j.donation_id = coalesce(g.donation_id, g.id) AND j.status = 'posted'
      AND g.posted_restriction IS NULL;

-- Every change staff make to one gift's restriction, with the reason.
CREATE TABLE IF NOT EXISTS gift_restriction_change (
    id                SERIAL PRIMARY KEY,
    gift_id           INTEGER NOT NULL REFERENCES gift(id) ON DELETE CASCADE,
    from_restriction  TEXT NOT NULL,
    to_restriction    TEXT NOT NULL,
    reason            TEXT NOT NULL,
    changed_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- The Campfire entry that moves a posted gift between net asset classes; its first journal is never edited.
CREATE TABLE IF NOT EXISTS gift_reclass (
    id                SERIAL PRIMARY KEY,
    gift_id           INTEGER NOT NULL REFERENCES gift(id) ON DELETE CASCADE,
    from_restriction  TEXT NOT NULL,
    to_restriction    TEXT NOT NULL,
    entry_date        DATE NOT NULL,
    status            TEXT NOT NULL DEFAULT 'posting',
    campfire_je_id    BIGINT,
    posted_at         TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS gift_reclass_one_posting ON gift_reclass (gift_id) WHERE status = 'posting';

-- A contract set up by hand in Campfire, linked by its number (CTR-...) until Lantern sees
-- its id on an invoice (Dave, 2026-12-30: apps can't create Revenue v2 contracts yet).
ALTER TABLE pledge ADD COLUMN IF NOT EXISTS campfire_contract_number TEXT;

-- Campfire's answer to "could this contract be approved now?" right after Lantern creates it.
ALTER TABLE pledge ADD COLUMN IF NOT EXISTS campfire_activation_note TEXT;
-- Staff's own name for the pledge's Campfire contract; empty = donor and pledge date.
ALTER TABLE pledge ADD COLUMN IF NOT EXISTS contract_name TEXT;

-- Pledge payments (Dave, 2026-12-31): which Campfire invoice payment each payment recorded on a
-- pledge is, so one payment is never recorded twice and only cash Campfire has is invested.
CREATE TABLE IF NOT EXISTS pledge_receipt (
    campfire_payment_id  BIGINT PRIMARY KEY,
    donation_id          INTEGER NOT NULL UNIQUE,
    pledge_id            INTEGER NOT NULL REFERENCES pledge(id) ON DELETE CASCADE,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Gift acknowledgments emailed to donors (Dave, 2027-01-01). Written before the email service is
-- called; token is the form's one-time key, so one click never sends twice (app/gift_email.py).
CREATE TABLE IF NOT EXISTS gift_email (
    id           SERIAL PRIMARY KEY,
    donation_id  INTEGER NOT NULL REFERENCES gift(id) ON DELETE CASCADE,
    token        TEXT NOT NULL UNIQUE,
    to_address   TEXT NOT NULL,
    subject      TEXT NOT NULL,
    body         TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'sending',  -- sending | sent | failed | unknown
    provider_id  TEXT,
    error        TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS gift_email_donation ON gift_email (donation_id);
