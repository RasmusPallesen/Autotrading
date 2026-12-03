"""
Storage layer: PostgreSQL-backed trade log with SQLite fallback for local dev.
Set DATABASE_URL env var to use PostgreSQL, otherwise falls back to SQLite.
"""

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)

DB_PATH = Path(__file__).parent.parent / "logs" / "trades.db"


def _is_postgres(url: str) -> bool:
    return url.startswith("postgresql") or url.startswith("postgres")


class TradeStore:
    """
    Persists trade decisions and executions.
    Uses PostgreSQL if DATABASE_URL is set, otherwise SQLite.
    """

    def __init__(self):
        # Read at runtime not import time
        database_url = os.getenv("DATABASE_URL", "")
        if _is_postgres(database_url):
            self._setup_postgres(database_url)
        else:
            self._setup_sqlite()

    def _setup_postgres(self, url: str = ""):
        try:
            import psycopg2
            from urllib.parse import urlparse, unquote
            if not url:
                url = os.getenv("DATABASE_URL", "")
            url = url.replace("postgres://", "postgresql://", 1)
            parsed = urlparse(url)
            self.conn = psycopg2.connect(
                host=parsed.hostname,
                port=parsed.port or 5432,
                dbname=parsed.path.lstrip("/"),
                user=parsed.username,
                password=unquote(parsed.password or ""),
                sslmode="require",
                connect_timeout=10,
                keepalives=1,
                keepalives_idle=60,
                keepalives_interval=10,
                keepalives_count=5,
            )
            self.conn.autocommit = True
            self._backend = "postgres"
            self._create_tables_postgres()
            logger.info("TradeStore connected to PostgreSQL")
        except ImportError:
            raise ImportError("Install psycopg2: pip install psycopg2-binary")

    def _setup_sqlite(self):
        import sqlite3
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
        self._backend = "sqlite"
        self._create_tables_sqlite()
        logger.info("TradeStore opened at %s", DB_PATH)

    def _create_tables_postgres(self):
        with self.conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS decisions (
                    id SERIAL PRIMARY KEY,
                    ts TIMESTAMPTZ NOT NULL,
                    symbol TEXT NOT NULL,
                    action TEXT NOT NULL,
                    confidence REAL,
                    rationale TEXT,
                    urgency TEXT,
                    approved INTEGER,
                    approval_reason TEXT,
                    notional REAL
                );
                CREATE TABLE IF NOT EXISTS executions (
                    id SERIAL PRIMARY KEY,
                    ts TIMESTAMPTZ NOT NULL,
                    order_id TEXT,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    notional REAL,
                    qty REAL,
                    stop_loss REAL,
                    take_profit REAL,
                    extra_json TEXT
                );
                CREATE TABLE IF NOT EXISTS api_usage (
                    id                    SERIAL PRIMARY KEY,
                    ts                    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    agent                 TEXT NOT NULL,
                    model                 TEXT NOT NULL,
                    input_tokens          INTEGER DEFAULT 0,
                    output_tokens         INTEGER DEFAULT 0,
                    cache_creation_tokens INTEGER DEFAULT 0,
                    cache_read_tokens     INTEGER DEFAULT 0,
                    cost_usd              REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS api_usage_ts ON api_usage(ts);
                CREATE TABLE IF NOT EXISTS symbol_locks (
                    symbol      TEXT PRIMARY KEY,
                    locked_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
            """)

    def _create_tables_sqlite(self):
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                symbol TEXT NOT NULL,
                action TEXT NOT NULL,
                confidence REAL,
                rationale TEXT,
                urgency TEXT,
                approved INTEGER,
                approval_reason TEXT,
                notional REAL
            );
            CREATE TABLE IF NOT EXISTS executions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                order_id TEXT,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                notional REAL,
                qty REAL,
                stop_loss REAL,
                take_profit REAL,
                extra_json TEXT
            );
            CREATE TABLE IF NOT EXISTS api_usage (
                id                    INTEGER PRIMARY KEY AUTOINCREMENT,
                ts                    TEXT NOT NULL DEFAULT (datetime('now')),
                agent                 TEXT NOT NULL,
                model                 TEXT NOT NULL,
                input_tokens          INTEGER DEFAULT 0,
                output_tokens         INTEGER DEFAULT 0,
                cache_creation_tokens INTEGER DEFAULT 0,
                cache_read_tokens     INTEGER DEFAULT 0,
                cost_usd              REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS api_usage_ts ON api_usage(ts);
            CREATE TABLE IF NOT EXISTS symbol_locks (
                symbol      TEXT PRIMARY KEY,
                locked_at   TEXT NOT NULL DEFAULT (datetime('now'))
            );
        """)
        self.conn.commit()

    def log_decision(self, symbol, action, confidence, rationale, urgency,
                     approved, approval_reason, notional):
        ts = datetime.now(timezone.utc).isoformat()
        params = (ts, symbol, action, confidence, rationale, urgency,
                  int(approved), approval_reason, notional)
        sql = """INSERT INTO decisions
                 (ts, symbol, action, confidence, rationale, urgency,
                  approved, approval_reason, notional)
                 VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)"""
        self._execute(sql, params)

    def log_execution(self, order_id, symbol, side, notional=None, qty=None,
                      stop_loss=None, take_profit=None, extra=None):
        ts = datetime.now(timezone.utc).isoformat()
        params = (ts, order_id, symbol, side, notional, qty, stop_loss,
                  take_profit, json.dumps(extra) if extra else None)
        sql = """INSERT INTO executions
                 (ts, order_id, symbol, side, notional, qty,
                  stop_loss, take_profit, extra_json)
                 VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)"""
        self._execute(sql, params)

    # USD per token. Haiku 4.5: $1 in / $5 out; Sonnet: $3 in / $15 out;
    # cache write = 1.25x input, cache read = 0.1x input.
    _PRICING = {
        "claude-haiku-4-5-20251001": {
            "input":       1.00 / 1_000_000,
            "output":      5.00 / 1_000_000,
            "cache_write": 1.25 / 1_000_000,
            "cache_read":  0.10 / 1_000_000,
        },
        "claude-sonnet-4-6": {
            "input":       3.00 / 1_000_000,
            "output":     15.00 / 1_000_000,
            "cache_write": 3.75 / 1_000_000,
            "cache_read":  0.30 / 1_000_000,
        },
        # Add new models here as needed
    }

    def log_api_usage(self, agent: str, model: str, usage) -> None:
        """
        Log token usage from an Anthropic API response.usage object (or an
        equivalent object for subscription/CLI calls).

        Subscription calls arrive with model "sub:<model>": tokens are kept for
        volume tracking but cost_usd is 0 — there is no per-token charge.
        """
        is_sub = model.startswith("sub:")
        p = self._PRICING.get(model, self._PRICING["claude-haiku-4-5-20251001"])
        inp = getattr(usage, "input_tokens", 0) or 0
        out = getattr(usage, "output_tokens", 0) or 0
        cw  = getattr(usage, "cache_creation_input_tokens", 0) or 0
        cr  = getattr(usage, "cache_read_input_tokens", 0) or 0
        cost = 0.0 if is_sub else (
            inp * p["input"] + out * p["output"] + cw * p["cache_write"] + cr * p["cache_read"]
        )
        self._execute(
            "INSERT INTO api_usage (agent, model, input_tokens, output_tokens, "
            "cache_creation_tokens, cache_read_tokens, cost_usd) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (agent, model, inp, out, cw, cr, cost),
        )

    def lock_symbol(self, symbol: str) -> None:
        self._execute(
            "INSERT INTO symbol_locks (symbol) VALUES (%s) ON CONFLICT (symbol) DO NOTHING",
            (symbol,),
        )

    def unlock_symbol(self, symbol: str) -> None:
        self._execute("DELETE FROM symbol_locks WHERE symbol = %s", (symbol,))

    def get_latest_stops(self, symbols) -> dict:
        """
        Return {symbol: {"stop_loss": float|None, "take_profit": float|None}}
        from the most recent BUY execution for each symbol. Used by the
        software stop-monitor to protect positions (especially extended-hours
        entries that cannot carry a broker bracket).
        """
        out = {}
        for sym in symbols:
            rows = self._fetchall(
                "SELECT stop_loss, take_profit FROM executions "
                "WHERE symbol = %s AND side = 'BUY' ORDER BY id DESC LIMIT 1",
                (sym,),
            )
            if rows:
                r = rows[0]
                sl = r.get("stop_loss")
                tp = r.get("take_profit")
                out[sym] = {
                    "stop_loss": float(sl) if sl is not None else None,
                    "take_profit": float(tp) if tp is not None else None,
                }
        return out

    def get_locked_symbols(self) -> set:
        rows = self._fetchall("SELECT symbol FROM symbol_locks", ())
        return {r["symbol"] for r in rows}

    def _reconnect(self):
        try:
            self.conn.close()
        except Exception:
            pass
        if self._backend == "postgres":
            self._setup_postgres()
        else:
            self._setup_sqlite()
        logger.info("TradeStore reconnected to %s", self._backend)

    def _execute(self, sql: str, params: tuple):
        for attempt in range(2):
            try:
                if self._backend == "postgres":
                    with self.conn.cursor() as cur:
                        cur.execute(sql, params)
                else:
                    self.conn.execute(sql.replace("%s", "?"), params)
                    self.conn.commit()
                return
            except Exception as e:
                if attempt == 0 and "closed" in str(e).lower():
                    logger.warning("TradeStore: connection closed — reconnecting")
                    self._reconnect()
                    continue
                logger.error("DB write error: %s", e)
                return

    def recent_decisions(self, limit: int = 200) -> List[dict]:
        return self._fetchall(
            "SELECT * FROM decisions ORDER BY id DESC LIMIT %s", (limit,))

    def recent_executions(self, limit: int = 100) -> List[dict]:
        return self._fetchall(
            "SELECT * FROM executions ORDER BY id DESC LIMIT %s", (limit,))

    def get_symbol_history(self, symbol: str, held: bool = False) -> dict:
        """
        Memory for the decision model: the last few decisions on this symbol and, for a held
        position, when it was entered and why. Each model call is otherwise stateless, so the
        same symbol could flip BUY/SELL between loops with no sense of how long it was held.
        """
        out = {"recent": [], "entry_ts": None, "entry_rationale": None, "entry_confidence": None}
        try:
            rows = self._fetchall(
                "SELECT ts, action, confidence, approved FROM decisions "
                "WHERE symbol = %s ORDER BY id DESC LIMIT 4", (symbol,))
            out["recent"] = [dict(r) for r in rows]
            if held:
                rows = self._fetchall(
                    "SELECT ts FROM executions WHERE symbol = %s AND side = 'BUY' AND id > "
                    "COALESCE((SELECT MAX(id) FROM executions WHERE symbol = %s AND side = 'SELL'), 0) "
                    "ORDER BY id ASC LIMIT 1", (symbol, symbol))
                if rows:
                    out["entry_ts"] = rows[0].get("ts")
                rows = self._fetchall(
                    "SELECT rationale, confidence FROM decisions "
                    "WHERE symbol = %s AND action = 'BUY' AND approved = 1 ORDER BY id DESC LIMIT 1", (symbol,))
                if rows:
                    out["entry_rationale"] = rows[0].get("rationale")
                    out["entry_confidence"] = rows[0].get("confidence")
        except Exception as e:
            logger.debug("get_symbol_history(%s) failed: %s", symbol, e)
        return out

    def bought_today(self, symbol: str) -> bool:
        """Return True if a BUY for this symbol was logged today (UTC). Used to avoid PDT violations."""
        today = datetime.now(timezone.utc).date().isoformat()
        rows = self._fetchall(
            "SELECT 1 FROM executions WHERE symbol = %s AND side = 'BUY' AND DATE(ts) = %s LIMIT 1",
            (symbol, today),
        )
        return len(rows) > 0

    def _fetchall(self, sql: str, params: tuple) -> List[dict]:
        for attempt in range(2):
            try:
                if self._backend == "postgres":
                    import psycopg2.extras
                    with self.conn.cursor(
                        cursor_factory=psycopg2.extras.RealDictCursor
                    ) as cur:
                        cur.execute(sql, params)
                        return [dict(r) for r in cur.fetchall()]
                else:
                    sql_lite = sql.replace("%s", "?")
                    cur = self.conn.execute(sql_lite, params)
                    cols = [d[0] for d in cur.description]
                    return [dict(zip(cols, row)) for row in cur.fetchall()]
            except Exception as e:
                if attempt == 0 and "closed" in str(e).lower():
                    logger.warning("TradeStore: connection closed — reconnecting for read")
                    self._reconnect()
                    continue
                logger.error("DB read error: %s", e)
                return []
        return []

    def close(self):
        self.conn.close()
