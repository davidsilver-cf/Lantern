# Lantern

The SuiteEndowment engine for Campfire. It posts endowment Fund Journals to Campfire
and keeps the computed state (units, daily balances, ownership, requests) in its own
Postgres. This first piece is the OAuth connection: a small web service on Render that
connects to a Campfire workspace and keeps a valid access token.

## How the connection works

1. An admin opens `/oauth/connect?key=<ADMIN_TOKEN>`. Lantern stores a PKCE verifier
   under a random `state` and redirects to Campfire's consent screen.
2. On the consent screen, pick the workspace (DS - Lantern for the demo) and approve.
3. Campfire redirects to `/oauth/callback`. Lantern exchanges the code, asks Campfire
   which workspace it got (`/users/api/get-user-permissions`), and saves the tokens,
   encrypted, in `campfire_connection`, one row per workspace.
4. Engine code calls Campfire through `CampfireClient`, which gets a token from the store.
   Access tokens last 1 hour and are refreshed 5 minutes early.

Campfire refresh tokens are single use, and reusing one revokes the whole connection.
Refresh therefore runs under a row lock (`SELECT ... FOR UPDATE`) and the new pair is
saved in the same transaction. If Campfire answers `invalid_grant`, the row is marked
revoked and someone reconnects through step 1. A connection that refreshes at least
once every 30 days never expires.

Scopes requested by default: `journal_entries:write transactions:read tags:read reports:read`.
Override with `CAMPFIRE_SCOPES` (space-separated).

## Routes

| Route | Who | What |
| --- | --- | --- |
| `GET /healthz` | Render | Health check |
| `GET /oauth/connect` | Admin (`?key=` or `X-Admin-Token`) | Starts the consent flow |
| `GET /oauth/callback` | Campfire | Finishes it |
| `GET /oauth/status` | Admin | Connected workspaces, expiry times, last error. No secrets |
| `GET /campfire/whoami?tenant_id=` | Admin | Calls Campfire with the stored token to prove it works |

## Staff screens

Sign in at `/login` with the `ADMIN_TOKEN` value (Render shows it in the service's Environment tab).

- **Dashboard**: gifts this year, open pledges, distributions waiting for approval, recent gifts.
- **Drill through**: a tile with a › opens the list behind its number, on the Dashboard and the fund, pool, pledge and Reports pages. Gifts, Pledges and Distributions open filtered to match the tile, with a total row (`/gifts?from=&to=`, `/gifts?posted=no`, `/pledges?status=open`, `/distributions?status=submitted`).
- **Transactions** (bottom of every fund and pool page): subtabs for All, Donations, Contributions (each gift's money going into the pool on the day it was sent to the custodian, marked as waiting until a valuation counts it, with the shares it bought that day at the latest valuation's NAV per share, and withdrawals for distributions) and Allocations (each valuation's income, realized and unrealized gain/loss and fees by fund), with totals.
- **Funds**: each fund page opens with stat tiles (value in pool, lifetime gifts, investment return, spendable at policy) and charts of value against gifts over time, what changed the value each period, and gifts by donor. the 12 funds and 3 pools seeded to match the Endowment Fund and Investment Pool tags in DS - Lantern; edit restriction, pool and spend policy. Checking Operating fund turns off the spending policy, admin fee and underwater rule, and the fund shows "Spends by budget".
- **Pools**: each pool page opens with stat tiles and charts (value against net contributions, who owns the pool, what changed the value each period, NAV per share or return by period); every chart has a matching table on the page. On What changed the value (Dashboard, fund and pool pages), click a color in the legend or a column to show only it, again to hide it, and a third time to show everything. enter each period's ending valuation (total value of the pool), income, realized gain/loss, management fee and other fees. Contributions come from gifts in the period, and unrealized gain/loss is the balancing figure. Between valuations, Current ownership adds the contributions sent since, at the last NAV per share, which doesn't move until the next valuation. Shares (beginning, new, ending) and NAV per share (beginning, ending) roll forward for unitized pools. Every component is allocated to the pool's funds by shares or ownership %, and on to donors by their share of each fund's gifts. Preview before saving; only the latest valuation can be deleted.
- **Pool details** (Edit details on each pool page): fund manager, Morningstar category, style box (Large Blend and the other eight stock boxes, or the nine bond boxes by credit quality and interest-rate sensitivity, shown as a small 3x3 grid), Morningstar risk against the category (Low to High), inception dates and expense ratios. The style box also shows on the Pools list and in the Style column of each fund's default allocation.
- **Demo data** (bottom of the Pools page): Load demo data fills Pool 1 with five funds invested in the Vanguard LifeStrategy 60/40 Fund (VSMGX): 10 donors, gifts, July spending distributions at 4.5%, and a valuation for every finished month since January 2022 that follows VSMGX's actual monthly total returns (quarterly dividends as income, December capital gain distributions as realized gain, a 0.30% advisory fee and monthly custody fees). Every demo row is marked and Clear demo data removes only those. Real gifts can share Pool 1: demo months stop before the month the first real money was invested, and it buys in at the last demo NAV per share. **Demo data in Campfire** posts an opening balance at December 31, 2023 and then each month's entries: one per gift under its donor's dummy Campfire customer, and one per type by fund. It can remove them all again. Pool 1's own valuations can't post until those are in Campfire, because their results are partly earned by the demo money.
- **Ready to invest**: every gift and pledge payment waiting to go into the pools. Tick the ones wired to the custodian together, enter one invested date and post them at once; each gift still gets its own Campfire entry. Everything is checked first, and one problem stops them all before anything is sent.
- **Invoice differences**: when a pledge's Campfire invoice has different funds, restrictions, amounts or dates than the pledge, the pledge page, pledge list, receipt and Ready to invest say so. It's a warning; posting still works.
- **Statement import** (on each pool page): upload a custodian or manager statement PDF and Lantern reads the period end, ending valuation, income, realized gain/loss and fees into the valuation form, and checks the statement's beginning value, contributions, withdrawals and unrealized gain/loss against Lantern's own figures. Nothing saves until you press Save valuation; the saved valuation links to its PDF. With `ANTHROPIC_API_KEY` set, Claude (`claude-opus-5-5`) reads every page, including scans, and the PDF is sent to Anthropic's API. Without it, a text reader matches common labels on PDFs with selectable text. Sample statements are in `tests/fixtures`.
- **Rollforward** (on each pool, fund and donor page): pick a start and end date (or a preset: fiscal year to date, last fiscal year, calendar year, since inception) and get beginning corpus, value and shares, then contributions, distributions, dividends and interest, realized and unrealized gain/loss and fees, then ending corpus, value and shares. A pool is one line, a fund has a line per pool, a donor has a line per fund (their share across the fund's pools). Values are read off pool valuations: the beginning is the last valuation before the start date, the ending the last one on or before the end date. Corpus is gifts to date and isn't reduced by spending. Each report downloads as CSV.
- **Donors**: add donors (each becomes a Campfire customer once posting is built), giving history.
- **Gifts**: staff entry of checks, wires and stock, optionally against a pledge; each gift gets a printable receipt. A gift split across funds is one gift in every list and count, with its funds underneath; a fund's own page shows only its share. A gift counts in fund and donor totals from its gift date, and in its pools from the day its Move into investments entry says it was invested (stock: the gift date). Until then the fund, donor and pool pages show it as waiting to be invested, and it doesn't touch the pool's value, NAV or results (`gift_slice` in `app/schema.sql`).
- **Pledges**: installment schedule with present value (installments due more than a year out are discounted at a rate fixed when the pledge is made, ASC 958-310). Edit pledge changes its amount, schedule, funds, rate or restriction, even with a Campfire contract linked; Lantern never changes the contract itself. The linked contract can be changed or removed. A pledge whose journal is in Campfire can't be edited or deleted, and one with payments can't be deleted. Once a contract is linked, each payment on the billing schedule links to its Campfire invoice when the date and amount match exactly; an invoice that matches no payment is named under the schedule instead. The donor page lists the donor's contracts and contract invoices, with links to both in Campfire. Both pages read the invoices and payments again each time they open or are refreshed: the saved ones show first, and changes are swapped in when Campfire answers. If it does not answer, the saved ones stay and the page says so. Read from Campfire does the same read, including every payment. When Campfire has a payment on one of those invoices, the pledge page offers **Record this payment**, which splits it across the pledge's funds and their pools, or **Match** if it was already typed in by hand. A Campfire payment can be recorded only once. The payment's receipt page then posts the entry that moves the cash into the pools.
- **Distributions**: spending requests per fund, saved as drafts or submitted for approval.
- **Reports**: Lantern is the system of record for donor history (a gift posted to Campfire as a journal doesn't show on the Campfire customer page). The giving summary totals gifts by fund and by donor for the last 3, 5 or 10 calendar or fiscal years (fiscal years are named for the year they end), with a chart and CSV downloads. Each donor page shows giving by calendar year, and each year links to a printable year-end giving statement: every gift with its receipt number, totals by fund, open pledge balances at December 31, and the no-goods-or-services line. Reports › Year-end giving statements prints every donor's statement for a year at once, one per page. The letterhead (organization name, address, EIN), set at the bottom of Account setup, prints on statements and gift receipts.
- **Account setup**: the Campfire GL account for each kind of posting (cash, pledges receivable and discount, investments in pools, DAF payable, the three net asset classes, contributions, investment income, realized and unrealized gain/loss, fees, distributions), seeded with the plan's suggested numbers. A CSV download lists the accounts to create in Campfire. Fund restrictions map to the net asset accounts.
- **Campfire connection**: app credential status, redirect URL, connect button.
- **Buttons**: a clicked button shows a spinner and says what it's doing, and further clicks are ignored until the page answers (`static/busy.js`). A pledge's page keeps the result of its Campfire contract: the number, or why the last try failed. If Campfire doesn't answer, Lantern says so and whether the request may have gone through.
- **Sidebar menus**: Donors opens onto All donors, Allocations, Gifts and Pledges; Reports onto its own Dashboard (the giving summary, `/reports`), Year-end statements and Rollforward (every pool, at `/reports/rollforward`). A menu is open on any of its own pages; elsewhere it stays how you left it, saved in the browser (`static/menu.js`).
- **Theme**: Light, Dark or Auto from the switch at the bottom of the sidebar. Auto follows the computer's setting; the choice is saved in the browser. Charts use their own dark-mode colors, and printing (receipts) is always light.

Nothing is posted to Campfire yet: records show "Not posted" until posting is built.

## Setup on Render

1. In Render, choose **New > Blueprint** and point it at this repo. `render.yaml`
   creates the `lantern` web service and the `lantern-db` Postgres database.
   It asks for `CAMPFIRE_CLIENT_ID` and `CAMPFIRE_CLIENT_SECRET`; leave them blank for now.
2. Note the service URL, for example `https://lantern-xxxx.onrender.com`.
3. In Campfire, go to **Settings > Apps** and register an app named Lantern:
   - Redirect URI: `https://lantern-xxxx.onrender.com/oauth/callback`
   - Scopes: the four above.
   Settings > Apps is feature-flagged; ask the Campfire team to enable it if it's missing.
4. Copy the Client ID and Client Secret straight into the Render service's
   environment variables. The secret is shown once; don't paste it anywhere else.
5. Open `https://lantern-xxxx.onrender.com/oauth/connect?key=<ADMIN_TOKEN>`
   (ADMIN_TOKEN is in the service's Environment tab), choose DS - Lantern, approve.
6. Check `/oauth/status` and `/campfire/whoami?tenant_id=46933` with the admin token.

### Lantern inside Campfire

The app registration can also add Lantern to Campfire's sidebar and a Manage link:

- Navigation URL template: `https://lantern-xxxx.onrender.com/` (opens in a frame inside Campfire)
- Manage URL: `https://lantern-xxxx.onrender.com/settings` (opens in a new tab)
- Connect URL: `https://lantern-xxxx.onrender.com/oauth/connect`

Campfire adds `?cf_ctx=<token>` to the navigation and Manage pages. Set the app's signing
secret (starts `whsec_`) as `CAMPFIRE_SIGNING_SECRET` in Render, and Lantern signs the person
in from that token (see `app/cfctx.py`): anyone signed in to a workspace that is connected to
Lantern gets staff access, with a cookie that works inside Campfire's frame. During a secret
rotation, put the old one in `CAMPFIRE_SIGNING_SECRET_PREVIOUS`.

### Free tier

`render.yaml` uses Render's free plans for both the web service and the database. What that means here:

- The web service spins down after 15 minutes without traffic. The next request waits about a minute while it starts. OAuth still works, it's just slow the first time.
- The free Postgres database expires 30 days after it's created, and Render deletes it 14 days later unless it's upgraded. It has 1 GB and no backups, and a workspace can have only one.
- When the database goes, the stored Campfire tokens go with it, so you reconnect through `/oauth/connect`. Upgrade the database (change `plan` in `render.yaml`) before keeping any engine data there.

`ANTHROPIC_API_KEY` is optional. Set it in the service's Environment tab to read scanned or unusual statements with Claude.

The Python version comes from `.python-version` (3.13). Render's `PYTHON_VERSION` variable would need a full version such as 3.13.5, so it isn't set.

The service starts without the Campfire client ID and secret, so it can deploy before the app is registered; `/oauth/connect` answers 503 until both are set.

`APP_BASE_URL` is optional; Render's `RENDER_EXTERNAL_URL` is used when it's unset.
Set it if you put a custom domain in front, and register that callback URL instead.

## Local development

```sh
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
TEST_DATABASE_URL=postgresql://localhost/lantern_test .venv/bin/pytest
```

Database tests are skipped when `TEST_DATABASE_URL` is unset.
