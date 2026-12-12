"""magpie's vendor store reading: Shopify addresses and images, product
extraction, and what `magpie store` writes."""

import json
from datetime import UTC, datetime

import httpx
import pytest

from aviary.magpie import ingest, store
from aviary.magpie.fetch import Fetcher
from aviary.magpie.shopify import (
    STORES,
    ListingError,
    content_hash,
    html_text,
    list_products,
    original_image_url,
    still_sold,
)
from aviary.magpie.store import ImageChecker, StoreRun, gone_rows
from aviary.magpie.vendor import (
    EXTRACTOR_VERSION,
    ProductIndex,
    extract_product,
    kit_of,
    match_profile,
    payload_images,
    skip_reason,
)

NOVELKEYS = STORES["novelkeys"]
CDN = "https://cdn.shopify.com/s/files/1/3099/8088/files"
PROFILES = [
    {"profile_id": "gmk", "name": "CYL", "profile": "Cherry"},
    {"profile_id": "mtnu", "name": "MTNU", "profile": "MTNU"},
    {"profile_id": "keykobo", "name": "KKB", "profile": "Cherry"},
    {"profile_id": "dcs", "name": "DCS", "profile": "DCS"},
]


def product(**overrides):
    base = {
        "id": 11394175828135,
        "title": "GMK CYL Draco",
        "handle": "gmk-cyl-draco",
        "body_html": "<p>Draco by <b>someone</b>.</p><p>Ships Q3.</p>",
        "published_at": "2026-11-27T10:00:29-05:00",
        "updated_at": "2026-12-06T09:13:43-05:00",
        "product_type": "Keycap Set",
        "images": [
            {"src": f"{CDN}/GMK_CYL_Draco_1.jpg?v=1795803370"},
            {"src": f"{CDN}/GMK_CYL_Draco_4.jpg?v=1795803772"},
        ],
        "variants": [
            {
                "title": "TKL Base",
                "price": "129.00",
                "available": True,
                "featured_image": {"src": f"{CDN}/GMK_CYL_Draco_4.jpg?v=1795803772"},
            },
            {
                "title": "Novelties",
                "price": "49.00",
                "available": True,
                "featured_image": {"src": f"{CDN}/GMK_CYL_Draco_6.jpg?v=1795803605"},
            },
        ],
    }
    return {**base, **overrides}


# Images


@pytest.mark.parametrize(
    ("url", "original"),
    [
        (
            "https://novelkeys.com/cdn/shop/files/LATIN_TKL_AD_3000x.png?v=1782991296",
            "https://novelkeys.com/cdn/shop/files/LATIN_TKL_AD.png",
        ),
        (f"{CDN}/Nov.png?v=1796361403", f"{CDN}/Nov.png"),
        (f"{CDN}/Nov_x800.jpg", f"{CDN}/Nov.jpg"),
        (f"{CDN}/Nov_1024x1024_crop_center@2x.png?v=1", f"{CDN}/Nov.png"),
        # a size-like part that is not at the end of the name stays
        (f"{CDN}/Kit_100x_Base.png?v=1", f"{CDN}/Kit_100x_Base.png"),
        # not a Shopify file
        (
            "https://i.imgur.com/abc_3000x.png?v=1",
            "https://i.imgur.com/abc_3000x.png?v=1",
        ),
    ],
)
def test_original_image_url(url, original):
    assert original_image_url(url) == original


def checker(handler, sleeps=None):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    sleep = sleeps.append if sleeps is not None else lambda _: None
    return ImageChecker(client=client, delay=0, backoff=1, sleep=sleep)


def test_a_loading_original_replaces_the_served_image():
    calls = []

    def handler(request):
        calls.append((request.method, str(request.url)))
        return httpx.Response(200, headers={"content-type": "image/png"})

    check = checker(handler)
    served = f"{CDN}/Nov_3000x.png?v=1"
    assert check.original(served) == f"{CDN}/Nov.png"
    assert check.original(served) == f"{CDN}/Nov.png"
    assert calls == [("HEAD", f"{CDN}/Nov.png")]
    assert check.fallbacks == []


def test_an_original_that_does_not_load_keeps_the_served_image():
    check = checker(lambda request: httpx.Response(404, text="Not found"))
    served = f"{CDN}/Gone.png?v=1"
    assert check.original(served) == served
    assert check.fallbacks == [served]


def test_a_page_is_not_an_image():
    check = checker(
        lambda request: httpx.Response(200, headers={"content-type": "text/html"})
    )
    assert check.original(f"{CDN}/Nov.png?v=1") == f"{CDN}/Nov.png?v=1"


def test_head_refused_falls_back_to_get_and_429_is_retried():
    responses = iter(
        [
            httpx.Response(429),
            httpx.Response(405),
            httpx.Response(200, headers={"content-type": "image/jpeg"}),
        ]
    )
    methods = []

    def handler(request):
        methods.append(request.method)
        return next(responses)

    sleeps = []
    assert checker(handler, sleeps).original(f"{CDN}/A.jpg?v=1") == f"{CDN}/A.jpg"
    assert methods == ["HEAD", "HEAD", "GET"]
    assert sleeps == [1]


def test_an_image_already_original_is_not_checked():
    check = checker(lambda request: pytest.fail("no request expected"))
    assert check.original(f"{CDN}/A.jpg") == f"{CDN}/A.jpg"


# Store addresses and listing


@pytest.mark.parametrize(
    ("url", "handle"),
    [
        ("https://novelkeys.com/products/gmk-olive-r2", "gmk-olive-r2"),
        (
            "https://novelkeys.xyz/collections/frontpage/products/gmk-camping-gb-r2",
            "gmk-camping-gb-r2",
        ),
        ("https://www.novelkeys.xyz/products/GMK-X?variant=1", "gmk-x"),
        ("https://geekhack.org/index.php?topic=1", None),
        ("https://novelkeys.com/collections/keycaps", None),
        (None, None),
    ],
)
def test_handle_of(url, handle):
    assert NOVELKEYS.handle_of(url) == handle


def store_site(pages):
    """robots.txt allows everything; products.json pages come from `pages`."""
    requested = []

    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /cart\n")
        requested.append(str(request.url))
        page = int(request.url.params["page"])
        return pages[page - 1]

    client = httpx.Client(transport=httpx.MockTransport(handler))
    fetcher = Fetcher(
        client=client, delay=0, sleep=lambda _: None, base_url=NOVELKEYS.base_url
    )
    return fetcher, requested


def products_page(*ids):
    return httpx.Response(200, json={"products": [{"id": i} for i in ids]})


def test_products_are_listed_until_an_empty_page():
    fetcher, requested = store_site(
        [products_page(1, 2), products_page(3), products_page()]
    )
    assert [p["id"] for p in list_products(fetcher, NOVELKEYS)] == [1, 2, 3]
    assert requested[0] == "https://novelkeys.com/products.json?limit=250&page=1"
    assert len(requested) == 3


def test_a_page_that_repeats_products_is_refused():
    fetcher, _ = store_site([products_page(1, 2), products_page(1, 2)])
    with pytest.raises(ListingError, match="repeats"):
        list_products(fetcher, NOVELKEYS)


def test_a_list_that_shifted_while_read_is_read_again():
    # a product added between page 1 and page 2 repeats the last of page 1
    answers = iter(
        [
            products_page(1, 2),
            products_page(2, 3),
            products_page(9, 1),
            products_page(2, 3),
            products_page(),
        ]
    )
    fetcher = product_site(lambda request: next(answers))
    assert [p["id"] for p in list_products(fetcher, NOVELKEYS)] == [9, 1, 2, 3]


def test_a_page_that_is_not_a_product_list_is_refused():
    fetcher, _ = store_site([httpx.Response(200, text="<html>Shop closed</html>")])
    with pytest.raises(ListingError, match="not a product list"):
        list_products(fetcher, NOVELKEYS)


def test_content_hash_ignores_stock_and_timestamps():
    first = product()
    restocked = product(updated_at="2026-12-07T00:00:00-05:00")
    restocked["variants"] = [{**v, "available": False} for v in first["variants"]]
    assert content_hash(first) == content_hash(restocked)
    repriced = product()
    repriced["variants"] = [{**first["variants"][0], "price": "139.00"}]
    assert content_hash(first) != content_hash(repriced)


def test_html_text_keeps_paragraphs():
    assert html_text("<p>Draco  by <b>X</b>.</p><p>Ships Q3.</p>") == (
        "Draco by\nX\n.\nShips Q3."
    )
    assert html_text("") == ""


# Extraction


@pytest.mark.parametrize(
    ("variant", "kit"),
    [
        ("Base", ("base", None)),
        ("Default Title", ("base", None)),
        ("TKL Base", ("base", "TKL Base")),
        ("Novelty", ("novelties", None)),
        ("Spacebar", ("spacebars", None)),
        ("Red Spacebars", ("spacebars", "Red Spacebars")),
        ("Numpad + ISO", ("numpad", "Numpad + ISO")),
        ("Hiragana - Alphas", ("alphas", "Hiragana - Alphas")),
        ("40s Ortholinear Base", ("forties", "40s Ortholinear Base")),
        ("Extension", ("extensions", None)),
        ("Novelty Kit", ("novelties", None)),
        ("The Novelties", ("novelties", None)),
        ("Novelties Kit - $45", ("novelties", None)),
        ("Novelties $45", ("novelties", None)),
        ("Spacebars 2", ("spacebars", "Spacebars 2")),
        ("Spacebars Pack", ("spacebars", None)),
        ("Accent Keys", ("accent", None)),
        ("Base Kit", ("base", None)),
        ("Fourties", ("forties", None)),
        ("Modifiers", ("mods", None)),
        ("Internationals", ("international", None)),
        ("Dark Novelties", ("novelties", "Dark Novelties")),
        ("Glarses Novelties", ("novelties", "Glarses Novelties")),
        ("Extension Accents", ("extensions", "Extension Accents")),
        ("Battleship", (None, "Battleship")),
    ],
)
def test_kit_of(variant, kit):
    assert kit_of(variant) == kit


@pytest.mark.parametrize(
    ("title", "profile_id", "rest"),
    [
        ("GMK CYL Draco", "gmk", "Draco"),
        ("CYL Zombie", "gmk", "Zombie"),
        ("GMK MTNU 1976", "mtnu", "1976"),
        ("Key Kobo Darling", "keykobo", "Darling"),
        ("Cherry RAW", None, "Cherry RAW"),
    ],
)
def test_match_profile(title, profile_id, rest):
    match = match_profile(title, PROFILES)
    assert (match.profile or {}).get("profile_id") == profile_id
    assert " ".join(match.rest) == rest


@pytest.mark.parametrize(
    ("title", "profile_id", "rest"),
    [
        ("Signature Plastics Pastel", "sa", "Pastel"),
        ("Signature Plastics DSA Foo", "dsa", "Foo"),
    ],
)
def test_a_profile_code_after_an_alias_wins(title, profile_id, rest):
    profiles = [
        *PROFILES,
        {"profile_id": "sa", "name": "SA", "profile": "SA"},
        {"profile_id": "dsa", "name": "DSA", "profile": "DSA"},
    ]
    match = match_profile(title, profiles)
    assert match.profile["profile_id"] == profile_id
    assert " ".join(match.rest) == rest


def test_extract_product():
    extraction = extract_product(product(), NOVELKEYS, PROFILES)
    assert extraction.key == "gmk/draco"
    assert extraction.missing == []
    keyset = extraction.payload["keyset"]
    assert keyset == {
        "profile_id": "gmk",
        "name": "Draco",
        "slug": "draco",
        "designer": None,
        "sculpt": "1-1-2-3-4-4",
        "img": f"{CDN}/GMK_CYL_Draco_1.jpg?v=1795803370",
        "url": "https://novelkeys.com/products/gmk-cyl-draco",
        "status": "Confirmed",
        "ic_date": None,
        "description": "Draco by\nsomeone\n.\nShips Q3.",
    }
    assert extraction.payload["kits"] == [
        {
            "kit_id": "base",
            "name": "TKL Base",
            "img": f"{CDN}/GMK_CYL_Draco_4.jpg?v=1795803772",
            "price": 129.0,
        },
        {
            "kit_id": "novelties",
            "name": None,
            "img": f"{CDN}/GMK_CYL_Draco_6.jpg?v=1795803605",
            "price": 49.0,
        },
    ]
    assert extraction.confidence["kits"] == 0.8


def test_extract_product_maps_the_images_it_uses():
    extraction = extract_product(
        product(), NOVELKEYS, PROFILES, image_url=original_image_url
    )
    assert extraction.payload["keyset"]["img"] == f"{CDN}/GMK_CYL_Draco_1.jpg"
    assert [k["img"] for k in extraction.payload["kits"]] == [
        f"{CDN}/GMK_CYL_Draco_4.jpg",
        f"{CDN}/GMK_CYL_Draco_6.jpg",
    ]
    assert payload_images(product()) == [
        f"{CDN}/GMK_CYL_Draco_1.jpg?v=1795803370",
        f"{CDN}/GMK_CYL_Draco_4.jpg?v=1795803772",
        f"{CDN}/GMK_CYL_Draco_6.jpg?v=1795803605",
    ]


def test_a_single_variant_takes_the_cover_and_several_without_images_are_unsure():
    single = product(variants=[{"title": "Default Title", "price": "70.00"}])
    extraction = extract_product(single, NOVELKEYS, PROFILES)
    assert extraction.payload["kits"] == [
        {
            "kit_id": "base",
            "name": None,
            "img": f"{CDN}/GMK_CYL_Draco_1.jpg?v=1795803370",
            "price": 70.0,
        }
    ]
    assert extraction.confidence["kits"] == 0.8
    several = product(
        variants=[{"title": "Base", "price": "1"}, {"title": "Alphas", "price": "2"}]
    )
    assert extract_product(several, NOVELKEYS, PROFILES).confidence["kits"] == 0.4


def test_an_unknown_profile_is_reported_with_its_code():
    extraction = extract_product(product(title="DSA Milkshake"), NOVELKEYS, PROFILES)
    assert extraction.profile_id is None
    assert extraction.profile_code == "DSA"
    assert extraction.payload["keyset"]["name"] == "DSA Milkshake"
    assert extraction.missing == ["profile (no Keebdex profile for DSA)"]


@pytest.mark.parametrize(
    "title",
    [
        "CYL Finer Things R2 Artisans",
        "GMK Leftover Sale",
        "GMK Child Kits",
        "GMK 2Pack",
        "GMK CYL Mini Orange Accent Pack",
        "GMK Advent Calendar",
    ],
)
def test_products_that_are_not_keysets(title):
    assert skip_reason(product(title=title)).startswith("not a keyset")


@pytest.mark.parametrize(
    "title",
    [
        "GMK Centinela Extension Kit",
        "CYL OG Extensions",
        "CYL WoB Extensions",
        "JTK Classic FC R2 Extras",
        "CYL WoB Essentials",
    ],
)
def test_kits_for_another_keyset_are_not_keysets(title):
    assert skip_reason(product(title=title)).startswith("kits for another keyset")


@pytest.mark.parametrize(
    "title",
    [
        "GMK CYL Draco",
        "CYL Extended 2048",
        "GMK Packrat",
        "CYL Extras Dolch",
        "GMK Jetpack",
        "GMK CYL Wolfpack",
        # the add-on word is the whole name
        "GMK Essentials",
        "CYL Extras",
    ],
)
def test_keysets_are_not_skipped(title):
    assert skip_reason(product(title=title), PROFILES) is None


def test_keysets_match_by_any_store_url_then_by_key():
    keysets = [
        {
            "profile_id": "gmk",
            "slug": "mr.-sleeves-r2",
            "profile_keyset_id": "gmk/mr.-sleeves-r2",
            "url": "https://novelkeys.xyz/collections/frontpage/products/gmk-mr-sleeves-r2",
        },
        {
            "profile_id": "gmk",
            "slug": "draco",
            "profile_keyset_id": "gmk/draco",
            "url": None,
        },
    ]
    index = ProductIndex(NOVELKEYS, keysets)
    by_url = index.match("gmk-mr-sleeves-r2", "gmk/mr-sleeves-r2")
    assert by_url["profile_keyset_id"] == "gmk/mr.-sleeves-r2"
    assert index.match("gmk-cyl-draco", "gmk/draco")["profile_keyset_id"] == "gmk/draco"
    assert index.match("gmk-cyl-new", "gmk/new") is None
    # the key as url_slugify makes it now
    legacy = ProductIndex(NOVELKEYS, [{**keysets[1], "slug": "hi!-viz-r2"}])
    assert legacy.match("gmk-cyl-hi-viz-r2", "gmk/hi-viz-r2") is not None


# What a run writes


NOW = datetime(2026, 12, 6, tzinfo=UTC)


class Recorder:
    def __init__(self, monkeypatch, next_id=7, saved=ingest.ADDED):
        self.threads, self.candidates = [], []

        def upsert_thread(client, row, dry_run):
            self.threads.append(row)
            return None if dry_run else next_id

        def save_candidate(client, candidate, dry_run):
            self.candidates.append(candidate)
            return saved

        monkeypatch.setattr(ingest, "upsert_thread", upsert_thread)
        monkeypatch.setattr(ingest, "save_candidate", save_candidate)


def run(stored=None, made=(), keysets=(), dry_run=False):
    images = checker(
        lambda request: httpx.Response(200, headers={"content-type": "image/jpeg"})
    )
    return StoreRun(
        client=None,
        store=NOVELKEYS,
        profiles=PROFILES,
        index=ProductIndex(NOVELKEYS, list(keysets)),
        stored=stored or {},
        made=set(made),
        checker=images,
        dry_run=dry_run,
    )


def stored_thread(item, **overrides):
    return {
        "id": 7,
        "external_id": str(item["id"]),
        "content_hash": content_hash(item),
        "gone_at": None,
        "ignored_at": None,
        **overrides,
    }


def test_a_new_product_is_stored_with_original_images_and_proposed(monkeypatch):
    recorder = Recorder(monkeypatch)
    store_run = run()
    item = product()
    store_run.save(item, NOW)
    [thread] = recorder.threads
    assert thread["source"] == "novelkeys"
    assert thread["external_id"] == "11394175828135"
    assert thread["author"] == "NovelKeys"
    assert thread["board"] is None
    assert thread["next_fetch_at"] is None
    assert thread["changed_at"] == NOW.isoformat()
    assert thread["posted_at"] == "2026-11-27T15:00:29+00:00"
    assert thread["images"] == [
        f"{CDN}/GMK_CYL_Draco_1.jpg",
        f"{CDN}/GMK_CYL_Draco_4.jpg",
    ]
    assert json.loads(thread["raw_body"]) == item
    [candidate] = recorder.candidates
    assert candidate["thread_id"] == 7
    assert candidate["extractor_version"] == EXTRACTOR_VERSION
    assert candidate["content_hash"] == content_hash(item)
    assert candidate["match_key"] is None
    assert candidate["payload"]["keyset"]["img"] == f"{CDN}/GMK_CYL_Draco_1.jpg"
    assert store_run.counters.threads_new == 1
    assert store_run.counters.candidates == 1


def test_an_unchanged_product_with_its_candidate_writes_nothing(monkeypatch):
    recorder = Recorder(monkeypatch)
    item = product()
    thread = stored_thread(item)
    store_run = run(
        stored={thread["external_id"]: thread},
        made={(7, EXTRACTOR_VERSION, content_hash(item))},
    )
    store_run.save(item, NOW)
    assert recorder.threads == []
    assert recorder.candidates == []


def test_a_new_extractor_proposes_an_unchanged_product_again(monkeypatch):
    recorder = Recorder(monkeypatch)
    item = product()
    thread = stored_thread(item)
    store_run = run(
        stored={thread["external_id"]: thread},
        made={(7, "store-0", content_hash(item))},
    )
    store_run.save(item, NOW)
    [row] = recorder.threads
    assert "changed_at" not in row
    assert len(recorder.candidates) == 1


@pytest.mark.parametrize(
    ("slug", "url"),
    [
        ("draco", "https://novelkeys.com/products/gmk-cyl-draco"),
        ("draco", None),
        # a slug made before url_slugify, with its punctuation
        ("dra.co", None),
    ],
)
def test_a_keyset_keebdex_has_gets_no_candidate(monkeypatch, slug, url):
    recorder = Recorder(monkeypatch)
    item = product(title="GMK CYL Dra.co") if "." in slug else product()
    keyset = {
        "profile_id": "gmk",
        "slug": slug,
        "profile_keyset_id": f"gmk/{slug}",
        "url": url,
    }
    store_run = run(keysets=[keyset])
    store_run.save(item, NOW)
    # still stored, with the images as served: nothing was checked
    [thread] = recorder.threads
    assert thread["images"][0].endswith("?v=1795803370")
    assert recorder.candidates == []
    assert store_run.counters.existing == 1


def test_a_waiting_candidate_is_matched_once_keebdex_has_the_keyset(monkeypatch):
    recorder = Recorder(monkeypatch)
    matched = []
    monkeypatch.setattr(
        ingest,
        "set_match_key",
        lambda client, candidate_id, key, dry_run: matched.append((candidate_id, key)),
    )
    item = product()
    thread = stored_thread(item)
    keyset = {"profile_id": "gmk", "slug": "draco", "profile_keyset_id": "gmk/draco"}
    store_run = run(
        stored={thread["external_id"]: thread},
        made={(7, EXTRACTOR_VERSION, content_hash(item))},
        keysets=[keyset],
    )
    store_run.waiting = {7: {"id": 31, "thread_id": 7, "match_key": None}}
    store_run.save(item, NOW)
    assert matched == [(31, "gmk/draco")]
    assert store_run.counters.rematched == 1
    assert recorder.candidates == []
    # matched already: nothing to write next run
    store_run.waiting[7]["match_key"] = "gmk/draco"
    store_run.save(item, NOW)
    assert len(matched) == 1


def test_a_product_under_an_unknown_profile_gets_no_candidate(monkeypatch):
    recorder = Recorder(monkeypatch)
    store_run = run()
    store_run.save(product(title="Cherry Olivia"), NOW)
    assert len(recorder.threads) == 1
    assert recorder.candidates == []
    assert store_run.counters.unknown_profiles == {"Cherry": ["Cherry Olivia"]}


def test_an_ignored_product_gets_no_candidate(monkeypatch):
    recorder = Recorder(monkeypatch)
    item = product(title="GMK CYL Draco R2")
    thread = stored_thread(product(), ignored_at=NOW.isoformat())
    run(stored={thread["external_id"]: thread}).save(item, NOW)
    assert len(recorder.threads) == 1
    assert recorder.candidates == []


def test_a_dry_run_of_a_new_product_counts_its_candidate(monkeypatch):
    recorder = Recorder(monkeypatch)
    store_run = run(dry_run=True)
    store_run.save(product(), NOW)
    assert len(recorder.threads) == 1
    assert recorder.candidates == []
    assert store_run.counters.candidates == 1


def test_a_product_back_in_the_list_is_no_longer_gone(monkeypatch):
    recorder = Recorder(monkeypatch)
    item = product()
    thread = stored_thread(item, gone_at="2026-11-01T00:00:00+00:00")
    store_run = run(
        stored={thread["external_id"]: thread},
        made={(7, EXTRACTOR_VERSION, content_hash(item))},
    )
    store_run.save(item, NOW)
    assert recorder.threads[0]["gone_at"] is None
    assert store_run.counters.threads_back == 1


def test_gone_rows_are_stored_products_no_longer_listed():
    stored = {
        "1": {"id": 1, "external_id": "1", "gone_at": None},
        "2": {"id": 2, "external_id": "2", "gone_at": None},
        "3": {"id": 3, "external_id": "3", "gone_at": "2026-01-01"},
    }
    assert [r["id"] for r in gone_rows(stored, {"1"})] == [2]


def product_site(answer):
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: (
                httpx.Response(200, text="User-agent: *\n")
                if request.url.path == "/robots.txt"
                else answer(request)
            )
        )
    )
    return Fetcher(
        client=client, delay=0, sleep=lambda _: None, base_url=NOVELKEYS.base_url
    )


@pytest.mark.parametrize(
    ("answer", "sold"),
    [
        (httpx.Response(404), False),
        (httpx.Response(200, json={"product": {"id": 5}}), True),
        # the handle is another product's now
        (httpx.Response(200, json={"product": {"id": 6}}), False),
        # can't tell: not marked gone
        (httpx.Response(403), True),
    ],
)
def test_still_sold(answer, sold):
    requested = []

    def handler(request):
        requested.append(request.url.path)
        return answer

    fetcher = product_site(handler)
    url = "https://novelkeys.com/collections/gmk/products/gmk-foo"
    assert still_sold(fetcher, NOVELKEYS, url, "5") is sold
    assert requested == ["/products/gmk-foo.json"]


def test_store_summary_lists_what_did_not_load():
    counters = store.Counters(products=3, keysets=2, candidates=1)
    images = checker(lambda request: httpx.Response(404))
    images.original(f"{CDN}/A.jpg?v=1")
    summary = store.store_summary(NOVELKEYS, False, counters, images, None)
    assert "Products listed: 3 (2 keycap sets)" in summary
    assert "Added keyset candidates: 1" in summary
    assert "1 did not load" in summary
    assert f"{CDN}/A.jpg?v=1" in summary
