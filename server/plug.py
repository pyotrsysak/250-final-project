# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Kasa smart plug control (optional, lowest priority)."""

import os
import logging

log = logging.getLogger(__name__)

PLUG_IP = os.getenv('KASA_PLUG_IP', '')


async def set_plug(on: bool):
    """Turn the Kasa smart plug on or off."""
    if not PLUG_IP:
        log.warning("[plug] No KASA_PLUG_IP configured.")
        return False
    try:
        from kasa import SmartPlug
        plug = SmartPlug(PLUG_IP)
        await plug.update()
        if on:
            await plug.turn_on()
        else:
            await plug.turn_off()
        log.info(f"[plug] Turned {'on' if on else 'off'}")
        return True
    except Exception as e:
        log.error(f"[plug] Error: {e}")
        return False
