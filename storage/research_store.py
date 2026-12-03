"""
Research signal store.
Persists research agent findings so the trading agent can consume them.
"""

import json
import logging
import os
import sqlite3
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)

DB_PATH = Path(__file__).parent.parent / "logs" / "trades.db"
DATABASE_URL = os.getenv("DATABASE_URL", "")


def _is_postgres() -> bool:
    return DATABASE_URL.startswith("postgresql") or DATABASE_URL.startswith("postgres")


def keeps_existing_signal(old_sentiment, old_conviction, new_sentiment, new_conviction) -> bool:
    """Precedence for mechanical writers: never replace a bearish signal with a non-bearish one,
    and never replace a signal with a weaker (or equal) one."""
    old_s = (old_sentiment or "").upper()
    new_s = (new_sentiment or "").upper()
    if old_s == "BEARISH" and new_s != "BEARISH":
        return True
    try:
        return float(old_conviction or 0) >= float(new_conviction or 0)
    except (TypeError, ValueError):
        return False


class ResearchStore:
    """
    Stores and retrieves research signals.
    Uses the same backend (PostgreSQL or SQLite) as TradeStore.
    """

    def __init__(self):
        if _is_postgres():
            self._setup_postgres()
        else:
            self._setup_sqlite()
        self._create_table()
        self._has_signal_type = self._check_signal_type_column()
        self._ensure_catalyst_column()
        self._has_catalyst_type = self._column_exists("catalyst_type")
        self._has_politician_table = self._create_politician_table()

    def _setup_postgres(self):
        import psycopg2
        from urllib.parse import urlparse, unquote
        url = DATABASE_URL.replace("postgres://", "postgresql://", 1)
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
        # Prevent runaway queries from blocking the research loop indefinitely
        with self.conn.cursor() as cur:
            cur.execute("SET statement_timeout = '30s'")
        self._backend = "postgres"
        logger.info("ResearchStore connected to PostgreSQL")

    def _setup_sqlite(self):
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
        self._backend = "sqlite"
        logger.info("ResearchStore opened SQLite at %s", DB_PATH)

    def _create_table(self):
        sql = """
            CREATE TABLE IF NOT EXISTS research_signals (
                id {serial} PRIMARY KEY,
                ts {tz} NOT NULL,
                symbol TEXT NOT NULL,
                sentiment TEXT NOT NULL,
                conviction REAL NOT NULL,
                recommended_action TEXT NOT NULL,
                summary TEXT,
                key_points TEXT,
                risk_factors TEXT,
                sources_used INTEGER,
                expires_at {tz} NOT NULL,
                signal_type TEXT DEFAULT 'FUNDAMENTAL',
                catalyst_type TEXT
            )
        """.format(
            serial="SERIAL" if self._backend == "postgres" else "INTEGER AUTOINCREMENT",
            tz="TIMESTAMPTZ" if self._backend == "postgres" else "TEXT",
        )
        if self._backend == "sqlite":
            sql = sql.replace("INTEGER AUTOINCREMENT", "INTEGER")
            self.conn.execute(sql)
            self.conn.commit()
        else:
            with self.conn.cursor() as cur:
                cur.execute(sql)

    def _check_signal_type_column(self) -> bool:
        """
        Check whether signal_type column exists in the live table.
        The app user may not have ALTER TABLE privilege, so we never attempt
        DDL here — we just adapt the INSERT shape to what's actually there.
        """
        try:
            if self._backend == "postgres":
                with self.conn.cursor() as cur:
                    cur.execute(
                        "SELECT 1 FROM information_schema.columns "
                        "WHERE table_name = 'research_signals' "
                        "AND column_name = 'signal_type'"
                    )
                    exists = cur.fetchone() is not None
            else:
                cur = self.conn.execute("PRAGMA table_info(research_signals)")
                cols = [row[1] for row in cur.fetchall()]
                exists = "signal_type" in cols

            if not exists:
                logger.critical(
                    "ResearchStore: signal_type column missing — signals will be written "
                    "without it. To fix permanently, drop and recreate the table:\n"
                    "  DROP TABLE research_signals;\n"
                    "Then restart the service. All signals will be repopulated within "
                    "one research cycle."
                )
            return exists
        except Exception as e:
            logger.warning("ResearchStore: could not check signal_type column: %s", e)
            return False

    def _ensure_catalyst_column(self):
        """
        Best-effort add of the catalyst_type column to an existing table.
        CREATE TABLE IF NOT EXISTS won't add a column to a table that already
        exists (the live case), so attempt a non-destructive ALTER. If the app
        user lacks ALTER privilege it fails harmlessly and the trader falls back
        to conviction-only news admission until the column is added manually.
        """
        if self._column_exists("catalyst_type"):
            return
        try:
            if self._backend == "postgres":
                with self.conn.cursor() as cur:
                    cur.execute(
                        "ALTER TABLE research_signals "
                        "ADD COLUMN IF NOT EXISTS catalyst_type TEXT"
                    )
            else:
                self.conn.execute(
                    "ALTER TABLE research_signals ADD COLUMN catalyst_type TEXT"
                )
                self.conn.commit()
            logger.info("ResearchStore: added catalyst_type column")
        except Exception as e:
            logger.warning(
                "ResearchStore: could not add catalyst_type column (%s); "
                "news catalyst gating falls back to conviction-only until added.", e,
            )

    def _column_exists(self, column: str) -> bool:
        """Generic check for whether a column exists on research_signals (no DDL)."""
        try:
            if self._backend == "postgres":
                with self.conn.cursor() as cur:
                    cur.execute(
                        "SELECT 1 FROM information_schema.columns "
                        "WHERE table_name = 'research_signals' AND column_name = %s",
                        (column,),
                    )
                    return cur.fetchone() is not None
            else:
                cur = self.conn.execute("PRAGMA table_info(research_signals)")
                return column in [row[1] for row in cur.fetchall()]
        except Exception as e:
            logger.warning("ResearchStore: could not check %s column: %s", column, e)
            return False

    def write_signal(
        self,
        symbol: str,
        sentiment: str,
        conviction: float,
        recommended_action: str,
        summary: str,
        key_points: List[str],
        risk_factors: List[str],
        sources_used: int,
        ttl_hours: int = 4,
        signal_type: str = "FUNDAMENTAL",
        catalyst_type: str = None,
        protect_existing: bool = False,
    ) -> bool:
        """
        Write a research signal, replacing any existing signal for this symbol.

        With protect_existing=True (used by the mechanical technical/momentum/keyword writers) an
        active signal is kept when it is bearish and the new one is not, or when it is at least as
        convincing. Without this a 3-minute technical blip deleted a fresh news or fundamental
        signal, including the SELL reason for a held position. Returns False when skipped.
        """
        if protect_existing:
            existing = self.get_signal(symbol)
            if existing and keeps_existing_signal(
                existing.get("sentiment"), existing.get("conviction"), sentiment, conviction
            ):
                logger.info(
                    "Signal for %s kept: active %s %.0f%% [%s] outranks new %s %.0f%% [%s]",
                    symbol, existing.get("sentiment"), float(existing.get("conviction") or 0) * 100,
                    existing.get("signal_type"), sentiment, conviction * 100, signal_type,
                )
                return False
        now = datetime.now(timezone.utc)
        expires = now + timedelta(hours=ttl_hours)

        self._execute("DELETE FROM research_signals WHERE symbol = %s", (symbol,))

        # Build the INSERT dynamically so it adapts to whichever optional
        # columns actually exist in the live table (no ALTER TABLE required).
        cols = [
            "ts", "symbol", "sentiment", "conviction", "recommended_action",
            "summary", "key_points", "risk_factors", "sources_used", "expires_at",
        ]
        vals = [
            now.isoformat(), symbol, sentiment, conviction, recommended_action,
            summary, json.dumps(key_points), json.dumps(risk_factors),
            sources_used, expires.isoformat(),
        ]
        if self._has_signal_type:
            cols.append("signal_type")
            vals.append(signal_type)
        if self._has_catalyst_type:
            cols.append("catalyst_type")
            # Only news signals have a catalyst. Everything else stays NULL (= not a news signal),
            # so the catalyst gate never mistakes a research/technical signal for watch-only news.
            vals.append(catalyst_type)

        placeholders = ",".join(["%s"] * len(vals))
        sql = f"INSERT INTO research_signals ({', '.join(cols)}) VALUES ({placeholders})"
        self._execute(sql, tuple(vals))
        logger.info(
            "Research signal written for %s: %s %.0f%% [%s]",
            symbol, sentiment, conviction * 100, signal_type,
        )
        return True

    def get_signal(self, symbol: str) -> Optional[dict]:
        """Get the most recent non-expired signal for a symbol."""
        now = datetime.now(timezone.utc).isoformat()
        sql = """
            SELECT * FROM research_signals
            WHERE symbol = %s AND expires_at > %s
            ORDER BY ts DESC LIMIT 1
        """
        rows = self._fetchall(sql, (symbol, now))
        if not rows:
            return None
        row = rows[0]
        row["key_points"] = json.loads(row.get("key_points") or "[]")
        row["risk_factors"] = json.loads(row.get("risk_factors") or "[]")
        return row

    def get_all_active(self) -> List[dict]:
        """Get all non-expired signals."""
        now = datetime.now(timezone.utc).isoformat()
        sql = "SELECT * FROM research_signals WHERE expires_at > %s ORDER BY conviction DESC"
        rows = self._fetchall(sql, (now,))
        for row in rows:
            row["key_points"] = json.loads(row.get("key_points") or "[]")
            row["risk_factors"] = json.loads(row.get("risk_factors") or "[]")
        return rows

    def get_signals_since(self, since: datetime) -> List[dict]:
        """Return non-expired signals written at or after `since`."""
        now = datetime.now(timezone.utc).isoformat()
        since_iso = since.isoformat()
        extra = ", catalyst_type" if self._has_catalyst_type else ""
        sql = (
            f"SELECT symbol, sentiment, conviction, recommended_action, signal_type{extra} "
            "FROM research_signals WHERE ts >= %s AND expires_at > %s "
            "ORDER BY conviction DESC"
        )
        return self._fetchall(sql, (since_iso, now))

    # ── Politician (STOCK Act) trades ─────────────────────────────────────────
    # Kept in their own table on purpose: write_signal() deletes every other
    # signal for a symbol, so storing these as research_signals would overwrite
    # news/fundamental signals. This data is a slow, supplementary signal only.

    def _table_exists(self, table: str) -> bool:
        try:
            if self._backend == "postgres":
                with self.conn.cursor() as cur:
                    cur.execute(
                        "SELECT 1 FROM information_schema.tables WHERE table_name = %s",
                        (table,),
                    )
                    return cur.fetchone() is not None
            cur = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            )
            return cur.fetchone() is not None
        except Exception as e:
            logger.warning("ResearchStore: could not check table %s: %s", table, e)
            return False

    def _create_politician_table(self) -> bool:
        """Create politician_trades if possible. Returns whether the table exists."""
        serial = "SERIAL" if self._backend == "postgres" else "INTEGER"
        self._execute(
            f"""
            CREATE TABLE IF NOT EXISTS politician_trades (
                id {serial} PRIMARY KEY,
                ingested_at TEXT NOT NULL,
                politician TEXT NOT NULL,
                chamber TEXT,
                ticker TEXT NOT NULL,
                side TEXT NOT NULL,
                amount_min INTEGER NOT NULL,
                amount_max INTEGER,
                trade_date TEXT NOT NULL,
                disclosure_date TEXT NOT NULL,
                disclosure_est INTEGER DEFAULT 0,
                weight REAL DEFAULT 1.0,
                source TEXT
            )
            """,
            (),
        )
        self._execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_politician_trades "
            "ON politician_trades (politician, ticker, trade_date, side, amount_min)",
            (),
        )
        return self._table_exists("politician_trades")

    def write_politician_trades(self, trades: List[dict]) -> int:
        """
        Store politician trades (dicts from CongressTrade.to_dict()), skipping
        duplicates. Also prunes rows disclosed more than 90 days ago.
        Returns the number of NEW rows actually inserted.
        """
        if not self._has_politician_table or not trades:
            return 0
        count_sql = "SELECT COUNT(*) AS n FROM politician_trades"
        before_rows = self._fetchall(count_sql, ())
        before = int(before_rows[0]["n"]) if before_rows else 0

        now = datetime.now(timezone.utc).isoformat()
        sql = (
            "INSERT INTO politician_trades "
            "(ingested_at, politician, chamber, ticker, side, amount_min, amount_max, "
            " trade_date, disclosure_date, disclosure_est, weight, source) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING"
        )
        for t in trades:
            self._execute(sql, (
                now, t["politician"], t.get("chamber"), t["ticker"], t["side"],
                int(t["amount_min"]), int(t.get("amount_max") or t["amount_min"]),
                t["trade_date"], t["disclosure_date"],
                1 if t.get("disclosure_est") else 0,
                float(t.get("weight", 1.0)), t.get("source", ""),
            ))

        cutoff = (datetime.now(timezone.utc).date() - timedelta(days=90)).isoformat()
        self._execute("DELETE FROM politician_trades WHERE disclosure_date < %s", (cutoff,))

        after_rows = self._fetchall(count_sql, ())
        after = int(after_rows[0]["n"]) if after_rows else before
        return max(0, after - before)

    def get_politician_activity(self, days: int = 30) -> dict:
        """
        Aggregate trades disclosed in the last `days` days, per ticker:
            {ticker: {"buyers", "sellers", "weighted_buyers", "buy_amount",
                      "sell_amount", "last_disclosure", "max_lag_days",
                      "buyer_names", "net_buy"}}
        Amounts use the midpoint of each disclosed range. Returns {} if the
        table is unavailable.
        """
        if not self._has_politician_table:
            return {}
        cutoff = (datetime.now(timezone.utc).date() - timedelta(days=days)).isoformat()
        rows = self._fetchall(
            "SELECT politician, ticker, side, amount_min, amount_max, trade_date, "
            "disclosure_date, disclosure_est, weight "
            "FROM politician_trades WHERE disclosure_date >= %s",
            (cutoff,),
        )
        acc: dict = {}
        for r in rows:
            a = acc.setdefault(r["ticker"], {
                "_buyers": {}, "_sellers": set(), "buy_amount": 0, "sell_amount": 0,
                "last_disclosure": "", "max_lag_days": 0,
            })
            mid = ((r.get("amount_min") or 0) + (r.get("amount_max") or r.get("amount_min") or 0)) / 2
            if r["side"] == "buy":
                a["_buyers"][r["politician"]] = max(
                    a["_buyers"].get(r["politician"], 0.0), float(r.get("weight") or 1.0)
                )
                a["buy_amount"] += mid
            else:
                a["_sellers"].add(r["politician"])
                a["sell_amount"] += mid
            a["last_disclosure"] = max(a["last_disclosure"], r["disclosure_date"])
            if not r.get("disclosure_est"):
                try:
                    lag = (
                        datetime.fromisoformat(r["disclosure_date"]).date()
                        - datetime.fromisoformat(r["trade_date"]).date()
                    ).days
                    a["max_lag_days"] = max(a["max_lag_days"], lag)
                except Exception:
                    pass

        out = {}
        for ticker, a in acc.items():
            buyers = a["_buyers"]
            out[ticker] = {
                "buyers": len(buyers),
                "sellers": len(a["_sellers"]),
                "weighted_buyers": round(sum(buyers.values()), 3),
                "buy_amount": int(a["buy_amount"]),
                "sell_amount": int(a["sell_amount"]),
                "last_disclosure": a["last_disclosure"],
                "max_lag_days": a["max_lag_days"],
                "buyer_names": sorted(buyers)[:5],
                "net_buy": len(buyers) > len(a["_sellers"]),
            }
        return out

    def _reconnect(self):
        try:
            self.conn.close()
        except Exception:
            pass
        if self._backend == "postgres":
            self._setup_postgres()
        else:
            self._setup_sqlite()
        logger.info("ResearchStore reconnected to %s", self._backend)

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
                    logger.warning("ResearchStore: connection closed — reconnecting")
                    self._reconnect()
                    continue
                logger.error("ResearchStore write error: %s", e)
                return

    def _fetchall(self, sql: str, params: tuple) -> List[dict]:
        for attempt in range(2):
            try:
                if self._backend == "postgres":
                    import psycopg2.extras
                    with self.conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                        cur.execute(sql, params)
                        return [dict(r) for r in cur.fetchall()]
                else:
                    cur = self.conn.execute(sql.replace("%s", "?"), params)
                    cols = [d[0] for d in cur.description]
                    return [dict(zip(cols, row)) for row in cur.fetchall()]
            except Exception as e:
                if attempt == 0 and "closed" in str(e).lower():
                    logger.warning("ResearchStore: connection closed — reconnecting for read")
                    self._reconnect()
                    continue
                logger.error("ResearchStore read error: %s", e)
                return []
        return []

    def close(self):
        self.conn.close()
