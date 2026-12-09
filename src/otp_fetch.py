import os
import re
import time
import email
import imaplib
import logging

from email.header import decode_header, make_header
from pathlib import Path

from bs4 import BeautifulSoup
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / "config" / ".env")

logger = logging.getLogger(__name__)

EMAIL = os.getenv("EMAIL")
APP_PASSWORD = os.getenv("APP_PASSWORD")

if not EMAIL:
    raise RuntimeError("EMAIL not found in .env")
if not APP_PASSWORD:
    raise RuntimeError("APP_PASSWORD not found in .env")

IMAP_SERVER = "imap.gmail.com"
FROM_EMAIL = "noreply.sdc@vitap.ac.in"
EXPECTED_SUBJECT = "VTOP Login OTP Needed"


class OTPFetcher:

    def __init__(self):
        try:
            self.mail = imaplib.IMAP4_SSL(IMAP_SERVER, timeout=30)
            self.mail.login(EMAIL, APP_PASSWORD)
        except (imaplib.IMAP4.error, OSError) as e:
            raise RuntimeError(f"Failed to login to Gmail: {e}")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def _uids(self) -> list[int]:
        self.mail.select("INBOX", readonly=True)
        status, data = self.mail.uid("SEARCH", None, f'(FROM "{FROM_EMAIL}")')
        if status != "OK" or not data or not data[0]:
            return []
        return [int(u) for u in data[0].split()]

    def latest_uid(self) -> int:
        uids = self._uids()
        return max(uids) if uids else 0

    @classmethod
    def snapshot(cls) -> int:
        with cls() as fetcher:
            return fetcher.latest_uid()

    def _otp_from(self, uid: int) -> str | None:
        status, msg_data = self.mail.uid("FETCH", str(uid), "(BODY.PEEK[])")
        if status != "OK" or not msg_data or not msg_data[0]:
            return None

        msg = email.message_from_bytes(msg_data[0][1])
        subject = str(make_header(decode_header(msg.get("Subject", ""))))
        if EXPECTED_SUBJECT not in subject:
            return None

        plain, html = [], []
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype not in ("text/plain", "text/html"):
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            text = payload.decode(part.get_content_charset() or "utf-8", errors="ignore")
            (plain if ctype == "text/plain" else html).append(text)

        body = " ".join(plain)
        if not body and html:
            soup = BeautifulSoup(" ".join(html), "lxml")
            for tag in soup(["style", "script"]):
                tag.decompose()
            body = soup.get_text(" ", strip=True)

        match = re.search(r"your one-time password\s+(\S+)", body, re.IGNORECASE)
        return match.group(1) if match else None

    def fetch_latest_otp(self, after_uid: int, timeout: int = 90, poll_interval: int = 2) -> str:
        deadline = time.monotonic() + timeout
        checked: set[int] = set()

        while time.monotonic() < deadline:
            new = sorted(u for u in self._uids() if u > after_uid and u not in checked)
            for uid in reversed(new):
                otp = self._otp_from(uid)
                if otp:
                    logger.info("OTP found")
                    return otp
                checked.add(uid)
            time.sleep(poll_interval)

        raise TimeoutError("OTP email did not arrive.")

    def close(self):
        try:
            self.mail.close()
        except Exception:
            pass
        try:
            self.mail.logout()
        except Exception:
            pass