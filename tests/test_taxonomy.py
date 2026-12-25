"""Stage T1: taxonomy/prompt v1 (verbatim vs the T0 benchmark spike) + strict parser/normalizers."""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

from filetransfermanager.core.taxonomy import (
    Analysis,
    AnalysisError,
    CATEGORIES,
    CATEGORY_KEYS,
    IMAGE_EXTS,
    PROMPT_VERSION,
    SYSTEM_PROMPT,
    TAXONOMY_VERSION,
    TEXT_KIND_ALIASES,
    TEXT_KINDS,
    USER_PROMPT,
    USER_PROMPT_TEMPLATE,
    build_messages,
    build_prompt_text,
    normalize_category,
    normalize_tag,
    parse_analysis,
    path_hint,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
RESULTS_DIR = REPO_ROOT / "docs" / "benchmark" / "t0" / "results"


def _load_t0_spike():
    spec = importlib.util.spec_from_file_location("t0_vlm_bench_spike", REPO_ROOT / "spikes" / "t0_vlm_bench.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _analysis_json(**overrides):
    data = {
        "category": "documents",
        "tags": ["id", "ktp", "indonesia"],
        "caption": "Indonesian ID card with photo and personal details",
        "contains_text": True,
        "text_kind": "id",
        "confidence": 0.98,
    }
    data.update(overrides)
    return json.dumps(data, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Constants / prompt v1
# ---------------------------------------------------------------------------
def test_taxonomy_constants_match_plan():
    assert len(CATEGORIES) == 17
    assert list(CATEGORY_KEYS) == [
        "documents", "receipts", "screenshots", "people", "family", "food", "travel", "nature",
        "vehicles", "pets", "shopping", "home", "events", "work_study", "memes", "social", "other",
    ]
    assert CATEGORIES["people"] == "People & Selfies"
    assert CATEGORIES["work_study"] == "Work & Study"
    assert CATEGORIES["memes"] == "Art & Memes/Social images"
    assert CATEGORIES["social"] == "Chat & Social Media"
    assert CATEGORIES["other"] == "Other"
    assert PROMPT_VERSION == 1
    assert TAXONOMY_VERSION == 1
    assert set(TEXT_KINDS) == {"none", "receipt", "document", "id", "screenshot", "handwriting", "sign"}
    assert IMAGE_EXTS == frozenset({"jpg", "jpeg", "jfif", "png", "webp", "heic", "heif", "gif", "bmp", "tif", "tiff"})


def test_prompt_v1_is_verbatim_the_t0_benchmark_strings():
    spike = _load_t0_spike()
    assert PROMPT_VERSION == spike.PROMPT_VERSION == 1
    assert SYSTEM_PROMPT == spike.SYSTEM_PROMPT
    assert build_prompt_text() == spike.USER_PROMPT
    assert USER_PROMPT == spike.USER_PROMPT
    assert build_prompt_text(list(CATEGORY_KEYS)) == spike.USER_PROMPT
    # `{categories}` is the only placeholder in the template, filled with the default key list
    assert "{categories}" in USER_PROMPT_TEMPLATE
    assert USER_PROMPT == USER_PROMPT_TEMPLATE.replace("{categories}", "\n".join([
        "documents, receipts, screenshots, people, family, food, travel, nature, vehicles, pets,",
        "shopping, home, events, work_study, memes, social, other",
    ]))


def test_prompt_lists_every_category_key_and_rules():
    prompt = build_prompt_text()
    for key in CATEGORY_KEYS:
        assert key in prompt
    assert "use screenshots only if the image is a screen capture" in prompt
    assert "documents for photographed or scanned papers" in prompt
    assert "receipts for invoices, receipts, payment proofs" in prompt
    assert "Return ONLY JSON" in prompt
    # a custom taxonomy list is reflected in the prompt
    custom = build_prompt_text(["documents", "receipts", "other"])
    assert "Categories: documents, receipts, other" in custom
    assert "people" not in custom


def test_build_messages_shape_matches_spike():
    spike = _load_t0_spike()
    uri = "data:image/jpeg;base64,AAAA"
    assert build_messages(uri) == spike.build_messages(uri)
    messages = build_messages(uri)
    assert messages[0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert messages[1]["role"] == "user"
    assert messages[1]["content"][0] == {"type": "image_url", "image_url": {"url": uri}}
    assert messages[1]["content"][1] == {"type": "text", "text": USER_PROMPT}
    assert build_messages(uri, prompt_text="custom")[1]["content"][1]["text"] == "custom"


# ---------------------------------------------------------------------------
# parse_analysis: shapes
# ---------------------------------------------------------------------------
def test_parse_valid_pretty_printed_json():
    text = json.dumps(json.loads(_analysis_json()), indent=2, ensure_ascii=False)
    assert "\n" in text
    parsed = parse_analysis(text)
    assert parsed == Analysis(
        category="documents",
        tags=("id", "ktp", "indonesia"),
        caption="Indonesian ID card with photo and personal details",
        contains_text=True,
        text_kind="id",
        confidence=0.98,
    )
    assert parsed.category == "documents"
    assert list(parsed.tags) == ["id", "ktp", "indonesia"]
    assert parsed.contains_text is True


def test_parse_code_fenced_json():
    text = "```json\n" + _analysis_json(category="receipts", tags=["invoice"], text_kind="receipt") + "\n```"
    parsed = parse_analysis(text)
    assert parsed.category == "receipts"
    assert parsed.tags == ("invoice",)
    assert parsed.text_kind == "receipt"
    # fence without language tag
    assert parse_analysis("```\n" + _analysis_json() + "\n```").category == "documents"


def test_parse_prose_before_and_after_json_is_tolerated():
    text = "Sure, here is the classification:\n" + _analysis_json(category="food", tags=["burger"]) + "\nHope that helps!"
    parsed = parse_analysis(text)
    assert parsed.category == "food"
    assert parsed.tags == ("burger",)
    # braces inside the caption string do not confuse the balanced-object finder
    nested = _analysis_json(caption="A sign reading {OPEN} above a door")
    assert parse_analysis("Here: " + nested).caption == "A sign reading {OPEN} above a door"


def test_parse_skips_undecodable_brace_candidates_in_prose():
    # a prose "{note}" before the real JSON must not sink the reply (L5)
    text = 'Here {note} is the result: {"category": "food", "tags": ["a"], "confidence": 0.5}'
    parsed = parse_analysis(text)
    assert parsed.category == "food" and parsed.tags == ("a",)
    # several junk candidates are tolerated; the first decodable object wins
    text2 = "{x} {y} {z} " + _analysis_json(category="pets", tags=["cat"])
    assert parse_analysis(text2).category == "pets"
    # ...but candidate scanning is bounded (25): 30 junk objects before the JSON -> invalid_json
    junk = " ".join("{junk%d}" % i for i in range(30))
    with pytest.raises(AnalysisError) as exc:
        parse_analysis(junk + " " + _analysis_json())
    assert exc.value.code == "invalid_json"
    # the first decodable object decides shape: a JSON object without category is invalid_shape
    with pytest.raises(AnalysisError) as shape:
        parse_analysis('{"note": "x"} then {"category": "food"}')
    assert shape.value.code == "invalid_shape"


def test_parse_deeply_nested_json_raises_invalid_json_not_recursion_error():
    # 3000-deep nesting makes json.loads raise RecursionError -> must surface as AnalysisError
    deep = '{"category":"food","x":' + "[" * 3000 + "]" * 3000 + "}"
    with pytest.raises(AnalysisError) as exc:
        parse_analysis(deep)
    assert exc.value.code == "invalid_json"
    deep_obj = '{"a":' * 1500 + "1" + "}" * 1500
    with pytest.raises(AnalysisError) as exc2:
        parse_analysis(deep_obj)
    assert exc2.value.code in ("invalid_json", "invalid_shape")


@pytest.mark.parametrize("text", [
    "",
    "   \n\t ",
    "no json here at all",
    '{"category": "food", "tags": ["a"]',   # truncated / unbalanced
    "{not valid json}",
    None,
    123,
])
def test_parse_invalid_json_raises_code_invalid_json(text):
    with pytest.raises(AnalysisError) as exc:
        parse_analysis(text)
    assert exc.value.code == "invalid_json"


@pytest.mark.parametrize("text", [
    '{"tags": ["a"], "caption": "x"}',      # missing category
    '{"category": "", "tags": ["a"]}',      # blank category
    '{"category": "   ", "tags": ["a"]}',
    '{"category": 5, "tags": ["a"]}',       # non-string category
    '{"category": null, "tags": ["a"]}',
    '{}',
])
def test_parse_missing_or_invalid_category_raises_invalid_shape(text):
    with pytest.raises(AnalysisError) as exc:
        parse_analysis(text)
    assert exc.value.code == "invalid_shape"


def test_parse_error_codes_are_limited_to_the_two_documented_values():
    codes = set()
    for bad, code in (("", "invalid_json"), ("{}", "invalid_shape")):
        try:
            parse_analysis(bad)
        except AnalysisError as exc:
            codes.add(exc.code)
            assert exc.code == code
    assert codes == {"invalid_json", "invalid_shape"}


# ---------------------------------------------------------------------------
# Category normalization
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("raw, expected", [
    ("documents", "documents"),
    ("Documents", "documents"),
    ("document", "documents"),
    ("DOCS", "documents"),
    ("id", "documents"),
    ("card", "documents"),
    ("id_card", "documents"),
    ("Document & Certificate", "documents"),
    ("Documents & Certificates", "documents"),
    ("receipt", "receipts"),
    ("Receipts & Bills", "receipts"),
    ("invoice", "receipts"),
    ("screenshot", "screenshots"),
    ("screen_capture", "screenshots"),
    ("screen capture", "screenshots"),
    ("People & Selfies", "people"),
    ("people_selfie", "people"),
    ("selfie", "people"),
    ("Family & Friends", "family"),
    ("family_friends", "family"),
    ("friends", "family"),
    ("Food & Drink", "food"),
    ("food_drink", "food"),
    ("Travel & Places", "travel"),
    ("Nature & Outdoors", "nature"),
    ("Vehicles", "vehicles"),
    ("vehicle", "vehicles"),
    ("Pets & Animals", "pets"),
    ("pets", "pets"),
    ("Shopping & Products", "shopping"),
    ("Home & Interior", "home"),
    ("Events & Celebrations", "events"),
    ("Work & Study", "work_study"),
    ("work_study", "work_study"),
    ("WORK & STUDY", "work_study"),
    ("workstudy", "work_study"),
    ("Memes", "memes"),
    ("Art & Memes/Social images", "memes"),
    ("art_memes", "memes"),
    ("sticker", "memes"),
    ("Chat & Social Media", "social"),
    ("social media", "social"),
    ("social_media", "social"),
    ("misc", "other"),
    ("other", "other"),
    ("  Other  ", "other"),
    ("banana", "other"),
    ("", "other"),
    ("---", "other"),
    (None, "other"),
    (7, "other"),
])
def test_normalize_category_aliases_display_names_and_fallback(raw, expected):
    assert normalize_category(raw) == expected


def test_parse_uses_category_aliases_and_unknown_falls_back_to_other():
    assert parse_analysis(_analysis_json(category="document")).category == "documents"
    assert parse_analysis(_analysis_json(category="People & Selfies")).category == "people"
    assert parse_analysis(_analysis_json(category="screen_capture")).category == "screenshots"
    assert parse_analysis(_analysis_json(category="completely_made_up")).category == "other"


# ---------------------------------------------------------------------------
# Tag normalization
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("raw, expected", [
    ("Food", "food"),
    ("#Food", "food"),
    ("  #FOOD  ", "food"),
    ("  a   b  ", "a b"),
    ("Hot Dog", "hot dog"),
    ("one two three", "one two three"),
    ("one two three four", None),
    ("", None),
    ("   ", None),
    ("#", None),
    ("###", None),
    ("!!!", None),
    ("-_-", None),
    ("x" * 40, "x" * 40),
    ("x" * 41, None),
    ("café", "café"),
    ("日本語", "日本語"),
    ("\u200bfood", "food"),          # zero-width space (Cf) stripped
    ("\ufefffood", "food"),          # BOM (Cf) stripped
    ("a\x00b", "ab"),                # NUL (Cc) stripped
    ("a\x07b", "ab"),                # BEL (Cc) stripped
    ("a\nb", "a b"),                 # whitespace control chars collapse to a space
    ("\u200b", None),
    ("Café\u0301", "café\u0301"),          # NFD -> NFC applied first (decomposed e+acute)
    ("2024", "2024"),
    ("a-b", "a-b"),
    ("Food, Drink", "food, drink"),
    (5, None),
    (None, None),
    (["food"], None),
])
def test_normalize_tag_rules(raw, expected):
    assert normalize_tag(raw) == expected


def test_normalize_tag_nfc_normalizes_decomposed_input():
    # "café" typed as c a f e + combining acute (NFD) must normalize to the precomposed NFC form
    assert normalize_tag("cafe\u0301") == "caf\u00e9"
    assert normalize_tag("cafe\u0301") == normalize_tag("caf\u00e9")


def test_parse_tag_list_dedupe_drop_nonstring_cap_and_bare_string():
    # duplicates (#Food/FOOD/food), blanks, punctuation-only, non-strings and 4-word tags dropped
    raw = _analysis_json(tags=[
        "#Food", "FOOD", "food", "   ", "!!!", 5, None, ["nested"],
        "one two three four", "hot dog", "noodles", "spicy", "restaurant", "dinner",
        "lunch", "indonesian", "street food", "night market", "sauce",
    ])
    parsed = parse_analysis(raw)
    assert parsed.tags == (
        "food", "hot dog", "noodles", "spicy", "restaurant", "dinner",
        "lunch", "indonesian", "street food", "night market", "sauce",
    )
    assert len(parsed.tags) == 11

    # 15 distinct valid tags -> capped at exactly 12, in order
    many = _analysis_json(tags=[f"tag{i}" for i in range(15)])
    assert parse_analysis(many).tags == tuple(f"tag{i}" for i in range(12))

    # a bare string is wrapped as ONE tag (not split on commas)
    assert parse_analysis(_analysis_json(tags="food, drink")).tags == ("food, drink",)
    # non-list tags -> []
    assert parse_analysis(_analysis_json(tags={"a": 1})).tags == ()
    assert parse_analysis(_analysis_json(tags=None)).tags == ()
    assert parse_analysis(_analysis_json(tags=7)).tags == ()
    # missing tags -> []
    data = json.loads(_analysis_json())
    data.pop("tags")
    assert parse_analysis(json.dumps(data)).tags == ()


def test_parse_caption_truncated_and_whitespace_collapsed():
    long_caption = "A  very\nlong\tcaption " + ("word " * 60)
    parsed = parse_analysis(_analysis_json(caption=long_caption))
    assert len(parsed.caption) == 140
    assert parsed.caption.startswith("A very long caption word")
    assert "\n" not in parsed.caption and "\t" not in parsed.caption and "  " not in parsed.caption
    short = parse_analysis(_analysis_json(caption="  One  sentence.\nSecond line.  "))
    assert short.caption == "One sentence. Second line."
    # non-string caption coerced, None -> ""
    assert parse_analysis(_analysis_json(caption=None)).caption == ""
    assert parse_analysis(_analysis_json(caption=123)).caption == "123"


@pytest.mark.parametrize("raw, expected", [
    (True, True), (False, False),
    ("true", True), ("True", True), ("TRUE", True), ("yes", True), ("YES", True),
    ("1", True), ("y", True),
    ("false", False), ("False", False), ("FALSE", False), ("no", False), ("No", False),
    ("0", False), ("n", False), ("", False), ("maybe", False),
    (1, True), (0, False), (0.0, False), (2, True),
    (None, False),
])
def test_contains_text_coercion(raw, expected):
    parsed = parse_analysis(_analysis_json(contains_text=raw))
    assert parsed.contains_text is expected


def test_missing_contains_text_defaults_false():
    data = json.loads(_analysis_json())
    data.pop("contains_text")
    assert parse_analysis(json.dumps(data)).contains_text is False


@pytest.mark.parametrize("raw, expected", [
    ("none", "none"), ("receipt", "receipt"), ("document", "document"), ("id", "id"),
    ("screenshot", "screenshot"), ("handwriting", "handwriting"), ("sign", "sign"),
    (" DOCUMENT ", "document"), ("ID", "id"),
    # tiny exact-synonym alias map (L7)
    ("signature", "sign"), ("SIGNATURE", "sign"), ("signed", "sign"),
    ("id card", "id"), ("ID_CARD", "id"), ("ID-Card", "id"), ("identity", "id"),
    ("identity_card", "id"), ("Identity Card", "id"),
    # unknown kinds still become 'none'
    ("unknown_kind", "none"), ("license_plate", "none"), ("character name", "none"),
    ("memes", "none"), ("photobooth", "none"),
    ("", "none"), (5, "none"), (None, "none"),
])
def test_text_kind_known_kept_unknown_becomes_none(raw, expected):
    assert parse_analysis(_analysis_json(text_kind=raw)).text_kind == expected


def test_missing_text_kind_defaults_to_none():
    data = json.loads(_analysis_json())
    data.pop("text_kind")
    assert parse_analysis(json.dumps(data)).text_kind == "none"


@pytest.mark.parametrize("raw, expected", [
    (0.98, 0.98), (0, 0.0), (1, 1.0),
    ("0.7", 0.7), ("1", 1.0), ("0", 0.0),
    (1.5, 1.0), (-0.3, 0.0), ("2.5", 1.0), ("-1", 0.0),
    ("abc", 0.0), ("", 0.0), (None, 0.0), (float("nan"), 0.0), ("nan", 0.0),
    (float("inf"), 0.0), ("inf", 0.0),
])
def test_confidence_string_parsing_and_clamp(raw, expected):
    parsed = parse_analysis(_analysis_json(confidence=raw))
    assert parsed.confidence == expected
    assert 0.0 <= parsed.confidence <= 1.0


def test_missing_confidence_defaults_zero():
    data = json.loads(_analysis_json())
    data.pop("confidence")
    assert parse_analysis(json.dumps(data)).confidence == 0.0


# ---------------------------------------------------------------------------
# path_hint
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("rel, category, expected", [
    (r"DCIM\Screenshots\shot.png", "other", "screenshots"),
    (r"DCIM\Screenshots\sub\shot.png", "other", "screenshots"),
    (r"dcim\screenshots\shot.png", "other", "screenshots"),
    (r"Pictures\Screenshots\x.jpg", "other", "screenshots"),
    (r"Android\media\WhatsApp Images\IMG-1.jpg", "other", "social"),
    (r"Android\media\WhatsApp\IMG-1.jpg", "other", "social"),
    (r"Android\media\Telegram Images\x.jpg", "other", "social"),
    (r"Android\media\Telegram\x.jpg", "other", "social"),
    (r"DCIM\Camera\IMG_1.jpg", "other", "other"),
    (r"Pictures\Download\Other\x.jpg", "other", "other"),
    (r"DCIM\Screenshots\shot.png", "documents", "documents"),
    (r"Android\media\WhatsApp\x.jpg", "people", "people"),
    (r"DCIM\Camera\IMG_1.jpg", "food", "food"),
    ("", "other", "other"),
])
def test_path_hint_only_refines_other(rel, category, expected):
    assert path_hint(rel, category) == expected


# ---------------------------------------------------------------------------
# Analysis dataclass
# ---------------------------------------------------------------------------
def test_analysis_to_dict_from_dict_roundtrip():
    analysis = Analysis(category="food", tags=("burger", "fries"), caption="A burger and fries",
                        contains_text=False, text_kind="none", confidence=0.5)
    data = analysis.to_dict()
    assert data == {
        "category": "food", "tags": ["burger", "fries"], "caption": "A burger and fries",
        "contains_text": False, "text_kind": "none", "confidence": 0.5,
    }
    assert Analysis.from_dict(data) == analysis
    # list tags are coerced to a tuple; aliases / bad text_kind / confidence are normalized
    from_list = Analysis(category="food", tags=["burger"])
    assert from_list.tags == ("burger",)
    rebuilt = Analysis.from_dict({"category": "Food & Drink", "tags": ["Burger", "burger", "x"], "contains_text": 1,
                                  "text_kind": "weird", "confidence": 3})
    assert rebuilt.category == "food"
    assert rebuilt.tags == ("burger", "x")
    assert rebuilt.contains_text is True
    assert rebuilt.text_kind == "none"
    assert rebuilt.confidence == 1.0
    assert Analysis.from_dict({"category": 5}) == Analysis(category="other")


# ---------------------------------------------------------------------------
# Real T0 benchmark outputs (quirks from docs/reports/t0_benchmark_report.md)
# ---------------------------------------------------------------------------
def test_parse_every_real_t0_benchmark_reply():
    files = sorted(RESULTS_DIR.glob("*.json"))
    assert len(files) == 5, "T0 result files missing from docs/benchmark/t0/results"
    valid_rows = 0
    invalid_rows = 0
    for path in files:
        payload = json.loads(path.read_text(encoding="utf-8"))
        for row in payload["rows"]:
            raw = row.get("raw") or ""
            if not row.get("valid_json"):
                with pytest.raises(AnalysisError):
                    parse_analysis(raw)
                invalid_rows += 1
                continue
            parsed = parse_analysis(raw)
            valid_rows += 1
            assert parsed.category == row["category"], (path.name, row["sample_file"])
            assert list(parsed.tags) == row["tags"], (path.name, row["sample_file"])
            assert parsed.caption == row["caption"], (path.name, row["sample_file"])
            assert parsed.contains_text == row["contains_text"], (path.name, row["sample_file"])
            assert parsed.confidence == row["confidence"], (path.name, row["sample_file"])
            # text_kind: the raw reply's kind is kept when it is one of TEXT_KINDS, a few exact
            # synonyms map via TEXT_KIND_ALIASES (e.g. signature -> sign), anything else unknown
            # -> 'none' (T1 rule; the T0 report notes replies emitted e.g. 'license_plate')
            obj = json.loads(raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip())
            raw_kind = obj.get("text_kind")
            if raw_kind in TEXT_KINDS:
                expected_kind = raw_kind
            elif isinstance(raw_kind, str) and re.sub(r"[\s\-]+", "_", raw_kind.strip().lower()) in TEXT_KIND_ALIASES:
                expected_kind = TEXT_KIND_ALIASES[re.sub(r"[\s\-]+", "_", raw_kind.strip().lower())]
            else:
                expected_kind = "none"
            assert parsed.text_kind == expected_kind, (path.name, row["sample_file"], raw_kind)
            assert parsed.text_kind in TEXT_KINDS
    # 5 result files x 60 samples = 300 replies; qwen25vl-3b had one degenerate repetition loop
    assert valid_rows + invalid_rows == 300
    assert invalid_rows == 1
    assert valid_rows == 299
    # Measured on the real replies: 10 valid rows carry an off-list text_kind; the alias map
    # recovers 1 of them (signature -> sign), the other 9 become 'none'.
    unknown_rows = []
    for path in files:
        payload = json.loads(path.read_text(encoding="utf-8"))
        for row in payload["rows"]:
            if not row.get("valid_json"):
                continue
            obj = json.loads((row["raw"]).strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip())
            raw_kind = obj.get("text_kind")
            if raw_kind not in TEXT_KINDS:
                unknown_rows.append(raw_kind)
    assert len(unknown_rows) == 10
    assert sum(1 for kind in unknown_rows if isinstance(kind, str)
               and re.sub(r"[\s\-]+", "_", kind.strip().lower()) in TEXT_KIND_ALIASES) == 1
    assert TEXT_KIND_ALIASES == {
        "signature": "sign", "signed": "sign",
        "id_card": "id", "identity_card": "id", "identity": "id",
    }
