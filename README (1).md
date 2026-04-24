# POLYTRACK — Polymarket Winning Wallet Tracker

A real-time intelligence dashboard for tracking top-performing wallets on Polymarket. See when winning bettors place new bets and tail them instantly.

```
polymarket-tracker/
├── backend/
│   ├── main.py           # FastAPI app — all routes, background polling, refresh logic
│   ├── database.py       # SQLite schema & init
│   ├── polymarket.py     # API client (CLOB + Gamma + Data APIs)
│   └── requirements.txt
└── frontend/
    └── index.html        # Single-file Tailwind dashboard (no build step)
```

---

## Features

| Feature | Details |
|---------|---------|
| **Wallet Discovery** | Pulls top wallets from Polymarket's public leaderboard API, ranked by all-time / 30d / 7d profit |
| **Wallet Tracking** | Tag any wallet to monitor it. Live polling fetches new trades every 30s |
| **Alert Feed** | Highlighted feed of new bets from tagged wallets — shown immediately with side, outcome, price, and size |
| **Ticker Tape** | Scrolling live ticker at the top of the page showing recent tagged-wallet activity |
| **Leaderboard** | Sortable table: All-time P&L, 7d P&L, ROI %, Win Rate, Trade Count, Volume |
| **Wallet Detail** | Slide-in panel: open positions, trade history, P&L stats |
| **Market Grid** | Active markets with YES/NO prices, volume, liquidity, visual price bars |
| **SQLite Cache** | All data cached locally; backend survives API downtime gracefully |
| **Live Polling** | Frontend polls the backend every 30s; backend polls tagged wallets every 30s |

---

## Quick Start

### 1. Backend

```bash
cd backend
pip install -r requirements.txt
python main.py
```

The API runs at **http://localhost:8000**

On startup it automatically:
- Initialises the SQLite database (`polymarket.db`)
- Fetches the Polymarket leaderboard (top 100 wallets)
- Fetches active markets
- Starts background polling of tagged wallets every 30s

### 2. Frontend

Open `frontend/index.html` directly in a browser — no build step needed.

```bash
# macOS
open frontend/index.html

# Linux
xdg-open frontend/index.html

# Or serve it
python -m http.server 3000 --directory frontend
# then open http://localhost:3000
```

---

## API Reference

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/api/leaderboard` | Top wallets. Params: `sort_by`, `limit` |
| `GET` | `/api/wallets/{addr}` | Wallet stats |
| `GET` | `/api/wallets/{addr}/positions` | Open positions |
| `GET` | `/api/wallets/{addr}/trades` | Trade history |
| `POST` | `/api/wallets/{addr}/tag` | Start tracking a wallet |
| `DELETE` | `/api/wallets/{addr}/tag` | Stop tracking |
| `GET` | `/api/alerts` | Alert feed. Params: `limit`, `unread_only` |
| `POST` | `/api/alerts/mark-read` | Clear unread badge |
| `GET` | `/api/markets` | Active markets. Params: `limit`, `sort_by` |
| `GET` | `/api/stats` | Dashboard header stats |
| `POST` | `/api/refresh` | Trigger manual data refresh |

---

## Polymarket APIs Used

| API | Base URL | Usage |
|-----|----------|-------|
| **Data API** | `https://data-api.polymarket.com` | Leaderboard, positions, profit, activity |
| **Gamma API** | `https://gamma-api.polymarket.com` | Market metadata, resolution, prices |
| **CLOB API** | `https://clob.polymarket.com` | Order book, trade history fallback |

All public endpoints — no API key required.

---

## How Wallet Alerts Work

1. You **tag a wallet** (click ☆ TRACK on any leaderboard row, or paste an address into the left panel)
2. The backend **immediately fetches** that wallet's recent trades to establish a baseline
3. Every **30 seconds**, the background poller checks all tagged wallets for new activity
4. New trades appear in the **Alert Feed** (left sidebar) highlighted in amber
5. A **ticker tape** scrolls new bets across the top of the dashboard
6. The header badge shows **unread alert count** — click MARK READ to clear

---

## Configuration

Edit the top of `frontend/index.html` to change the poll interval:

```js
const POLL_MS = 30_000;   // frontend polling interval (ms)
```

The backend polling interval is set in `main.py`:

```python
await asyncio.sleep(30)   # seconds between wallet checks
```

---

## Notes

- Polymarket's public APIs may have rate limits. The backend handles errors gracefully and caches all results in SQLite.
- Wallet P&L figures come directly from Polymarket's leaderboard API — they reflect the same numbers shown on `polymarket.com/leaderboard`.
- The backend falls back across multiple API endpoints if one fails (e.g., CLOB → Data API → Gamma API).
