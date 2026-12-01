"""Market analysis: named questions asked in the same call as the basic fields, and the market
fields code builds from their answers.

Everything worded is private and read from EL_MARKET_DATA_DIR: the questions
(questions.json), the system prompt and how the state and questions are rendered
(market_prompt.json), the asset lists and ticker rules (ticker_rules.json and the files it
names) and the sector ids (sectors.json). With the folder unset, or a file missing, unreadable
or malformed, one warning is logged and analysis keeps to the basic fields. Equity names in
company_profile.json in the same folder join the candidates; it is read again whenever its
modified time changes, so a new file needs no restart. A missing file is no names; an
unreadable one keeps the names last read.

A yes/no ("noul") question is answered with one probability, a choice question with a
distribution over its options. With any article answer missing (or a choice with no option
above 0), or more than ASSET_MISSING_MAX asset answers missing, no market fields are built.
Otherwise the answers are normalised (clamped, renormalised) and stored as they are; the
thresholds below turn them into fields.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from app import config
from app.services.tickers import Asset, Candidate, Finder

logger = logging.getLogger(__name__)

# market_relevant below this: impact negligible, content type other, no assets.
MARKET_RELEVANT_AT = 0.5
# promotional at or above: sponsored.
PROMOTIONAL_AT = 0.6
# junk at or above: credibility_flag suspected_spam.
JUNK_AT = 0.6
# Source trust at or above: verified_source.
VERIFIED_AT = 0.6
# An asset is kept only when the answers say the text refers to it.
NOT_THIS_DROP_AT = 0.5
# Signed direction (p_bull - p_bear) beyond this is a direction.
DIRECTION_BAND = 0.2
# An asset's share of the text: P(primary) + P(material) + PASSING_WEIGHT * P(passing).
PASSING_WEIGHT = 0.25
# The market fields are not built when any article answer is missing, or more than this many
# asset answers are.
ASSET_MISSING_MAX = 2
# Found more than this long after it was published: recycled_content.
STALE_S = 3 * 86400

SENTIMENT_SCORE = {
    "very_bearish": -0.85, "bearish": -0.55, "slightly_bearish": -0.25, "neutral": 0.0,
    "slightly_bullish": 0.25, "bullish": 0.55, "very_bullish": 0.85,
}
MAGNITUDE_VALUE = {"none": 0.0, "small": 0.3, "moderate": 0.6, "large": 0.9}

# The questions the fields are built from, by type; asset questions are asked once per
# candidate as a{i}_<name>.
ARTICLE = {"market_relevant": "noul", "promotional": "noul", "junk": "noul",
           "sentiment": "choice", "impact": "choice", "content_type": "choice",
           "factual_confidence": "choice", "event_type": "choice", "primary_geo": "choice",
           "sector": "choice"}
ASSET = {"about": "choice", "direction": "choice", "magnitude": "choice"}
_OPTIONS = {"about": {"primary", "material", "passing", "not_this"},
            "direction": {"bullish", "bearish"}}
FIELDS = ("summary", "sentiment", "country", "region")
# Fields the prompt may leave out, asked as these then (as in enrich.SYSTEM).
_TEXT = {"type": ["string", "null"]}
PLACE = {"locality": {**_TEXT, "description": "The most specific named populated place (city, "
                      "town, district) in English, when country is set and the text names one, "
                      "else null; country, region and locality are one place."},
         "site": {**_TEXT, "description": "A named site there (port, plant, stadium, airport, "
                  "data centre, headquarters building), else null."},
         "place_kind": {"type": ["string", "null"], "enum": ["event", "organization", None],
                        "description": "event: the place is where the event physically "
                        "happens; organization: the event is not tied to a place and it is "
                        "where the main subject is based; null when unknown."}}
_PARTY = {"type": "object", "additionalProperties": False,
          "required": ["name", "role", "country", "region", "locality"],
          "properties": {"name": {"type": "string"}, "role": {"type": "string"},
                         "country": _TEXT, "region": _TEXT, "locality": _TEXT}}
PLACE["parties"] = {"type": "array", "items": _PARTY, "description": (
    "When the event is between two or more named parties, each one (at most 6), else []: the "
    "name as written; role one of acquirer, target, investor, investee, imposer, regulator, "
    "regulated, plaintiff, defendant, supplier, customer, from_club, to_club, attacker, "
    "victim, partner, team, party, player; country (ISO 3166-1 alpha-2), region and locality "
    "where it is based, only when the text says so or its name does, never from what you know "
    "of it.")}
_PROMPT_KEYS = ("version", "system", "state", "unknown_date", "header", "question", "kinds",
                "yes_when", "no_when", "option", "noul_description", "schema_name",
                "questions_key", "fields")


class Malformed(Exception):
    pass


@dataclass
class Question:
    type: str
    instructions: str
    criteria: Optional[dict] = None
    options: Optional[dict] = None


@dataclass
class MarketData:
    version: str
    article: dict
    asset: dict
    prompt: dict
    finder: Finder
    sector_ids: Dict[str, int]
    lists: list = field(default_factory=list)
    too_common: tuple = ()
    exchanges: tuple = ()
    profiles: int = 0


def _read(folder: Path, name: str):
    try:
        return json.loads((folder / name).read_text())
    except (OSError, ValueError) as e:
        raise Malformed(f"{name}: {type(e).__name__}") from None


def _items(raw) -> list:
    items = raw if isinstance(raw, list) else (raw.get("assets", raw) if isinstance(raw, dict)
                                               else [])
    return list(items.values()) if isinstance(items, dict) else list(items)


def _check_questions(book: dict) -> None:
    if not isinstance(book, dict) or not isinstance(book.get("article"), dict) \
            or not isinstance(book.get("asset"), dict) or not book.get("version"):
        raise Malformed("questions.json: needs version, article and asset")
    for group, want in (("article", ARTICLE), ("asset", ASSET)):
        for name, kind in want.items():
            spec = book[group].get(name)
            if not isinstance(spec, dict) or spec.get("type") != kind \
                    or not isinstance(spec.get("instructions"), str):
                raise Malformed(f"questions.json: {group}.{name} missing or not {kind}")
    for group in ("article", "asset"):
        for name, spec in book[group].items():
            if spec.get("type") == "choice" and not (isinstance(spec.get("options"), dict)
                                                     and spec["options"]):
                raise Malformed(f"questions.json: {group}.{name} has no options")
    opts = {**{k: set(book["asset"][k]["options"]) for k in ASSET},
            "sentiment": set(book["article"]["sentiment"]["options"])}
    if not opts["sentiment"] <= set(SENTIMENT_SCORE) \
            or not opts["magnitude"] <= set(MAGNITUDE_VALUE) \
            or any(not need <= opts[k] for k, need in _OPTIONS.items()):
        raise Malformed("questions.json: options the fields need are missing")


def load(folder: str, profiles: Sequence[tuple] = ()) -> MarketData:
    """The market data in `folder`; Malformed when anything needed is missing or wrong."""
    path = Path(folder)
    book = _read(path, "questions.json")
    _check_questions(book)
    prompt = _read(path, "market_prompt.json")
    if not isinstance(prompt, dict) or any(k not in prompt for k in _PROMPT_KEYS) \
            or not isinstance(prompt["fields"], dict) \
            or any(f not in prompt["fields"] for f in FIELDS):
        raise Malformed("market_prompt.json: missing keys")
    rules = _read(path, "ticker_rules.json")
    if not isinstance(rules, dict) or not rules.get("asset_files"):
        raise Malformed("ticker_rules.json: needs asset_files")
    lists = [_items(_read(path, f)) for f in rules["asset_files"]]
    common, exchanges = tuple(rules.get("too_common") or ()), tuple(rules.get("exchanges") or ())
    try:
        finder = Finder(lists, common, exchanges, profiles)
    except re.error as e:
        raise Malformed(f"ticker_rules.json: {e}") from None
    sectors = {str(s.get("symbol")): int(s["id"]) for s in _items(_read(path, "sectors.json"))
               if isinstance(s, dict) and s.get("symbol") and isinstance(s.get("id"), int)}
    data = MarketData(version=f"market:{book['version']}:{prompt['version']}",
                      article=book["article"], asset=book["asset"], prompt=prompt,
                      finder=finder, sector_ids=sectors, lists=lists, too_common=common,
                      exchanges=exchanges, profiles=len(profiles))
    try:
        qs = questions_for(data, [Candidate(Asset("TEST", "Test asset", "equity", None, None))])
        message(data, state(data, "Title", None, "Body"), qs)
        json.dumps(response_format(data, qs))
        if not isinstance(prompt["system"], str):
            raise TypeError("system")
    except Exception as e:
        raise Malformed(f"questions or prompt do not render ({type(e).__name__})") from None
    return data


_loaded: Dict[str, Optional[MarketData]] = {}


def get() -> Optional[MarketData]:
    """The market data, loaded once per folder; None (with one warning) when it can't be."""
    folder = config.MARKET["DATA_DIR"]
    if folder not in _loaded:
        data = None
        if not folder:
            logger.warning("[MARKET] EL_MARKET_DATA_DIR unset: basic fields only")
        else:
            try:
                data = load(folder)
                logger.info(f"[MARKET] {data.version}, {len(data.finder.by_symbol)} assets")
            except Malformed as e:
                logger.warning(f"[MARKET] market data unusable ({e}): basic fields only")
            except Exception as e:
                logger.warning(f"[MARKET] market data unusable ({e!r}): basic fields only")
        _loaded[folder] = data
    return _loaded[folder]


def reset() -> None:
    _loaded.clear()
    _warned.clear()
    _profile_mtime.clear()


# Company profiles

PROFILE_FILE = "company_profile.json"
_warned: set = set()
_profile_mtime: Dict[str, Optional[float]] = {}


def read_profiles(path: Path) -> List[tuple]:
    """(ticker, company name, sector) rows from a JSON list of {ticker, company_name, sector}."""
    rows = json.loads(path.read_text())
    if not isinstance(rows, list):
        raise ValueError("not a list")
    return [(str(r["ticker"]), str(r["company_name"]), r.get("sector")) for r in rows
            if isinstance(r, dict) and r.get("ticker") and r.get("company_name")]


async def refresh_profiles() -> int:
    """Rebuild the candidate index when the profile file's modified time changes; returns how
    many names the index holds. A missing file is no names; a failed read keeps the index as it
    was, with one warning."""
    data = get()
    folder = config.MARKET["DATA_DIR"]
    if data is None:
        return 0
    path = Path(folder) / PROFILE_FILE
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = None
    if folder in _profile_mtime and _profile_mtime[folder] == mtime:
        return data.profiles
    try:
        rows = await asyncio.to_thread(read_profiles, path) if mtime is not None else []
        finder = await asyncio.to_thread(Finder, data.lists, data.too_common, data.exchanges,
                                         rows)
    except Exception as e:
        if "profiles" not in _warned:
            _warned.add("profiles")
            logger.warning(f"[MARKET] {PROFILE_FILE} unusable ({type(e).__name__}): "
                           f"keeping {data.profiles} company profiles")
        return data.profiles
    _profile_mtime[folder] = mtime
    _warned.discard("profiles")
    data.finder, data.profiles = finder, len(rows)
    logger.info(f"[MARKET] {len(rows)} company profiles, {len(finder.by_symbol)} assets")
    return len(rows)


# Questions and the request

def _q(spec: dict, **fmt) -> Question:
    def f(s: str) -> str:
        return s.format(**fmt) if fmt else s
    return Question(
        type=spec["type"], instructions=f(spec["instructions"]),
        criteria={k: f(v) for k, v in spec["criteria"].items()} if spec.get("criteria") else None,
        options={k: f(v) for k, v in spec["options"].items()} if spec.get("options") else None)


def questions_for(data: MarketData, cands: List[Candidate]) -> Dict[str, Question]:
    qs = {name: _q(spec) for name, spec in data.article.items()}
    for i, c in enumerate(cands):
        for name, spec in data.asset.items():
            qs[f"a{i}_{name}"] = _q(spec, asset=c.asset.label)
    return qs


def clean(text: Optional[str]) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", text).strip()


def state(data: MarketData, title: str, published_ms: Optional[int], body: str) -> str:
    p = data.prompt
    when = (datetime.fromtimestamp(published_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
            if published_ms else p["unknown_date"])
    return p["state"].format(title=clean(title), published=when,
                             body=clean(body)[:config.MARKET["BODY_CHARS"]])


def _instructions(data: MarketData, q: Question) -> str:
    lines = [q.instructions]
    if q.type == "noul" and q.criteria:
        lines += [data.prompt["yes_when"].format(text=q.criteria.get("true", "")),
                  data.prompt["no_when"].format(text=q.criteria.get("false", ""))]
    return "\n".join(lines)


def message(data: MarketData, state_text: str, qs: Dict[str, Question]) -> str:
    p = data.prompt
    parts = [p["header"].format(state=state_text)]
    for name, q in qs.items():
        parts.append(p["question"].format(name=name, kind=p["kinds"].get(q.type, q.type),
                                          instructions=_instructions(data, q)))
        if q.type == "choice":
            parts += [p["option"].format(key=k, text=v) for k, v in q.options.items()]
    return "\n".join(parts)


def response_format(data: MarketData, qs: Dict[str, Question]) -> dict:
    """A strict JSON schema: the fields at the top, the answers under questions_key."""
    p = data.prompt
    answers: dict = {}
    for name, q in qs.items():
        if q.type == "noul":
            answers[name] = {"type": "number", "description": p["noul_description"]}
        else:
            opts = {k: {"type": "number"} for k in q.options}
            answers[name] = {"type": "object", "additionalProperties": False,
                             "properties": opts, "required": list(opts)}
    props = {f: p["fields"][f] for f in FIELDS}
    props.update({f: p["fields"].get(f) or d for f, d in PLACE.items()})
    props[p["questions_key"]] = {"type": "object", "additionalProperties": False,
                                 "properties": answers, "required": list(answers)}
    return {"type": "json_schema", "json_schema": {
        "name": p["schema_name"], "strict": True, "schema": {
            "type": "object", "additionalProperties": False, "properties": props,
            "required": list(props)}}}


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _answered(q: Question, v) -> bool:
    if q.type != "choice":
        return _num(v)
    return isinstance(v, dict) and any(_num(v.get(k)) and v[k] > 0 for k in q.options)


def missing(data: MarketData, raw, qs: Dict[str, Question]) -> Tuple[int, int]:
    """How many article and how many asset questions have no answer of their type; a choice
    with no option above 0 has none."""
    raw = raw if isinstance(raw, dict) else {}
    gaps = [name for name, q in qs.items() if not _answered(q, raw.get(name))]
    article = sum(1 for name in gaps if name in data.article)
    return article, len(gaps) - article


def normalise(raw, qs: Dict[str, Question]) -> dict:
    """Every question's answer: a probability in [0, 1] (0.5 when missing), or a distribution
    over its options summing to 1 (uniform when missing)."""
    raw = raw if isinstance(raw, dict) else {}
    out: dict = {}
    for name, q in qs.items():
        v = raw.get(name)
        if q.type == "noul":
            p = float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.5
            out[name] = min(1.0, max(0.0, p))
        else:
            v = v if isinstance(v, dict) else {}
            dist = {k: max(0.0, float(v[k]) if isinstance(v.get(k), (int, float))
                           and not isinstance(v.get(k), bool) else 0.0) for k in q.options}
            total = sum(dist.values())
            out[name] = ({k: x / total for k, x in dist.items()} if total > 0
                         else {k: 1.0 / len(dist) for k in dist})
    return out


# The fields

def _argmax(dist: dict) -> str:
    return max(dist, key=dist.get)


def _expect(dist: dict, values: dict) -> float:
    return sum(p * values.get(k, 0.0) for k, p in dist.items())


def _round(d: dict) -> dict:
    return {k: round(v, 4) for k, v in d.items()}


def staleness(published_ms: Optional[int], found_ms: Optional[int]) -> str:
    if not published_ms or not found_ms:
        return "unknown"
    return "fresh" if found_ms - published_ms <= STALE_S * 1000 else "recycled_content"


def credibility(trust: Optional[float], junk_p: float) -> str:
    if junk_p >= JUNK_AT:
        return "suspected_spam"
    if trust is None:
        return "unverified"
    return "verified_source" if trust >= VERIFIED_AT else "low_credibility"


def _asset(c: Candidate, ans: dict, i: int) -> Optional[dict]:
    about = ans[f"a{i}_about"]
    if about["not_this"] >= NOT_THIS_DROP_AT:
        return None
    direction = ans[f"a{i}_direction"]
    signed = direction["bullish"] - direction["bearish"]
    label = ("bullish" if signed >= DIRECTION_BAND
             else "bearish" if signed <= -DIRECTION_BAND else "neutral")
    magnitude = _expect(ans[f"a{i}_magnitude"], MAGNITUDE_VALUE)
    relevance = about["primary"] + about["material"] + PASSING_WEIGHT * about["passing"]
    return {
        "ticker": c.asset.symbol, "yahoo_ticker": c.asset.yahoo_ticker,
        "asset_name": c.asset.name, "asset_class": c.asset.asset_class,
        "direction": label, "magnitude": round(magnitude, 3),
        "confidence": round(max(direction.values()), 3),
        "relevance_score": round(min(1.0, relevance), 3),
        "is_primary_subject": about["primary"] >= max(about["material"], about["passing"],
                                                      about["not_this"]),
        "sentiment_score": round(max(-1.0, min(1.0, signed * (0.35 + 0.65 * magnitude))), 3),
        "resolved_via": c.via, "evidence": {"hits": c.hits, "in_title": c.in_title},
        "decisions": {"about": _round(about), "direction": _round(direction),
                      "magnitude": _round(ans[f"a{i}_magnitude"])},
    }


def build(data: MarketData, cands: List[Candidate], ans: dict, *, trust: Optional[float],
          published_ms: Optional[int], found_ms: Optional[int], lang: str) -> dict:
    """The market fields (store.MARKET_FIELDS) from the normalised answers."""
    relevant = ans["market_relevant"] >= MARKET_RELEVANT_AT
    sponsored = ans["promotional"] >= PROMOTIONAL_AT
    content_type = _argmax(ans["content_type"]) if relevant else "other"
    sector = _argmax(ans["sector"])
    assets = [x for i, c in enumerate(cands) if (x := _asset(c, ans, i))] if relevant else []
    return {
        "market_sentiment": _argmax(ans["sentiment"]),
        "overall_sentiment_score": round(_expect(ans["sentiment"], SENTIMENT_SCORE), 3),
        "sector_symbol": sector,
        "sector_id": data.sector_ids.get(sector),
        "impact_level": _argmax(ans["impact"]) if relevant else "negligible",
        "content_type": "sponsored" if sponsored else content_type,
        "factual_confidence": _argmax(ans["factual_confidence"]),
        "event_type": _argmax(ans["event_type"]),
        "primary_geo": _argmax(ans["primary_geo"]),
        "market_relevant": round(ans["market_relevant"], 4),
        "is_sponsored": sponsored,
        "credibility_flag": credibility(trust, ans["junk"]),
        "staleness_flag": staleness(published_ms, found_ms),
        "detected_language": lang,
        "mentioned_assets": [x["ticker"] for x in assets],
        "assets": assets,
        "candidates": [c.as_json() for c in cands],
        "decisions": ans,
    }


def detect_language(title: Optional[str], body: Optional[str]) -> str:
    try:
        from langdetect import DetectorFactory, detect
        DetectorFactory.seed = 0
        return detect(". ".join(t for t in (title, (body or "")[:2000]) if t))
    except Exception:
        return "unknown"
