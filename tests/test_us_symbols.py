"""10 Dec log: 'No data returned for PET / NDM / MAIRE / OCDO / SAF / MKS / RNO ...', 'invalid symbol: AMV0', stream 'invalid syntax (400)'.
News tags from foreign exchanges were stripped to bare tickers and treated as US symbols."""
import json
import os
from types import SimpleNamespace

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")

import pytest

from common import us_symbols as us


class Client:
    def __init__(self, symbols=("AAPL", "PLUG", "TFPM", "BRK.B"), fail=False):
        self.symbols, self.fail, self.calls = symbols, fail, 0

    def get_all_assets(self, req):
        self.calls += 1
        if self.fail:
            raise RuntimeError("api down")
        return [SimpleNamespace(symbol=s, tradable=True) for s in self.symbols] + [SimpleNamespace(symbol="DEAD", tradable=False)]


def test_foreign_tags_are_dropped_not_stripped(tmp_path):
    t = us.TradableSymbols(Client(), cache_path=str(tmp_path / "c.json"))
    raw = ["LSE:OCDO", "EPA:SAF", "XETRA:AMV0", "BIT:MAIRE", "NYSE:TFPM", "TSX:TFPM", "PLUG", "plug", "AMV0", "RNO", "DEAD", "BRK.B"]
    assert us.clean_news_symbols(raw, t) == ["TFPM", "PLUG", "BRK.B"]


def test_without_the_asset_list_only_syntax_is_checked(tmp_path):
    t = us.TradableSymbols(Client(fail=True), cache_path=str(tmp_path / "c.json"))
    assert t.contains("RNO") is True and t.contains("AMV0") is False and t.contains("toolongname") is False
    assert us.clean_news_symbols(["LSE:OCDO", "OCDO"], None) == ["OCDO"]       # bare tag: syntax only without a list


def test_asset_list_is_cached_in_a_file_for_a_day(tmp_path):
    now = {"t": 1000.0}
    c = Client()
    path = str(tmp_path / "c.json")
    t = us.TradableSymbols(c, cache_path=path, clock=lambda: now["t"])
    assert t.contains("AAPL") and not t.contains("OCDO") and c.calls == 1
    t2 = us.TradableSymbols(c, cache_path=path, clock=lambda: now["t"] + 60)  # new process: read from the file
    assert t2.contains("PLUG") and c.calls == 1
    now["t"] += us.CACHE_TTL + 1
    t2 = us.TradableSymbols(c, cache_path=path, clock=lambda: now["t"])
    t2.contains("PLUG")
    assert c.calls == 2


def test_failed_refresh_is_not_retried_every_call(tmp_path):
    c = Client(fail=True)
    t = us.TradableSymbols(c, cache_path=str(tmp_path / "c.json"), clock=lambda: 5000.0)
    for _ in range(5):
        t.contains("AAPL")
    assert c.calls == 1


# ── trading agent ────────────────────────────────────────────────────────────

main = pytest.importorskip("main")


class Research:
    def get_all_active(self):
        return [{"symbol": s, "conviction": 0.8, "signal_type": "NEWS_SENTIMENT", "catalyst_type": "PARTNERSHIP", "summary": "x", "sentiment": "BULLISH"}
                for s in ("OCDO", "SAF", "AMV0", "PLUG", "TFPM")]


@pytest.fixture
def tradable(monkeypatch, tmp_path):
    t = us.TradableSymbols(Client(), cache_path=str(tmp_path / "c.json"))
    monkeypatch.setattr(main, "_tradable", t)
    return t


def test_discoveries_are_limited_to_tradable_us_symbols(tradable):
    active, discovered, signals = main.get_dynamic_symbols(Research(), ["AAPL"], positions_map={}, politician_activity={})
    assert "OCDO" not in signals and "SAF" not in signals and "AMV0" not in signals
    assert {"PLUG", "TFPM"} <= set(signals) and not ({"OCDO", "SAF", "AMV0"} & set(discovered))


def test_held_symbols_are_never_dropped(tradable):
    _, _, signals = main.get_dynamic_symbols(Research(), ["AAPL"], positions_map={"OCDO": {}}, politician_activity={})
    assert "OCDO" in signals


def test_stream_fast_track_skips_non_us_symbols(tradable, monkeypatch):
    monkeypatch.setattr(main, "_dynamic_stream_symbols", set())
    seen = {}
    stream = SimpleNamespace(update_symbols=lambda syms: seen.setdefault("s", set(syms)))
    main._sync_dynamic_stream(stream, Research(), {"AAPL"})
    assert seen["s"] == {"AAPL", "PLUG", "TFPM"}


def test_stream_never_subscribes_an_invalid_symbol():
    from data.alpaca_stream import AlpacaBarStream
    s = AlpacaBarStream.__new__(AlpacaBarStream)
    import threading
    s._lock, s._subscribed, s._held = threading.Lock(), set(), set()
    added = {}
    s._subscribe = lambda syms: added.setdefault("a", set(syms))
    s._unsubscribe = lambda syms: None
    s.update_symbols(["AAPL", "AMV0", "brk", "PLUG"])
    assert added["a"] == {"AAPL", "PLUG"}
