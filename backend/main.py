import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta
from typing import Optional

import aiosqlite
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from database import DB_PATH, init_db
from polymarket import PolymarketClient

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

polymarket = PolymarketClient()


# ─── Lifespan ─────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    logger.info("Seeding initial data...")
    asyncio.create_task(seed_data())
    asyncio.create_task(background_poll_loop())
    yield
    await polymarket.close()
    logger.info("Shutdown complete")


async def seed_data():
    await refresh_leaderboard("monthly")
    await refresh_markets()


async def background_poll_loop():
    await asyncio.sleep(15)
    while True:
        try:
            await poll_tagged_wallets()
        except Exception as e:
            logger.error(f"Background poll error: {e}")
        await asyncio.sleep(30)


# ─── Category Detection ───────────────────────────────────────────────────────

CATEGORY_KEYWORDS = {
    "crypto":       ["bitcoin", "btc", "eth", "ethereum", "crypto", "token", "blockchain",
                     "up or down", "xrp", "solana", "sol", "doge", "dogecoin", "binance",
                     "altcoin", "defi", "nft", "web3"],
    "politics":     ["election", "president", "congress", "senate", "democrat", "republican",
                     "vote", "governor", "trump", "biden", "harris", "political", "party",
                     "minister", "parliament", "legislation", "government", "gop", "policy"],
    "sports":       ["nba", "nfl", "mlb", "nhl", "championship", "finals", "tournament",
                     "super bowl", "world cup", "fifa", "uefa", "playoff", "win the",
                     "league", "season", "mvp", "champion"],
    "finance":      ["fed", "federal reserve", "rate", "gdp", "recession", "inflation",
                     "market", "economy", "stock", "earnings", "unemployment", "interest",
                     "cpi", "treasury", "dow", "nasdaq", "s&p"],
    "entertainment":["oscar", "grammy", "emmy", "celebrity", "movie", "show", "music",
                     "album", "award", "film", "box office", "streaming", "series"],
    "world":        ["war", "conflict", "nuclear", "ceasefire", "invasion", "military",
                     "treaty", "sanction", "diplomat", "nato", "un ", "united nations"],
}

CATEGORY_EMOJI = {
    "crypto":        "₿",
    "politics":      "🗳️",
    "sports":        "🏆",
    "finance":       "📈",
    "entertainment": "🎬",
    "world":         "🌍",
    "general":       "❓",
}

def is_noise_market(question: str) -> bool:
    """
    Filter out very short-interval crypto up/down markets (5 or 10 min).
    These fire dozens of alerts per hour and drown out real signals.
    Keep 15-min and longer intervals.
    """
    q = question.lower()
    span_re  = re.compile(r'(\d+):(\d+)\s*[apm]*\s*[-–]\s*(\d+):(\d+)')
    m = span_re.search(q)
    if m:
        start_mins = int(m.group(1)) * 60 + int(m.group(2))
        end_mins   = int(m.group(3)) * 60 + int(m.group(4))
        diff = abs(end_mins - start_mins)
        if diff <= 10:
            return True
    return False


def detect_category(question: str) -> str:
    q = question.lower()
    for cat, keywords in CATEGORY_KEYWORDS.items():
        if any(kw in q for kw in keywords):
            return cat
    return "general"


# ─── Grading System ───────────────────────────────────────────────────────────

def calculate_grade(win_rate: float, roi: float, trades_count: int,
                    clv_score: float, volume: float) -> tuple[str, int]:
    """
    Score 0-100 based only on verifiable data.
    Win rate and CLV are real. ROI is only used if non-zero (came from leaderboard API).
    Needs 10+ trades for a meaningful grade.
    """
    if trades_count < 10:
        return "NEW", 0

    score = 0

    # Win rate (0–40 pts) — only signal we can verify from trade data
    if win_rate >= 65:   score += 40
    elif win_rate >= 58: score += 32
    elif win_rate >= 52: score += 22
    elif win_rate >= 48: score += 10
    elif win_rate >= 42: score += 3

    # ROI (0–30 pts) — only counted if it came from a real API source (non-zero)
    if roi != 0:
        if roi >= 40:    score += 30
        elif roi >= 20:  score += 24
        elif roi >= 10:  score += 16
        elif roi >= 3:   score += 8
        elif roi >= 0:   score += 3

    # CLV (0–20 pts) — did they enter before the price moved?
    if clv_score >= 0.08:   score += 20
    elif clv_score >= 0.04: score += 14
    elif clv_score >= 0.01: score += 8
    elif clv_score >= 0:    score += 3

    # Experience (0–10 pts)
    if trades_count >= 100: score += 10
    elif trades_count >= 50: score += 7
    elif trades_count >= 20: score += 4

    if score >= 82:   grade = "A+"
    elif score >= 70: grade = "A"
    elif score >= 58: grade = "B+"
    elif score >= 46: grade = "B"
    elif score >= 34: grade = "C+"
    elif score >= 22: grade = "C"
    elif score >= 12: grade = "D"
    else:             grade = "F"

    return grade, score


def grade_label(grade: str) -> str:
    labels = {
        "A+": "Elite Trader",
        "A":  "Strong Trader",
        "B+": "Good Trader",
        "B":  "Decent Trader",
        "C+": "Average Trader",
        "C":  "Below Average",
        "D":  "Struggling",
        "F":  "Losing Trader",
        "NEW":"New / Not Enough Data",
    }
    return labels.get(grade, grade)


def should_fade(grade: str, roi: float, win_rate: float, trades_count: int) -> bool:
    """Returns True if this wallet is a reliable fade (bet opposite) candidate."""
    return grade in ("F", "D") and trades_count >= 10 and roi < -5


def plain_english_alert(wallet_label: str, grade: str, side: str,
                         question: str, outcome: str, price: float,
                         size: float, category: str) -> str:
    """Generate a human-readable alert description."""
    name   = wallet_label or "A trader"
    g_txt  = grade_label(grade)
    emoji  = CATEGORY_EMOJI.get(category, "❓")
    is_yes = side.upper() in ("BUY", "ENTER", "YES")
    if category == "crypto":
        side_w = "UP" if is_yes else "DOWN"
    else:
        side_w = "YES" if is_yes else "NO"
    pct    = round(price * 100, 1) if price > 0 else "?"
    amt    = f"${int(size):,}" if size >= 1 else f"${size:.2f}"
    short_q = question[:60] + "…" if len(question) > 60 else question

    return f"{emoji} {name} ({g_txt}) bet {amt} {side_w} · \"{short_q}\" at {pct}¢"


# ─── CLV Approximation ────────────────────────────────────────────────────────

async def estimate_clv(address: str) -> float:
    """
    Approximate CLV: for each BUY trade, check if the current market price
    is higher than entry (they entered before the move = positive CLV).
    Returns average price edge across recent trades.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT t.price, t.side, m.yes_price, m.no_price
               FROM trades t
               LEFT JOIN markets m ON t.market_id = m.id
               WHERE t.wallet = ? AND t.price > 0
               ORDER BY t.timestamp DESC LIMIT 30""",
            (address,)
        ) as cur:
            rows = await cur.fetchall()

    if not rows:
        return 0.0

    edges = []
    for r in rows:
        entry = r["price"]
        side  = (r["side"] or "BUY").upper()
        current = r["yes_price"] if side in ("BUY","YES") else r["no_price"]
        if current and current > 0 and entry > 0:
            edge = current - entry if side in ("BUY","YES") else entry - current
            edges.append(edge)

    return round(sum(edges) / len(edges), 4) if edges else 0.0


# ─── Leaderboard Refresh ──────────────────────────────────────────────────────

async def refresh_leaderboard(window: str = "all"):
    logger.info(f"Refreshing leaderboard (window={window})…")
    data = await polymarket.get_leaderboard(window=window, limit=100)
    if not data:
        data = await polymarket.get_leaderboard(window="1w", limit=100)
    if not data:
        logger.warning("Leaderboard empty, skipping")
        return 0

    # Tally top category per wallet from existing trades
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT wallet, category, COUNT(*) as cnt
               FROM trades GROUP BY wallet, category"""
        ) as cur:
            cat_rows = await cur.fetchall()

    wallet_top_cat: dict = {}
    from collections import Counter
    wallet_cats: dict = {}
    for r in cat_rows:
        wallet_cats.setdefault(r["wallet"], Counter())[r["category"]] += r["cnt"]
    for addr, counter in wallet_cats.items():
        wallet_top_cat[addr] = counter.most_common(1)[0][0]

    now = utcnow()
    inserted = 0
    async with aiosqlite.connect(DB_PATH) as db:
        for item in data:
            address = (item.get("proxyWallet") or item.get("address") or
                       item.get("user") or item.get("wallet") or "")
            if not address or len(address) < 10:
                continue

            label       = item.get("name") or item.get("username") or item.get("pseudonym") or ""
            # profit_all comes from the scraped leaderboard page — this is REAL P&L
            profit      = sf(item.get("profit_all") or item.get("profit") or item.get("profitAndLoss") or 0)
            roi         = sf(item.get("roi") or item.get("percentProfitAndLoss") or 0)
            win_rate    = sf(item.get("winRate") or item.get("win_rate") or 0)
            trades_count= si(item.get("tradesCount") or item.get("numTrades") or 0)
            volume      = sf(item.get("volume") or item.get("totalVolume") or 0)

            # Estimate CLV from existing trade data
            clv = await estimate_clv(address)
            grade, gscore = calculate_grade(win_rate, roi, trades_count, clv, volume)
            top_cat = wallet_top_cat.get(address, "general")
            fade = 1 if should_fade(grade, roi, win_rate, trades_count) else 0

            await db.execute(
                """INSERT INTO wallets (address, label, tagged, first_seen, last_updated)
                   VALUES (?,?,0,?,?)
                   ON CONFLICT(address) DO UPDATE SET label=excluded.label, last_updated=excluded.last_updated""",
                (address, label, now, now))

            await db.execute(
                """INSERT INTO wallet_stats
                   (address, profit_all, roi, win_rate, trades_count, volume,
                    grade, grade_score, clv_score, top_category, fade_candidate, last_updated)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(address) DO UPDATE SET
                     profit_all=excluded.profit_all, roi=excluded.roi,
                     win_rate=excluded.win_rate, trades_count=excluded.trades_count,
                     volume=excluded.volume, grade=excluded.grade,
                     grade_score=excluded.grade_score, clv_score=excluded.clv_score,
                     top_category=excluded.top_category,
                     fade_candidate=excluded.fade_candidate,
                     last_updated=excluded.last_updated""",
                (address, profit, roi, win_rate, trades_count, volume,
                 grade, gscore, clv, top_cat, fade, now))
            inserted += 1

        await db.commit()
    logger.info(f"Leaderboard: upserted {inserted} wallets")
    return inserted


# ─── Markets Refresh ──────────────────────────────────────────────────────────

async def refresh_markets():
    logger.info("Refreshing markets…")
    markets = await polymarket.get_gamma_markets(limit=100)
    if not markets:
        logger.warning("No markets returned")
        return

    now = utcnow()
    async with aiosqlite.connect(DB_PATH) as db:
        for m in markets[:200]:
            mid = str(m.get("id") or m.get("conditionId") or "")
            if not mid:
                continue

            question  = m.get("question") or m.get("title") or ""
            volume    = sf(m.get("volume") or m.get("volumeNum") or 0)
            liquidity = sf(m.get("liquidity") or m.get("liquidityNum") or 0)
            end_date  = m.get("endDate") or ""
            active    = m.get("active", True) and not m.get("closed", False)
            status    = "active" if active else "closed"
            category  = detect_category(question)

            # Parse outcomePrices — Gamma sends it as a JSON string
            yes_price, no_price = 0.5, 0.5
            raw = m.get("outcomePrices")
            if raw:
                if isinstance(raw, str):
                    try:
                        raw = json.loads(raw)
                    except Exception:
                        raw = None
                if isinstance(raw, list) and len(raw) >= 2:
                    yes_price = sf(raw[0])
                    no_price  = sf(raw[1])

            if yes_price == 0.5:
                for tok in (m.get("tokens") or []):
                    outcome = (tok.get("outcome") or "").upper()
                    p = sf(tok.get("price") or 0)
                    if outcome == "YES" and p > 0: yes_price = p
                    elif outcome == "NO"  and p > 0: no_price  = p

            await db.execute(
                """INSERT INTO markets
                   (id, question, condition_id, volume, liquidity,
                    yes_price, no_price, end_date, status, category, last_updated)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                     question=excluded.question, volume=excluded.volume,
                     liquidity=excluded.liquidity, yes_price=excluded.yes_price,
                     no_price=excluded.no_price, end_date=excluded.end_date,
                     status=excluded.status, category=excluded.category,
                     last_updated=excluded.last_updated""",
                (mid, question, mid, volume, liquidity, yes_price, no_price,
                 end_date, status, category, now))
        await db.commit()
    logger.info(f"Markets: upserted {len(markets)}")


# ─── Tagged Wallet Polling ────────────────────────────────────────────────────

async def poll_tagged_wallets():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT w.address, w.label,
                      COALESCE(s.grade,'NEW') as grade,
                      COALESCE(s.fade_candidate,0) as fade_candidate
               FROM wallets w
               LEFT JOIN wallet_stats s ON w.address = s.address
               WHERE w.tagged = 1"""
        ) as cur:
            tagged = await cur.fetchall()

    if not tagged:
        return

    logger.info(f"Polling {len(tagged)} tagged wallets…")
    await asyncio.gather(*[_check_wallet_activity(dict(w)) for w in tagged])
    await _check_smart_alerts()


async def _check_wallet_activity(wallet: dict):
    address = wallet["address"]
    label   = wallet["label"] or address[:10]
    grade   = wallet["grade"]
    is_fade = wallet["fade_candidate"]

    trades = await polymarket.get_wallet_activity(address, limit=20)
    if not trades:
        return

    now = utcnow()
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT COALESCE(MAX(timestamp),'2020-01-01') as last_ts FROM trades WHERE wallet=?",
            (address,)
        ) as cur:
            row = await cur.fetchone()
            last_ts = row["last_ts"] if row else "2020-01-01"

        for t in trades:
            ts   = str(t.get("timestamp") or t.get("createdAt") or now)
            tid  = str(t.get("id") or t.get("transactionHash") or f"{address}_{ts}")
            mid  = str(t.get("marketId") or t.get("market") or t.get("conditionId") or "")
            q    = t.get("title") or t.get("question") or t.get("market_slug") or "Unknown Market"
            out  = t.get("outcome") or t.get("outcomeName") or ""
            price= sf(t.get("price") or 0)
            size = sf(t.get("size") or t.get("amount") or t.get("usdcSize") or 0)
            side = t.get("type") or t.get("side") or t.get("action") or "BUY"
            cat  = detect_category(q)

            await db.execute(
                """INSERT OR IGNORE INTO trades
                   (id,wallet,market_id,market_question,outcome,price,size,amount,side,timestamp,type,category)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (tid, address, mid, q, out, price, size, size, side, ts, side, cat))

            if ts > last_ts:
                # Skip 5-min and 10-min interval crypto markets — too noisy
                if is_noise_market(q):
                    continue

                alert_type = "fade" if is_fade else ("smart" if grade in ("A+","A") else "normal")
                plain = plain_english_alert(label, grade, side, q, out, price, size, cat)

                await db.execute(
                    """INSERT INTO alerts
                       (wallet,wallet_label,market_id,market_question,outcome,
                        price,size,side,timestamp,seen,alert_type,grade,category,plain_english)
                       VALUES (?,?,?,?,?,?,?,?,?,0,?,?,?,?)""",
                    (address, label, mid, q, out, price, size, side, ts,
                     alert_type, grade, cat, plain))

        await db.commit()


async def _check_smart_alerts():
    """Detect when 2+ tagged wallets bet the same side on the same market within 15 min."""
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
    now    = utcnow()

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        # Get recent alerts from tagged wallets
        async with db.execute(
            """SELECT a.market_id, a.market_question, a.outcome, a.side,
                      a.wallet, a.wallet_label, a.size
               FROM alerts a
               JOIN wallets w ON a.wallet = w.address
               WHERE w.tagged=1 AND a.timestamp > ? AND a.alert_type != 'smart_group'
               ORDER BY a.market_id, a.side""",
            (cutoff,)
        ) as cur:
            rows = await cur.fetchall()

    # Group by market + side
    from collections import defaultdict
    groups: dict = defaultdict(list)
    for r in rows:
        key = (r["market_id"], r["side"])
        groups[key].append(dict(r))

    async with aiosqlite.connect(DB_PATH) as db:
        for (mid, side), entries in groups.items():
            if len(entries) < 2:
                continue
            # Check we haven't already created this smart alert
            async with db.execute(
                "SELECT id FROM smart_alerts WHERE market_id=? AND timestamp>?",
                (mid, cutoff)
            ) as cur:
                existing = await cur.fetchone()
            if existing:
                continue

            wallets_str = ", ".join(e["wallet_label"] or e["wallet"][:8] for e in entries)
            total_size  = sum(e["size"] for e in entries)
            question    = entries[0]["market_question"]
            outcome     = entries[0]["outcome"]

            await db.execute(
                """INSERT INTO smart_alerts
                   (market_id, market_question, outcome, wallet_count, wallets, total_size, timestamp, seen)
                   VALUES (?,?,?,?,?,?,?,0)""",
                (mid, question, outcome, len(entries), wallets_str, total_size, now))
        await db.commit()


# ─── FastAPI App ───────────────────────────────────────────────────────────────

app = FastAPI(title="Polymarket Tracker", version="2.0.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


# ─── Leaderboard ──────────────────────────────────────────────────────────────

@app.get("/api/leaderboard")
async def get_leaderboard(sort_by: str = "profit_all", limit: int = 50,
                           category: str = "", exclude_fade: bool = False,
                           window: str = "monthly"):
    """
    Scrape Polymarket leaderboard fresh for the requested window,
    merge with any cached wallet data (tagged status, grades etc),
    and return sorted results.
    """
    # Always scrape fresh so window switching works correctly
    scraped = await polymarket.get_leaderboard(window=window, limit=100)

    if not scraped:
        # Fall back to DB cache if scrape fails
        scraped = []

    # Upsert scraped wallets into DB so we have current profit figures
    now = utcnow()
    if scraped:
        async with aiosqlite.connect(DB_PATH) as db:
            for item in scraped:
                address = item.get("address") or item.get("proxyWallet") or ""
                if not address or len(address) < 10:
                    continue
                label  = item.get("name") or ""
                profit = sf(item.get("profit_all") or item.get("profit") or 0)
                await db.execute(
                    """INSERT INTO wallets (address, label, tagged, first_seen, last_updated)
                       VALUES (?,?,0,?,?)
                       ON CONFLICT(address) DO UPDATE SET
                         label=CASE WHEN excluded.label!='' THEN excluded.label ELSE label END,
                         last_updated=excluded.last_updated""",
                    (address, label, now, now))
                await db.execute(
                    """INSERT INTO wallet_stats (address, profit_all, last_updated)
                       VALUES (?,?,?)
                       ON CONFLICT(address) DO UPDATE SET
                         profit_all=excluded.profit_all,
                         last_updated=excluded.last_updated""",
                    (address, profit, now))
            await db.commit()

    # Now query DB for full enriched data, ordered by scraped profit rank
    scraped_addresses = [
        (item.get("address") or item.get("proxyWallet") or "").lower()
        for item in scraped
        if item.get("address") or item.get("proxyWallet")
    ]

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        where_extra = ""
        if category and category != "all":
            where_extra += f" AND COALESCE(s.top_category,'general') = '{category}'"
        if exclude_fade:
            where_extra += " AND COALESCE(s.fade_candidate,0) = 0"

        async with db.execute(
            f"""SELECT w.address, w.label, w.tagged,
                       COALESCE(s.profit_all,0) as profit_all,
                       COALESCE(s.profit_7d,0) as profit_7d,
                       COALESCE(s.roi,0) as roi,
                       COALESCE(s.win_rate,0) as win_rate,
                       COALESCE(s.trades_count,0) as trades_count,
                       COALESCE(s.volume,0) as volume,
                       COALESCE(s.grade,'NEW') as grade,
                       COALESCE(s.grade_score,0) as grade_score,
                       COALESCE(s.clv_score,0) as clv_score,
                       COALESCE(s.top_category,'general') as top_category,
                       COALESCE(s.fade_candidate,0) as fade_candidate
                FROM wallets w
                INNER JOIN wallet_stats s ON w.address = s.address
                WHERE s.address IS NOT NULL {where_extra}
                ORDER BY s.profit_all DESC LIMIT ?""",
            (limit,)
        ) as cur:
            rows = await cur.fetchall()

    # Re-sort by scraped order if we have it (preserves leaderboard rank)
    addr_rank = {addr: i for i, addr in enumerate(scraped_addresses)}
    result = []
    for r in rows:
        d = dict(r)
        d["grade_label"]    = grade_label(d["grade"])
        d["category_emoji"] = CATEGORY_EMOJI.get(d["top_category"], "❓")
        d["_rank"]          = addr_rank.get(d["address"].lower(), 9999)
        result.append(d)

    result.sort(key=lambda x: x["_rank"])
    return result


@app.get("/api/fade-list")
async def get_fade_list(limit: int = 20):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT w.address, w.label, w.tagged,
                      COALESCE(s.profit_all,0) as profit_all,
                      COALESCE(s.roi,0) as roi,
                      COALESCE(s.win_rate,0) as win_rate,
                      COALESCE(s.trades_count,0) as trades_count,
                      COALESCE(s.grade,'F') as grade,
                      COALESCE(s.top_category,'general') as top_category
               FROM wallets w
               INNER JOIN wallet_stats s ON w.address = s.address
               WHERE s.fade_candidate = 1
               ORDER BY s.roi ASC LIMIT ?""",
            (limit,)
        ) as cur:
            rows = await cur.fetchall()
    result = []
    for r in rows:
        d = dict(r)
        d["grade_label"] = grade_label(d["grade"])
        d["category_emoji"] = CATEGORY_EMOJI.get(d["top_category"], "❓")
        result.append(d)
    return result


# ─── Wallet Detail ────────────────────────────────────────────────────────────

@app.get("/api/wallets/{address}")
async def get_wallet(address: str):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT w.*, COALESCE(s.profit_all,0) as profit_all,
                      COALESCE(s.roi,0) as roi, COALESCE(s.win_rate,0) as win_rate,
                      COALESCE(s.trades_count,0) as trades_count,
                      COALESCE(s.volume,0) as volume,
                      COALESCE(s.grade,'NEW') as grade,
                      COALESCE(s.grade_score,0) as grade_score,
                      COALESCE(s.clv_score,0) as clv_score,
                      COALESCE(s.top_category,'general') as top_category,
                      COALESCE(s.fade_candidate,0) as fade_candidate
               FROM wallets w
               LEFT JOIN wallet_stats s ON w.address = s.address
               WHERE w.address=?""",
            (address,)
        ) as cur:
            row = await cur.fetchone()

    if row:
        d = dict(row)
        d["grade_label"]     = grade_label(d["grade"])
        d["category_emoji"]  = CATEGORY_EMOJI.get(d["top_category"], "❓")
        d["should_copy"]     = d["grade"] in ("A+","A","B+")
        d["should_fade"]     = d["fade_candidate"] == 1
        d["copy_confidence"] = _copy_confidence(d["grade"])
        return d

    now = utcnow()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO wallets (address,label,tagged,first_seen,last_updated) VALUES(?,?,0,?,?)",
            (address,"",now,now))
        await db.execute(
            "INSERT OR IGNORE INTO wallet_stats (address,last_updated) VALUES(?,?)",
            (address,now))
        await db.commit()
    return {"address": address, "grade": "NEW", "grade_label": "New / Not Enough Data",
            "should_copy": False, "should_fade": False, "copy_confidence": "Unknown"}


def _copy_confidence(grade: str) -> str:
    return {"A+":"Very High","A":"High","B+":"Medium-High","B":"Medium",
            "C+":"Low-Medium","C":"Low","D":"Very Low","F":"Don't Copy","NEW":"Unknown"}.get(grade,"Unknown")


@app.get("/api/wallets/{address}/positions")
async def get_wallet_positions(address: str):
    raw = await polymarket.get_wallet_positions(address)
    return [{"market": p.get("title") or p.get("question") or "Unknown",
             "market_id": str(p.get("conditionId") or p.get("marketId") or ""),
             "outcome": p.get("outcome") or "YES",
             "size": sf(p.get("size") or p.get("amount") or 0),
             "avg_price": sf(p.get("avgPrice") or p.get("price") or 0),
             "current_price": sf(p.get("currentPrice") or p.get("price") or 0.5),
             "pnl": sf(p.get("curPnl") or p.get("profit") or 0),
             "category": detect_category(p.get("title") or p.get("question") or "")}
            for p in raw]


@app.get("/api/wallets/{address}/trades")
async def get_wallet_trades(address: str, limit: int = 50):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM trades WHERE wallet=? ORDER BY timestamp DESC LIMIT ?",
            (address, limit)
        ) as cur:
            cached = await cur.fetchall()

    if cached:
        return [dict(r) for r in cached]

    raw = await polymarket.get_wallet_activity(address, limit=limit)
    now = utcnow()
    result = []
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO wallets (address,label,tagged,first_seen,last_updated) VALUES(?,?,0,?,?)",
            (address,"",now,now))
        for t in raw:
            ts   = str(t.get("timestamp") or t.get("createdAt") or now)
            tid  = str(t.get("id") or t.get("transactionHash") or f"{address}_{ts}")
            mid  = str(t.get("marketId") or t.get("market") or "")
            q    = t.get("title") or t.get("question") or "Unknown"
            out  = t.get("outcome") or ""
            price= sf(t.get("price") or 0)
            size = sf(t.get("size") or t.get("amount") or 0)
            side = t.get("type") or t.get("side") or "BUY"
            cat  = detect_category(q)
            await db.execute(
                """INSERT OR IGNORE INTO trades
                   (id,wallet,market_id,market_question,outcome,price,size,amount,side,timestamp,type,category)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (tid,address,mid,q,out,price,size,size,side,ts,side,cat))
            result.append({"id":tid,"market":q,"market_id":mid,"outcome":out,
                           "price":price,"size":size,"side":side,"timestamp":ts,"category":cat})
        await db.commit()
    return result


# ─── Tags ─────────────────────────────────────────────────────────────────────

@app.post("/api/wallets/{address}/tag")
async def tag_wallet(address: str):
    now = utcnow()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO wallets (address,label,tagged,first_seen,last_updated) VALUES(?,?,1,?,?)",
            (address,"",now,now))
        await db.execute(
            "UPDATE wallets SET tagged=1, last_updated=? WHERE address=?", (now,address))
        await db.commit()
    asyncio.create_task(_check_wallet_activity(
        {"address":address,"label":"","grade":"NEW","fade_candidate":0}))
    return {"status":"tagged","address":address}


@app.delete("/api/wallets/{address}/tag")
async def untag_wallet(address: str):
    now = utcnow()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE wallets SET tagged=0, last_updated=? WHERE address=?", (now,address))
        await db.commit()
    return {"status":"untagged","address":address}


# ─── Alerts ───────────────────────────────────────────────────────────────────

@app.get("/api/alerts")
async def get_alerts(limit: int = 100, unread_only: bool = False,
                     alert_type: str = ""):
    where = "WHERE 1=1"
    if unread_only:
        where += " AND a.seen=0"
    if alert_type:
        where += f" AND a.alert_type='{alert_type}'"

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"""SELECT a.* FROM alerts a {where}
                ORDER BY a.timestamp DESC LIMIT ?""",
            (limit,)
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@app.get("/api/smart-alerts")
async def get_smart_alerts(limit: int = 20):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM smart_alerts ORDER BY timestamp DESC LIMIT ?", (limit,)
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@app.post("/api/alerts/mark-read")
async def mark_alerts_read():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE alerts SET seen=1")
        await db.execute("UPDATE smart_alerts SET seen=1")
        await db.commit()
    return {"status":"ok"}


# ─── Markets ──────────────────────────────────────────────────────────────────

@app.get("/api/markets")
async def get_markets(limit: int = 60, sort_by: str = "volume", category: str = ""):
    allowed = {"volume","liquidity","yes_price","no_price"}
    if sort_by not in allowed:
        sort_by = "volume"
    where = "WHERE status='active'"
    if category and category != "all":
        where += f" AND category='{category}'"
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"SELECT * FROM markets {where} ORDER BY {sort_by} DESC LIMIT ?", (limit,)
        ) as cur:
            rows = await cur.fetchall()
    result = []
    for r in rows:
        d = dict(r)
        d["category_emoji"] = CATEGORY_EMOJI.get(d.get("category","general"), "❓")
        result.append(d)
    return result


# ─── Stats & Categories ───────────────────────────────────────────────────────

@app.get("/api/stats")
async def get_stats():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row

        async def cnt(q, *a):
            async with db.execute(q, a) as c:
                r = await c.fetchone()
                return r[0] if r else 0

        return {
            "total_wallets":   await cnt("SELECT COUNT(*) FROM wallets"),
            "tagged_wallets":  await cnt("SELECT COUNT(*) FROM wallets WHERE tagged=1"),
            "unread_alerts":   await cnt("SELECT COUNT(*) FROM alerts WHERE seen=0"),
            "smart_alerts":    await cnt("SELECT COUNT(*) FROM smart_alerts WHERE seen=0"),
            "active_markets":  await cnt("SELECT COUNT(*) FROM markets WHERE status='active'"),
            "total_trades":    await cnt("SELECT COUNT(*) FROM trades"),
            "elite_wallets":   await cnt("SELECT COUNT(*) FROM wallet_stats WHERE grade IN ('A+','A')"),
            "fade_wallets":    await cnt("SELECT COUNT(*) FROM wallet_stats WHERE fade_candidate=1"),
            "last_updated":    utcnow(),
        }


@app.get("/api/categories")
async def get_categories():
    cats = list(CATEGORY_KEYWORDS.keys()) + ["general"]
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        result = []
        for cat in cats:
            async with db.execute(
                "SELECT COUNT(*) as c FROM wallet_stats WHERE top_category=?", (cat,)
            ) as cur:
                row = await cur.fetchone()
            result.append({"category": cat, "emoji": CATEGORY_EMOJI.get(cat,"❓"),
                           "wallet_count": row["c"] if row else 0})
    return result


@app.post("/api/refresh")
async def manual_refresh(background_tasks: BackgroundTasks):
    background_tasks.add_task(refresh_leaderboard, "all")
    background_tasks.add_task(refresh_markets)
    background_tasks.add_task(poll_tagged_wallets)
    return {"status":"refreshing"}


# ─── Helpers ──────────────────────────────────────────────────────────────────

def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()

def sf(v, d=0.0) -> float:
    try: return float(v) if v is not None else d
    except: return d

def si(v, d=0) -> int:
    try: return int(float(v)) if v is not None else d
    except: return d


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)