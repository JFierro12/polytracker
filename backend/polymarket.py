import httpx
import asyncio
import re
import logging
from typing import Optional, List, Dict

logger = logging.getLogger(__name__)

CLOB_BASE = "https://clob.polymarket.com"
GAMMA_BASE = "https://gamma-api.polymarket.com"
DATA_BASE  = "https://data-api.polymarket.com"

SCRAPE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


class PolymarketClient:
    def __init__(self):
        self.client = httpx.AsyncClient(
            timeout=30.0,
            headers={"User-Agent": "PolymarketTracker/1.0", "Accept": "application/json"},
            follow_redirects=True,
        )

    # ─── Leaderboard ─────────────────────────────────────────────────────────

    async def get_leaderboard(self, window: str = "all", limit: int = 100, offset: int = 0) -> List[Dict]:
        """
        Scrape the public Polymarket leaderboard page.
        This is the only reliable public source of real P&L ranked wallets.
        """
        window_map = {"all": "all", "1w": "weekly", "7d": "weekly",
                      "1m": "monthly", "30d": "monthly", "1d": "today",
                      "daily": "today", "today": "today",
                      "weekly": "weekly", "monthly": "monthly"}
        period = window_map.get(window, "monthly")

        urls = [
            f"https://polymarket.com/leaderboard/overall/{period}/profit",
            "https://polymarket.com/leaderboard/overall/monthly/profit",
            "https://polymarket.com/leaderboard/overall/all/profit",
        ]

        for url in urls:
            try:
                resp = await self.client.get(url, headers=SCRAPE_HEADERS)
                logger.info(f"Leaderboard scrape {url}: HTTP {resp.status_code}")
                if resp.status_code == 200:
                    wallets = _parse_leaderboard_html(resp.text)
                    if wallets:
                        logger.info(f"Leaderboard: {len(wallets)} wallets parsed")
                        return wallets[:limit]
            except Exception as e:
                logger.warning(f"Leaderboard scrape error: {e}")

        logger.warning("All leaderboard scrape attempts failed")
        return []

    # ─── Wallet Data ──────────────────────────────────────────────────────────

    async def get_wallet_profit(self, address: str, window: str = "all") -> Optional[Dict]:
        try:
            resp = await self.client.get(f"{DATA_BASE}/profit",
                                         params={"user": address, "window": window})
            if resp.status_code == 200:
                return resp.json()
        except Exception as e:
            logger.warning(f"Profit ({address[:8]}...) error: {e}")
        return None

    async def get_wallet_positions(self, address: str) -> List[Dict]:
        for url, params in [
            (f"{DATA_BASE}/positions",  {"user": address, "sizeThreshold": "0.01"}),
            (f"{GAMMA_BASE}/positions", {"user": address}),
        ]:
            try:
                resp = await self.client.get(url, params=params)
                if resp.status_code == 200:
                    data = resp.json()
                    rows = data if isinstance(data, list) else data.get("data", [])
                    if rows:
                        return rows
            except Exception as e:
                logger.warning(f"Positions error ({url}): {e}")
        return []

    async def get_wallet_activity(self, address: str, limit: int = 50) -> List[Dict]:
        for url, params in [
            (f"{DATA_BASE}/activity", {"user": address, "limit": limit}),
            (f"{DATA_BASE}/trades",   {"user": address, "limit": limit}),
            (f"{CLOB_BASE}/trades",   {"maker_address": address, "limit": limit}),
        ]:
            try:
                resp = await self.client.get(url, params=params)
                if resp.status_code == 200:
                    data = resp.json()
                    rows = data if isinstance(data, list) else data.get("data", [])
                    if rows:
                        return rows
            except Exception as e:
                logger.warning(f"Activity error ({url}): {e}")
        return []

    # ─── Markets ──────────────────────────────────────────────────────────────

    async def get_gamma_markets(self, limit: int = 100, offset: int = 0) -> List[Dict]:
        try:
            resp = await self.client.get(
                f"{GAMMA_BASE}/markets",
                params={"limit": limit, "offset": offset, "active": "true",
                        "closed": "false", "order": "volumeNum", "ascending": "false"},
            )
            if resp.status_code == 200:
                data = resp.json()
                return data if isinstance(data, list) else data.get("data", [])
        except Exception as e:
            logger.warning(f"Gamma markets error: {e}")
        return []

    async def get_market_price(self, token_id: str) -> Optional[float]:
        try:
            resp = await self.client.get(f"{CLOB_BASE}/midpoint",
                                         params={"token_id": token_id})
            if resp.status_code == 200:
                return float(resp.json().get("mid", 0.5))
        except Exception as e:
            logger.debug(f"Price fetch error {token_id}: {e}")
        return None

    async def close(self):
        await self.client.aclose()


# ─── HTML Parser (module-level) ───────────────────────────────────────────────

def _parse_leaderboard_html(html: str) -> List[Dict]:
    """
    Extract wallet addresses, usernames, profit, and volume from
    the Polymarket leaderboard HTML page.

    The page contains entries like:
      /profile/0xABC...  -> username -> +$1,234,567 -> $6,789,000
    """
    results = []
    seen    = set()

    # All wallet addresses in page order
    addr_re   = re.compile(r'/profile/(0x[a-fA-F0-9]{40})', re.IGNORECASE)
    # Signed profit values e.g. +$1,234,567 or -$45,678
    profit_re = re.compile(r'([+\-])\$([0-9,]+(?:\.[0-9]+)?)')
    # Username: text between > and < near a profile link (not starting with 0x)
    name_re   = re.compile(
        r'/profile/0x[a-fA-F0-9]{40}[^"]*"[^>]*>\s*([^<\n]{2,50}?)\s*<'
    )

    addresses = addr_re.findall(html)
    names_raw = name_re.findall(html)
    profits   = profit_re.findall(html)  # list of (sign, digits)

    # Clean names — skip ones that look like addresses or image alts
    names_clean = []
    for n in names_raw:
        n = n.strip()
        if n.startswith("0x") or len(n) > 50 or not n:
            n = ""
        names_clean.append(n)

    for i, addr in enumerate(addresses):
        addr_lower = addr.lower()
        if addr_lower in seen:
            continue
        seen.add(addr_lower)

        name       = names_clean[i] if i < len(names_clean) else ""
        profit_val = 0.0

        if i < len(profits):
            sign, digits = profits[i]
            try:
                profit_val = float(digits.replace(",", ""))
                if sign == "-":
                    profit_val = -profit_val
            except Exception:
                pass

        results.append({
            "proxyWallet":  addr_lower,
            "address":      addr_lower,
            "name":         name,
            "profit":       profit_val,
            "profit_all":   profit_val,
            "roi":          0.0,
            "win_rate":     0.0,
            "trades_count": 0,
            "volume":       0.0,
        })

    return results