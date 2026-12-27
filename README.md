# Personal Finance Tracker

Self-hosted Python spending & TFSA/FHSA tracker for Wealthsimple via Plaid, with automated bi-weekly digest emails.

## Quick Start

```bash
uv sync
cp .env.example .env
uv run finance generate-key   # paste into ENCRYPTION_KEY in .env
uv run finance db-upgrade
uv run finance serve --reload
```

Open `http://localhost:8000/connect` to link Wealthsimple (after adding `PLAID_CLIENT_ID`, `PLAID_SECRET`, and `PLAID_ENV` to `.env`), then run `uv run finance sync`. Optional demo data: `uv run finance seed-demo` / `uv run finance clear-demo`.

## Emails & Cron Job

### 1. Configure Provider (`.env`)

**Resend** (use `onboarding@resend.dev` to test, or your verified domain):
```env
EMAIL_PROVIDER=resend
EMAIL_TO=you@example.com
EMAIL_FROM=Spend <spend@yourdomain.com>
RESEND_API_KEY=re_xxxxxxxxx
```

**Gmail SMTP** (use a Google App Password):
```env
EMAIL_PROVIDER=smtp
EMAIL_TO=you@gmail.com
EMAIL_FROM=you@gmail.com
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USERNAME=you@gmail.com
SMTP_PASSWORD=your-16-char-app-password
```

### 2. Schedule the Cron Job

**Built-in scheduler (default)** — runs automatically inside `finance serve` and Docker:
```env
SCHEDULER_ENABLED=true
TIMEZONE=America/Toronto
SYNC_CRON_HOUR=6
DIGEST_ANCHOR_DATE=2026-12-27
DIGEST_HOUR=9
```
Check upcoming runs anytime with:
```bash
uv run finance schedule
```

**System cron (optional)** — set `SCHEDULER_ENABLED=false` in `.env`, then run `crontab -e`:
```cron
0 6 * * * cd /path/to/personal-finance-tracker && uv run finance sync
0 9 * * 0 cd /path/to/personal-finance-tracker && uv run finance send-digest
```

*(Note: `digest_runs` prevents duplicate sends for the same 14-day window; to run strictly every second Sunday in system cron, keep `SCHEDULER_ENABLED=true` or use a 14-day check script.)*

### 3. Test Emails Locally

- **Browser preview (no email sent):** `http://localhost:8000/digest/preview`
- **Render HTML file (no email sent):**
  ```bash
  uv run finance send-digest --dry-run --output data/preview.html
  ```
- **Send a real test email now:**
  ```bash
  uv run finance send-digest --force
  uv run finance send-digest --start 2026-12-13 --end 2026-12-26 --force
  ```

## Docker

```bash
chmod 600 .env
mkdir -p data && chown 1000:1000 data
docker compose up --build -d
```

> **Security:** This app has no built-in login. Keep it bound to `127.0.0.1` (default) and access it privately via Tailscale or a reverse proxy with authentication (e.g., Caddy `basic_auth`). Never commit `.env` or `data/`.
