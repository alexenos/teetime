"""The shared Chrome setup: headed for Cloudflare, headless on request.

waldengolf.com is behind Cloudflare's managed challenge, which headless
Chromium never clears (race report 2026-12-31). These tests pin the options
each mode launches with, the headless fallback, and the challenge-aware login
wait - no browser and no network.
"""

import sys
from unittest.mock import MagicMock, patch

import pytest
from selenium.common.exceptions import TimeoutException, WebDriverException

from app.providers import browser
from app.providers.browser import (
    CHALLENGE_TIMEOUT_S,
    HEADLESS_ENV_VAR,
    LOGIN_FIELD_TIMEOUT_S,
    chrome_options,
    cloudflare_challenge_active,
    create_driver,
    settle_after_login_submit,
    wait_for_login_form,
)


@pytest.fixture(autouse=True)
def _chromedriver_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep _service off ChromeDriverManager's network call."""
    monkeypatch.setenv("CHROMEDRIVER_PATH", sys.executable)
    monkeypatch.delenv(HEADLESS_ENV_VAR, raising=False)


class TestChromeOptions:
    def test_headed_has_no_headless_flag(self) -> None:
        assert "--headless=new" not in chrome_options(headless=False).arguments

    def test_headless_keeps_the_flag(self) -> None:
        assert "--headless=new" in chrome_options(headless=True).arguments

    def test_stealth_flags_are_present_either_way(self) -> None:
        for headless in (False, True):
            args = chrome_options(headless=headless).arguments
            assert "--disable-blink-features=AutomationControlled" in args
            assert "--no-sandbox" in args


class TestCreateDriver:
    def test_defaults_to_headed(self) -> None:
        with patch("selenium.webdriver.Chrome") as chrome:
            create_driver()

        options = chrome.call_args.kwargs["options"]
        assert "--headless=new" not in options.arguments
        # The webdriver stealth patch and the consent-banner stylesheet.
        assert chrome.return_value.execute_cdp_cmd.call_count == 2

    def test_env_var_forces_headless(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(HEADLESS_ENV_VAR, "1")
        with patch("selenium.webdriver.Chrome") as chrome:
            create_driver()

        options = chrome.call_args.kwargs["options"]
        assert "--headless=new" in options.arguments

    def test_a_failed_headed_launch_retries_headless(self) -> None:
        fallback = MagicMock(name="fallback_driver")
        with patch("selenium.webdriver.Chrome") as chrome:
            chrome.side_effect = [WebDriverException("no display"), fallback]
            driver = create_driver()

        assert driver is fallback
        first, second = chrome.call_args_list
        assert "--headless=new" not in first.kwargs["options"].arguments
        assert "--headless=new" in second.kwargs["options"].arguments

    def test_a_failed_headless_launch_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(HEADLESS_ENV_VAR, "1")
        with patch("selenium.webdriver.Chrome", side_effect=WebDriverException("no driver")):
            with pytest.raises(WebDriverException):
                create_driver()

    def test_managed_chromedriver_when_env_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("CHROMEDRIVER_PATH", raising=False)
        with (
            patch("app.providers.browser.ChromeDriverManager") as manager,
            patch("selenium.webdriver.Chrome"),
        ):
            manager.return_value.install.return_value = "/managed/chromedriver"
            create_driver()

        assert manager.return_value.install.called


class TestCloudflareChallengeActive:
    @pytest.mark.parametrize(
        "title,source",
        [
            ("Just a moment...", "<html>challenge</html>"),
            ("Login - Northgate", "verify you are human"),
            ("", "Performing security verification"),
        ],
    )
    def test_interstitial_markers(self, title: str, source: str) -> None:
        driver = MagicMock(title=title, page_source=source)
        assert cloudflare_challenge_active(driver) is True

    def test_a_real_walden_page_is_not_the_challenge(self) -> None:
        # The rejected-login fixture carries Cloudflare's beacon script; only
        # the interstitial's own wording counts.
        driver = MagicMock(
            title="Login - Northgate CC & Walden GC",
            page_source="challenge-platform scripts jsd cf beacon",
        )
        assert cloudflare_challenge_active(driver) is False

    def test_a_dead_driver_is_not_the_challenge(self) -> None:
        class DeadDriver:
            @property
            def title(self) -> str:
                raise WebDriverException("gone")

            @property
            def page_source(self) -> str:
                return ""

        assert cloudflare_challenge_active(DeadDriver()) is False  # type: ignore[arg-type]


class _Wait:
    """Stands in for WebDriverWait, recording the timeout it was built with."""

    made: list["_Wait"] = []
    until_result: object = None
    until_error: Exception | None = None

    def __init__(self, driver: object, timeout: float) -> None:
        self.driver = driver
        self.timeout = timeout
        _Wait.made.append(self)

    def until(self, condition: object) -> object:
        if _Wait.until_error is not None:
            raise _Wait.until_error
        return _Wait.until_result


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> type[_Wait]:
    _Wait.made = []
    _Wait.until_result = MagicMock(name="member_input")
    _Wait.until_error = None
    monkeypatch.setattr(browser, "WebDriverWait", _Wait)
    return _Wait


class TestWaitForLoginForm:
    def test_returns_the_field_within_the_usual_wait(self, waits: type[_Wait]) -> None:
        driver = MagicMock()
        element = wait_for_login_form(driver, log_prefix="T")

        assert element is waits.until_result
        assert [w.timeout for w in waits.made] == [LOGIN_FIELD_TIMEOUT_S]

    def test_a_plain_timeout_is_not_retried(self, waits: type[_Wait]) -> None:
        waits.until_error = TimeoutException("no field")
        driver = MagicMock(title="Login", page_source="the club's page")

        with pytest.raises(TimeoutException):
            wait_for_login_form(driver, log_prefix="T")
        assert [w.timeout for w in waits.made] == [LOGIN_FIELD_TIMEOUT_S]

    def test_a_challenge_gets_the_extended_wait(self, waits: type[_Wait]) -> None:
        driver = MagicMock(title="Just a moment...", page_source="challenge")
        outcomes = iter([TimeoutException("no field"), waits.until_result])

        def until(_condition: object) -> object:
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        waits.until_error = None
        with patch.object(_Wait, "until", side_effect=until):
            element = wait_for_login_form(driver, log_prefix="T")

        assert element is waits.until_result
        assert [w.timeout for w in waits.made] == [
            LOGIN_FIELD_TIMEOUT_S,
            CHALLENGE_TIMEOUT_S,
        ]

    def test_a_challenge_that_never_clears_still_times_out(self, waits: type[_Wait]) -> None:
        waits.until_error = TimeoutException("no field")
        driver = MagicMock(title="Just a moment...", page_source="challenge")

        with pytest.raises(TimeoutException):
            wait_for_login_form(driver, log_prefix="T")
        assert [w.timeout for w in waits.made] == [
            LOGIN_FIELD_TIMEOUT_S,
            CHALLENGE_TIMEOUT_S,
        ]


ACTION_URL = "https://www.waldengolf.com/web/pages/login?p_p_id=com_liferay_login_web_portlet"
HOME_URL = "https://www.waldengolf.com/group/pages/home"


@pytest.fixture
def fast_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink the settle budgets to milliseconds; the poll itself is instant."""
    monkeypatch.setattr(browser, "CHALLENGE_DETECT_S", 0.05)
    monkeypatch.setattr(browser, "CHALLENGE_TIMEOUT_S", 0.05)
    monkeypatch.setattr(browser, "POST_CHALLENGE_SETTLE_S", 0.02)
    monkeypatch.setattr(browser, "CHALLENGE_POLL_S", 0)


class TestSettleAfterLoginSubmit:
    def test_a_result_page_with_no_challenge_returns_at_once(self, fast_clock: None) -> None:
        driver = MagicMock(current_url=HOME_URL)
        with patch.object(browser, "cloudflare_challenge_active", return_value=False) as active:
            settle_after_login_submit(driver, log_prefix="T")
        assert active.call_count == 1

    def test_waits_out_a_post_submit_challenge(self, fast_clock: None) -> None:
        driver = MagicMock(current_url=ACTION_URL)
        calls = {"n": 0}

        def fake_active(_driver: object) -> bool:
            calls["n"] += 1
            if calls["n"] <= 2:
                return True
            driver.current_url = HOME_URL
            return False

        with patch.object(browser, "cloudflare_challenge_active", side_effect=fake_active):
            settle_after_login_submit(driver, log_prefix="T")

        assert calls["n"] >= 3

    def test_the_budget_expiring_still_returns(
        self, fast_clock: None, caplog: pytest.LogCaptureFixture
    ) -> None:
        driver = MagicMock(current_url=ACTION_URL)
        with (
            patch.object(browser, "cloudflare_challenge_active", return_value=True),
            caplog.at_level("WARNING", logger=browser.__name__),
        ):
            settle_after_login_submit(driver, log_prefix="T")

        assert "still settling" in caplog.text
