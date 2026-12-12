"""Read a keyset candidate out of a vendor store's product. Pure functions,
no I/O.

The payload has the shape of a geekhack candidate's (`proposal.py`): the
`keysets` columns under `keyset` and its `keyset_kits` under `kits`. A product
is one keyset and each of its variants one kit, with its price.
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from aviary.common.db import Row
from aviary.common.slug import url_slugify
from aviary.magpie.classify import KEYCAP_CODES
from aviary.magpie.plan import KeysetIndex
from aviary.magpie.proposal import CHERRY_SCULPT, Extraction, find_profile
from aviary.magpie.shopify import Store, html_text, image_src

# Bump when what extract_product() reads changes: the next run extracts every
# listed product again.
EXTRACTOR_VERSION = "store-1"
# A store sells what it has made: the keyset is in production or sold.
STATUS = "Confirmed"
# Keysets.description is free text; a product page can run long.
MAX_DESCRIPTION_CHARS = 5000

# Products filed as keycap sets that are not one: artisans, leftover kits of
# other sets, and small packs and gifts ("GMK 2Pack", "Mini Orange Accent
# Pack", "GMK Advent Calendar"). "Pack" is a word of its own or follows a
# count ("2Pack"), so names that end in it ("GMK Jetpack", "Wolfpack") stay
# keysets.
NOT_A_KEYSET_RE = re.compile(
    r"\bartisans?\b|\bleftovers?\b|\bchild kits?\b|(?:\b|\d)packs?\b"
    r"|\bcalendar\b|\bsampler\b|\bbundle\b",
    re.IGNORECASE,
)
# Kits sold for another keyset, named after it with what they add at the end
# ("GMK Centinela Extension Kit", "CYL OG Extensions", "JTK Classic FC R2
# Extras", "CYL WoB Essentials"): staff add them to that keyset's page. A
# title whose name is only that word ("GMK Essentials") is a keyset of that
# name (`skip_reason`).
ADD_ON_RE = re.compile(
    r"\b(?:extension kits?|extensions|extras|essentials|add-?ons?)$", re.IGNORECASE
)

# Profiles a store spells out in more than one word, by `profile_id`. A
# profile code right after one wins ("Signature Plastics DSA Foo" is DSA's).
PROFILE_ALIASES = {"key kobo": "keykobo", "signature plastics": "sa"}
# A product title rarely says "keycaps", but when it does it is not the name.
_KEYCAPS_TAIL_RE = re.compile(r"\s+key ?caps?(?:\s+set)?$", re.IGNORECASE)

# How sure extract_product() is of each field (0..1). A product title is
# exact but can carry a round ("R2") or an edition the keyset in Keebdex
# names differently; the first image is a gallery tile, not always the
# keyset on a board.
CONFIDENCE = {
    "profile_id": 1.0,
    "name": 0.8,
    "slug": 0.8,
    "url": 1.0,
    "status": 0.7,
    "description": 0.5,
    "sculpt": 0.6,
    "img": 0.6,
    "kits_imaged": 0.8,
    "kits_cover": 0.4,
}

# Variant titles to kit categories, first match wins: a specific kit before
# Base, so "Numpad + ISO" is a numpad and "Hiragana Base" a base.
KIT_PATTERNS: tuple[tuple[str, str], ...] = (
    ("numpad", r"num ?pad|numeric"),
    ("novelties", r"novelt(?:y|ies)"),
    ("spacebars", r"space ?bars?"),
    ("alphas", r"alphas?"),
    ("extensions", r"extensions?"),
    ("international", r"internationals?"),
    ("accent", r"accents?"),
    ("forties", r"40s|fou?rties"),
    ("ergo", r"ergo"),
    ("ortho", r"ortho(?:linear)?"),
    ("mods", r"mods?|modifiers?"),
    ("arrows", r"arrows?"),
    ("addons", r"add-?ons?"),
    ("extras", r"extras?"),
    ("relegendables", r"relegendables?"),
    ("nordeuk", r"nordeuk"),
    ("norde", r"norde"),
    ("iso", r"iso"),
    ("uk", r"uk"),
    ("base", r"base|default title"),
)
_KIT_RES = tuple(
    (
        kit,
        re.compile(rf"\b(?:{pattern})\b", re.IGNORECASE),
        re.compile(pattern, re.IGNORECASE),
    )
    for kit, pattern in KIT_PATTERNS
)
# Words around a category's name that are not a kit's own name: "The
# Novelties", "Novelty Kit", "Spacebars Pack", "Accent Keys", and a price
# ("Novelties - $45"). A price follows a dash or colon, or carries a "$": a
# bare number ends the kit's own name ("Spacebars 2").
_LEADING_FILLER_RE = re.compile(r"^(?:the|extra|additional)\s+", re.IGNORECASE)
_TRAILING_FILLER_RE = re.compile(
    r"\s+(?:kits?|sets?|packs?|keys|keycaps|caps)$", re.IGNORECASE
)
_PRICE_RE = re.compile(r"\s*(?:[:\-\u2013\u2014]\s*\$?|\$)\s*\d[\d.,]*$")


def _bare_kit_title(title: str) -> str:
    """A variant title without filler words, a price, and punctuation at
    the ends."""
    bare = _PRICE_RE.sub("", title).strip(" -:|()")
    while True:
        shorter = _LEADING_FILLER_RE.sub("", bare)
        shorter = _TRAILING_FILLER_RE.sub("", shorter).strip(" -:|()")
        if shorter == bare or not shorter:
            return bare
        bare = shorter


def kit_of(variant_title: str) -> tuple[str | None, str | None]:
    """The kit category (`kit_categories.slug`) and the kit's own name of a
    variant. A kit has a name of its own only when the title says more than
    its category, in any number and with filler words or a price around it:
    ("base", "TKL Base"), ("novelties", "Dark Novelties"), but ("novelties",
    None) for "Novelty", "The Novelties" or "Novelties Kit - $45"; (None,
    "Battleship") for a kit no category names."""
    title = " ".join(variant_title.split())
    bare = _bare_kit_title(title)
    for kit, anywhere, whole in _KIT_RES:
        if anywhere.search(title):
            return kit, None if whole.fullmatch(bare) else title
    return None, title or None


@dataclass(frozen=True)
class ProfileMatch:
    profile: Row | None
    # the words the title starts with that name the profile ("GMK CYL")
    codes: list[str]
    # what is left: the keyset's name
    rest: list[str]


def match_profile(title: str, profiles: Sequence[Row]) -> ProfileMatch:
    """The published profile a product title starts with, and the words
    naming it. Up to two leading words, each a profile's `profile_id` or
    name, the last one winning: "GMK CYL Draco" is GMK's (its name is CYL),
    "GMK MTNU 1976" MTNU's. A store's spelled-out name ("Key Kobo") is
    looked up by `PROFILE_ALIASES`, unless a profile code follows it
    ("Signature Plastics DSA Foo" is DSA's)."""
    words = title.split()
    lowered = [w.lower() for w in words]
    for alias, profile_id in PROFILE_ALIASES.items():
        size = len(alias.split())
        if lowered[:size] == alias.split():
            rest = words[size:]
            if rest and (code := find_profile(rest[0], profiles)):
                return ProfileMatch(code, words[: size + 1], rest[1:])
            found = next((p for p in profiles if p["profile_id"] == profile_id), None)
            return ProfileMatch(found, words[:size], rest)
    profile = None
    codes: list[str] = []
    rest = words
    while rest and len(codes) < 2 and (found := find_profile(rest[0], profiles)):
        profile = found
        codes.append(rest[0])
        rest = rest[1:]
    return ProfileMatch(profile, codes, rest)


def is_keyset_product(product: Row, store: Store) -> bool:
    """A product sold as a keycap set (its `product_type`)."""
    return (product.get("product_type") or "").strip() == store.keyset_type


def skip_reason(product: Row, profiles: Sequence[Row] = ()) -> str | None:
    """Why a keycap-set product is not a keyset of its own, if it is not.
    A title ending with an add-on word is a keyset when, after the profile
    (`profiles`), that word is all its name says ("GMK Essentials")."""
    title = " ".join((product.get("title") or "").split())
    if match := NOT_A_KEYSET_RE.search(title):
        return f'not a keyset: title says "{match.group()}"'
    if match := ADD_ON_RE.search(title):
        name = " ".join(match_profile(title, profiles).rest)
        if name.lower() != match.group().lower():
            return f'kits for another keyset: title ends with "{match.group()}"'
    return None


def published_at(product: Row) -> datetime | None:
    value = product.get("published_at")
    return datetime.fromisoformat(value) if value else None


def extract_product(
    product: Row,
    store: Store,
    profiles: Sequence[Row],
    image_url: Callable[[str], str] = lambda url: url,
) -> Extraction:
    """The keyset candidate of a keycap-set product. `image_url` maps each
    image the payload uses (the checked original file, `store.py`)."""
    title = " ".join((product.get("title") or "").split())
    missing: list[str] = []
    confidence: dict[str, float] = {}

    match = match_profile(title, profiles)
    profile = match.profile
    code = None
    if match.codes:
        code = " ".join(match.codes)
    elif match.rest and match.rest[0].upper() in KEYCAP_CODES:
        code = match.rest[0]
    if profile is None:
        missing.append(
            f"profile (no Keebdex profile for {code})"
            if code
            else "profile (no profile code in the title)"
        )
    profile_id = profile["profile_id"] if profile else None
    if profile_id:
        confidence["profile_id"] = CONFIDENCE["profile_id"]

    name = _KEYCAPS_TAIL_RE.sub("", " ".join(match.rest if profile else title.split()))
    name = name.strip(" -|:")
    if not name:
        missing.append("name (only the profile in the title)")
    slug = url_slugify(name) if name else ""
    if name and not slug:
        missing.append(f"slug (none for {name!r})")
    if slug:
        confidence["name"] = CONFIDENCE["name"]
        confidence["slug"] = CONFIDENCE["slug"]

    images = [image_src(i["src"]) for i in product.get("images") or [] if i.get("src")]
    cover = image_url(images[0]) if images else None
    if cover is None:
        missing.append("cover image (no product image)")
    else:
        confidence["img"] = CONFIDENCE["img"]

    description = html_text(product.get("body_html"))[:MAX_DESCRIPTION_CHARS]
    sculpt = CHERRY_SCULPT if profile and profile.get("profile") == "Cherry" else None
    keyset = {
        "profile_id": profile_id,
        "name": name or None,
        "slug": slug or None,
        "designer": None,
        "sculpt": sculpt,
        "img": cover,
        "url": store.product_url(product["handle"]),
        "status": STATUS,
        "ic_date": None,
        "description": description or None,
    }
    for field in ("url", "status", "description", "sculpt"):
        if keyset[field]:
            confidence[field] = CONFIDENCE[field]

    kits: list[Row] = []
    imaged = True
    for variant in product.get("variants") or []:
        kit_id, kit_name = kit_of(variant.get("title") or "")
        src = (variant.get("featured_image") or {}).get("src")
        if src:
            img = image_url(image_src(src))
        else:
            # one image for the whole product: right for a single kit, a
            # placeholder staff should replace when there are several
            imaged = imaged and len(product["variants"]) == 1
            img = cover
        if img is None:
            continue
        kits.append(
            {
                "kit_id": kit_id,
                "name": kit_name,
                "img": img,
                "price": _price(variant.get("price")),
            }
        )
    if kits:
        confidence["kits"] = CONFIDENCE["kits_imaged" if imaged else "kits_cover"]
    else:
        missing.append("kits (no variant with an image)")

    return Extraction(
        name=name or None,
        profile_id=profile_id,
        profile_code=code,
        payload={"keyset": keyset, "kits": kits},
        confidence=confidence,
        missing=missing,
    )


def _price(value: object) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def payload_images(product: Row) -> list[str]:
    """The images extract_product() puts in a payload, as served: the cover
    and each variant's."""
    images = [image_src(i["src"]) for i in product.get("images") or [] if i.get("src")]
    used = images[:1]
    used += [
        image_src(src)
        for v in product.get("variants") or []
        if (src := (v.get("featured_image") or {}).get("src"))
    ]
    return list(dict.fromkeys(used))


class ProductIndex:
    """Keebdex keysets by the store product their `url` links to (any host
    the store had, `/collections/.../products/<handle>` too), then by key, of
    every source and review status. Keys match as `url_slugify` makes them
    now too: slugs made before it kept punctuation (`gmk/hi!-viz-r2`)."""

    def __init__(self, store: Store, keysets: Sequence[Row]):
        self.keys = KeysetIndex(keysets)
        self.by_handle: dict[str, Row] = {}
        self.by_slugified: dict[str, Row] = {}
        for keyset in keysets:
            if (handle := store.handle_of(keyset.get("url"))) is not None:
                self.by_handle.setdefault(handle, keyset)
            if keyset.get("profile_id") and keyset.get("slug"):
                slug = url_slugify(keyset["slug"])
                self.by_slugified.setdefault(f"{keyset['profile_id']}/{slug}", keyset)

    def match(self, handle: str, key: str | None) -> Row | None:
        found = self.by_handle.get(handle.lower())
        if found is None and key is not None:
            found = self.keys.by_key.get(key) or self.by_slugified.get(key)
        return found
