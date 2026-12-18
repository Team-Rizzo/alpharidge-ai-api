"""Store rows and the Store protocol."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import (
    AsyncContextManager, Callable, Dict, Iterable, List, Optional, Protocol, Sequence, Tuple,
)

from app.services.entities import EntityRecord


# Claims that use no check budget: rejected before any check, or left unjudged.
INTAKE_REJECTS = ("kind_off", "type_off", "role_off", "judge_unavailable")
# Routes that take an event prize from their source document.
PRIZE_ROUTES = ("event", "scoop")
# Claims that hold what they won.
WON = ("verified", "provisional", "settled")
# Claims that count as passes for the check budget.
PASSED = ("provisional", "settled")
# Quality counts a claim clawed back later as paid where it was decided, so the claims after
# it keep their locked pay.
QUALITY_PAID = PASSED + ("clawed_back",)
# Claims whose page passed the check and judge: placed, or behind another claim on the event.
# The verifier judges the page before a claim becomes fetched (one that fails goes on to
# rejected), so a fetched claim passed and waits for its line.
CHECKED = ("fetched", "verified") + QUALITY_PAID
BEHIND = ("known_event", "lost_line")
# Also a sighting under the lead pay table: a trusted page the judge could not decide on, or
# a release it passed but that is not paid.
SIGHTED = BEHIND + ("judge_unclear", "release_source")
# Claims that were paid or rejected; a claim set back to any other status loses its decision
# time.
DECIDED = ("rejected",) + QUALITY_PAID
# Scoop outcomes that count against a hotkey's scoop record.
SCOOP_MISSES = ("scoop_unconfirmed", "scoop_mismatch")


class DuplicateClaim(Exception):
    """The (hotkey, nonce) or (hotkey, body hash) pair already exists."""


class DuplicateEvent(Exception):
    """An event with this fingerprint or identity key already exists."""


@dataclass
class ClaimRow:
    hotkey: str
    signature: str
    nonce: str
    signed_at: Optional[int]
    body_hash: str
    body: str
    received_ms: int
    bucket: int
    kind: str
    category: str
    event_type: Optional[str]
    payload: dict
    source_url: str
    status: str = "received"
    reason: Optional[str] = None
    event_id: Optional[int] = None
    novelty: Optional[str] = None
    route: Optional[str] = None
    held: bool = False
    verified_ms: Optional[int] = None
    judged_ms: Optional[int] = None
    settle_ms: Optional[int] = None
    # When the claim was paid or rejected; quality goes by it. Set once, on that transition.
    decided_ms: Optional[int] = None
    pending_of_event_id: Optional[int] = None
    doc_hash: Optional[str] = None
    source_id: Optional[int] = None
    # Source trust and band frozen at verification.
    trust: Optional[float] = None
    trust_band: Optional[str] = None
    wrong: Optional[str] = None
    # The hotkey's coldkey at receipt.
    coldkey: Optional[str] = None
    id: int = 0


@dataclass
class EventRecord:
    """An event as the novelty index sees it. confidence "line" is an open line."""
    event_type: str
    category: str
    event_date: date
    fingerprint: str
    headline: str = ""
    actor_keys: Tuple[str, ...] = ()
    # Names and aliases of every actor, for the post-fetch checks.
    names: Tuple[str, ...] = ()
    subject_keys: Tuple[str, ...] = ()
    # Figures of the claim that opened the event, as (field, value, unit).
    numbers: Tuple[Tuple[str, float, Optional[str]], ...] = ()
    place_key: Optional[str] = None
    identity_key: Optional[str] = None
    stage: Optional[str] = None
    first_claim_id: Optional[int] = None
    confidence: str = "reported"
    first_seen_ms: Optional[int] = None
    official_match: bool = False
    publish_ms: Optional[int] = None
    hold: Optional[str] = None
    storyline_id: Optional[int] = None
    marked: Optional[str] = None
    id: int = 0


@dataclass
class SourceFetchRow:
    """One fetch of a claim's source. Hashes, offsets and metadata only, never the text."""
    claim_id: int
    verdict: str
    http_status: Optional[int] = None
    content_hash: Optional[str] = None
    spans: Optional[list] = None
    final_url: Optional[str] = None
    canonical_url: Optional[str] = None
    published_ms: Optional[int] = None
    bytes: Optional[int] = None
    page_type: Optional[str] = None
    reason: Optional[str] = None
    check: Optional[dict] = None
    fetched_ms: Optional[int] = None
    title: Optional[str] = None
    id: int = 0


@dataclass
class ClaimHead:
    """The few columns of a claim a scan orders by, without its body."""
    id: int
    event_id: Optional[int]
    source_url: str
    received_ms: int
    event_date: Optional[str]


@dataclass
class Job:
    id: int
    kind: str
    claim_id: Optional[int]
    attempts: int = 0
    status: str = "pending"
    error: Optional[str] = None
    run_ms: int = 0


@dataclass
class ScoopCandidateRow:
    """A page a validator found for an open scoop."""
    scoop_id: int
    url: str
    validator: str
    found_ms: int
    status: str = "queued"
    reason: Optional[str] = None
    id: int = 0


@dataclass
class JudgeItemRow:
    """A claim or a found page waiting for the listed validators' page verdicts."""
    key: str
    claim_id: int
    kind: str
    task: dict
    created_ms: int
    hotkey: Optional[str] = None
    status: str = "pending"
    id: int = 0


@dataclass
class JudgePostRow:
    """One validator's posted verdict on a judge item, with its signature over the body."""
    item_id: int
    validator: str
    body: str
    signed_at: int
    nonce: str
    signature: str
    posted_ms: int
    id: int = 0


@dataclass
class HotkeyStats:
    passes: int = 0


@dataclass
class LedgerRow:
    hotkey: str
    claim_id: Optional[int]
    event_id: Optional[int]
    kind: str
    points: float
    epoch: int
    route: Optional[str] = None
    category: Optional[str] = None
    factors: Optional[dict] = None
    reason: Optional[str] = None
    received_ms: Optional[int] = None
    bucket: Optional[int] = None
    coldkey: Optional[str] = None
    id: int = 0


@dataclass
class EventFactRow:
    """One fact on an event. Status is accepted, pending or offschema; only accepted fills a slot."""
    event_id: int
    field: str
    value: object
    unit: Optional[str] = None
    claim_id: Optional[int] = None
    slot: Optional[str] = None
    doc_hash: Optional[str] = None
    status: str = "accepted"
    paid: bool = False
    source_url: Optional[str] = None
    id: int = 0


@dataclass
class ReverifyRow:
    claim_id: int
    validator: str
    epoch: int
    verdict: str
    observed: dict = field(default_factory=dict)
    id: int = 0


@dataclass
class SourceRow:
    """A host ("*.host" for it and its subdomains) plus path prefix ("" for the whole host),
    filed under its registrable domain."""
    domain: str
    path_rule: str = ""
    owner_id: Optional[str] = None
    status: str = "pending"
    base_trust: float = 0.1
    category_trust: dict = field(default_factory=dict)
    reset_ms: Optional[int] = None
    id: int = 0
    host: str = ""

    def __post_init__(self):
        if not self.host:
            self.host = self.domain


@dataclass
class OwnerRow:
    id: str
    evidence: dict = field(default_factory=dict)
    first_seen_ms: int = 0


@dataclass
class SourceTrustRow:
    source_id: int
    category: str
    base: float
    earned: float = 0.0
    penalties: float = 0.0
    trust: float = 0.1
    judged_firsts: float = 0.0
    confirmed_firsts: float = 0.0
    confirm_owners: int = 0


@dataclass
class SourceEventRow:
    source_id: int
    role: str
    category: str
    at_ms: int
    event_id: Optional[int] = None
    claim_id: Optional[int] = None
    owner_id: Optional[str] = None
    by_source_id: Optional[int] = None
    published_ms: Optional[int] = None
    id: int = 0


@dataclass
class PageRuleRow:
    pattern: str
    kind: str
    reason: str
    created_by: str = "seed"
    id: int = 0


@dataclass
class TrustLogRow:
    field: str
    old: Optional[str]
    new: Optional[str]
    reason: str
    actor: str
    source_id: Optional[int] = None
    rule_id: Optional[int] = None
    at_ms: int = 0
    id: int = 0


@dataclass
class AnswerKeyRow:
    """One record from an official feed. Kept private; never creates an event."""
    adapter: str
    external_id: str
    payload: dict
    category: Optional[str] = None
    event_type: Optional[str] = None
    event_date: Optional[date] = None
    published_ms: Optional[int] = None
    status: str = "open"
    matched_claim_id: Optional[int] = None
    matched_event_id: Optional[int] = None
    matched_ms: Optional[int] = None
    observed_ms: int = 0
    id: int = 0


@dataclass
class AccuracyCheckRow:
    claim_id: int
    hotkey: str
    category: str
    kind: str
    correct: bool
    at_ms: int
    ref: str = ""
    id: int = 0


@dataclass
class MinerAccuracyRow:
    hotkey: str
    category: str
    n: int
    correct: int
    q: float


@dataclass
class FeedRow:
    """One product feed record. The payload is public."""
    kind: str
    event_id: int
    category: str
    event_type: str
    at_ms: int
    payload: dict = field(default_factory=dict)
    seq: int = 0


@dataclass
class EventQuery:
    """Published product events, newest first; `before` is a (first_seen_ms, id) cursor."""
    published_by_ms: int
    confidences: Tuple[str, ...]
    category: Optional[str] = None
    event_type: Optional[str] = None
    stage: Optional[str] = None
    entity_keys: Tuple[str, ...] = ()
    since_ms: Optional[int] = None
    until_ms: Optional[int] = None
    before: Optional[Tuple[int, int]] = None
    storyline_id: Optional[int] = None
    # Detected page languages (ISO 639-1); empty means every language.
    languages: Tuple[str, ...] = ()
    limit: int = 50


# Market fields of an analysis (app/services/market.py), its column names.
MARKET_FIELDS = (
    "market_sentiment", "overall_sentiment_score", "sector_symbol", "sector_id", "impact_level",
    "content_type", "factual_confidence", "event_type", "primary_geo", "market_relevant",
    "is_sponsored", "credibility_flag", "staleness_flag", "detected_language",
    "mentioned_assets", "assets", "candidates", "decisions")
EVENT, FEED_ITEM = "event", "feed_item"
# An analysis is listed once it was saved this long ago, so a row whose save (stamped by the
# database clock in a short transaction) commits a little late is in place before a cursor
# passes it.
DONE_LAG_MS = 60_000


@dataclass
class AnalysisRow:
    """A published event's or feed item's analysis: pending, running, done, failed or skipped.
    `market` holds the MARKET_FIELDS when the market questions were asked."""
    subject_kind: str
    subject_id: int
    status: str = "pending"
    backfill: bool = False
    attempts: int = 0
    run_ms: int = 0
    confidence: Optional[str] = None
    summary: Optional[str] = None
    sentiment: Optional[str] = None
    sentiment_score: Optional[float] = None
    country: Optional[str] = None
    region: Optional[str] = None
    locality: Optional[str] = None
    site: Optional[str] = None
    place_kind: Optional[str] = None
    parties: Optional[list] = None
    cost_usd: float = 0.0
    error: Optional[str] = None
    done_ms: Optional[int] = None
    market: Dict[str, object] = field(default_factory=dict)
    analysis_version: Optional[str] = None
    model: Optional[str] = None
    transport: Optional[str] = None


@dataclass
class SourceFeed:
    """A feed the scraper polls: rss, x, telegram, filing and so on."""
    kind: str
    outlet: str
    url: Optional[str] = None
    handle: Optional[str] = None
    category: Optional[str] = None
    trust: Optional[float] = None
    lang: Optional[str] = None
    enabled: bool = True
    id: int = 0


@dataclass
class FeedItem:
    """An item read from a feed; outlet, trust and feed_lang are its feed's."""
    kind: str
    url: str
    url_norm: str
    feed_id: Optional[int] = None
    title: Optional[str] = None
    summary: Optional[str] = None
    text: Optional[str] = None
    published_ms: Optional[int] = None
    first_seen_ms: Optional[int] = None
    lang: Optional[str] = None
    event_id: Optional[int] = None
    claim_id: Optional[int] = None
    extras: dict = field(default_factory=dict)
    outlet: Optional[str] = None
    trust: Optional[float] = None
    feed_lang: Optional[str] = None
    id: int = 0


@dataclass
class MinerStats:
    claims: int = 0
    verified: int = 0
    rejected: Dict[str, int] = field(default_factory=dict)
    # route -> ledger kind -> points
    points: Dict[str, Dict[str, float]] = field(default_factory=dict)


class Store(Protocol):
    def transaction(self, timeout_ms: Optional[int] = None) -> AsyncContextManager["Store"]:
        """A store whose writes commit together, or not at all if the block raises. Inside
        one, it is the store itself. timeout_ms bounds how long it may stay open."""
    async def lock_ledger(self, exclusive: bool = False) -> Optional[int]:
        """Inside a transaction, the ledger lock until it ends: shared for ledger rows and
        claim decisions, exclusive for sealing an epoch. Returns the store's clock in ms once
        held, when it has one. A wait longer than app.db.LEDGER_LOCK_TIMEOUT_MS fails."""
    async def lock_claim(self, claim_id: int) -> None:
        """Inside a transaction and after the ledger lock: the claim until the transaction
        ends, so that what is read about it before a write is still so when it commits."""
    async def is_blacklisted(self, hotkey: str) -> bool: ...
    async def set_blacklisted(self, hotkey: str, blocked: bool, reason: Optional[str] = None) -> None: ...
    async def claim_by_body(self, hotkey: str, body_hash: str) -> Optional[ClaimRow]: ...
    async def create_claim(self, row: ClaimRow, jobs: Sequence[str] = (),
                           receipt: Optional[Callable[[int, Optional[dict]], dict]] = None
                           ) -> ClaimRow: ...
    async def receipt_of(self, claim_id: int) -> Optional[dict]: ...
    async def receipts_for(self, claim_ids: Sequence[int]) -> Dict[int, dict]: ...
    async def get_claim(self, claim_id: int) -> Optional[ClaimRow]: ...
    async def update_claim(self, claim_id: int, expect: str, **fields) -> bool:
        """Set fields on a claim that still has status `expect`. A status outside DECIDED
        clears decided_ms."""
    async def claims_by_status(self, status: str, received_before_ms: Optional[int] = None,
                               limit: int = 500, skip: Sequence[int] = (),
                               after: Optional[Tuple[int, int]] = None) -> List[ClaimRow]:
        """Claims with the status, by (bucket, id), after the `after` (bucket, id) cursor."""
    async def judge_repeats(self, owner: str, event_type: str, doc_hash: str, since_ms: int,
                            judged_since_ms: int, exclude_id: int,
                            reasons: Sequence[str]) -> int:
        """Claims of an owner (coldkey, else hotkey) on one page and type, received since
        `since_ms` and judged since `judged_since_ms` with one of `reasons`."""
    async def claim_changes(self, hotkey: str, after: Tuple[int, int], until_ms: int,
                            limit: int) -> List[Tuple[int, int]]:
        """(claim id, changed ms) of a hotkey's claims changed after the (ms, id) cursor and
        before `until_ms`, oldest change first."""
    async def claim_heads(self, status: str, limit: int = 500,
                          skip: Sequence[int] = ()) -> List[ClaimHead]: ...
    async def claims_ahead(self, claim: ClaimRow, since_ms: int) -> int: ...
    async def budget_use(self, hotkey: str, since_ms: int) -> Tuple[int, Optional[int]]: ...
    async def queued_hotkeys(self) -> List[str]: ...
    async def admissible_claims(self, limits: Dict[str, int], since_ms: int,
                                limit: int) -> List[ClaimRow]: ...
    async def quality_outcomes(self, since_ms: int, junk: Sequence[str],
                               until_ms: Optional[int] = None) -> List[Tuple[str, bool, int]]:
        """(owner, paid, claim id) for each claim decided (decided_ms) in [since_ms,
        until_ms) that was paid (clawed back later included) or rejected as junk by the page
        check or judge (judged_ms set): a junk reason, or judge_unclear whose judge found none
        of the claim's types; in decision order, ties by id."""

    async def hotkey_stats(self, since_ms: int,
                           hotkeys: Optional[Iterable[str]] = None) -> Dict[str, HotkeyStats]: ...
    async def scoop_record(self, since_ms: int,
                           owners: Iterable[str]) -> Dict[str, Tuple[int, int]]: ...
    async def open_scoops(self, owners: Iterable[str], since_ms: int = 0) -> Dict[str, int]:
        """Scoops each owner (coldkey, else hotkey) holds: verified on the scoop route and
        received at or after `since_ms`."""
    async def first_trusted_ms(self, event_id: int, exclude_id: int, trust_min: float,
                               reasons: Tuple[str, ...] = BEHIND) -> Optional[int]:
        """The earliest receipt or page publish time of another claim on the event whose page
        had at least `trust_min` trust and passed the check and judge, or was rejected for one
        of `reasons`."""
    async def bucket_claim_ids(self, buckets: Iterable[int]) -> Dict[int, List[int]]: ...
    async def tie_seeds(self, buckets: Iterable[int]) -> Dict[int, Tuple[int, str]]: ...
    async def put_tie_seed(self, bucket: int, block: int, block_hash: str) -> None: ...
    async def take_jobs(self, kinds: Sequence[str], limit: int, lease_ms: int,
                        now_ms: int, skip_hotkeys: Sequence[str] = (),
                        per_hotkey: int = 0) -> List[Job]:
        """Due jobs, each hotkey's oldest claims first. With `per_hotkey`, the oldest claims
        across hotkeys go first, up to that many per hotkey; without, hotkeys take turns."""
    async def finish_job(self, job_id: int, error: Optional[str] = None) -> None: ...
    async def defer_job(self, job_id: int, run_ms: int, retry: bool = False) -> None: ...
    async def add_job(self, kind: str, claim_id: Optional[int], run_ms: int) -> Job: ...
    async def add_job_once(self, kind: str, claim_id: int, run_ms: int) -> Optional[Job]: ...
    async def append_ledger(self, row: LedgerRow) -> LedgerRow: ...
    async def ledger_rows(self, epochs: Sequence[int], after_id: int = 0,
                          limit: Optional[int] = None) -> List[LedgerRow]:
        """Rows of the epochs by id, from after `after_id`, at most `limit` of them."""
    async def claim_ledger(self, claim_id: int) -> List[LedgerRow]: ...
    async def claim_points(self, claim_id: int) -> Dict[str, float]: ...
    async def claims_for_event(self, event_id: int, statuses: Sequence[str]) -> List[ClaimRow]: ...
    async def claims_for_events(self, event_ids: Sequence[int],
                                statuses: Sequence[str]) -> List[ClaimRow]: ...
    async def claims_to_settle(self, now_ms: int, limit: int = 200) -> List[ClaimRow]: ...
    async def update_event(self, event_id: int, **fields) -> None: ...
    async def add_facts(self, rows: Sequence[EventFactRow]) -> None: ...
    async def event_facts(self, event_id: int) -> List[EventFactRow]: ...
    async def update_facts(self, claim_id: int, status: str,
                           fields: Optional[Sequence[str]] = None) -> None: ...
    async def add_scoop_candidate(self, row: ScoopCandidateRow) -> Optional[ScoopCandidateRow]: ...
    async def scoop_candidates(self, scoop_id: int,
                               statuses: Optional[Sequence[str]] = None
                               ) -> List[ScoopCandidateRow]: ...
    async def update_scoop_candidate(self, candidate_id: int, **fields) -> None: ...
    async def add_stage(self, event_id: int, stage: str, claim_id: Optional[int],
                        at_ms: int) -> bool: ...
    async def get_attestation(self, signer: str, epoch: int) -> Optional[dict]: ...
    async def put_attestation(self, signer: str, epoch: int, body: dict,
                              issued_ms: Optional[int] = None) -> None:
        """Stored once per signer and epoch, issued at issued_ms (default now). A sealed
        epoch keeps its seal's time."""
    async def attestation_issued_ms(self, signer: str, epoch: int) -> Optional[int]:
        """When a signed epoch was issued: its seal's cut. None until it is signed."""
    async def seal(self, signer: str, epoch: int, cut_ms: int) -> None:
        """Mark an epoch closed to new rows, with its quality cut, before it is signed."""
    async def drop_carry(self, signer: str, epoch: int) -> int:
        """Inside the seal's transaction: delete the carry rows of an epoch not yet sealed or
        signed, and return how many there were. Raises for a sealed or signed epoch."""
    async def sealed_ms(self, signer: str, epoch: int) -> Optional[int]:
        """The cut of a sealed or signed epoch, else None."""
    async def latest_seal_ms(self, signer: str) -> Optional[int]:
        """The cut of the last epoch sealed, else None."""
    async def last_sealed_epoch(self, signer: str) -> Optional[int]:
        """The last epoch sealed or signed, else None."""
    async def put_reverify(self, row: ReverifyRow) -> None: ...
    async def add_reverify_pull(self, validator: str, epoch: int, at_ms: int) -> None: ...
    async def reverify_claims(self, validator: str, epoch: int) -> set: ...
    async def add_reverify_report(self, validator: str, epoch: int, at_ms: int) -> None: ...
    async def reverify_reports(self, epochs: Sequence[int]) -> Dict[Tuple[str, int], int]: ...
    async def last_attestation_epoch(self, signer: str) -> Optional[int]:
        """The last epoch signed; a sealed one not yet signed does not count."""
    async def get_event(self, event_id: int) -> Optional[EventRecord]: ...
    async def event_by_identity(self, keys: Sequence[str],
                                fingerprint: str) -> Optional[EventRecord]: ...
    async def event_candidates(self, date_lo: date, date_hi: date, actor_keys: Sequence[str],
                               event_types: Sequence[str],
                               event_date: date) -> List[EventRecord]: ...
    async def add_event(self, rec: EventRecord) -> EventRecord: ...
    async def events_by_source(self, source_url: str, event_type: str,
                               event_date: date) -> List[EventRecord]:
        """Events of this type and date that a claim on this URL, not rejected, is on."""
    async def dead_lines(self, before_ms: int, limit: int = 500) -> List[int]:
        """Lines opened before `before_ms` with no claim left but rejected ones and no ledger
        row, oldest first."""
    async def drop_lines(self, event_ids: Sequence[int]) -> int:
        """Delete the given lines that are still dead; returns how many."""
    async def prize_docs(self, since_ms: int,
                         probe: Optional[Tuple[str, str, int, List[str]]] = None) -> List[str]: ...
    async def add_source_fetch(self, row: SourceFetchRow) -> SourceFetchRow: ...
    async def update_source_fetch(self, fetch_id: int, **fields) -> None: ...
    async def source_fetches(self, claim_id: int) -> List[SourceFetchRow]: ...
    async def fetches_since(self, since_ms: int, limit: int = 100_000) -> List[SourceFetchRow]: ...
    async def won_by_host(self, since_ms: int,
                          hour_ms: int) -> List[Tuple[str, str, int, int]]: ...
    async def held_claims(self, limit: int = 500) -> List[ClaimRow]: ...
    async def add_judge_item(self, row: JudgeItemRow) -> JudgeItemRow: ...
    async def judge_item(self, key: str) -> Optional[JudgeItemRow]: ...
    async def judge_items(self, status: str = "pending",
                          limit: int = 500) -> List[JudgeItemRow]: ...
    async def update_judge_item(self, item_id: int, status: str) -> None: ...
    async def judge_items_count(self, hotkey: str, since_ms: int) -> int: ...
    async def add_judge_post(self, row: JudgePostRow) -> Optional[JudgePostRow]: ...
    async def judge_posts(self, item_ids: Sequence[int]) -> List[JudgePostRow]: ...
    async def judge_verdict(self, key: str) -> Optional[dict]: ...
    async def add_judge_verdict(self, key: str, claim_id: Optional[int], record: dict) -> None: ...
    async def claims_by_source(self, source_id: int, statuses: Sequence[str]) -> List[ClaimRow]: ...
    async def sources(self, domain: Optional[str] = None) -> List[SourceRow]: ...
    async def get_source(self, source_id: int) -> Optional[SourceRow]: ...
    async def sources_by_ids(self, source_ids: Sequence[int]) -> List[SourceRow]: ...
    async def add_source(self, row: SourceRow) -> SourceRow: ...
    async def update_source(self, source_id: int, **fields) -> None: ...
    async def get_owner(self, owner_id: str) -> Optional[OwnerRow]: ...
    async def put_owner(self, row: OwnerRow) -> None: ...
    async def source_trust(self, source_id: Optional[int] = None) -> List[SourceTrustRow]: ...
    async def put_source_trust(self, rows: Sequence[SourceTrustRow]) -> None: ...
    async def add_source_event(self, row: SourceEventRow) -> SourceEventRow: ...
    async def source_events(self, source_id: Optional[int] = None,
                            event_id: Optional[int] = None,
                            claim_id: Optional[int] = None) -> List[SourceEventRow]: ...
    async def source_events_for(self, event_ids: Sequence[int]) -> List[SourceEventRow]: ...
    async def page_rules(self) -> List[PageRuleRow]: ...
    async def add_page_rule(self, row: PageRuleRow) -> PageRuleRow: ...
    async def add_trust_log(self, row: TrustLogRow) -> None: ...
    async def trust_log(self, source_id: Optional[int] = None, actor: Optional[str] = None,
                        since_ms: Optional[int] = None) -> List[TrustLogRow]: ...
    async def add_answer_items(self, rows: Sequence[AnswerKeyRow]) -> List[AnswerKeyRow]: ...
    async def answer_items(self, statuses: Sequence[str], observed_since_ms: Optional[int] = None,
                           limit: int = 500) -> List[AnswerKeyRow]: ...
    async def update_answer_item(self, item_id: int, **fields) -> None: ...
    async def add_accuracy_check(self, row: AccuracyCheckRow) -> bool: ...
    async def accuracy_checks(self, since_ms: int, hotkeys: Optional[Iterable[str]] = None,
                              category: Optional[str] = None) -> List[AccuracyCheckRow]: ...
    async def put_miner_accuracy(self, rows: Sequence[MinerAccuracyRow]) -> None: ...
    async def miner_accuracy(self, hotkey: Optional[str] = None) -> List[MinerAccuracyRow]: ...
    async def claims_by_settle(self, since_ms: int, until_ms: int,
                               statuses: Sequence[str]) -> List[ClaimRow]: ...
    async def event_stages(self, event_id: int) -> List[Tuple[str, Optional[int], int]]: ...
    async def list_events(self, q: EventQuery) -> List[EventRecord]: ...
    async def event_languages(self, ids: Sequence[int]) -> Dict[int, str]: ...
    async def narratives(self) -> List[dict]: ...
    async def sync_narratives(self, rows: Sequence[dict]) -> int: ...
    async def link_storylines(self, event_id: int, narrative_ids: Sequence[int]) -> None: ...
    async def add_feed(self, row: FeedRow) -> FeedRow: ...
    async def feed(self, after_seq: int = 0, until_ms: Optional[int] = None,
                   event_id: Optional[int] = None, category: Optional[str] = None,
                   event_type: Optional[str] = None, entity_keys: Sequence[str] = (),
                   limit: int = 500) -> List[FeedRow]: ...
    async def api_key_owner(self, key_hash: str) -> Optional[str]: ...
    async def add_api_key(self, key_hash: str, owner_id: str) -> None: ...
    async def revoke_api_keys(self, owner_id: Optional[str] = None,
                              key_hash: Optional[str] = None) -> int: ...
    async def registry_entities(self) -> List[EntityRecord]: ...
    async def put_entity(self, record: EntityRecord) -> None: ...
    async def miner_stats(self, since_ms: int, until_ms: int,
                          category: Optional[str] = None) -> Dict[str, MinerStats]: ...
    async def claims_page(self, until_ms: int, hotkey: Optional[str] = None,
                          route: Optional[str] = None, status: Optional[str] = None,
                          category: Optional[str] = None, since_ms: Optional[int] = None,
                          before_id: Optional[int] = None, limit: int = 50,
                          event_type: Optional[str] = None,
                          reason: Optional[str] = None) -> List[ClaimRow]: ...
    async def banded_claims(self, since_ms: int) -> List[ClaimRow]: ...
    async def claims_of_types(self, since_ms: int,
                              event_types: Sequence[str]) -> List[ClaimRow]: ...
    async def ledger_for_claims(self, claim_ids: Sequence[int]) -> List[LedgerRow]: ...
    async def reverify_for_claims(self, claim_ids: Sequence[int]) -> List[ReverifyRow]: ...
    async def fetches_for_claims(self, claim_ids: Sequence[int]) -> List[SourceFetchRow]: ...
    async def claims_by_ids(self, claim_ids: Sequence[int]) -> List[ClaimRow]: ...
    async def judge_items_for_claims(self, claim_ids: Sequence[int]) -> List[JudgeItemRow]: ...
    async def judge_posts_since(self, since_ms: int) -> List[Tuple[int, JudgePostRow]]: ...
    async def candidates_for_scoops(self, scoop_ids: Sequence[int]) -> List[ScoopCandidateRow]: ...
    async def reverify_reports_since(self, since_ms: int) -> Dict[Tuple[str, int], int]: ...
    async def reverify_in_epochs(self, epochs: Sequence[int]) -> List[ReverifyRow]: ...
    async def enrich_candidates(self, confidences: Sequence[str], since_ms: int, until_ms: int,
                                limit: int) -> List[Tuple[EventRecord, Optional[str]]]:
        """Events published in [since_ms, until_ms], not held, with no analysis row and one
        of the confidences or unverified with no first claim (a scoop), oldest first; a scoop
        with the owner (coldkey, else hotkey) of its first won scoop claim."""
    async def add_analyses(self, kind: str, ids: Sequence[int], run_ms: int,
                           backfill: bool = False, status: str = "pending",
                           error: Optional[str] = None) -> int:
        """Rows for the subjects that have none; returns how many were added."""
    async def reopen_analyses(self, confidences: Sequence[str], run_ms: int) -> int:
        """Skipped event rows whose event now has one of the confidences and no hold, back to
        pending."""
    async def take_analyses(self, kind: str, limit: int, lease_ms: int, now_ms: int,
                            backfill: bool) -> List[AnalysisRow]:
        """Due rows of a kind, pending or with a lapsed lease, marked running with one more
        attempt; backfill rows only when `backfill`, after the others."""
    async def finish_analysis(self, row: AnalysisRow,
                              embedding: Optional[Sequence[float]] = None) -> bool:
        """Store a taken row's outcome and embedding, if the row is still running on the same
        attempt; for an event also its summary, sentiment and embedding on the event. A store
        with a clock stamps done_ms with the time of the save."""
    async def defer_analysis(self, kind: str, subject_id: int, attempts: int, run_ms: int,
                             error: Optional[str], count: bool = True) -> bool:
        """Back to pending at run_ms, if still running on that attempt; `count` False gives
        the attempt back."""
    async def get_analysis(self, kind: str, subject_id: int) -> Optional[AnalysisRow]: ...
    async def touch_analysis(self, kind: str, subject_id: int) -> bool:
        """A done row saved again now, so /analysis serves it once more (an event shown again
        after a hold); False when there is none."""
    async def analysis_spend(self, day: date, scope: str) -> float: ...
    async def add_analysis_spend(self, day: date, scope: str, usd: float) -> None: ...
    async def analysis_page(self, kind: Optional[str], after: Optional[Tuple[int, str, int]],
                            limit: int, now_ms: int, settled_only: bool = True) -> List[dict]:
        """Done analyses saved more than DONE_LAG_MS ago, an event's only while it is published
        and not held, after the (done_ms, kind, id) cursor in that order, each as a dict of
        its columns (embedding a list) with its subject: title, url, published_ms,
        first_seen_ms, lang, outlet, and an event's id, event_type, category, confidence and
        event_date. An event's url is its first claim's page once that claim has settled by
        now_ms, or at once when not `settled_only`; its published_ms is when it was
        published."""
    async def add_source_feed(self, row: SourceFeed) -> SourceFeed:
        """The feed with this kind and url (or handle), added if new."""
    async def add_feed_items(self, items: Sequence[FeedItem]) -> List[FeedItem]:
        """The items whose url_norm is new, with their ids."""
    async def get_feed_item(self, item_id: int) -> Optional[FeedItem]: ...
    async def feed_item_candidates(self, since_ms: int, until_ms: int,
                                   limit: int) -> List[int]:
        """Feed items first seen in [since_ms, until_ms] with no analysis row, oldest first."""
    async def unlinked_feed_items(self, since_ms: int, after: Optional[Tuple[int, int]],
                                  limit: int) -> List[FeedItem]:
        """Feed items first seen since since_ms with no event, in (first_seen_ms, id) order
        after `after`."""
    async def link_feed_item(self, item_id: int, claim_id: int,
                             event_id: Optional[int]) -> None: ...
    async def claims_at_urls(self, urls: Sequence[str]) -> List[ClaimRow]:
        """Claims whose source_url is exactly one of the urls."""
    async def read_only_json(self, sql: str, timeout_ms: int):
        """The one value `sql` selects, run read only and cut off after timeout_ms."""
    async def similar_events(self, event_id: Optional[int], vector: Optional[list],
                             limit: int, now_ms: int) -> List[dict]:
        """The published events nearest an event's embedding, or `vector`, closest first."""
