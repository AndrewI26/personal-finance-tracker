# Personal Finance Tracker

Self-hosted, strictly typed Python personal finance tracker for Wealthsimple via Plaid. Includes an interactive spending dashboard (FastAPI + Jinja2 + HTMX + Chart.js) and automated bi-weekly category spending digest emails.

## Features

- **100% Python stack** with strict type safety (`mypy --strict`, Pydantic v2, SQLAlchemy 2.0 `Mapped` ORM models).
- **Exact currency math**: stores integer cents in SQLite (WAL mode) and uses `decimal.Decimal` for all conversions and percentages.
- **Wealthsimple via Plaid**: incremental `/transactions/sync` with Fernet-encrypted access tokens at rest, automatic internal transfer / credit card payment exclusion, and optional `ENABLE_INVESTMENTS=true` TFSA/RRSP holdings sync.
- **Interactive spending reports**: bi-weekly, monthly, 30-day, YTD, and custom date ranges; category breakdown with period-over-period deltas; daily trend chart; top merchants; searchable transaction explorer with inline HTMX category overrides & auto-rules; CSV export.
- **Automated bi-weekly email digest**: sends a clean HTML + plain-text 14-day spending report every two weeks via **Gmail SMTP** or **Resend**, guarded by a `digest_runs` idempotency table.
- **Docker-ready**: binds to `127.0.0.1:8000` by default for private access behind Tailscale or Caddy on an Ubuntu home server.

## Quick Start (Local Development)

```bash
# 1. Install dependencies (Python 3.12+)
uv sync

# 2. Configure environment
cp .env.example .env
uv run finance generate-key   # paste into ENCRYPTION_KEY in .env

# 3. Run database migrations
uv run finance db-upgrade

# 4. (Optional) Seed realistic Wealthsimple demo data to explore the UI immediately
uv run finance seed-demo

# 5. Start the web app
uv run finance serve
```

Open `http://localhost:8000` to view the dashboard, `http://localhost:8000/transactions` to filter/re-categorize transactions, and `http://localhost:8000/digest/preview` to preview the bi-weekly email.

## CLI Commands

```bash
uv run finance serve --host 127.0.0.1 --port 8000
uv run finance db-upgrade
uv run finance generate-key
uv run finance seed-demo
uv run finance sync
uv run finance schedule
uv run finance send-digest --dry-run --output data/digest_preview.html
uv run finance send-digest --start 2026-12-13 --end 2026-12-26 --force
```

## Connecting Wealthsimple via Plaid

1. Create a Plaid developer account and grab your **Sandbox** `client_id` and `secret`.
2. Add them to `.env` with `PLAID_ENV=sandbox`.
3. Visit `http://localhost:8000/connect`, click **Connect Bank Account**, and link a test institution.
4. Once you are ready for live Wealthsimple data, switch to Plaid **Production / Limited Production** keys in `.env` (`PLAID_ENV=production`) and re-link Wealthsimple Cash / Credit Card.
5. *(Optional)* Set `ENABLE_INVESTMENTS=true` to also attempt syncing TFSA/RRSP holdings if your Plaid tier enables the `Investments` product for Wealthsimple Canada.

> Note: Keep `ENCRYPTION_KEY` safe and backed up. It encrypts your Plaid access tokens in SQLite.

## Configuring Automated Bi-Weekly Emails

### Option A: Gmail SMTP (App Password)
```env
EMAIL_PROVIDER=smtp
EMAIL_TO=you@gmail.com
EMAIL_FROM=you@gmail.com
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USERNAME=you@gmail.com
SMTP_PASSWORD=your-16-char-app-password
```

### Option B: Resend API
```env
EMAIL_PROVIDER=resend
EMAIL_TO=you@example.com
EMAIL_FROM=finance@yourdomain.com
RESEND_API_KEY=re_xxxxx
```

### Testing Your Email Before Scheduling
```bash
uv run finance send-digest --dry-run --output data/digest_preview.html
```

The built-in scheduler runs inside the app when `SCHEDULER_ENABLED=true`:
- Daily transaction sync at `SYNC_CRON_HOUR:00` (`TIMEZONE`, default `America/Toronto`).
- Bi-weekly digest every 14 days anchored on `DIGEST_ANCHOR_DATE` at `DIGEST_HOUR:00`.

## Security & Self-Hosting

> **Important:** This app does **not** include built-in user login/authentication. It is designed for single-user self-hosting on `127.0.0.1` or inside a private network (e.g., **Tailscale**). Never expose port `8000` directly to the public internet (avoid `docker run -p 8000:8000`) without placing an authenticated reverse proxy in front of it.

- **Protect local secrets & data**: Run `chmod 600 .env`, back up `ENCRYPTION_KEY` safely (it decrypts your stored Plaid access tokens), and never commit `.env` or `data/finance.db*` (both are excluded in `.gitignore` and `.dockerignore`).
- **External requests**: When `ENABLE_INVESTMENTS=true` and Plaid is configured, held ticker symbols (e.g., `XEQT`, `XBAL`) are queried against Yahoo Finance to cache daily closing prices for the TFSA/FHSA historical chart.
- **Docker volume permissions**: The container runs as non-root UID `1000`. Before first start on Linux, run `mkdir -p data && chown 1000:1000 data`.

## Docker Deployment (Home Server)

```bash
cp .env.example .env
chmod 600 .env
# Edit .env with ENCRYPTION_KEY, Plaid keys, and Email settings
mkdir -p data && chown 1000:1000 data
docker compose up --build -d
```

The container binds to `127.0.0.1:8000` and persists SQLite data in `./data/finance.db`. Access it privately over Tailscale, or put it behind Caddy with authentication (`caddy hash-password`):

```caddy
finance.example.com {
    basic_auth {
        admin $2a$14$REPLACE_WITH_CADDY_HASH_PASSWORD
    }
    reverse_proxy 127.0.0.1:8000
}
```

## Development & Verification

```bash
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src tests
uv run pytest -v
```
