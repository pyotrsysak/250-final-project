# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Vision LLM abstraction — item recognition in zone crops.

Calibration model: each camera has a calibrated BACKGROUND picture (taken with the surface cleared).
Whenever the picture visibly changes (cheap pixel diff in zones.py), we ask:
  new_objects(background, now, known) → {"blocked": bool, "moved": bool, "present": [every object in NOW not in BACKGROUND]}
zones.py then derives added/removed by comparing with the previous answer. Any object counts, not
just a fixed list. At calibration time:
  list_zone_items(crop)               → {"blocked": bool, "present": [...]}   (just checks nothing's in the way)
"blocked" = a hand/arm/body covers the area → caller ignores the frame.
"moved" = the camera itself moved since calibration (not just objects covering the view) → "recalibrate" warning.

Both return None on any failure; callers then keep the old baseline/state and retry on the next
settled frame instead of logging bogus events.

Telegram questions (bot.py) use two more calls, logged under "query_*" metrics so they don't mix
with the detection numbers:
  parse_question(text, cams, known)  → {"intent", "items", "camera"}   (text only; no answer, just routing)
  look_for(photo, item, zone)        → {"present": bool, "where": str}  (a fresh look before saying "no")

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
    # carry-with
    "keys", "wallet", "phone", "airpods case", "earbuds", "headphones", "charger", "id card", "badge",
    "cards", "cash", "glasses", "sunglasses", "watch", "medication", "lip balm", "lighter", "vape",
    "backpack", "bag", "umbrella", "hat",
    # college desk
    "laptop", "tablet", "mouse", "calculator", "pen", "pencil", "highlighter", "marker", "eraser",
    "notebook", "textbook", "book", "paper", "sticky notes", "folder", "binder", "stapler", "scissors",
    "tape", "ruler", "usb drive", "cable", "remote", "water bottle", "mug", "cup", "can", "snack",
    "hand sanitizer", "tissues", "lotion",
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
    "pens": "pen", "pencils": "pencil", "papers": "paper", "sheet of paper": "paper", "post-it notes": "sticky notes",
    "post-its": "sticky notes", "flash drive": "usb drive", "thumb drive": "usb drive", "computer mouse": "mouse",
    "soda can": "can", "coffee mug": "mug", "notepad": "notebook",
}

_item_list = {"type": "array", "items": {"type": "string"}}
# "blocked": a hand/arm/body is covering the area → the caller ignores this frame (occlusion check;
# far better at hands seen from above than YOLO's "person" class).
LIST_SCHEMA = {
    "type": "object",
    "properties": {"blocked": {"type": "boolean"}, "present": _item_list},
    "required": ["blocked", "present"],
    "additionalProperties": False,
}

# new_objects also answers "moved": is NOW a different camera view than the BACKGROUND? A big pixel difference
# can be a moved camera OR big objects covering the surface; only the moved camera means "recalibrate".
NEW_OBJECTS_SCHEMA = {
    "type": "object",
    "properties": {"blocked": {"type": "boolean"}, "moved": {"type": "boolean"}, "present": _item_list},
    "required": ["blocked", "moved", "present"],
    "additionalProperties": False,
}

HINT_TEXT = """
Hint from a basic object detector that is often wrong on these images (treat it with a grain of salt:
use it only as a pointer to look more carefully, and report only what you can see yourself): {hints}."""

BLOCKED_RULE = """Set "blocked" to true only if part of a PERSON (hand, arm, body) is in the image you are judging,
covering the area; otherwise false. The camera sits very close to the surface, so ordinary objects can look large
and fill part of the picture: they are never "blocked", they are either part of the scene or objects to report."""

NAMING = """Any loose object counts (anything someone could pick up and move: pens, pencils, keys, cups, papers,
chargers, ...), not only the ones listed. Not furniture, fixtures, walls or the surface itself. Name each object
with a short, generic, lowercase name of 1-2 words (one name per object; several pens = "pen"), using one of
these standard names when it fits: {vocab}."""

NEW_OBJECTS_PROMPT = """Two pictures of the "{zone}" area in a home, from the same low-resolution camera.
Image 1 is the calibrated BACKGROUND: how the area normally looks. Image 2 is NOW.

Set "moved" to true only if the camera itself was moved or turned since the BACKGROUND: NOW shows a different
surface, or the same surface from a clearly different position or angle (its edges, texture and the furniture
around it are in different places). Objects put on or taken off the surface, a hand, lighting, shadows and
small shifts of a few pixels do not count: then "moved" is false.

List every object you can see in NOW that is not part of the BACKGROUND, i.e. anything that was placed there since.
Objects that are also in the BACKGROUND are not new, even if lit differently or shifted slightly: leave them out.
Ignore lighting changes, shadows and image noise. Judge NOW only by what is visible in it: objects are often
taken away, so never list something you can't see in NOW.
Names used for this area before (for naming only, NOT a hint about what is there now): {known}. If you see one of
those objects, use exactly that name.
""" + NAMING + """
""" + BLOCKED_RULE.replace("the image you are judging", "NOW")

LIST_PROMPT = """This is a picture of the "{zone}" area in a home, taken by a fixed low-resolution security camera.
Which items are visible? Small items matter most (keys, wallet, AirPods case, charger cable/brick).
Only report items you can actually see; when unsure, leave it out.
""" + NAMING + """
""" + BLOCKED_RULE

QUESTION_SCHEMA = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": ["where", "is_on", "taken", "brought", "what_on", "other"]},
        "items": _item_list,
        "camera": {"type": "string"},
    },
    "required": ["intent", "items", "camera"],
    "additionalProperties": False,
}

QUESTION_PROMPT = """You route questions sent to a home item-tracking app. Turn the question into JSON; do not answer it.
Cameras (each watches one surface): {cams}.
Items the cameras have seen so far: {known}.

intent:
- "where": where an item is / where it was left ("where are my keys?", "where did I last leave my keys?")
- "is_on": whether an item is on a surface or still at home ("is my calculator on the desk?", "did I leave my wallet at home?")
- "taken": whether / when an item was taken ("did I take my wallet?", "when did I take my meds?")
- "brought": when an item was put down or brought back ("when did I put my keys down?")
- "what_on": what is on a surface or at home ("what's on my desk?", "what did I leave behind?")
- "other": anything else
items: the item(s) asked about as short lowercase generic names (1-2 words). When the user means an item from the
list above, use exactly that name ("my meds" -> "medication", "ID" -> "id card", "AirPods" -> "airpods case");
otherwise prefer these standard names when they fit: {vocab}. Empty for "what_on" and "other".
camera: the camera name from the list when the question names one of those surfaces or cameras, else "".

Question: {question}"""

LOOK_SCHEMA = {
    "type": "object",
    "properties": {"present": {"type": "boolean"}, "where": {"type": "string"}},
    "required": ["present", "where"],
    "additionalProperties": False,
}

LOOK_PROMPT = """This is a picture of the "{zone}" area in a home, from a fixed low-resolution camera.
Is there a {item} in it? Look carefully, including small, partly hidden or oddly lit objects, but answer only
from what you can actually see; if you are not reasonably sure, say it is not there.
"where": if present, where it is in the picture in a few words (e.g. "bottom left, next to the mug"), else ""."""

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


def new_objects(background, now, known_items=(), zone_name="zone", hints=()):
    """background/now: JPEG bytes, path or PIL image of the same view.
    Returns {"blocked": bool, "moved": bool (camera view changed), "present": [objects in NOW not in
    BACKGROUND]} or None."""
    prompt = _with_hints(NEW_OBJECTS_PROMPT.format(zone=zone_name, known=", ".join(known_items) or "none",
                                                   vocab=", ".join(ITEM_VOCABULARY)), hints)
    return _call(prompt, [_jpeg_bytes(background), _jpeg_bytes(now)], NEW_OBJECTS_SCHEMA, "new_objects", _clean)


def list_zone_items(crop, zone_name="zone", hints=()):
    """First inventory of a zone (no baseline yet). Returns {"blocked", "present": [...]} or None."""
    return _call(_with_hints(LIST_PROMPT.format(zone=zone_name, vocab=", ".join(ITEM_VOCABULARY)), hints),
                 [_jpeg_bytes(crop)], LIST_SCHEMA, "list", _clean)


def parse_question(question, cams, known_items):
    """Free-text Telegram question → {"intent", "items": [...], "camera": name or ""} or None.
    cams: e.g. ['desk (camera 3)', 'cam2 (camera 2)']. Text only, no photos."""
    prompt = QUESTION_PROMPT.format(cams=", ".join(cams) or "none", known=", ".join(known_items) or "none yet",
                                    vocab=", ".join(ITEM_VOCABULARY), question=question.strip()[:500])
    def post(d):
        return {"intent": d.get("intent", "other"), "items": [normalize_item(i) for i in d.get("items", []) if str(i).strip()],
                "camera": str(d.get("camera", "")).strip()}
    return _call(prompt, [], QUESTION_SCHEMA, "question", post, metric="query")


def look_for(photo, item, zone_name="zone"):
    """Fresh photo + one item → {"present": bool, "where": str} or None."""
    return _call(LOOK_PROMPT.format(zone=zone_name, item=item), [_jpeg_bytes(photo)], LOOK_SCHEMA, "look_for",
                 lambda d: {"present": bool(d.get("present")), "where": str(d.get("where", ""))}, metric="query")


def _call(prompt, images, schema, kind, post, metric="llm"):
    """post: turns the provider's parsed JSON into the result. metric: prefix for the metrics rows
    ("llm" = detection pipeline, shown on Stats; "query" = Telegram questions)."""
    t0 = time.time()
    try:
        if PROVIDER == 'anthropic':
            result, usage = _call_anthropic(prompt, images, schema)
        elif PROVIDER == 'openai':
            result, usage = _call_openai(prompt, images, schema)
        else:
            log.error(f"[llm] Unknown LLM_PROVIDER: {PROVIDER}")
            return None
        result = post(result) if result is not None else None
    except Exception as e:
        log.error(f"[llm] {kind} call failed: {type(e).__name__}: {e}")
        result, usage = None, {}

    ms = (time.time() - t0) * 1000
    from server.db import get_db, record_metric
    db = get_db()
    record_metric(f"{metric}_calls", 1, db=db)
    record_metric(f"{metric}_ms", ms, db=db)
    for k, v in usage.items():
        record_metric(f"{metric}_{k}", v, db=db)
    if result is None:
        record_metric(f"{metric}_failures", 1, db=db)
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
    return json.loads(text), usage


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
    return json.loads(response.choices[0].message.content), usage


def normalize_item(name):
    """'  Car Keys ' → 'keys'; short lowercase names, synonyms mapped to the standard name."""
    n = " ".join(str(name).lower().strip().split())[:30]
    return ALIASES.get(n, n)


def _clean(d):
    """Normalize names (lowercase, synonyms → standard names), de-duplicate."""
    out = {k: sorted({normalize_item(i) for i in v if str(i).strip()})
           for k, v in d.items() if isinstance(v, list)}
    out["blocked"] = bool(d.get("blocked", False))
    if "moved" in d:
        out["moved"] = bool(d["moved"])
    return out
