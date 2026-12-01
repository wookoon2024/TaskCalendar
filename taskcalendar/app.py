from __future__ import annotations

import ctypes
import json
import logging
import sys
from urllib.parse import parse_qs, unquote, urlparse

logger = logging.getLogger(__name__)

ERROR_ALREADY_EXISTS = 183
_single_instance_mutex = None

IPC_SERVER_NAME = "TaskCalendar_IPC"
IPC_TIMEOUT_MS = 3000


def _enable_windows_dpi_awareness() -> None:
    try:
        # Set Windows Per-Monitor V2 DPI awareness before Qt initializes
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass


def _set_windows_app_id() -> None:
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("taskcalendar.calendar")
    except Exception:
        pass


def _configure_logging() -> None:
    handlers: list[logging.Handler] = []
    # stderr 로만 기록한다. (파일 로그는 생성하지 않음)
    # windowed 빌드(pythonw / --windowed exe)는 stderr 가 없어 로그가 버려진다.
    if sys.stderr:
        handlers.append(logging.StreamHandler(sys.stderr))
    if not handlers:
        handlers.append(logging.NullHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


def _acquire_single_instance_lock() -> bool:
    global _single_instance_mutex
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        ctypes.set_last_error(0)
        handle = kernel32.CreateMutexW(None, 0, "Local\\TaskCalendar.SingleInstance")
        if not handle:
            return True
        _single_instance_mutex = handle
        return ctypes.get_last_error() != ERROR_ALREADY_EXISTS
    except Exception:
        return True


def _parse_query_params_to_entry_data(action: str, query_string: str) -> dict:
    params = parse_qs(query_string, keep_blank_values=True)
    if action == "sync_memos":
        payload_data = params.get("data", [""])[0]
        return {
            "action": "sync_memos",
            "data": unquote(payload_data),
        }
    return {
        "action": action or "add",
        "type": params.get("type", ["schedule"])[0],
        "title": unquote(params.get("title", [""])[0]),
        "department": unquote(params.get("department", [""])[0] or params.get("dept", [""])[0]),
        "author": unquote(params.get("author", [""])[0]),
        "category": unquote(params.get("category", [""])[0]),
        "status": unquote(params.get("status", [""])[0]),
        "desc": unquote(params.get("desc", [""])[0]),
        "url": unquote(params.get("url", [""])[0]),
        "date": params.get("date", [""])[0],
        "deadline": params.get("deadline", [""])[0],
        "all_day": params.get("all_day", ["1"])[0],
    }


def _parse_protocol_url(argv: list[str]) -> dict | None:
    """Parse taskcalendar:// URL (브라우저 확장 연동)."""
    if len(argv) < 2:
        return None

    # 2. Check for taskcalendar:// protocol URL
    for arg in argv[1:]:
        if arg.startswith("taskcalendar://"):
            try:
                parsed = urlparse(arg)
                data = _parse_query_params_to_entry_data(parsed.netloc or "add", parsed.query)
                logger.info(f"[_parse_protocol_url] Parsed: {data}")
                return data
            except Exception as e:
                logger.error(f"[_parse_protocol_url] Failed to parse '{arg}': {e}")
                return None
    return None


def _send_to_existing_instance(data: dict) -> bool:
    """Send data to the already-running primary instance via Win32 Named Pipe (or QLocalSocket fallback)."""
    try:
        # Explicitly permit the target process to set foreground window
        try:
            ctypes.windll.user32.AllowSetForegroundWindow(-1)
        except Exception:
            pass

        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")

        # 1. Fast path: write directly to QLocalServer's underlying Windows Named Pipe (\\.\pipe\TaskCalendar_IPC)
        # No PySide6 import or QApplication initialization required (~5ms)
        if sys.platform == "win32":
            try:
                k32 = ctypes.windll.kernel32
                pipe_name = rf"\\.\pipe\{IPC_SERVER_NAME}"
                GENERIC_WRITE = 0x40000000
                OPEN_EXISTING = 3
                INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
                k32.CreateFileW.restype = ctypes.c_void_p
                handle = k32.CreateFileW(pipe_name, GENERIC_WRITE, 0, None, OPEN_EXISTING, 0, None)
                if handle and handle != INVALID_HANDLE_VALUE:
                    written = ctypes.c_ulong(0)
                    ok = k32.WriteFile(handle, payload, len(payload), ctypes.byref(written), None)
                    k32.FlushFileBuffers(handle)
                    k32.CloseHandle(handle)
                    if ok:
                        logger.info(f"[IPC Pipe] Sent data to existing instance: {data}")
                        return True
            except Exception:
                pass

        # 2. Fallback path: QLocalSocket
        from PySide6.QtNetwork import QLocalSocket
        from taskcalendar.qt_entry_dialog_bridge import ensure_qt_application

        ensure_qt_application()

        socket = QLocalSocket()
        socket.connectToServer(IPC_SERVER_NAME)
        if not socket.waitForConnected(IPC_TIMEOUT_MS):
            logger.warning(f"[IPC] Could not connect to server: {socket.errorString()}")
            return False

        socket.write(payload)
        socket.flush()
        socket.waitForBytesWritten(IPC_TIMEOUT_MS)
        socket.disconnectFromServer()
        logger.info(f"[IPC] Sent data to existing instance: {data}")
        return True
    except Exception as e:
        logger.error(f"[IPC] Send failed: {e}")
        return False


def _start_local_server(window):
    """Start QLocalServer to receive data from new instances."""
    from PySide6.QtCore import QTimer
    from PySide6.QtNetwork import QLocalServer

    # Remove any stale server
    QLocalServer.removeServer(IPC_SERVER_NAME)

    server = QLocalServer(window)

    def _on_new_connection():
        while server.hasPendingConnections():
            conn = server.nextPendingConnection()
            if conn is None:
                continue
            # Read data when it arrives
            conn.waitForReadyRead(IPC_TIMEOUT_MS)
            raw = bytes(conn.readAll())
            conn.disconnectFromServer()
            if raw:
                try:
                    data = json.loads(raw.decode("utf-8"))
                    logger.info(f"[IPC Server] Received: {data}")
                    # Use QTimer to safely call UI from the main thread
                    QTimer.singleShot(0, lambda d=data: window.receive_external_entry(d))
                except Exception as e:
                    logger.error(f"[IPC Server] Failed to process: {e}")

    server.newConnection.connect(_on_new_connection)

    if not server.listen(IPC_SERVER_NAME):
        logger.error(f"[IPC Server] Failed to start: {server.errorString()}")
    else:
        logger.info(f"[IPC Server] Listening on '{IPC_SERVER_NAME}'")

    return server


def run() -> None:
    url_data = _parse_protocol_url(sys.argv)

    if not _acquire_single_instance_lock():
        # Another instance is already running
        if url_data:
            _configure_logging()
            _send_to_existing_instance(url_data)
        return

    _configure_logging()
    _enable_windows_dpi_awareness()
    _set_windows_app_id()

    from PySide6.QtCore import QTimer
    from taskcalendar import fonts
    from taskcalendar.desktop_services import (
        default_doc_shortcut,
        default_memo_shortcut,
        default_shortcut,
        default_work_shortcut,
        is_startup_enabled,
        set_startup_enabled,
    )
    from taskcalendar.paths import runtime_root
    from taskcalendar.qt_entry_dialog_bridge import ensure_qt_application
    from taskcalendar.qt_main_window import MainWindow, app_icon
    from taskcalendar.storage import EncryptedRepository

    app = ensure_qt_application()
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("바로업무")
    # 내장 폰트(Pretendard) 등록 + 전역 글자 크기 배율 훅 설치
    fonts.install_style_hook()
    fonts.load_bundled_fonts()
    icon = app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)

    try:
        from taskcalendar.migration import cleanup_database_paths, migrate_to_data_root
    except ImportError:
        # 혹시 구버전 migration.py가 있는 환경 대비 안전 Fallback
        from taskcalendar.migration import migrate_to_data_root
        cleanup_database_paths = None
    from taskcalendar.paths import db_path, runtime_root

    # 기존 데이터 구조가 있다면 새 data/ 계층 구조로 안전하게 1회 자동 마이그레이션
    try:
        migrate_to_data_root()
    except Exception as e:
        logger.error("Data migration error: %s", e)

    target_db = db_path()
    target_db.parent.mkdir(parents=True, exist_ok=True)
    repository = EncryptedRepository(target_db)
    if cleanup_database_paths is not None:
        cleanup_database_paths(repository)
    else:
        try:
            repository.migrate_work_attachments_into_work_tree()
            repository.cleanup_duplicate_work_categories()
        except Exception as e:
            logger.debug("Work attachments DB path migration error: %s", e)

    settings_dirty = False
    for key, default_val in (
        ("toggle_shortcut", default_shortcut()),
        ("memo_toggle_shortcut", default_memo_shortcut()),
        ("doc_toggle_shortcut", default_doc_shortcut()),
        ("work_toggle_shortcut", default_work_shortcut()),
        ("theme", "warm"),
        ("ui_font_family", fonts.DEFAULT_FAMILY),
        ("ui_font_scale", fonts.DEFAULT_SCALE),
    ):
        if not repository.get_setting(key):
            repository.set_setting(key, default_val)
            settings_dirty = True
    # 자동 실행은 사용자가 정한 경우에만 맞춘다. 처음 실행(값 없음)이면 창이 뜬 뒤 한 번 물어본다.
    auto_start_choice = repository.get_setting("auto_start", "")
    if auto_start_choice in ("0", "1"):
        if (auto_start_choice == "1") != is_startup_enabled():
            set_startup_enabled(auto_start_choice == "1")
    if settings_dirty:
        repository.save()

    # 저장된 글꼴/크기 설정을 UI를 만들기 전에 반영
    fonts.set_ui_font(
        repository.get_setting("ui_font_family", fonts.DEFAULT_FAMILY),
        repository.get_setting("ui_font_scale", fonts.DEFAULT_SCALE),
    )

    window = MainWindow(repository)

    # Start IPC server for receiving data from Chrome extension
    ipc_server = _start_local_server(window)

    # 브라우저 확장 연동(taskcalendar://) 등록. 탐색기 우클릭 메뉴 기능은 없앴으므로 예전에 등록된 메뉴를 정리한다.
    from taskcalendar.desktop_services import register_protocol_handler

    register_protocol_handler()
    _cleanup_old_explorer_menus(repository)

    # 예전 실행 파일(바로업무.exe)이 같은 폴더에 남아 있으면 실행되지 않게 이름을 바꾸고, 바로가기를 이 exe 로 바꾼다
    try:
        from taskcalendar.legacy_exe import retire_legacy_exe_in_background

        retire_legacy_exe_in_background()
    except Exception:
        logger.exception("legacy exe cleanup could not start")

    # Process URL data if this is the first instance launched with a protocol URL
    if url_data:
        QTimer.singleShot(500, lambda: window.receive_external_entry(url_data))

    window.show()
    try:
        from taskcalendar.desktop_services import set_native_window_icon
        set_native_window_icon(int(window.winId()))
    except Exception:
        pass
    window.raise_()
    window.activateWindow()
    if auto_start_choice not in ("0", "1"):
        QTimer.singleShot(800, lambda: _ask_auto_start_once(window, repository))
    app.exec()


def _cleanup_old_explorer_menus(repository) -> None:
    """예전 버전이 등록한 탐색기 우클릭 메뉴를 지운다. 윈도우 11 메뉴 방식은 바로업무가 켰다고 기록된 경우에만 되돌린다
    (반디집 등 다른 프로그램이 켠 설정은 건드리지 않음)."""
    from taskcalendar.desktop_services import set_win11_classic_menu, unregister_explorer_context_menus

    try:
        unregister_explorer_context_menus()
        changed = False
        if repository.get_setting("work_enable_context_menu", "") not in ("", "0"):
            repository.set_setting("work_enable_context_menu", "0")
            changed = True
        if repository.get_setting("win11_classic_menu_by_app", "") == "1":
            set_win11_classic_menu(False)
            repository.set_setting("win11_classic_menu_by_app", "")
            changed = True
        if changed:
            repository.save()
    except Exception:
        logger.debug("old explorer menu cleanup failed", exc_info=True)


def _ask_auto_start_once(window, repository) -> None:
    """처음 실행 때 한 번만: 윈도우 시작 시 자동 실행 여부를 묻는다(동의 없이 등록하지 않음)."""
    from PySide6.QtWidgets import QMessageBox
    from taskcalendar.desktop_services import set_startup_enabled

    answer = QMessageBox.question(
        window,
        "자동 실행",
        "윈도우를 시작할 때 바로업무를 자동으로 실행할까요?\n\n"
        "일정 알림을 놓치지 않으려면 켜 두는 것을 권장합니다.\n"
        "나중에 [설정] → [기본]에서 언제든 바꿀 수 있습니다.",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.Yes,
    )
    enabled = answer == QMessageBox.StandardButton.Yes
    ok = set_startup_enabled(enabled)
    repository.set_setting("auto_start", "1" if (enabled and ok) else "0")
    repository.save()
