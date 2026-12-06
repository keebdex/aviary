"""`magpie store <name>`: read the keycap sets a vendor store sells into
`ingest`, one thread per product and a keyset candidate for staff to review
in Keebdex's Discovered tab.

Every run reads the whole product list again (one or two requests). A
product is written only when it is new, changed, back after being gone, or
lacks a candidate of the current extractor; a run with nothing new writes
nothing. Candidates are never promoted here: staff approve them in Keebdex.
"""

import argparse
import json
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx
from supabase import Client

from aviary.common.db import Row, create_supabase
from aviary.common.http import create_http_client
from aviary.common.report import write_summary
from aviary.magpie import ingest, keebdex
from aviary.magpie.fetch import USER_AGENT, Fetcher, FetchError
from aviary.magpie.proposal import MODULE, Extraction
from aviary.magpie.shopify import (
    STORES,
    ListingError,
    Store,
    content_hash,
    image_src,
    list_products,
    original_image_url,
)
from aviary.magpie.summary import MAX_LISTED
from aviary.magpie.vendor import (
    EXTRACTOR_VERSION,
    ProductIndex,
    extract_product,
    is_keyset_product,
    published_at,
    skip_reason,
)

log = logging.getLogger(__name__)

# ingest.threads limits
MAX_NAME_CHARS = 200
MAX_IMAGES = 100
MAX_BODY_CHARS = 500_000
# Products stored as listed but missing from this run are marked gone only
# when this run lists at least this share of them: a store answering with a
# short list (a broken page, a filtered view) must not mark its catalog gone.
GONE_SHARE = 0.5


class ImageChecker:
    """Turns a store image into its original file (`original_image_url`)
    once that file is checked to load: a HEAD (a GET when HEAD is refused)
    answering 200 with an image type. Otherwise the image stays as the store
    served it. One request at a time, with a short delay (the files are on
    Shopify's CDN, not the store), and each URL checked once per run."""

    def __init__(
        self,
        client: httpx.Client | None = None,
        delay: float = 0.2,
        backoff: float = 2.0,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if client is None:
            client = create_http_client()
            client.headers["User-Agent"] = USER_AGENT
        self._client = client
        self._delay = delay
        self._backoff = backoff
        self._sleep = sleep
        self._checked: dict[str, bool] = {}
        self._last: float | None = None
        self.fallbacks: list[str] = []

    def close(self) -> None:
        self._client.close()

    @property
    def checked(self) -> int:
        return len(self._checked)

    def original(self, url: str) -> str:
        rewritten = original_image_url(url)
        if rewritten == url:
            return url
        if rewritten not in self._checked:
            self._checked[rewritten] = self._loads(rewritten)
            if not self._checked[rewritten]:
                log.warning("Image %s does not load; keeping %s", rewritten, url)
                self.fallbacks.append(url)
        return rewritten if self._checked[rewritten] else url

    def _loads(self, url: str) -> bool:
        for attempt in range(3):
            response = self._request("HEAD", url)
            if response is not None and response.status_code == 405:
                response = self._request("GET", url)
            if response is None or response.status_code in (429, 500, 502, 503, 504):
                self._sleep(self._backoff * 2**attempt)
                continue
            content_type = response.headers.get("content-type", "")
            return response.status_code == 200 and content_type.startswith("image/")
        return False

    def _request(self, method: str, url: str) -> httpx.Response | None:
        if self._last is not None:
            wait = self._delay - (time.monotonic() - self._last)
            if wait > 0:
                self._sleep(wait)
        self._last = time.monotonic()
        try:
            if method == "GET":
                # only the headers are read
                with self._client.stream("GET", url) as response:
                    return response
            return self._client.request(method, url)
        except httpx.TransportError as error:
            log.warning("Image %s: %s", url, error)
            return None


@dataclass
class Counters:
    products: int = 0
    keysets: int = 0
    threads_new: int = 0
    threads_changed: int = 0
    threads_back: int = 0
    candidates: int = 0
    candidates_restored: int = 0
    # matched to a keyset Keebdex has, and published before --max-age-days
    matched_old: int = 0
    gone: int = 0
    skipped: list[tuple[str, str]] = field(default_factory=list)
    unknown_profiles: dict[str, list[str]] = field(default_factory=dict)
    no_profile_code: int = 0

    def count_profile(self, extraction: Extraction, title: str) -> None:
        if extraction.profile_id is not None:
            return
        if extraction.profile_code is None:
            self.no_profile_code += 1
        else:
            self.unknown_profiles.setdefault(extraction.profile_code, []).append(title)


def thread_row(
    product: Row,
    store: Store,
    digest: str,
    extraction: Extraction | None,
    images: Sequence[str],
    changed: bool,
    now: datetime,
) -> Row:
    """The `ingest.threads` row of a product."""
    posted = published_at(product)
    body = json.dumps(product, ensure_ascii=False)
    if len(body) > MAX_BODY_CHARS:
        log.warning("Product %s: stored JSON cut", product["id"])
        body = body[:MAX_BODY_CHARS]
    name = extraction.name if extraction else None
    row = {
        "source": store.source,
        "external_id": str(product["id"]),
        "url": store.product_url(product["handle"]),
        "board": None,
        "title": product.get("title") or product["handle"],
        "author": store.name,
        "name": name[:MAX_NAME_CHARS] if name else None,
        "profile_id": extraction.profile_id if extraction else None,
        "images": list(images[:MAX_IMAGES]),
        "posted_at": posted.astimezone(UTC).isoformat() if posted else None,
        "raw_body": body,
        "content_hash": digest,
        "fetched_at": now.isoformat(),
        "listed_at": now.isoformat(),
        "next_fetch_at": None,
        "fetch_attempts": 0,
        "fetch_error": None,
        "gone_at": None,
    }
    if changed:
        row["changed_at"] = now.isoformat()
    return row


@dataclass
class StoreRun:
    client: Client
    store: Store
    profiles: list[Row]
    index: ProductIndex
    stored: dict[str, Row]
    made: set[tuple[int, str, str]]
    checker: ImageChecker
    matched_since: datetime
    dry_run: bool
    counters: Counters = field(default_factory=Counters)

    def save(self, product: Row, now: datetime) -> None:
        """Store a keycap-set product and add its candidate when needed."""
        stored = self.stored.get(str(product["id"]))
        digest = content_hash(product)
        thread_id = stored["id"] if stored else None
        changed = stored is None or stored.get("content_hash") != digest
        back = bool(stored and stored.get("gone_at"))
        if stored is None:
            self.counters.threads_new += 1
        elif changed:
            self.counters.threads_changed += 1
        if back:
            self.counters.threads_back += 1

        reason = skip_reason(product)
        if reason:
            self.counters.skipped.append((product.get("title") or "", reason))
        extraction = (
            None if reason else extract_product(product, self.store, self.profiles)
        )
        wanted = extraction is not None and self._wants_candidate(
            product, stored, digest, extraction
        )

        images = [
            image_src(i["src"]) for i in product.get("images") or [] if i.get("src")
        ]
        if wanted:
            # the images staff pick from: original files, checked
            images = [self.checker.original(url) for url in images]
            extraction = extract_product(
                product, self.store, self.profiles, self.checker.original
            )
        if changed or back or wanted:
            row = thread_row(
                product, self.store, digest, extraction, images, changed, now
            )
            saved_id = ingest.upsert_thread(self.client, row, self.dry_run)
            thread_id = saved_id or thread_id
        if not wanted or extraction is None:
            return

        self.counters.count_profile(extraction, product.get("title") or "")
        match = self.index.match(product["handle"], extraction.key)
        candidate = {
            "thread_id": thread_id,
            "module": MODULE,
            "extractor_version": EXTRACTOR_VERSION,
            "content_hash": digest,
            "payload": extraction.payload,
            "confidence": extraction.confidence,
            "match_key": match["profile_keyset_id"] if match else None,
        }
        if thread_id is None:
            # a dry run of a new product: nothing to read back
            log.info("[DRY RUN] Would add candidate: %s", ingest.dump(candidate))
            self.counters.candidates += 1
            return
        saved = ingest.save_candidate(self.client, candidate, self.dry_run)
        if saved == ingest.ADDED:
            self.counters.candidates += 1
        elif saved == ingest.RESTORED:
            self.counters.candidates_restored += 1

    def _wants_candidate(
        self, product: Row, stored: Row | None, digest: str, extraction: Extraction
    ) -> bool:
        """A product gets a candidate unless staff ignored it, this
        extraction exists already, or it is a keyset Keebdex has and was put
        on sale before `matched_since` (old products a store still lists
        would only fill the queue)."""
        if stored and stored.get("ignored_at"):
            return False
        if self.index.match(product["handle"], extraction.key) is not None:
            posted = published_at(product)
            if posted is None or posted < self.matched_since:
                self.counters.matched_old += 1
                return False
        if stored is None:
            return True
        return (stored["id"], EXTRACTOR_VERSION, digest) not in self.made


def gone_rows(stored: dict[str, Row], listed: set[str]) -> list[Row]:
    """Stored products, not marked gone yet, that the store no longer lists."""
    return [
        row
        for external_id, row in stored.items()
        if external_id not in listed and not row.get("gone_at")
    ]


def store_summary(
    store: Store,
    dry_run: bool,
    counters: Counters,
    checker: ImageChecker | None,
    max_age_days: int,
    error: str | None,
) -> str:
    would = "Would add" if dry_run else "Added"
    lines = [
        f"## magpie store {store.source}",
        "",
        f"- Products listed: {counters.products} ({counters.keysets} keycap sets)",
        f"- New products: {counters.threads_new}, changed: {counters.threads_changed}"
        f", listed again after being gone: {counters.threads_back}",
        f"- {would} keyset candidates: {counters.candidates}",
        f"- Keyset candidates waiting again: {counters.candidates_restored}",
        f"- Keysets Keebdex has, on sale for over {max_age_days} days (no"
        f" candidate): {counters.matched_old}",
        f"- {'Would mark' if dry_run else 'Marked'} gone (no longer listed):"
        f" {counters.gone}",
    ]
    if checker is not None:
        lines.append(
            f"- Original images checked: {checker.checked}"
            f" ({len(checker.fallbacks)} did not load, kept as served)"
        )
        lines += [f"  - {url}" for url in checker.fallbacks[:MAX_LISTED]]
    if counters.skipped:
        lines.append(f"- Not keysets: {len(counters.skipped)}")
        lines += [f"  - {t} ({r})" for t, r in counters.skipped[:MAX_LISTED]]
    if error:
        lines.append(f"- **Failed**: {error}")
    if counters.unknown_profiles or counters.no_profile_code:
        lines += ["", "### Unknown profiles", ""]
        by_count = sorted(
            counters.unknown_profiles.items(),
            key=lambda item: (-len(item[1]), item[0]),
        )
        for code, titles in by_count[:MAX_LISTED]:
            lines.append(f"- `{code}`: {len(titles)}: {'; '.join(titles[:3])}")
        if counters.no_profile_code:
            lines.append(f"- No profile code in the title: {counters.no_profile_code}")
    return "\n".join(lines)


def run_store(args: argparse.Namespace) -> int:
    store = STORES[args.store]
    client = create_supabase()
    profiles = keebdex.fetch_profiles(client)
    keysets = keebdex.fetch_keysets(client)
    if not profiles or not keysets:
        log.error(
            "Read %d profiles and %d keysets, nothing written",
            len(profiles),
            len(keysets),
        )
        return 1

    counters = Counters()
    fetcher = Fetcher(base_url=store.base_url)
    try:
        products = list_products(fetcher, store)
    except (FetchError, ListingError) as failure:
        error = f"listing {store.name}: {failure}"
        log.error("%s; nothing written", error)
        write_summary(
            store_summary(store, args.dry_run, counters, None, args.max_age_days, error)
        )
        return 1
    finally:
        fetcher.close()
    keyset_products = [p for p in products if is_keyset_product(p, store)]
    counters.products = len(products)
    counters.keysets = len(keyset_products)
    if not keyset_products:
        log.error("%s lists no keycap sets; nothing written", store.name)
        return 1

    stored = ingest.fetch_store_threads(client, store.source)
    now = datetime.now(UTC)
    checker = ImageChecker()
    run = StoreRun(
        client=client,
        store=store,
        profiles=profiles,
        index=ProductIndex(store, keysets),
        stored=stored,
        made=ingest.fetch_extractions(client, store.source),
        checker=checker,
        matched_since=now - timedelta(days=args.max_age_days),
        dry_run=args.dry_run,
        counters=counters,
    )
    try:
        for product in keyset_products:
            run.save(product, now)
    finally:
        checker.close()

    listed = {str(p["id"]) for p in keyset_products}
    gone = gone_rows(stored, listed)
    live = sum(1 for row in stored.values() if not row.get("gone_at"))
    if gone and len(listed & stored.keys()) < GONE_SHARE * live:
        log.warning(
            "Only %d of %d stored products listed; not marking %d gone",
            len(listed & stored.keys()),
            live,
            len(gone),
        )
    elif gone:
        ingest.mark_gone(client, gone, now, args.dry_run)
        counters.gone = len(gone)

    summary = store_summary(
        store, args.dry_run, counters, checker, args.max_age_days, None
    )
    log.info("\n%s", summary)
    write_summary(summary)
    return 0
