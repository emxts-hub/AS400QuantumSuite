# main.py

import sys
import os
import ctypes
import traceback
import html
import json
from PyQt6.QtWidgets import QApplication, QSplashScreen
from PyQt6.QtGui import QIcon, QPixmap
from PyQt6.QtCore import Qt, QTimer

from config import (
    get_app_data_dir,
    get_resource_path,
    APP_VERSION,
    is_build_expired,
    parse_version,
    safe_json_save,
)
from dialogs import AppExpirationDialog, show_information_dialog
from system_logging import configure_system_logging
from ui.styles import DARK_STYLESHEET
from version_worker import VersionCheckWorker


# Safe logger setup to capture crashes instead of freezing silently
LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app_error.log")

class DummyStream:
    """Safe fall-through stream to prevent write blocks on Windows frozen builds."""
    def write(self, data):
        return len(data)

    def flush(self):
        pass


if sys.platform == "win32" and getattr(sys, 'frozen', False):
    try:
        ctypes.windll.kernel32.FreeConsole()
    except Exception:
        pass
    sys.stdout = DummyStream()
    sys.stderr = DummyStream()


def log_exception(exc_type, exc_value, exc_traceback):
    """Logs unhandled exceptions to app_error.log instead of freezing."""
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    logger, _ = configure_system_logging()
    logger.error("Unhandled application exception")
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write("\n--- UNHANDLED EXCEPTION ---\n")
        traceback.print_exception(exc_type, exc_value, exc_traceback, file=f)


sys.excepthook = log_exception


def _whats_new_state_path():
    return os.path.join(get_app_data_dir(), "whats_new_state.json")


def _read_last_seen_version(state_path, logger):
    try:
        with open(state_path, "r", encoding="utf-8") as state_file:
            state = json.load(state_file)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("Could not read What's New state %s: %s", state_path, exc)
        return None

    if not isinstance(state, dict):
        logger.warning("Ignoring invalid What's New state %s", state_path)
        return None
    version = state.get("last_seen_version")
    return version if isinstance(version, str) and version.strip() else None


def _save_last_seen_version(state_path, version, logger):
    if not safe_json_save(state_path, {"last_seen_version": version}):
        logger.warning("Could not save What's New state %s", state_path)


def _load_whats_new_entry(logger):
    notes_path = get_resource_path("whats_new.json")
    try:
        with open(notes_path, "r", encoding="utf-8") as notes_file:
            notes = json.load(notes_file)
    except (OSError, ValueError) as exc:
        logger.warning("Could not read What's New notes %s: %s", notes_path, exc)
        return None

    if not isinstance(notes, dict):
        logger.warning("Ignoring invalid What's New notes %s", notes_path)
        return None
    return notes


def _build_whats_new_message(entry, version):
    if entry is None:
        notes = [
            "This update includes improvements to reliability and performance.",
            "Please review the application for the latest changes.",
        ]
    else:
        notes = entry.get("notes", [])
        if not isinstance(notes, list):
            notes = []
        notes = [str(note).strip() for note in notes if str(note).strip()]

    if not notes:
        notes = ["This update includes improvements to reliability and performance."]

    rendered_notes = "".join(
        f"<li>{html.escape(note)}</li>"
        for note in notes
    )
    return (
        f"<p>AS400 Quantum Suite has been updated to <b>v{html.escape(version)}</b>.</p>"
        f"<ul>{rendered_notes}</ul>"
    )


def show_whats_new_if_updated(window, logger, state_path=None):
    state_path = state_path or _whats_new_state_path()
    previous_version = _read_last_seen_version(state_path, logger)

    should_show = previous_version is None
    if previous_version is not None:
        try:
            should_show = parse_version(APP_VERSION) > parse_version(previous_version)
        except ValueError:
            logger.warning(
                "Could not compare What's New version %r with current version %s",
                previous_version,
                APP_VERSION,
            )
            should_show = True

    if should_show:
        entry = _load_whats_new_entry(logger)
        title = "What's New"
        if isinstance(entry, dict):
            configured_title = entry.get("title")
            if isinstance(configured_title, str) and configured_title.strip():
                title = configured_title.strip()
        show_information_dialog(
            window,
            title,
            _build_whats_new_message(entry, APP_VERSION),
        )

    _save_last_seen_version(state_path, APP_VERSION, logger)


def main():
    splash = None
    try:
        # 1. Initialize QApplication FIRST
        app = QApplication(sys.argv)
        logger, _ = configure_system_logging()
        logger.info("Application startup")
        app.setProperty("is_dark_theme", True)
        app.setStyleSheet(DARK_STYLESHEET)

        app_icon = QIcon(get_resource_path("logo.png"))
        app.setWindowIcon(app_icon)

        splash = QSplashScreen(QPixmap(get_resource_path("logo.png")))
        splash.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        splash.showMessage(
            "Loading AS400 Quantum Suite...",
            Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignHCenter,
            Qt.GlobalColor.white,
        )
        splash.show()
        app.processEvents()

        # 2. Check Expiration right after QApplication setup
        if is_build_expired():
            splash.close()
            dialog = AppExpirationDialog(
                title="Application Expired",
                message="This build of the application has expired.",
                download_url="https://github.com/emxts-hub/AS400QuantumSuite/releases/latest"
            )
            dialog.exec()
            sys.exit(0)

        # 3. Load & Render Main UI First
        import ui.main_window as ui_main_window

        window = ui_main_window.IBMiDashboard()
        window.setWindowIcon(app_icon)
        window.showMaximized()
        app.processEvents()
        splash.finish(window)
        splash = None

        show_whats_new_if_updated(window, logger)

        # 4. Defer Version Worker check until GUI loop is active
        def run_version_check():
            def handle_version_check(success, min_ver, latest_ver, download_url, err):
                if success:
                    current_ver_tuple = parse_version(APP_VERSION)
                    latest_ver_tuple = parse_version(latest_ver)
                    min_ver_tuple = parse_version(min_ver)

                    if current_ver_tuple < latest_ver_tuple:
                        logger.info(
                            "Update available: v%s (installed: v%s)",
                            latest_ver,
                            APP_VERSION,
                        )

                    if current_ver_tuple < min_ver_tuple:
                        window.hide()
                        dialog = AppExpirationDialog(
                            title="Update Required",
                            message=f"Your version ({APP_VERSION}) is no longer supported. Minimum required version is {min_ver}.",
                            download_url=download_url,
                        )
                        dialog.exec()
                        sys.exit(0)
                elif err:
                    logger.warning("Version check failed: %s", err)

            worker = VersionCheckWorker()
            worker.version_checked.connect(handle_version_check)
            worker.start()
            window._version_worker = worker

        # Let the GUI paint before starting the background checks.
        QTimer.singleShot(200, run_version_check)

        sys.exit(app.exec())

    except Exception as e:
        if splash is not None:
            splash.close()
        logger, _ = configure_system_logging()
        logger.error("Fatal startup error")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"\nFatal startup crash: {str(e)}\n")
            traceback.print_exc(file=f)
        sys.exit(1)


if __name__ == "__main__":
    main()