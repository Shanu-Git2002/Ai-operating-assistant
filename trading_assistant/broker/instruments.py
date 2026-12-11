"""
Angel One instrument master → symbol/token mapping for NSE cash equities.

The master is a public ~35 MB JSON file (no login needed), republished daily.
Only the NSE "-EQ" rows are kept, cached as a small JSON file per IST date
under memory/trading_cache/ (git-ignored).

Field notes, checked against the live file on 2026-11-02:
  token "2029", symbol "IRFC-EQ", name "IRFC", exch_seg "NSE",
  tick_size "1.000000"  ← in PAISE (IRFC 0.01, SBIN 0.05, RELIANCE 0.10),
  lotsize "1", freeze_qty "1359124".
"""
from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

import requests

from ..session import now_ist
from .base import BrokerError, BrokerUnavailable

MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
MIN_EXPECTED_ROWS = 1_000
_REQUIRED = ("token", "symbol", "name", "exch_seg", "tick_size", "lotsize")


def default_cache_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "memory" / "trading_cache"


class InstrumentError(BrokerError):
    pass


@dataclass(frozen=True)
class Instrument:
    symbol: str          # IRFC
    trading_symbol: str  # IRFC-EQ
    token: str           # 2029
    exchange: str        # NSE
    name: str
    tick_size: float     # rupees
    lot_size: int
    freeze_qty: int

    def round_price(self, price: float, direction: str = "nearest") -> float:
        """Snap a price onto the tick grid. 'down' for sell limits / stops,
        'up' for buy limits, so rounding never makes an order more aggressive
        than intended in the wrong direction."""
        t = self.tick_size
        n = price / t
        n = math.floor(n + 1e-9) if direction == "down" else math.ceil(n - 1e-9) if direction == "up" else round(n)
        return round(n * t, 2)


def parse_rows(rows: Iterable[dict]) -> dict[str, Instrument]:
    out: dict[str, Instrument] = {}
    for r in rows:
        if not isinstance(r, dict) or any(k not in r for k in _REQUIRED):
            continue
        if r.get("exch_seg") != "NSE" or not str(r.get("symbol", "")).endswith("-EQ"):
            continue
        try:
            tick = float(r["tick_size"]) / 100.0
            inst = Instrument(symbol=r["symbol"][:-3].upper(), trading_symbol=r["symbol"],
                              token=str(r["token"]), exchange="NSE", name=str(r["name"]),
                              tick_size=tick if tick > 0 else 0.05,
                              lot_size=max(1, int(float(r["lotsize"]))),
                              freeze_qty=int(float(r.get("freeze_qty") or 0)))
        except (TypeError, ValueError):
            continue
        out[inst.symbol] = inst
    return out


class InstrumentMaster:
    def __init__(self, cache_dir: Optional[Path] = None, *,
                 http_get: Callable = requests.get, clock: Callable[[], datetime] = now_ist,
                 url: str = MASTER_URL):
        self.cache_dir = Path(cache_dir) if cache_dir else default_cache_dir()
        self._get, self._clock, self._url = http_get, clock, url
        self._by_symbol: dict[str, Instrument] = {}
        self._by_token: dict[str, Instrument] = {}
        self.loaded_for: Optional[str] = None

    def _cache_file(self, day: str) -> Path:
        return self.cache_dir / f"nse_eq_{day}.json"

    def _set(self, insts: dict[str, Instrument], day: str) -> None:
        self._by_symbol = insts
        self._by_token = {i.token: i for i in insts.values()}
        self.loaded_for = day

    def load(self, force: bool = False) -> int:
        day = self._clock().date().isoformat()
        f = self._cache_file(day)
        if not force and f.exists():
            try:
                rows = json.loads(f.read_text(encoding="utf-8"))
                self._set({r["symbol"]: Instrument(**r) for r in rows}, day)
                return len(self._by_symbol)
            except Exception:
                pass   # corrupt cache → re-download
        insts = self._download()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.cache_dir, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump([asdict(i) for i in insts.values()], fh)
        os.replace(tmp, f)
        for old in self.cache_dir.glob("nse_eq_*.json"):
            if old != f:
                old.unlink(missing_ok=True)
        self._set(insts, day)
        return len(insts)

    def _download(self) -> dict[str, Instrument]:
        try:
            r = self._get(self._url, timeout=60, stream=True)
        except requests.RequestException as e:
            raise BrokerUnavailable(f"instrument master: network error ({type(e).__name__})") from None
        if getattr(r, "status_code", 200) != 200:
            raise BrokerUnavailable(f"instrument master: HTTP {r.status_code}")
        buf, size = bytearray(), 0
        for chunk in r.iter_content(chunk_size=1 << 20):
            size += len(chunk)
            if size > MAX_DOWNLOAD_BYTES:
                raise InstrumentError("instrument master larger than expected; refusing")
            buf.extend(chunk)
        try:
            rows = json.loads(bytes(buf))
        except ValueError:
            raise InstrumentError("instrument master is not valid JSON") from None
        if not isinstance(rows, list) or len(rows) < MIN_EXPECTED_ROWS:
            raise InstrumentError("instrument master looks truncated")
        insts = parse_rows(rows)
        if not insts:
            raise InstrumentError("instrument master has no NSE equities")
        return insts

    def get(self, symbol: str) -> Instrument:
        s = symbol.strip().upper()
        s = s[:-3] if s.endswith("-EQ") else s
        inst = self._by_symbol.get(s)
        if inst is None:
            raise InstrumentError(f"unknown NSE equity symbol: {symbol}")
        return inst

    def by_token(self, token: str) -> Optional[Instrument]:
        return self._by_token.get(str(token))

    def __len__(self) -> int:
        return len(self._by_symbol)
