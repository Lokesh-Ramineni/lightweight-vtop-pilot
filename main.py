import os
import json
import httpx
import asyncio
import aiofiles
import logging

from pathlib import Path
from dotenv import load_dotenv

from src.saving_cookies import save
from src.otp_fetch import OTPFetcher
from src.session import cookie_check
from src.get_client import get_client
from src.prelogin import get_prelogin
from checks.prelogin_check import check
from src.get_captcha import get_captcha
from src.post_prelog import get_post_prelogin
from src.get_csrf import get_csrf, get_csrf_token
from src.get_otp import get_otp_pg, validate, redirect
from src.login_check import login_ch, is_otp_page, cap_check, alert_text

from enpoints import OPEN_PAGE, ERROR

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / "config" / ".env")
session = ROOT_DIR / "config" / "session.json"

logger = logging.getLogger(__name__)

MAX_CAPTCHA_ATTEMPTS = 10


class LoginError(Exception):
    """Login did not complete."""


def _session_id(client):
    ids = [c.value for c in client.cookies.jar if c.name == "JSESSIONID"]
    return ids[-1] if ids else None


def _read_otp(after_uid):
    with OTPFetcher() as fetcher:
        return fetcher.fetch_latest_otp(after_uid, timeout=60)  


class VtopClient:

    def __init__(self):
        self.registration_number = os.getenv("VTOP_USERNAME")
        self.password = os.getenv("VTOP_PASSWORD")
        if not self.registration_number or not self.password:
            raise RuntimeError("VTOP_USERNAME / VTOP_PASSWORD missing in config/.env")

    async def _saved_session(self, client):
        """(csrf, cookie) if the saved session is still valid, else None."""
        try:
            async with aiofiles.open(session, "r") as f:
                cookie = json.loads(await f.read())["JSESSIONID"]
        except (FileNotFoundError, json.JSONDecodeError, KeyError):
            logger.info("No usable saved session")
            return None

        logger.debug("Loaded saved session (%s...)", cookie[:4])
        r, u = await cookie_check(client, cookie)
        if r.status_code == 200 and "login" not in str(u).lower():
            logger.info("Session is active")
            return get_csrf_token(r.text), cookie
        logger.info("Saved session expired, logging in again")
        return None

    async def _password_login(self, client):
        """Password + captcha step. Returns the page after the login POST."""
        request = await client.get(OPEN_PAGE)
        logger.info("/open/page status: %s", request.status_code)

        parsed = get_csrf(request.text)
        if parsed is None:
            raise LoginError("Could not read the CSRF token from the open page")
        csrf_token, flag_value = parsed
        prelog_data = {"_csrf": csrf_token, "flag": flag_value}

        for attempt in range(1, MAX_CAPTCHA_ATTEMPTS + 1):
            prelog = await get_prelogin(client, prelog_data)
            if check(prelog.text) is not True:
                logger.info("/vtop/prelogin/setup failed: %s", prelog.status_code)
            else:
                logger.info("/vtop/prelogin/setup success: %s", prelog.status_code)

            try:
                _, html_src, text = await get_captcha(prelog.text, client)
            except ValueError as e:
                
                logger.info("Captcha not solved (attempt %d/%d): %s", attempt, MAX_CAPTCHA_ATTEMPTS, e)
                await asyncio.sleep(1)
                continue
            logger.debug("Captcha guess: %s", text)

            postprelog = await get_post_prelogin(client, {
                "_csrf": get_csrf_token(html_src),
                "username": self.registration_number,
                "password": self.password,
                "captchaStr": text,
            })
            logger.info(postprelog.url)

            if cap_check(postprelog.text):
                logger.info("Invalid captcha (attempt %d/%d), retrying", attempt, MAX_CAPTCHA_ATTEMPTS)
                await asyncio.sleep(1)
                continue

            if postprelog.url == ERROR:
                return postprelog         
            if not login_ch(postprelog.text):
                return postprelog          

            raise LoginError(f"VTOP rejected the login: {alert_text(postprelog.text) or 'unknown reason'}")

        raise LoginError(f"Captcha not solved after {MAX_CAPTCHA_ATTEMPTS} attempts")

    async def _otp_login(self, client, baseline):
        if baseline is None:
            raise LoginError("OTP needed but the mailbox could not be opened (check EMAIL / APP_PASSWORD)")

        otp_page = await get_otp_pg(client)
        logger.info("OTP required")
        otp_csrf = get_csrf_token(otp_page.text)

        try:
            otp = await asyncio.to_thread(_read_otp, baseline)
        except TimeoutError:
            raise LoginError("OTP email did not arrive in time")
        except RuntimeError as e:
            raise LoginError(f"Could not read the OTP mailbox: {e}")
        logger.debug("OTP fetched (%s****)", otp[:2])

        cont = await validate(client, {"otpCode": otp, "_csrf": otp_csrf})
        redirect_url = cont.json().get("redirectUrl")
        if not redirect_url:
            raise LoginError("OTP was rejected by VTOP")
        return await redirect(client, redirect_url)


    async def run_flow(self):
        logger.info("Flow initiated")
        client = await get_client()
        try:
            saved = await self._saved_session(client)
            if saved:
                csrf, cookie = saved
                return client, csrf, cookie

            baseline = None
            try:
                baseline = await asyncio.to_thread(OTPFetcher.snapshot)
            except RuntimeError as e:
                logger.warning("Mailbox unavailable, OTP login will not work: %s", e)

            page = await self._password_login(client)
            if page.url == ERROR or is_otp_page(page.text):
                page = await self._otp_login(client, baseline)

            cookie = _session_id(client)
            if not cookie:
                raise LoginError("Login finished but no session cookie was set")
            save(cookie)
            return client, get_csrf_token(page.text), cookie

        except httpx.ConnectTimeout:
            logger.error("Connection to VTOP timed out")
        except httpx.HTTPError as e:
            if "CERTIFICATE_VERIFY_FAILED" in str(e):
                logger.error("TLS certificate verification failed. Not retrying over an insecure connection: %s", e)
            else:
                logger.error("HTTP error during login: %s", e)
        except LoginError as e:
            logger.error("%s", e)
        except Exception:
            logger.exception("Unexpected error during login")

        await client.aclose()
        return None


async def start():
    result = await VtopClient().run_flow()
    if result:
        await result[0].aclose()


if __name__ == "__main__":
    from logging_config import setup_logging
    setup_logging()
    asyncio.run(start())