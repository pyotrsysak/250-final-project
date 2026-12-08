# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Draws YOLO boxes and zone rectangles on a frame and returns JPEG bytes for the Telegram photos."""

import io
from PIL import Image, ImageDraw, ImageFont

PERSON = (255, 107, 107)
OBJECT = (77, 171, 247)
ZONE = (255, 212, 59)


def annotate(image_path, detections=(), zones=(), highlight_zone_id=None, crop_zone=None):
    """Returns the annotated image as JPEG bytes.

    detections are YOLO dicts with a pixel "bbox" and a "class".
    zones are zone rows with normalized x, y, w, h and a name.
    If crop_zone is given, only that zone is returned with a small margin. Item alerts and /snap of a zone use this.
    """
    img = Image.open(image_path).convert("RGB")
    W, H = img.size
    d = ImageDraw.Draw(img)
    lw = max(2, W // 240)
    try:
        font = ImageFont.load_default(size=max(14, W // 35))   # readable on a phone screen
    except TypeError:                                          # Pillow < 10.1
        font = ImageFont.load_default()
    fh = getattr(font, "size", 10)

    for z in zones:
        if z['x'] <= 0.01 and z['y'] <= 0.01 and z['w'] >= 0.98 and z['h'] >= 0.98:
            continue   # skip the default full-frame zone, a box around the whole photo doesn't help
        box = [z['x'] * W, z['y'] * H, (z['x'] + z['w']) * W, (z['y'] + z['h']) * H]
        width = lw * 2 if z.get('id') == highlight_zone_id else lw
        d.rectangle(box, outline=ZONE, width=width)
        d.text((box[0] + 4, box[1] + 2), z['name'], fill=ZONE, font=font)

    for det in detections:
        color = PERSON if det['class'] == 'person' else OBJECT
        x1, y1, x2, y2 = det['bbox']
        d.rectangle([x1, y1, x2, y2], outline=color, width=lw)
        label = f"{det['class']} {det['confidence']:.2f}"
        ty = y1 - fh - 4 if y1 - fh - 4 >= 0 else y1 + 2       # above the box, or inside if at top edge
        tw = d.textlength(label, font=font)
        d.rectangle([x1, ty, x1 + tw + 6, ty + fh + 4], fill=color)
        d.text((x1 + 3, ty + 1), label, fill=(0, 0, 0), font=font)

    if crop_zone is not None:
        m = 0.05  # 5% margin around the zone
        z = crop_zone
        img = img.crop((max(0, (z['x'] - m) * W), max(0, (z['y'] - m) * H),
                        min(W, (z['x'] + z['w'] + m) * W), min(H, (z['y'] + z['h'] + m) * H)))

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()
