"""Diagnostic files are saved somewhere that exists on every platform.

The local path was a fixed ``/tmp``, so on Windows a failed login on 2026-12-31
left nothing to diagnose it with. No browser and no network here.
"""

import logging
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from selenium.common.exceptions import WebDriverException

from app.providers.walden_provider import WaldenGolfProvider

PAGE = "<html><title>Just a moment...</title>\u2713</html>"


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The debug folder, inside a temp folder of this test's own; not created yet."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.delenv("DEBUG_ARTIFACTS_BUCKET", raising=False)
    return tmp_path / "teetime-debug"


@pytest.fixture
def driver() -> MagicMock:
    def save(path: str) -> bool:
        Path(path).write_bytes(b"png")
        return True

    driver = MagicMock(page_source=PAGE)
    driver.get_screenshot_as_png.return_value = b"png"
    driver.save_screenshot.side_effect = save
    return driver


@pytest.fixture
def provider() -> WaldenGolfProvider:
    return WaldenGolfProvider("test_member", "test_password")


def _saved(folder: Path) -> dict[str, bytes]:
    return {path.suffix: path.read_bytes() for path in folder.iterdir()}


def test_saves_page_and_screenshot_and_logs_where(
    provider: WaldenGolfProvider,
    driver: MagicMock,
    folder: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO):
        provider._capture_diagnostic_info(driver, "login_failed_x")

    assert _saved(folder) == {".html": PAGE.encode(), ".png": b"png"}
    assert all(p.name.startswith("walden_debug_login_failed_x_") for p in folder.iterdir())
    assert f"Saved debug HTML to {folder}" in caplog.text
    assert f"Saved debug screenshot to {folder}" in caplog.text


def test_a_failed_upload_falls_back_to_the_folder(
    provider: WaldenGolfProvider,
    driver: MagicMock,
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEBUG_ARTIFACTS_BUCKET", "artifacts")

    with patch.object(provider, "_upload_bytes_to_gcs", side_effect=RuntimeError("no access")):
        provider._capture_diagnostic_info(driver, "login_failed_x")

    assert _saved(folder) == {".html": PAGE.encode(), ".png": b"png"}


def test_a_screenshot_that_was_not_written_is_not_reported_as_saved(
    provider: WaldenGolfProvider,
    driver: MagicMock,
    folder: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    driver.save_screenshot.side_effect = None
    driver.save_screenshot.return_value = False

    with caplog.at_level(logging.INFO):
        provider._capture_diagnostic_info(driver, "login_failed_x")

    assert _saved(folder) == {".html": PAGE.encode()}
    assert "Saved debug screenshot" not in caplog.text
    assert "Could not save debug screenshot" in caplog.text


def test_a_dead_browser_never_raises_into_the_booking(
    provider: WaldenGolfProvider, driver: MagicMock, folder: Path
) -> None:
    driver.save_screenshot.side_effect = WebDriverException("gone")

    provider._capture_diagnostic_info(driver, "login_failed_x")

    assert _saved(folder) == {".html": PAGE.encode()}
