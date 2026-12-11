"""Failure forensics: screenshot + HTML dump for any step that goes wrong."""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Optional

from utils.stealth import PW_ERRORS

DEBUG_DIR = Path(__file__).resolve().parent.parent / "debug_screenshots"


def capture(page, step: str, html: bool = True) -> Optional[str]:
    """Save `debug_screenshots/<timestamp>_<step>.png` (+ .html). Never raises."""
    try:
        DEBUG_DIR.mkdir(exist_ok=True)
        slug = re.sub(r"[^a-zA-Z0-9]+", "-", step).strip("-")[:60] or "step"
        base = DEBUG_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}_{slug}"
        page.screenshot(path=str(base.with_suffix(".png")), full_page=True, timeout=5000)
        if html:
            base.with_suffix(".html").write_text(page.content(), encoding="utf-8")
        return str(base.with_suffix(".png"))
    except PW_ERRORS:
        return None
    except Exception:
        return None
