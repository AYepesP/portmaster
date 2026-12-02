# Portmaster

Local Trading 212 portfolio snapshot CLI (`pm`) for this homeserver, plus **live
SEC EDGAR fundamentals** (including earnings 8-K releases) and **Yahoo market
prices** (US + LSE equities/ETFs, GBPUSD). A scheduled job syncs T212 account
data into SQLite; Grok (and you) read holdings from that DB. Fundamentals hit
EDGAR on each call via
[edgartools](https://github.com/dgunning/edgartools). Prices are live via
[yfinance](https://github.com/ranaroussi/yfinance) (no API key).

## What it syncs

| Data | T212 endpoint |
|------|----------------|
| Cash / totals | `GET /api/v0/equity/account/summary` |
| Open holdings | `GET /api/v0/equity/positions` |
| Historical orders | `GET /api/v0/equity/history/orders` |
| Dividends | `GET /api/v0/equity/history/dividends` |
| Transactions | `GET /api/v0/equity/history/transactions` |

## Setup

### 1. Trading 212 API key

1. In the Trading 212 app: create an API key with **no trading / order permissions** (read-only).
2. Optionally restrict the key to this server’s IP (`192.168.1.154`).
3. Copy credentials into `.env`:

```bash
cd /home/homeserver/homeserver/portmaster
cp .env.example .env
# edit .env — set T212_API_KEY, T212_API_SECRET, T212_ENV=live|demo
# set EDGAR_IDENTITY="Portmaster/0.1 you@example.com"  (required by SEC)
```

### 2. Install

```bash
cd /home/homeserver/homeserver/portmaster
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

Optional: put `pm` on your PATH for Grok approvals:

```bash
mkdir -p ~/.local/bin
ln -sf /home/homeserver/homeserver/portmaster/.venv/bin/pm ~/.local/bin/pm
```

### 3. First sync

```bash
pm sync -v
pm status --json
pm portfolio --json
```

The first history backfill can take several minutes (history endpoints are ~20 req/min).

### 4. Scheduled sync (user systemd)

```bash
mkdir -p ~/.config/systemd/user
cp systemd/pm-sync.service systemd/pm-sync.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now pm-sync.timer
systemctl --user status pm-sync.timer
```

Logs: `journalctl --user -u pm-sync.service -n 50`

## CLI (Grok-friendly)

Every command accepts `--json`.

```bash
pm portfolio --json
pm history --range 6m --json
pm dividends --since 2026-01-01 --json
pm txns --since 2026-01-01 --json
pm sql "SELECT ticker, quantity, unrealized_pnl FROM positions ORDER BY unrealized_pnl" --json
pm status --json

# Live EDGAR fundamentals (no local cache)
pm fundamentals AAPL --json
pm income AAPL --form 10-K --limit 3 --json
pm balance MSFT --form 10-Q --limit 4 --json
pm cashflow JPM --form 10-K --limit 2 --json
pm metric NVDA Revenue --limit 8 --json          # discrete quarters
pm metric AAPL Revenue --period annual --json
pm metric AAPL fcf --period quarter --json

# Live EDGAR earnings 8-K text (press release; call transcript only if EX-99.2 filed)
pm transcript AAPL --json
pm transcript AAPL --limit 2 --max-chars 30000 --json

# Live Yahoo prices (US + LSE, GBPUSD; max 5y)
pm prices VUAGl_EQ SPX4l_EQ NOW_US_EQ --period 1mo --fields close --json
pm prices AAPL MSFT --interval 1d --period 5y --json
pm prices AAPL GBPUSD --interval 1d --period 5y --json
pm prices AAPL --fields close --period 1y --json
pm prices AAPL --interval 1wk --since 2021-01-01 --until 2026-10-29 --json
```

| Command | Purpose |
|---------|---------|
| `pm portfolio` | Cash, totals, all positions, weights, uPnL — one approval for most questions |
| `pm history` | Buy/sell orders (`--range 6m`, `--ticker`, `--since`) |
| `pm dividends` | Paid dividends |
| `pm txns` | Deposits / withdrawals / fees / interest |
| `pm sql` | Read-only `SELECT` only |
| `pm sync` | Talks to Trading 212 (not for Grok) |
| `pm status` | Last sync + row counts |
| `pm fundamentals <ticker>` | Live KPI snapshot: latest 10-K + 10-Q (revenue, NI, EPS, FCF, margins, …) |
| `pm income <ticker>` | Full standardized income statement (`--form`, `--limit`, `--fy`, `--fq`) |
| `pm balance <ticker>` | Full standardized balance sheet |
| `pm cashflow <ticker>` | Full standardized cash flow statement |
| `pm metric <ticker> <concept>` | One concept, one point per distinct period (`--period quarter|annual|ytd|all`; aliases: `Revenue`, `net_income`, `fcf`, …) |
| `pm transcript <ticker>` | Live earnings 8-K text: EX-99.1 press release (+ EX-99.2 call transcript when filed) |
| `pm prices <tickers…>` | Live Yahoo OHLCV (`--interval`, `--period` ≤5y, `--since`/`--until`, `--fields`) |

### Fundamentals notes

- **Live only** — each call hits `data.sec.gov` (respect SEC fair-access; set `EDGAR_IDENTITY`).
- KPI defaults need **no quarter flag**; optional `--fy` / `--fq` on statement/metric commands.
- Values are absolute USD (not millions). Missing line items are JSON `null`.
- `tags_used` / `xbrl_tag` show which raw XBRL tag won after unification.
- 10-Q cash-flow facts are filed **year-to-date**. `pm fundamentals` and `pm cashflow --form 10-Q` both convert to the **discrete quarter** (YTD minus prior YTD of the same fiscal year) via companyfacts. Look for `cash_flow_basis: "quarter"` on the period/line; filed YTD is kept as `*_ytd` / `value_ytd` when available. Lines that cannot be converted stay labeled `cash_flow_basis: "ytd"`.
- `pm metric` reads SEC companyfacts directly: non-dimensional facts only, one point per `(period_start, period_end)` (latest filing wins), with `duration_days` and `period_type` (`quarter` ~3 months, `annual` ~12 months, `ytd`, `instant`). Missing quarters (incl. Q4 and 10-Q cash flow) are derived from YTD differences and flagged in `derived`. `fiscal_year` / `fiscal_period` are computed from the period end against the company's fiscal calendar, not copied from the filing. `fcf` = operating cash flow − capex per period.
- US XBRL filers only; not a price/quote API.
- `pm transcript` scans recent Form **8-K** filings for Item **2.02** and returns exhibit text. **EX-99.1** is the earnings **press release** (results narrative / prepared remarks / often guidance) — available for nearly all US filers. A full earnings-**call** Q&A transcript appears only when the company also files **EX-99.2** (~20–30% of names); otherwise `call_transcript` is `null`. Use `--max-chars` (default 40000, per event) to keep Grok context bounded. Live only; no local cache; same `EDGAR_IDENTITY` as other EDGAR commands.

### Prices notes

- **Live only** — each call hits Yahoo Finance via yfinance (no API key / `.env`).
- Intervals: `1m,2m,5m,15m,30m,60m,90m,1h,1d,5d,1wk,1mo,3mo`. Periods: `1d,5d,1mo,3mo,6mo,1y,2y,5y` (hard max **5y**; no `10y`/`max`).
- Intraday caps: `1m` ≤ 30d; `2m`–`90m` ≤ 60d; `1h`/`60m` ≤ 730d.
- Use either `--period` **or** `--since`/`--until`, not both. Default period is `1y` when neither is set.
- `--fields close` emits compact `{t,c}` bars for smaller Grok context; default is full OHLCV.
- `GBPUSD` / `GBP/USD` / `GBPUSD=X` all map to Yahoo `GBPUSD=X`; JSON key is always `GBPUSD`.
- T212 tickers map to Yahoo: `NOW_US_EQ` → `NOW`; LSE `VUAGl_EQ` → `VUAG.L` (lowercase `l` = London). Plain `VUAG.L` works too, as does an ISIN that is in your positions/orders. JSON keys echo what you passed; each series has `symbol` (Yahoo) and `currency`.
- Currency comes from Yahoo per symbol. Pence quotes (`GBp`/`GBX`) are divided by 100 and reported as `GBP` (`source_currency` keeps Yahoo's value, `converted_from_minor_unit: true`).
- One bad ticker does not fail the call: it appears under `errors` alongside the successful `series`. The command exits non-zero only if every ticker fails.

## Security model

- Trading 212 key: **read-only** (no order placement scopes).
- Read commands open SQLite with `mode=ro` + `PRAGMA query_only=ON`.
- Only `pm sync` writes the database.
- `.env` and `data/*.db` are gitignored.

## Layout

```
portmaster/
├── src/portmaster/     # CLI, DB, T212 client, sync, edgar/, market/
│   ├── t212/           # Trading 212 provider
│   ├── edgar/          # Live SEC EDGAR fundamentals + earnings 8-K text
│   └── market/         # Live Yahoo prices (yfinance)
├── data/               # SQLite snapshot (gitignored)
├── systemd/            # user timer + oneshot service (T212 sync)
├── .env                # secrets (gitignored)
└── .venv/
```
