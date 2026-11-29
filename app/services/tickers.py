"""Candidate assets for one text, found by code from the private asset lists.

A match is only a candidate: the market questions then say whether the text really refers to
that asset. Exchange-qualified tickers ("(EXCH: XYZ)") are candidates too, named by the
ticker alone when the lists do not know them. The lists, the words too common to match on and
the exchange prefixes come from the market data folder (app/services/market.py), and further
equity names, when set, from a company profile table read only (EL_MARKET_PROFILE_DATABASE_URL).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence

_PAREN = re.compile(r"\(([A-Z]{2,5})\)")
_TITLE_LEAD = re.compile(r"^([A-Z]{2,5}):\s")
_CASHTAG = re.compile(r"(?<![\w$])\$([A-Z]{1,6})(?![\w])")
# Legal suffixes dropped from a profile's company name before it is matched.
_SUFFIX = re.compile(
    r"(?:,?\s+(?:inc\.?|incorporated|corp\.?|corporation|co\.?|company|holdings?|group|plc|"
    r"ltd\.?|limited|n\.v\.|s\.a\.|ag|se|lp|l\.p\.|llc|trust|bancorp|class [a-c]|"
    r"common stock|ordinary shares|adr|& co\.?|the))+\s*$", re.IGNORECASE)


def clean_name(name: str) -> str:
    """A company name without brackets, a leading "the" or legal suffixes."""
    out = re.sub(r"\(.*?\)", "", name or "").strip()
    out = re.sub(r"^the\s+", "", out, flags=re.IGNORECASE)
    prev = None
    while prev != out:
        prev, out = out, _SUFFIX.sub("", out).strip(" ,.")
    return out


def distinctive(word: str) -> bool:
    """A one-word name safe to match alone: it has a digit or an inner capital."""
    return any(ch.isdigit() for ch in word) or any(ch.isupper() for ch in word[1:])


@dataclass(frozen=True)
class Asset:
    symbol: str
    name: str
    asset_class: str
    yahoo_ticker: Optional[str]
    sector: Optional[str]

    @property
    def label(self) -> str:
        return self.name if self.name == self.symbol else f"{self.name} ({self.symbol})"


@dataclass
class Candidate:
    asset: Asset
    hits: int = 0
    in_title: bool = False
    via: str = "name"

    @property
    def rank(self) -> tuple:
        return (self.in_title, self.via != "name", self.hits)

    def as_json(self) -> dict:
        a = self.asset
        return {"symbol": a.symbol, "name": a.name, "asset_class": a.asset_class,
                "yahoo_ticker": a.yahoo_ticker, "sector": a.sector, "via": self.via,
                "hits": self.hits, "in_title": self.in_title}


def _alt(keys) -> str:
    return "|".join(re.escape(k) for k in sorted(keys, key=len, reverse=True))


class Finder:
    """An index over asset lists (each a list of dicts with symbol, name, asset_class,
    yahoo_ticker, sector, unique_identifiers and case_sensitive_identifiers), then company
    profiles as (ticker, company name, sector) for symbols the lists do not have."""

    def __init__(self, lists: Sequence[list], too_common: Sequence[str],
                 exchanges: Sequence[str], profiles: Sequence[tuple] = ()):
        common = {str(w).lower() for w in too_common}
        self.by_symbol: Dict[str, Asset] = {}
        self.insensitive: Dict[str, str] = {}
        self.sensitive: Dict[str, str] = {}
        for items in lists:
            for it in items:
                if not isinstance(it, dict):
                    continue
                sym = str(it.get("symbol") or "").upper()
                if not sym or sym in self.by_symbol:
                    continue
                cls = it.get("asset_class") or "equity"
                self.by_symbol[sym] = Asset(sym, it.get("name") or sym, cls,
                                            it.get("yahoo_ticker"), it.get("sector"))
                for ident in it.get("unique_identifiers") or []:
                    key = str(ident).strip().lower()
                    # A ticker spelled in lower case is a word: tickers match in capitals only.
                    if (len(key) >= 4 and key not in common and not key.startswith("$")
                            and key != sym.lower()):
                        self.insensitive.setdefault(key, sym)
                for ident in it.get("case_sensitive_identifiers") or []:
                    if len(str(ident)) >= 2:
                        self.sensitive.setdefault(str(ident), sym)
                if len(sym) >= 3 and sym.isalpha() and cls == "equity":
                    self.sensitive.setdefault(sym, sym)
        for sym, name, sector in profiles:
            if sym in self.by_symbol:
                continue
            self.by_symbol[sym] = Asset(sym, name, "equity", sym, sector)
            clean = clean_name(name)
            if not clean or clean.lower() in common:
                continue
            if " " in clean:
                if len(clean) >= 6:
                    self.insensitive.setdefault(clean.lower(), sym)
            elif len(clean) >= 4 and distinctive(clean):
                self.sensitive.setdefault(clean, sym)
        never = r"(?!)"
        self.rx_i = re.compile(rf"(?<![\w$])(?:{_alt(self.insensitive) or never})(?![\w])",
                               re.IGNORECASE)
        self.rx_s = re.compile(rf"(?<![\w$.])(?:{_alt(self.sensitive) or never})(?![\w])")
        exch = "|".join(exchanges) or never
        self.rx_x = re.compile(
            rf"\((?:{exch})\s*[:\-]\s*([A-Z][A-Z0-9]{{0,5}}(?:[.\-][A-Z])?)\)")

    def find(self, title: str, body: str, limit: int) -> List[Candidate]:
        found: Dict[str, Candidate] = {}

        def add(sym: str, via: str, where: str, asset: Optional[Asset] = None):
            asset = asset or self.by_symbol.get(sym)
            if asset is None:
                return
            c = found.setdefault(asset.symbol, Candidate(asset, via=via))
            c.hits += 1
            c.in_title = c.in_title or where == "title"
            if via != "name":
                c.via = via

        for where, text in (("title", title or ""), ("body", body or "")):
            for m in self.rx_x.finditer(text):
                sym = m.group(1).upper()
                add(sym, "exchange", where,
                    self.by_symbol.get(sym) or Asset(sym, sym, "equity", sym, None))
            for m in _PAREN.finditer(text):
                add(m.group(1), "ticker", where)
            if where == "title" and (m := _TITLE_LEAD.match(text)):
                add(m.group(1), "ticker", where)
            for m in _CASHTAG.finditer(text):
                add(m.group(1).upper(), "cashtag", where)
            for m in self.rx_s.finditer(text):
                add(self.sensitive[m.group(0)], "ticker", where)
            for m in self.rx_i.finditer(text):
                add(self.insensitive[m.group(0).lower()], "name", where)
        return sorted(found.values(), key=lambda c: c.rank, reverse=True)[:max(0, limit)]
