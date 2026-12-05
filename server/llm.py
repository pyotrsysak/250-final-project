# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Vision LLM abstraction — supports Anthropic and OpenAI for item detection in zone crops."""

import os
import base64
import json
import logging
from dotenv import load_dotenv

load_dotenv()
log = logging.getLogger(__name__)

PROVIDER = os.getenv('LLM_PROVIDER', 'anthropic')  # 'anthropic' or 'openai'

# Items we care about — the LLM should restrict its answers to these
ITEM_VOCABULARY = [
    "keys", "wallet", "airpods", "airpods case", "charger", "phone",
    "laptop", "water bottle", "glasses", "sunglasses", "watch",
    "backpack", "bag", "umbrella", "headphones", "book", "notebook",
    "pen", "medication", "id card", "badge"
]

PROMPT_TEMPLATE = """You are a home monitoring assistant. Compare these two images of the same zone.
Image 1 is the BEFORE (baseline). Image 2 is the AFTER (current).

Identify what items were added or removed. Only report items from this vocabulary:
{vocabulary}

Respond with ONLY valid JSON, no markdown:
{{"added": ["item1"], "removed": ["item2"], "present": ["item1", "item3"]}}

If nothing changed, return: {{"added": [], "removed": [], "present": [...]}}"""


def compare_zone_crops(baseline_image_path, current_image_path):
    """Compare baseline and current zone crops using vision LLM.

    Returns: {"added": [...], "removed": [...], "present": [...]}
    """
    prompt = PROMPT_TEMPLATE.format(vocabulary=", ".join(ITEM_VOCABULARY))

    if PROVIDER == 'anthropic':
        return _call_anthropic(prompt, baseline_image_path, current_image_path)
    elif PROVIDER == 'openai':
        return _call_openai(prompt, baseline_image_path, current_image_path)
    else:
        log.error(f"[llm] Unknown provider: {PROVIDER}")
        return {"added": [], "removed": [], "present": []}


def _encode_image(path):
    with open(path, 'rb') as f:
        return base64.b64encode(f.read()).decode('utf-8')


def _call_anthropic(prompt, baseline_path, current_path):
    try:
        import anthropic
        client = anthropic.Anthropic()
        b64_before = _encode_image(baseline_path)
        b64_after = _encode_image(current_path)

        response = client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=256,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64_before}},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64_after}},
                ]
            }]
        )
        text = response.content[0].text.strip()
        return json.loads(text)
    except Exception as e:
        log.error(f"[llm] Anthropic call failed: {e}")
        return {"added": [], "removed": [], "present": []}


def _call_openai(prompt, baseline_path, current_path):
    try:
        from openai import OpenAI
        client = OpenAI()
        b64_before = _encode_image(baseline_path)
        b64_after = _encode_image(current_path)

        response = client.chat.completions.create(
            model="gpt-4o-mini",
            max_tokens=256,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_before}"}},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_after}"}},
                ]
            }]
        )
        text = response.choices[0].message.content.strip()
        return json.loads(text)
    except Exception as e:
        log.error(f"[llm] OpenAI call failed: {e}")
        return {"added": [], "removed": [], "present": []}
