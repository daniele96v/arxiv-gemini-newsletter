# arXiv Gemini Newsletter

Automated weekly research digest powered by the **arXiv API**, **Google Gemini**, and **GitHub Actions**.

This repository fetches the latest preprints matching your custom categories in `config.yaml`, asks Gemini to select and critically analyze the most impactful papers, and emails you a clean HTML newsletter on a schedule — with zero server infrastructure required.

It ships with an **RF/Radar & EO-IR Counter-Drone (ECM)** preset in [config.yaml](config.yaml) and an alternative **LLM Agents & Robotics** preset in [examples/config.ai-ml.yaml](examples/config.ai-ml.yaml).

## Features

- **Config-driven domains**: Define categories, arXiv queries, paper limits, highlight count, and newsletter language in YAML without touching Python code.
- **Secure & resilient arXiv client**: Uses HTTPS, polite request delays, defensive Atom XML parsing, and cross-category deduplication.
- **No silent fake data**: If no papers are found, exits cleanly without calling Gemini or sending dummy entries (optionally sends a static notice if `send_on_empty: true`).
- **Gemini model fallback with retries**: Automatically retries transient `429`/`503`/`500` errors with exponential backoff and falls back across a configurable list of Gemini models.
- **Flexible SMTP delivery**: Supports separate sender and multiple recipients (`EMAIL_RECIPIENT`), plus configurable host/port for SSL (`465`) or STARTTLS (`587`).
- **Local testing modes**: Inspect queries with `--fetch-only` or generate an HTML preview without emailing via `--dry-run --output preview.html`.
- **Hardened GitHub Actions workflow**: Minimal permissions (`contents: read`), pip caching, job timeout, UTC schedule comments, and optional `dry_run` manual trigger.

## Architecture

```mermaid
flowchart LR
    GHA["GitHub Actions (cron UTC / manual)"] --> Script["fetch_papers.py + config.yaml"]
    Script --> ArXiv["arXiv API (HTTPS / Atom XML)"]
    ArXiv --> Script
    Script --> Gemini["Google Gemini API (fallback models)"]
    Gemini --> Script
    Script --> SMTP["SMTP Server (Gmail SSL or STARTTLS)"]
    SMTP --> Inbox["Recipient Inbox (HTML + Plain Text)"]
```

## Quick Start (Fork & GitHub Actions)

### 1. Fork this repository

Click **Fork** on GitHub to create your own copy. You can keep it public or make it private.

### 2. Get a Gemini API key

Create a free or paid API key in [Google AI Studio](https://aistudio.google.com/).

### 3. Generate a Gmail App Password

If you use Gmail to send the newsletter, Google requires an **App Password** instead of your regular account password:

1. Enable **2-Step Verification** in your Google Account (*Security → How you sign in to Google → 2-Step Verification*).
2. Go to **App passwords** (*Security → 2-Step Verification → App passwords*).
3. Create a new app password (e.g., named `arXiv Newsletter`).
4. Copy the generated 16-character password (no spaces needed).

> [!TIP]
> To use another provider (e.g., Outlook, Mailgun, SendGrid), set `SMTP_HOST` and `SMTP_PORT` accordingly. Port `465` uses SSL/TLS; any other port (such as `587`) uses STARTTLS.

### 4. Configure GitHub Repository Secrets

In your forked repository, go to **Settings → Secrets and variables → Actions → New repository secret**:

| Secret Name | Required | Description |
| --- | --- | --- |
| `GEMINI_API_KEY` | Yes | Google Gemini API key from Google AI Studio |
| `EMAIL_USER` | Yes | Sender email address (SMTP login) |
| `EMAIL_PASSWORD` | Yes | SMTP password or 16-character Gmail App Password |
| `EMAIL_RECIPIENT` | No | Comma-separated recipient email(s). Defaults to `EMAIL_USER` |
| `SMTP_HOST` | No | SMTP server hostname (default: `smtp.gmail.com`) |
| `SMTP_PORT` | No | SMTP port: `465` for SSL, `587` for STARTTLS (default: `465`) |
| `GEMINI_MODELS` | No | Comma-separated Gemini model override for `config.yaml` |

### 5. Run it manually

Open the **Actions** tab, select **Weekly arXiv Gemini Newsletter**, and click **Run workflow**:

- Leave `dry_run` unchecked to send your first newsletter email.
- Check `dry_run` to test arXiv fetching and Gemini generation without sending any email.

## Local Execution

```bash
python -m venv .venv
```

Activate the virtual environment:

- **Windows (PowerShell):** `.\.venv\Scripts\Activate.ps1`
- **macOS / Linux:** `source .venv/bin/activate`

Install dependencies and prepare your local `.env` file:

```bash
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` with your local values (never commit `.env` — it is ignored by `.gitignore`).

### Available CLI modes

```bash
# 1. Test arXiv queries only (no API key or SMTP credentials needed)
python fetch_papers.py --fetch-only

# 2. Fetch papers and generate HTML preview without sending email
python fetch_papers.py --dry-run --output preview.html

# 3. Use a different preset configuration
python fetch_papers.py --config examples/config.ai-ml.yaml --fetch-only

# 4. Full run (fetch, generate, and send email)
python fetch_papers.py
```

## Customization

### Change research topics or language

Edit [config.yaml](config.yaml):

- **`newsletter.language`**: Set to `"English"`, `"Italian"`, `"French"`, or any language supported by Gemini. Original abstracts remain in English for technical accuracy.
- **`newsletter.domain_context`**: Guides Gemini's critical summary framing.
- **`newsletter.highlights_count`**: Number of papers to receive a deep-dive summary.
- **`newsletter.send_on_empty`**: Set to `true` if you want a static email notice when 0 papers match.
- **`arxiv.categories`**: Add, remove, or edit `{name, query, limit}` entries using [arXiv API query syntax](https://info.arxiv.org/help/api/user-manual.html#query_details).

### Change Gemini fallback models

Update `gemini.models` in [config.yaml](config.yaml) or set the `GEMINI_MODELS` secret/environment variable (comma-separated).

### Change schedule

Edit `.github/workflows/paper_newsletter.yml`:

```yaml
on:
  schedule:
    - cron: '34 8 * * 1'  # Mondays at 08:34 UTC
```

GitHub Actions schedules always run in **UTC** and do not adjust for Daylight Saving Time (DST). Choosing an off-peak minute (like `:34`) helps avoid runner queue delays at `:00`.

## Troubleshooting

- **Scheduled workflow stopped running after 2 months**: GitHub automatically disables scheduled workflows in **public** repositories after 60 days without commits. Go to the **Actions** tab and click **Enable workflow** to resume.
- **Missing environment variables error**: The script validates all required variables upfront before calling arXiv, Gemini, or SMTP. Verify your GitHub Secrets or local `.env` file matches the table above.
- **Gmail `535` authentication error**: Make sure 2-Step Verification is enabled and `EMAIL_PASSWORD` is a generated **App Password**, not your normal Gmail password.
- **All Gemini models failed**: Check your `GEMINI_API_KEY` quota in Google AI Studio and verify the model IDs in `config.yaml` are still active.

## License

This project is licensed under the [MIT License](LICENSE).
