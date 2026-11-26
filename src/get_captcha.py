import os
import re
import base64
import logging

from pathlib import Path

from enpoints import POST_PRE_LOGIN

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parent.parent
CAPTCHA_FOLDER = ROOT_DIR / "captcha"
captcha_dir = CAPTCHA_FOLDER / "captcha.png"

IMG_PATTERN = re.compile(r'<img[^>]*src="data:image/[^;]+;base64,([^"]+)"', re.DOTALL)
MAX_RELOADS = 5

async def get_captcha(html_src, client):
    from src.solve_cap import solve_captcha
    curr_html = html_src
    match = IMG_PATTERN.search(curr_html)

    reloads = 0
    while match is None:
        if reloads >= MAX_RELOADS:
            raise ValueError("Captcha image not found on the page")
        reloads += 1
        logger.info("Captcha image not found, reloading (%d/%d)", reloads, MAX_RELOADS)
        curr_html = (await client.get(POST_PRE_LOGIN)).text
        match = IMG_PATTERN.search(curr_html)

    b64 = match.group(1)
    text = solve_captcha(b64)

    if os.getenv("VTOP_DEBUG") == "1":
        CAPTCHA_FOLDER.mkdir(parents=True, exist_ok=True)
        captcha_dir.write_bytes(base64.b64decode(b64))

    return client, curr_html, text