"""
The setup form's show/hide password toggle, driven in a real headless Chrome (#553).

tests/test_member_setup.py checks the page's markup; only a browser shows the
script does what the markup promises. The page is written to a file and opened
with a ``tgWebAppData`` hash, as Telegram opens it, so the submit handler is
live. ``fetch`` is stubbed after load to answer as the service does for a saved
login, so nothing leaves the browser.

Requires Chrome, on the same terms as tests/test_async_chain_integration.py:
skips locally without it, fails under CI.
"""

from pathlib import Path

import pytest

from app.api.onboarding import _page
from tests.test_async_chain_integration import _browser_required, _make_headless_driver

pytestmark = pytest.mark.integration

_POLL_TIMEOUT_S = 5
TYPED = "Example-Password 1"


@pytest.fixture(scope="module")
def driver():  # type: ignore[no-untyped-def]
    try:
        drv = _make_headless_driver()
    except Exception as exc:  # noqa: BLE001 - any startup failure: fails under CI, else skips
        if _browser_required():
            pytest.fail(f"Chrome is required here but could not start: {exc}.")
        pytest.skip(f"Chrome not available: {exc}")
    yield drv
    drv.quit()


@pytest.fixture
def page(driver, tmp_path: Path):  # type: ignore[no-untyped-def]
    from selenium.webdriver.support.ui import WebDriverWait

    html = tmp_path / "setup.html"
    html.write_text(_page("test-nonce"), encoding="utf-8")
    driver.get(html.resolve().as_uri() + "#tgWebAppData=signed-init-data")
    # The script drops the hash once it has read it; that is the signal that it
    # ran to the end and the handlers are attached.
    WebDriverWait(driver, _POLL_TIMEOUT_S).until(
        lambda d: d.execute_script(
            "return document.readyState === 'complete' && window.location.hash === ''"
        )
    )
    return driver


def _state(driver) -> dict[str, str]:  # type: ignore[no-untyped-def]
    return driver.execute_script(  # type: ignore[no-any-return]
        "var p = document.getElementById('password'), r = document.getElementById('reveal');"
        "return {type: p.type, value: p.value, pressed: r.getAttribute('aria-pressed')};"
    )


def test_toggle_shows_and_hides_without_changing_the_value(page) -> None:  # type: ignore[no-untyped-def]
    page.find_element("id", "password").send_keys(TYPED)
    reveal = page.find_element("id", "reveal")
    assert _state(page) == {"type": "password", "value": TYPED, "pressed": "false"}

    reveal.click()
    assert _state(page) == {"type": "text", "value": TYPED, "pressed": "true"}

    reveal.click()
    assert _state(page) == {"type": "password", "value": TYPED, "pressed": "false"}
    # A plain button: tapping it never submitted the form.
    assert page.find_element("id", "result").text == ""


def test_saved_login_clears_and_hides_the_password(page) -> None:  # type: ignore[no-untyped-def]
    from selenium.webdriver.support.ui import WebDriverWait

    page.execute_script(
        "window.fetch = function () { return Promise.resolve(new Response("
        "JSON.stringify({status: 'saved', message: 'Connected'}),"
        "{headers: {'Content-Type': 'application/json'}})); };"
    )
    page.find_element("id", "login").send_keys("A00000")
    page.find_element("id", "password").send_keys(TYPED)
    page.find_element("id", "reveal").click()
    page.find_element("id", "consent").click()
    page.find_element("id", "submit").click()

    WebDriverWait(page, _POLL_TIMEOUT_S).until(
        lambda d: d.find_element("id", "result").text == "Connected"
    )
    assert _state(page) == {"type": "password", "value": "", "pressed": "false"}
