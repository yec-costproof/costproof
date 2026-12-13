# CostProof

**What does it actually cost?** Name something you are buying. CostProof searches the live web, reads the official pricing pages, sends an agent into the pages that need a real browser, captures a screenshot as a visual receipt, and starts a daily watcher so the answer stays current.

**Live demo:** https://costproof.onrender.com

![CostProof comparing Asana and ClickUp for a 5-person studio](docs/demo.png)

Built for the TinyFish Ambassador Program with **five TinyFish endpoints**:

| Stage | TinyFish API | What it does |
| --- | --- | --- |
| Search | TinySearch | Finds official pricing pages, not listicles or review farms |
| Fetch | TinyFetch | Reads clean markdown and surfaces every price signal |
| Agent | TinyAgent | Opens the page in a real browser, handles sliders, contact selectors and JS pricing tables, and returns normalized JSON plans |
| Browser | TinyBrowser | Captures a visual receipt of the winning pricing page |
| Monitor | TinyMonitor | Starts a daily fetch monitor on the top vendor |

## Why it is useful

Most "cheap software" lists compare sticker prices that nobody pays. The real number depends on seats, contacts, billing period and hidden fees. CostProof normalizes plans to a monthly figure, reads the team size from the question (5-person studio → 5 seats, team of 12 → 12), and shows the exact page it used. It also keeps watching, because pricing pages change quietly.

Ask anything:

- `CRM for a 10-person team` → HubSpot, Pipedrive, Zoho
- `Email marketing for a small shop` → Mailchimp, Brevo
- `Project management for a 5-person studio` → Asana, ClickUp
- `Cloud hosting for a side project` → any vendor you name

## How a run flows

1. **Search** the live web for `vendor + product + pricing`.
2. **Fetch** the selected official pages to markdown and extract money signals.
3. **Agent** reads up to two pages in a real cloud browser and returns structured plans
   (name, monthly price, annual price, unit, limits, hidden fees, free tier).
4. **Browser** opens the cheapest priced page and takes a screenshot.
5. **Monitor** creates a daily watcher on that page.

The UI streams each stage over Server-Sent Events, so the run is visible while it happens. Results are cached for 24 hours and replay instantly for free.

## Cost and abuse guards

The demo runs on a prepaid TinyFish wallet, so the app protects it:

- one live proof at a time;
- a hard daily live-run cap (`COSTPROOF_DAILY_RUNS`, default 8);
- a per-IP hourly cap (`COSTPROOF_IP_RUNS_PER_HOUR`, default 8);
- at most 2 agent pages per run and 3 vendors per comparison;
- 24-hour cache keyed by query, market and vendor list;
- a precomputed sample so first-time visitors see a complete result instantly.

Cached comparisons never touch the wallet.

## Run locally

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows
pip install -r requirements.txt
copy .env.example .env          # add TINYFISH_API_KEY
uvicorn app:app --host 127.0.0.1 --port 7860
```

Open http://127.0.0.1:7860.

The API key can also be provided as an environment variable:

```bash
set TINYFISH_API_KEY=sk-tinyfish-...
```

On Linux/macOS use `export` instead of `set`.

## Deploy

The included `Dockerfile` reads `PORT`, so it runs on Render, Railway, Fly.io or any container host.

- Render: create a **Web Service** from the public GitHub repo, pick the **Free** instance, and set `TINYFISH_API_KEY` as an environment variable.
- Free instances sleep after 15 idle minutes; `.github/workflows/keepalive.yml` pings `/api/health` every 10 minutes to keep the demo awake.

Set the key as a secret; never commit it.

## Project layout

```
app.py                     FastAPI entry point, SSE stream, single-flight and IP guards
core.py                    Search -> Fetch -> Agent -> Browser -> Monitor pipeline
ui/index.html              single-page UI
ui/app.js                  EventSource client and result renderer
ui/styles.css              dark editorial design
data/sample.json           precomputed live comparison (CRM for 10 people)
static/shots/              browser screenshots (visual receipts)
docs/demo.png              product screenshot for this README
Dockerfile                 PORT-aware container
.github/workflows/         keepalive ping for the free instance
```

## Notes and limits

- Prices are what public pages said at check time. Taxes, negotiated rates and annual-only terms can change the final number.
- Some pages require a login or block automation; those fall back to page text and are marked **TEXT ONLY** rather than inventing a price.
- The agent reports only prices visible on the page. Cross-sell plans for separate products are excluded.
- TinyFish monitor schedules are UTC.

## License

MIT
