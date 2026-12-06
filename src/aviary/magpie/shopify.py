"""Vendor stores on Shopify: their addresses, the product list
(`products.json`), and the image URLs and HTML found in products."""

import hashlib
import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

from bs4 import BeautifulSoup

from aviary.common.db import Row
from aviary.magpie.fetch import Fetcher

# products.json returns at most this many products per page.
PAGE_LIMIT = 250
# A store lists a few hundred products; more pages than this means paging is
# broken (a store that ignores `page` returns page 1 forever).
MAX_PAGES = 40


@dataclass(frozen=True)
class Store:
    """A vendor store magpie reads."""

    # `ingest.threads.source`, and the command line name
    source: str
    # shown as the thread's author in Keebdex's Discovered tab
    name: str
    base_url: str
    # hosts the store answers on now or did before: keysets in Keebdex link
    # to products on any of them
    hosts: tuple[str, ...]
    # `product_type` of the products that are keycap sets
    keyset_type: str = "Keycap Set"

    def product_url(self, handle: str) -> str:
        return f"{self.base_url}/products/{handle}"

    def handle_of(self, url: str | None) -> str | None:
        """The product handle of a URL of this store
        (`/products/<handle>` or `/collections/<c>/products/<handle>`),
        or None."""
        if not url:
            return None
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower().removeprefix("www.")
        if host not in self.hosts:
            return None
        match = _HANDLE_RE.search(parts.path)
        return match.group(1).lower() if match else None


_HANDLE_RE = re.compile(r"/products/([^/?#]+)")

STORES: dict[str, Store] = {
    "novelkeys": Store(
        source="novelkeys",
        name="NovelKeys",
        base_url="https://novelkeys.com",
        hosts=("novelkeys.com", "novelkeys.xyz"),
    ),
}


class ListingError(Exception):
    """A product list that can't be trusted; nothing is written."""


def products_url(store: Store, page: int) -> str:
    return f"{store.base_url}/products.json?limit={PAGE_LIMIT}&page={page}"


def list_products(fetcher: Fetcher, store: Store) -> list[Row]:
    """Every product the store lists, page by page until an empty page.
    Raises ListingError on a page that is not a product list, and FetchError
    when a page can't be read: a partial list must not mark products gone."""
    products: list[Row] = []
    seen: set[int] = set()
    for page in range(1, MAX_PAGES + 1):
        text = fetcher.get(products_url(store, page))
        try:
            batch = json.loads(text)["products"]
        except (ValueError, KeyError, TypeError) as error:
            raise ListingError(f"page {page} is not a product list: {error}") from error
        if not isinstance(batch, list):
            raise ListingError(f"page {page} is not a product list")
        if not batch:
            return products
        for product in batch:
            if product["id"] in seen:
                raise ListingError(f"page {page} repeats product {product['id']}")
            seen.add(product["id"])
            products.append(product)
    raise ListingError(f"still listing products after {MAX_PAGES} pages")


# Shopify's resized copies: `_3000x`, `_x800`, `_1024x1024`, then optionally
# `_crop_center` and `@2x`, right before the extension.
_SIZE_RE = re.compile(
    r"_(?:\d+x\d*|x\d+)(?:_crop_(?:top|center|bottom|left|right))?(?:@\dx)?"
    r"(?=\.[A-Za-z0-9]+$)"
)


def is_shopify_file(url: str) -> bool:
    """A file on Shopify's CDN: `cdn.shopify.com/s/files/...`, or a store's
    own `/cdn/shop/...`."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return (host == "cdn.shopify.com" and parts.path.startswith("/s/files/")) or (
        parts.path.startswith("/cdn/shop/")
    )


def original_image_url(url: str) -> str:
    """The original file of a Shopify image: no size suffix and no query
    (`?v=` is a cache buster, `?width=` another resize).
    `.../files/LATIN_TKL_AD_3000x.png?v=1782991296` is
    `.../files/LATIN_TKL_AD.png`. Anything that is not a Shopify file is
    returned as it is."""
    if not is_shopify_file(url):
        return url
    parts = urlsplit(url)
    path = _SIZE_RE.sub("", parts.path)
    return urlunsplit((parts.scheme or "https", parts.netloc, path, "", ""))


def image_src(src: str) -> str:
    """An image `src` as products.json gives it, absolute."""
    return f"https:{src}" if src.startswith("//") else src


def html_text(html: str | None) -> str:
    """The text of a product description, one paragraph per line."""
    if not html:
        return ""
    soup = BeautifulSoup(html, "lxml")
    lines = (" ".join(line.split()) for line in soup.get_text("\n").splitlines())
    return "\n".join(line for line in lines if line)


def content_hash(product: Row) -> str:
    """A hash of what magpie reads from a product. Stock (`available`) and
    timestamps are left out: they change every day and would make a new
    candidate each time."""
    read = {
        "title": product.get("title"),
        "handle": product.get("handle"),
        "body_html": product.get("body_html"),
        "images": [i.get("src") for i in product.get("images") or []],
        "variants": [
            [
                v.get("title"),
                v.get("price"),
                (v.get("featured_image") or {}).get("src"),
            ]
            for v in product.get("variants") or []
        ],
    }
    return hashlib.sha256(
        json.dumps(read, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
