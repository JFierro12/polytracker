import aiosqlite
import logging

logger = logging.getLogger(__name__)
DB_PATH = "polymarket.db"

CREATE_TABLES = """
CREATE TABLE IF NOT EXISTS wallets (
    address TEXT PRIMARY KEY,
    label TEXT DEFAULT '',
    tagged INTEGER DEFAULT 0,
    first_seen TEXT,
    last_updated TEXT
);

CREATE TABLE IF NOT EXISTS wallet_stats (
    address TEXT PRIMARY KEY,
    profit_1d REAL DEFAULT 0,
    profit_7d REAL DEFAULT 0,
    profit_30d REAL DEFAULT 0,
    profit_all REAL DEFAULT 0,
    roi REAL DEFAULT 0,
    win_rate REAL DEFAULT 0,
    trades_count INTEGER DEFAULT 0,
    volume REAL DEFAULT 0,
    grade TEXT DEFAULT 'NEW',
    grade_score INTEGER DEFAULT 0,
    clv_score REAL DEFAULT 0,
    timing_label TEXT DEFAULT 'unknown',
    top_category TEXT DEFAULT 'general',
    fade_candidate INTEGER DEFAULT 0,
    last_updated TEXT,
    FOREIGN KEY (address) REFERENCES wallets(address)
);

CREATE TABLE IF NOT EXISTS trades (
    id TEXT PRIMARY KEY,
    wallet TEXT,
    market_id TEXT,
    market_question TEXT,
    outcome TEXT,
    price REAL DEFAULT 0,
    size REAL DEFAULT 0,
    amount REAL DEFAULT 0,
    side TEXT DEFAULT 'BUY',
    timestamp TEXT,
    type TEXT DEFAULT 'BUY',
    category TEXT DEFAULT 'general'
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    wallet TEXT,
    wallet_label TEXT DEFAULT '',
    market_id TEXT,
    market_question TEXT,
    outcome TEXT,
    price REAL DEFAULT 0,
    size REAL DEFAULT 0,
    side TEXT DEFAULT 'BUY',
    timestamp TEXT,
    seen INTEGER DEFAULT 0,
    alert_type TEXT DEFAULT 'normal',
    grade TEXT DEFAULT 'NEW',
    category TEXT DEFAULT 'general',
    plain_english TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS smart_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    market_id TEXT,
    market_question TEXT,
    outcome TEXT,
    wallet_count INTEGER DEFAULT 0,
    wallets TEXT DEFAULT '',
    total_size REAL DEFAULT 0,
    timestamp TEXT,
    seen INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS markets (
    id TEXT PRIMARY KEY,
    question TEXT,
    condition_id TEXT,
    volume REAL DEFAULT 0,
    liquidity REAL DEFAULT 0,
    yes_price REAL DEFAULT 0.5,
    no_price REAL DEFAULT 0.5,
    end_date TEXT,
    status TEXT DEFAULT 'active',
    category TEXT DEFAULT 'general',
    last_updated TEXT
);

CREATE INDEX IF NOT EXISTS idx_trades_wallet ON trades(wallet);
CREATE INDEX IF NOT EXISTS idx_trades_timestamp ON trades(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_trades_category ON trades(category);
CREATE INDEX IF NOT EXISTS idx_alerts_timestamp ON alerts(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_alerts_seen ON alerts(seen);
CREATE INDEX IF NOT EXISTS idx_wallets_tagged ON wallets(tagged);
CREATE INDEX IF NOT EXISTS idx_stats_grade ON wallet_stats(grade);
CREATE INDEX IF NOT EXISTS idx_stats_fade ON wallet_stats(fade_candidate);
"""

# New columns added to existing tables (safe to run on existing DBs)
MIGRATIONS = [
    "ALTER TABLE wallet_stats ADD COLUMN grade TEXT DEFAULT 'NEW'",
    "ALTER TABLE wallet_stats ADD COLUMN grade_score INTEGER DEFAULT 0",
    "ALTER TABLE wallet_stats ADD COLUMN clv_score REAL DEFAULT 0",
    "ALTER TABLE wallet_stats ADD COLUMN timing_label TEXT DEFAULT 'unknown'",
    "ALTER TABLE wallet_stats ADD COLUMN top_category TEXT DEFAULT 'general'",
    "ALTER TABLE wallet_stats ADD COLUMN fade_candidate INTEGER DEFAULT 0",
    "ALTER TABLE trades ADD COLUMN category TEXT DEFAULT 'general'",
    "ALTER TABLE alerts ADD COLUMN wallet_label TEXT DEFAULT ''",
    "ALTER TABLE alerts ADD COLUMN alert_type TEXT DEFAULT 'normal'",
    "ALTER TABLE alerts ADD COLUMN grade TEXT DEFAULT 'NEW'",
    "ALTER TABLE alerts ADD COLUMN category TEXT DEFAULT 'general'",
    "ALTER TABLE alerts ADD COLUMN plain_english TEXT DEFAULT ''",
]


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(CREATE_TABLES)
        # Run migrations safely (ignore if column already exists)
        for sql in MIGRATIONS:
            try:
                await db.execute(sql)
            except Exception:
                pass
        await db.commit()
    logger.info("Database initialized")