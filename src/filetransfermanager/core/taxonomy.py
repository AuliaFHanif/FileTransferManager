"""Image-tagging taxonomy v1, prompt v1 and the strict reply parser (plan §3.1, §3.4, T1).

Qt-free. The prompt text is **verbatim** the T0 benchmark prompt (`spikes/t0_vlm_bench.py`,
`PROMPT_VERSION = 1`): do not reword it here — a tag-count tweak would be prompt v2 and must
bump `PROMPT_VERSION` so stored analyses can be marked stale.

Public surface
- `CATEGORIES` (ordered key -> display name, 17 entries), `CATEGORY_KEYS`, `TEXT_KINDS`,
  `PROMPT_VERSION`, `TAXONOMY_VERSION`, `IMAGE_EXTS`
- `SYSTEM_PROMPT`, `USER_PROMPT_TEMPLATE`, `USER_PROMPT`, `build_prompt_text(categories=None)`,
  `build_messages(image_url, prompt_text=None)`
- `Analysis` dataclass (category, tags, caption, contains_text, text_kind, confidence) with
  `to_dict()` / `from_dict()`
- `AnalysisError` with `.code` in {'invalid_json', 'invalid_shape'}
- `normalize_category(raw)`, `normalize_tag(raw)`, `parse_analysis(text)`, `path_hint(rel, category)`
"""
from __future__ import annotations

import json
import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

PROMPT_VERSION = 1
TAXONOMY_VERSION = 1

# Ordered category key -> display name (plan §3.4). The keys are what the vision model is asked
# to emit and what is stored in tags.db; the display names are for the UI (Settings editor).
CATEGORIES: dict[str, str] = {
    "documents": "Documents & Certificates",
    "receipts": "Receipts & Bills",
    "screenshots": "Screenshots",
    "people": "People & Selfies",
    "family": "Family & Friends",
    "food": "Food & Drink",
    "travel": "Travel & Places",
    "nature": "Nature & Outdoors",
    "vehicles": "Vehicles",
    "pets": "Pets & Animals",
    "shopping": "Shopping & Products",
    "home": "Home & Interior",
    "events": "Events & Celebrations",
    "work_study": "Work & Study",
    "memes": "Art & Memes/Social images",
    "social": "Chat & Social Media",
    "other": "Other",
}
CATEGORY_KEYS: tuple[str, ...] = tuple(CATEGORIES)
_CATEGORY_KEY_SET = frozenset(CATEGORIES)
FALLBACK_CATEGORY = "other"

# Image extensions the indexer walks (D-T2: the same decoder set as `ui/thumbs.py`
# DECODABLE_EXTS, including jfif; T7 will make thumbs.py derive from this single source).
IMAGE_EXTS: frozenset[str] = frozenset({
    "jpg", "jpeg", "jfif", "png", "webp", "heic", "heif", "gif", "bmp", "tif", "tiff",
})

TEXT_KINDS: tuple[str, ...] = (
    "none", "receipt", "document", "id", "screenshot", "handwriting", "sign",
)
_TEXT_KIND_SET = frozenset(TEXT_KINDS)
# Tiny, exact-synonym alias map for the model's occasional off-list text_kind values.
# Anything else unknown still becomes 'none'.
TEXT_KIND_ALIASES: dict[str, str] = {
    "signature": "sign", "signed": "sign",
    "id_card": "id", "identity_card": "id", "identity": "id",
}

TAG_MAX_CHARS = 40
TAG_MAX_WORDS = 3
TAG_MAX_COUNT = 12
CAPTION_MAX_CHARS = 140

# Alias map derived from the T0 spike prototype plus the T0 result quirks (display-style
# categories, singulars, "id"/"card" -> documents). Keys are already in `_collapse` form.
CATEGORY_ALIASES: dict[str, str] = {
    # documents
    "document": "documents", "docs": "documents", "paper": "documents", "papers": "documents",
    "id": "documents", "id_card": "documents", "idcard": "documents", "identity_card": "documents",
    "ktp": "documents", "card": "documents", "cards": "documents",
    "certificate": "documents", "certificates": "documents", "form": "documents", "forms": "documents",
    "documents_certificates": "documents",
    # receipts
    "receipt": "receipts", "receipts_bills": "receipts", "invoice": "receipts", "invoices": "receipts",
    "bills": "receipts", "bill": "receipts", "payment_proof": "receipts",
    # screenshots
    "screenshot": "screenshots", "screen_capture": "screenshots", "screencapture": "screenshots",
    "screen_shot": "screenshots",
    # people
    "people_selfie": "people", "people_selfies": "people", "selfie": "people", "selfies": "people",
    "person": "people", "portrait": "people", "portraits": "people",
    # family
    "friends": "family", "family_friends": "family",
    # food
    "food_drink": "food", "food_drinks": "food", "drink": "food", "drinks": "food", "foods": "food",
    # travel
    "travel_places": "travel", "place": "travel", "places": "travel", "landscape": "travel",
    # nature
    "nature_outdoors": "nature", "outdoors": "nature", "outdoor": "nature",
    # vehicles
    "vehicle": "vehicles", "car": "vehicles", "cars": "vehicles", "motorcycle": "vehicles",
    # pets
    "pet": "pets", "animals": "pets", "animal": "pets", "pets_animals": "pets",
    # shopping
    "shopping_products": "shopping", "product": "shopping", "products": "shopping",
    # home
    "home_interior": "home", "interior": "home",
    # events
    "event": "events", "celebration": "events", "celebrations": "events",
    "events_celebrations": "events",
    # work & study
    "work": "work_study", "study": "work_study", "workstudy": "work_study",
    # memes
    "meme": "memes", "art": "memes", "art_memes": "memes", "sticker": "memes", "stickers": "memes",
    "art_memes_social_images": "memes",
    # social
    "social_media": "social", "chat": "social", "chats": "social", "messaging": "social",
    "chat_social_media": "social",
    # other
    "misc": "other", "miscellaneous": "other", "unknown": "other", "uncategorized": "other",
}

SYSTEM_PROMPT = "You are a precise image cataloguer. Reply with ONE JSON object only."

# Prompt v1. `{categories}` is filled by `build_prompt_text`; with the default taxonomy the result
# is character-for-character the T0 benchmark prompt (`USER_PROMPT` below).
USER_PROMPT_TEMPLATE = (
    "Classify this image for a personal photo/document library.\n"
    'Return ONLY JSON: {"category": "<one of the categories>", "tags": ["<3-12 lowercase tags, 1-3 words>"],\n'
    ' "caption": "<one English sentence, max 20 words>", "contains_text": true|false,\n'
    ' "text_kind": "<none|receipt|document|id|screenshot|handwriting|sign>", "confidence": 0.0-1.0}\n'
    "Categories: {categories}\n"
    "Rules: use screenshots only if the image is a screen capture; use memes for memes/stickers;\n"
    "documents for photographed or scanned papers, forms, certificates, cards (KTP, KK, ijazah, passport);\n"
    "receipts for invoices, receipts, payment proofs; tags describe visible things/places/activities/text topics."
)

_CATEGORY_LINE_WIDTH = 10  # prompt v1 wraps the category list after the 10th key


def _category_list_text(categories: Iterable[str]) -> str:
    keys = [str(item).strip().lower() for item in categories]
    keys = [key for key in keys if key]
    if not keys:
        return ""
    lines: list[str] = []
    for start in range(0, len(keys), _CATEGORY_LINE_WIDTH):
        chunk = ", ".join(keys[start:start + _CATEGORY_LINE_WIDTH])
        if start + _CATEGORY_LINE_WIDTH < len(keys):
            chunk += ","
        lines.append(chunk)
    return "\n".join(lines)


def build_prompt_text(categories: Iterable[str] | None = None) -> str:
    """Prompt v1 user text; `categories=None` is the default 17-key taxonomy (T0 verbatim)."""
    keys = CATEGORY_KEYS if categories is None else categories
    return USER_PROMPT_TEMPLATE.replace("{categories}", _category_list_text(keys))


USER_PROMPT = build_prompt_text()


def build_messages(image_url: str, prompt_text: str | None = None) -> list[dict]:
    """OpenAI-style multimodal chat messages (system + image + text), same shape as the T0 spike."""
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": image_url}},
            {"type": "text", "text": build_prompt_text() if prompt_text is None else prompt_text},
        ]},
    ]


class AnalysisError(Exception):
    """Reply cannot be validated. `.code` is 'invalid_json' or 'invalid_shape'."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass
class Analysis:
    """Validated, normalized model output for one image (one unique content sha256)."""

    category: str
    tags: tuple[str, ...] = ()
    caption: str = ""
    contains_text: bool = False
    text_kind: str = "none"
    confidence: float = 0.0

    def __post_init__(self) -> None:
        self.tags = tuple(self.tags)

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "tags": list(self.tags),
            "caption": self.caption,
            "contains_text": bool(self.contains_text),
            "text_kind": self.text_kind,
            "confidence": float(self.confidence),
        }

    @classmethod
    def from_dict(cls, data: "Analysis | Mapping[str, Any]") -> "Analysis":
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            raise ValueError("analysis must be a mapping")
        raw_category = data.get("category")
        category = normalize_category(raw_category) if isinstance(raw_category, str) and raw_category.strip() else FALLBACK_CATEGORY
        return cls(
            category=category,
            tags=tuple(_normalize_tags(data.get("tags"))),
            caption=_normalize_caption(data.get("caption")),
            contains_text=_coerce_bool(data.get("contains_text")),
            text_kind=_normalize_text_kind(data.get("text_kind")),
            confidence=_normalize_confidence(data.get("confidence")),
        )


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------
def _collapse(raw: str) -> str:
    """Lowercase + collapse runs of separators/punctuation into single underscores."""
    text = unicodedata.normalize("NFC", raw).strip().lower()
    text = re.sub(r"[\W_]+", "_", text, flags=re.UNICODE)
    return text.strip("_")


def normalize_category(raw: Any) -> str:
    """Map a raw category value (key, alias, singular or display name) to a taxonomy key.

    Unknown / non-string values fall back to 'other'.
    """
    if not isinstance(raw, str):
        return FALLBACK_CATEGORY
    key = _collapse(raw)
    if not key:
        return FALLBACK_CATEGORY
    if key in _CATEGORY_KEY_SET:
        return key
    alias = CATEGORY_ALIASES.get(key)
    if alias is not None:
        return alias
    # Display-style or compound values ("Documents & Certificates", "People & Selfies"): the
    # first token decides, mirroring the T0 prototype parser.
    first = key.split("_", 1)[0]
    if first in _CATEGORY_KEY_SET:
        return first
    if first in CATEGORY_ALIASES:
        return CATEGORY_ALIASES[first]
    return FALLBACK_CATEGORY


_CONTROL_CATEGORIES = frozenset({"Cc", "Cf"})


def normalize_tag(raw: Any) -> str | None:
    """Normalize one model/user tag; return None when it must be dropped.

    Rules: str only; NFC; whitespace collapsed; Unicode Cc/Cf characters (NUL, BEL, zero-width,
    BOM, ...) stripped; strip; drop leading '#'; lowercase; collapse whitespace again; reject
    empty, pure punctuation (no unicode letter/digit), > 40 chars or > 3 words. Unicode
    letters/digits (accents, CJK) are preserved.
    """
    if not isinstance(raw, str):
        return None
    tag = unicodedata.normalize("NFC", raw)
    tag = re.sub(r"\s+", " ", tag).strip()
    tag = "".join(ch for ch in tag if unicodedata.category(ch) not in _CONTROL_CATEGORIES)
    tag = tag.strip().lower().lstrip("#").strip()
    tag = re.sub(r"\s+", " ", tag)
    if not tag:
        return None
    if not any(ch.isalnum() for ch in tag):
        return None
    if len(tag) > TAG_MAX_CHARS:
        return None
    if len(tag.split(" ")) > TAG_MAX_WORDS:
        return None
    return tag


def _normalize_tags(raw: Any) -> list[str]:
    """List of normalized tags, deduped in order, capped at TAG_MAX_COUNT.

    A bare string is wrapped as ONE tag (not split); any non-list value yields [].
    """
    if isinstance(raw, str):
        items: list[Any] = [raw]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        items = []
    tags: list[str] = []
    seen: set[str] = set()
    for item in items:
        tag = normalize_tag(item)
        if tag and tag not in seen:
            seen.add(tag)
            tags.append(tag)
            if len(tags) >= TAG_MAX_COUNT:
                break
    return tags


def _normalize_caption(raw: Any) -> str:
    if not isinstance(raw, str):
        raw = "" if raw is None else str(raw)
    text = re.sub(r"\s+", " ", raw).strip()
    return text[:CAPTION_MAX_CHARS]


_TRUE_STRINGS = frozenset({"true", "yes", "1", "y"})
_FALSE_STRINGS = frozenset({"false", "no", "0", "n", ""})


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_STRINGS
    if isinstance(value, (int, float)):
        return bool(value) and not (isinstance(value, float) and not math.isfinite(value))
    return False


def _normalize_text_kind(raw: Any) -> str:
    if not isinstance(raw, str):
        return "none"
    value = raw.strip().lower()
    if value in _TEXT_KIND_SET:
        return value
    alias = TEXT_KIND_ALIASES.get(re.sub(r"[\s\-]+", "_", value))
    return alias if alias is not None else "none"


def _normalize_confidence(raw: Any) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, value))


_MAX_JSON_CANDIDATES = 25


def _balanced_object_end(text: str, start: int) -> int | None:
    """Index of the '}' closing the object that starts at ``start`` (string-aware), or None."""
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
    return None


def _iter_json_objects(text: str, limit: int = _MAX_JSON_CANDIDATES):
    """Yield up to ``limit`` balanced {...} substrings left to right (bounded work)."""
    pos = 0
    yielded = 0
    while yielded < limit:
        start = text.find("{", pos)
        if start == -1:
            return
        end = _balanced_object_end(text, start)
        if end is None:
            pos = start + 1
            continue
        yielded += 1
        yield text[start:end + 1]
        pos = end + 1


def _strip_fences(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned.strip())
    return cleaned


def parse_analysis(text: Any) -> Analysis:
    """Strict parse/validate/normalize of one model reply.

    Accepts plain, fenced, pretty-printed or prose-wrapped JSON (plain, fenced or prose-wrapped;
    the first balanced ``{...}`` candidate that decodes as a JSON object wins, so a ``{note}``
    in the prose before the JSON does not sink the reply; trailing prose tolerated; at most 25
    candidates are tried). Raises AnalysisError('invalid_json') when no JSON object can be
    decoded (including empty replies and pathologically nested JSON -> RecursionError), and
    AnalysisError('invalid_shape') when the object is not a dict or has no usable `category`.
    """
    if not isinstance(text, str) or not text.strip():
        raise AnalysisError("invalid_json", "empty reply")
    cleaned = _strip_fences(text.lstrip("\ufeff"))
    data: dict | None = None
    for candidate in _iter_json_objects(cleaned):
        try:
            loaded = json.loads(candidate)
        except (json.JSONDecodeError, ValueError, RecursionError):
            continue
        if isinstance(loaded, dict):
            data = loaded
            break
    if data is None:
        raise AnalysisError("invalid_json", "no decodable {...} object found")
    raw_category = data.get("category")
    if not isinstance(raw_category, str) or not raw_category.strip():
        raise AnalysisError("invalid_shape", f"missing category: {raw_category!r}")
    return Analysis(
        category=normalize_category(raw_category),
        tags=tuple(_normalize_tags(data.get("tags"))),
        caption=_normalize_caption(data.get("caption")),
        contains_text=_coerce_bool(data.get("contains_text")),
        text_kind=_normalize_text_kind(data.get("text_kind")),
        confidence=_normalize_confidence(data.get("confidence")),
    )


def path_hint(rel: str, category: str) -> str:
    """Folder-based post-processing hint. Only refines the 'other' category, never overrides.

    - 'other' under DCIM\\Screenshots (or any \\Screenshots\\ folder) -> 'screenshots'
    - 'other' under a path mentioning WhatsApp or Telegram -> 'social'
    - everything else -> the given category unchanged
    """
    if category != FALLBACK_CATEGORY:
        return category
    low = str(rel or "").replace("/", "\\").lower()
    if low.startswith("dcim\\screenshots\\") or "\\screenshots\\" in low:
        return "screenshots"
    if "whatsapp" in low or "telegram" in low:
        return "social"
    return FALLBACK_CATEGORY
