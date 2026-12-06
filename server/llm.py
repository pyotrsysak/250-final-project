# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Vision LLM abstraction — item recognition in zone crops.

YOLO (COCO) can't see small personal items (keys, wallet, AirPods case, charger), so for those
we ask a vision LLM. Cost control: it is only called when a zone *visibly changed* versus its
clean baseline on a settled frame (see zones.py), never per frame.

Two calls:
  compare_zone_crops(before, after, known_items) → {"blocked": bool, "added": [...], "removed": [...], "present": [...]}
  list_zone_items(crop)                          → {"blocked": bool, "present": [...]}   (first inventory)
"blocked" = a hand/arm/body covers the zone → caller ignores the frame and keeps its clean baseline.

Both return None on any failure; callers then keep the old baseline/state and retry on the next
settled frame instead of logging bogus events.

Provider is chosen by LLM_PROVIDER in .env ('anthropic' default, or 'openai').
Anthropic path uses structured outputs: the API guarantees the reply is JSON matching SCHEMA.
Item names are OPEN: Claude names any portable item it sees, using our standard names (ITEM_VOCABULARY)
when they fit and reusing names already recorded for the zone, so "keys" stays "keys" across calls.
(It used to be a closed enum of 20 items — a lighter in plain view came back as "nothing".)
"""

import os
import io
import time
import json
import base64
import logging
from dotenv import load_dotenv

load_dotenv()
log = logging.getLogger(__name__)

PROVIDER = os.getenv('LLM_PROVIDER', 'anthropic')            # 'anthropic' or 'openai'
MODEL = os.getenv('LLM_MODEL', 'claude-opus-5-5')             # Anthropic model
EFFORT = os.getenv('LLM_EFFORT', 'low')                       # simple visual check → low effort (fast, cheap)
OPENAI_MODEL = os.getenv('OPENAI_MODEL', 'gpt-4o-mini')

# Standard names (preferred by the LLM, offered as take-with chips). Not a hard limit.
ITEM_VOCABULARY = [
    "keys", "wallet", "airpods case", "charger", "phone",
    "laptop", "water bottle", "glasses", "sunglasses", "watch",
    "backpack", "bag", "umbrella", "headphones", "book", "notebook",
    "pen", "medication", "id card", "badge", "lighter", "vape",
    "lip balm", "earbuds", "remote", "mug", "cup", "tablet", "hat", "cards",
]
# Common synonyms → standard name, so alerts/take-with matching stay consistent
ALIASES = {
    "key": "keys", "keyring": "keys", "key ring": "keys", "car keys": "keys", "house keys": "keys",
    "cell phone": "phone", "smartphone": "phone", "iphone": "phone", "mobile phone": "phone",
    "airpods": "airpods case", "earbud case": "airpods case", "earbuds case": "airpods case",
    "phone charger": "charger", "charging cable": "charger", "charger cable": "charger",
    "eyeglasses": "glasses", "spectacles": "glasses", "bottle": "water bottle",
    "pills": "medication", "pill bottle": "medication", "medicine": "medication",
    "credit card": "cards", "card": "cards", "cigarette lighter": "lighter",
}

_item_list = {"type": "array", "items": {"type": "string"}}
# "blocked": a hand/arm/body is covering the area → the caller ignores this frame (occlusion check;
# far better at hands seen from above than YOLO's "person" class).
COMPARE_SCHEMA = {
    "type": "object",
    "properties": {"blocked": {"type": "boolean"},
                   "added": _item_list, "removed": _item_list, "present": _item_list},
    "required": ["blocked", "added", "removed", "present"],
    "additionalProperties": False,
}
LIST_SCHEMA = {
    "type": "object",
    "properties": {"blocked": {"type": "boolean"}, "present": _item_list},
    "required": ["blocked", "present"],
    "additionalProperties": False,
}

HINT_TEXT = """
Hint from a basic object detector that is often wrong on these images (treat it with a grain of salt:
use it only as a pointer to look more carefully, and report only what you can see yourself): {hints}."""

BLOCKED_RULE = """Set "blocked" to true if a hand, arm, body or other large object is covering part of the area in the
image you are judging, so you can't reliably tell which items are there; otherwise false."""

NAMING = """Report portable personal items: things a person could carry or leave behind (keys, wallet, phone,
lighter, charger, ...). Not furniture, surfaces, walls, paper towels or packaging. Name each item with a short,
generic, lowercase name of 1-2 words, using one of these standard names when it fits: {vocab}."""

COMPARE_PROMPT = """These are two pictures of the same "{zone}" area in a home, taken by a fixed low-resolution security camera.
Image 1 is BEFORE (last clean view). Image 2 is AFTER (now).
Items previously recorded in this area: {known}. Use exactly these names again for the same items.

Which items were added, which were removed, and which are present in AFTER?
Small items matter most (keys, wallet, AirPods case, charger cable/brick). Ignore lighting changes, shadows and
small shifts of an item that stayed. Only report an item when you can actually see it; when unsure, leave it out.
""" + NAMING + """
""" + BLOCKED_RULE.replace("the image you are judging", "AFTER")

LIST_PROMPT = """This is a picture of the "{zone}" area in a home, taken by a fixed low-resolution security camera.
Which items are visible? Small items matter most (keys, wallet, AirPods case, charger cable/brick).
Only report items you can actually see; when unsure, leave it out.
""" + NAMING + """
""" + BLOCKED_RULE

_client = None


def _jpeg_bytes(img_or_bytes):
    """Accept JPEG bytes, a file path, or a PIL image."""
    if isinstance(img_or_bytes, (bytes, bytearray)):
        return bytes(img_or_bytes)
    if isinstance(img_or_bytes, str):
        with open(img_or_bytes, 'rb') as f:
            return f.read()
    buf = io.BytesIO()
    img_or_bytes.convert("RGB").save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _with_hints(prompt, hints):
    """hints: YOLO guesses inside the zone, e.g. ["person 0.45", "cell phone 0.38"] (may be empty)."""
    return prompt + (HINT_TEXT.format(hints=", ".join(hints)) if hints else "")


def compare_zone_crops(before, after, known_items=(), zone_name="zone", hints=()):
    """before/after: JPEG bytes, path, or PIL image of the same zone. Returns dict or None."""
    prompt = _with_hints(COMPARE_PROMPT.format(zone=zone_name, known=", ".join(known_items) or "none",
                                               vocab=", ".join(ITEM_VOCABULARY)), hints)
    return _call(prompt, [_jpeg_bytes(before), _jpeg_bytes(after)], COMPARE_SCHEMA, "compare")


def list_zone_items(crop, zone_name="zone", hints=()):
    """First inventory of a zone (no baseline yet). Returns {"blocked", "present": [...]} or None."""
    return _call(_with_hints(LIST_PROMPT.format(zone=zone_name, vocab=", ".join(ITEM_VOCABULARY)), hints),
                 [_jpeg_bytes(crop)], LIST_SCHEMA, "list")


def _call(prompt, images, schema, kind):
    t0 = time.time()
    try:
        if PROVIDER == 'anthropic':
            result, usage = _call_anthropic(prompt, images, schema)
        elif PROVIDER == 'openai':
            result, usage = _call_openai(prompt, images, schema)
        else:
            log.error(f"[llm] Unknown LLM_PROVIDER: {PROVIDER}")
            return None
    except Exception as e:
        log.error(f"[llm] {kind} call failed: {type(e).__name__}: {e}")
        result, usage = None, {}

    ms = (time.time() - t0) * 1000
    from server.db import get_db, record_metric
    db = get_db()
    record_metric("llm_calls", 1, db=db)
    record_metric("llm_ms", ms, db=db)
    for k, v in usage.items():
        record_metric(f"llm_{k}", v, db=db)
    if result is None:
        record_metric("llm_failures", 1, db=db)
    db.commit()
    db.close()
    log.info(f"[llm] {kind} → {result} in {ms:.0f}ms {usage}")
    return result


def _call_anthropic(prompt, images, schema):
    global _client
    import anthropic
    if _client is None:
        _client = anthropic.Anthropic()   # reads ANTHROPIC_API_KEY from .env / environment

    content = [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                            "data": base64.standard_b64encode(b).decode()}}
               for b in images]
    content.append({"type": "text", "text": prompt})

    # Server-side refusal fallback (beta): if the model ever declines, the API retries the same
    # request on a fallback model inside the same call. Unlikely for desk photos; cheap insurance.
    response = _client.beta.messages.create(
        model=MODEL,
        max_tokens=8000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": EFFORT, "format": {"type": "json_schema", "schema": schema}},
        messages=[{"role": "user", "content": content}],
    )
    usage = {"input_tokens": response.usage.input_tokens, "output_tokens": response.usage.output_tokens}
    if response.stop_reason != "end_turn":
        log.warning(f"[llm] stop_reason={response.stop_reason} (request {response._request_id})")
        return None, usage
    text = next(b.text for b in response.content if b.type == "text")
    return _clean(json.loads(text)), usage


def _call_openai(prompt, images, schema):
    from openai import OpenAI
    client = OpenAI()
    content = [{"type": "text", "text": prompt}]
    content += [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," +
                                                    base64.standard_b64encode(b).decode()}} for b in images]
    response = client.chat.completions.create(
        model=OPENAI_MODEL, max_tokens=512,
        response_format={"type": "json_schema",
                         "json_schema": {"name": "items", "schema": schema, "strict": True}},
        messages=[{"role": "user", "content": content}],
    )
    usage = {"input_tokens": response.usage.prompt_tokens, "output_tokens": response.usage.completion_tokens}
    return _clean(json.loads(response.choices[0].message.content)), usage


def normalize_item(name):
    """'  Car Keys ' → 'keys'; short lowercase names, synonyms mapped to the standard name."""
    n = " ".join(str(name).lower().strip().split())[:30]
    return ALIASES.get(n, n)


def _clean(d):
    """Normalize names (lowercase, synonyms → standard names), de-duplicate."""
    out = {k: sorted({normalize_item(i) for i in v if str(i).strip()})
           for k, v in d.items() if isinstance(v, list)}
    out["blocked"] = bool(d.get("blocked", False))
    return out
