"""Chrome driver construction shared by the racer and the observer.

Cloudflare now fronts waldengolf.com with a managed challenge (race report
2026-12-31). Headless Chromium never clears it - the challenge page was still
up after 120s in a local probe - while the same page clears in about two
seconds in a headed browser. The container therefore runs Chrome headed on a
virtual display (Xvfb, started by docker/entrypoint.sh); ``TEETIME_CHROME_HEADLESS=1``
forces the old headless mode, and a headed launch that fails (a dev machine
with no display) retries once headless rather than failing outright.

Until 2026-12-31 this configuration lived twice, once in
``WaldenGolfProvider._create_driver`` and once in ``observer/sheet.py``'s
``create_driver``, kept identical by comment. It lives here now so the two
cannot drift again.
"""

import logging
import os
import time

from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support import expected_conditions
from selenium.webdriver.support.ui import WebDriverWait
from webdriver_manager.chrome import ChromeDriverManager

from app.providers.walden_consent import hide_consent_banner
from app.providers.walden_dom_schema import DOM

logger = logging.getLogger(__name__)

HEADLESS_ENV_VAR = "TEETIME_CHROME_HEADLESS"

# The login form wait the two login paths have always used. Cloudflare's
# challenge gets its own budget on top: it cleared in ~2s headed in the
# 2026-12-31 probe, but a slow clear must not be read as a dead login - the
# race still has the hold until execute_at behind it.
LOGIN_FIELD_TIMEOUT_S = 15
CHALLENGE_TIMEOUT_S = 60

# The login POST can be answered by a second interstitial (probe 2026-12-31:
# it rendered ~2s after the click and cleared ~6s later onto the signed-in
# home page). These bound the watch for it to appear, the wait for it to
# clear, and the settle after it clears - the real page takes a moment to
# replace the challenge DOM.
CHALLENGE_DETECT_S = 8.0
CHALLENGE_POLL_S = 0.5
POST_CHALLENGE_SETTLE_S = 5.0

# Strings only the interstitial carries. Real Walden pages now include
# Cloudflare's beacon script as well (the rejected-login fixture has the
# challenge-platform script), so script markers cannot tell the pages apart.
_CHALLENGE_MARKERS = (
    "just a moment",
    "verify you are human",
    "performing security verification",
)


def chrome_options(*, headless: bool) -> Options:
    """The Chrome flags both drivers have always run with."""
    options = Options()
    if headless:
        options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-setuid-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)
    return options


def _service() -> Service:
    """ChromeDriver from CHROMEDRIVER_PATH when set (the container), else managed."""
    chromedriver_path = os.environ.get("CHROMEDRIVER_PATH")
    if chromedriver_path and os.path.exists(chromedriver_path):
        return Service(chromedriver_path)
    return Service(ChromeDriverManager().install())


def _launch(options: Options) -> webdriver.Chrome:
    return webdriver.Chrome(service=_service(), options=options)


def create_driver() -> webdriver.Chrome:
    """A Chrome WebDriver for waldengolf.com, headed unless told otherwise."""
    headless = os.environ.get(HEADLESS_ENV_VAR) == "1"
    try:
        driver = _launch(chrome_options(headless=headless))
    except WebDriverException:
        if headless:
            raise
        logger.warning("Headed Chrome did not start; falling back to headless", exc_info=True)
        driver = _launch(chrome_options(headless=True))

    driver.execute_cdp_cmd(
        "Page.addScriptToEvaluateOnNewDocument",
        {
            "source": """
            Object.defineProperty(navigator, 'webdriver', {
                get: () => undefined
            })
        """
        },
    )
    hide_consent_banner(driver)
    return driver


def cloudflare_challenge_active(driver: webdriver.Chrome) -> bool:
    """Whether the page in ``driver`` is Cloudflare's interstitial, not Walden's.

    Reads the title and page source, so call it only when a wait has already
    failed - never per poll.
    """
    try:
        haystack = f"{driver.title}\n{driver.page_source}".lower()
    except WebDriverException:
        return False
    return any(marker in haystack for marker in _CHALLENGE_MARKERS)


def wait_for_login_form(driver: webdriver.Chrome, *, log_prefix: str) -> WebElement:
    """Wait for the member-number field, waiting out a Cloudflare challenge.

    The usual 15s applies first. Only when that expires *and* the page is the
    challenge does the wait extend: a login form that never arrives for any
    other reason fails at 15s exactly as it always has.
    """
    selector = (By.NAME, DOM.LOGIN.member_input_name)
    try:
        return WebDriverWait(driver, LOGIN_FIELD_TIMEOUT_S).until(
            expected_conditions.presence_of_element_located(selector)
        )
    except TimeoutException:
        if not cloudflare_challenge_active(driver):
            raise
    logger.info(
        "%s: Cloudflare challenge still up after %ss; waiting up to %ss more",
        log_prefix,
        LOGIN_FIELD_TIMEOUT_S,
        CHALLENGE_TIMEOUT_S,
    )
    return WebDriverWait(driver, CHALLENGE_TIMEOUT_S).until(
        expected_conditions.presence_of_element_located(selector)
    )


def _current_url(driver: webdriver.Chrome) -> str:
    try:
        return driver.current_url.lower()
    except WebDriverException:
        return ""


def settle_after_login_submit(driver: webdriver.Chrome, *, log_prefix: str) -> None:
    """Wait out a Cloudflare challenge that may answer the login POST.

    ``wait_for_login_form`` handles the challenge on the way in; Cloudflare can
    serve a second one in place of the POST's result. Returns once the page is
    no longer the interstitial and has had a moment to become the real page -
    or when the budget is spent, in which case the caller reads whatever page
    is there exactly as it always has. A submit that was never challenged
    returns as soon as its result page's URL shows, so the fast path is not
    slowed.
    """
    detect_until = time.monotonic() + CHALLENGE_DETECT_S
    deadline = detect_until + CHALLENGE_TIMEOUT_S + POST_CHALLENGE_SETTLE_S
    challenged = False
    post_clear_until: float | None = None
    while time.monotonic() < deadline:
        if cloudflare_challenge_active(driver):
            challenged = True
            post_clear_until = None
        elif challenged:
            # The interstitial is gone; the page it was covering takes a
            # moment to arrive. Leave early once the URL says it has.
            if post_clear_until is None:
                post_clear_until = time.monotonic() + POST_CHALLENGE_SETTLE_S
            elif "login" not in _current_url(driver) or time.monotonic() >= post_clear_until:
                return
        elif "login" not in _current_url(driver) or time.monotonic() >= detect_until:
            return
        time.sleep(CHALLENGE_POLL_S)
    logger.warning(
        "%s: still settling %ss after the login submit; reading the page as it stands",
        log_prefix,
        CHALLENGE_DETECT_S + CHALLENGE_TIMEOUT_S + POST_CHALLENGE_SETTLE_S,
    )
