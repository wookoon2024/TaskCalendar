from __future__ import annotations

import calendar
import ctypes
import json
import logging
import queue
import shutil
import threading
import sys
import time
from uuid import uuid4
from datetime import date, datetime, timedelta, time as datetime_time
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, QRectF, QSize, Qt, QTimer, QObject, QMimeData, Signal, QEvent, QUrl
from PySide6.QtGui import QAction, QColor, QDrag, QFont, QFontMetrics, QGuiApplication, QIcon, QKeySequence, QPainter, QPageLayout, QPalette, QPen, QPixmap, QShortcut, QTransform
from PySide6.QtPrintSupport import QPrintPreviewDialog, QPrintPreviewWidget, QPrinter
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractItemView,
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDateTimeEdit,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QSplitter,
    QScrollArea,
    QStackedWidget,
    QStyle,
    QStyleOptionButton,
    QSystemTrayIcon,
    QSizePolicy,
    QTextEdit,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from taskcalendar.desktop_services import (
    HOTKEY_ID,
    HOTKEY_MEMO_ID,
    HOTKEY_WORK_ID,
    HOTKEY_DOC_ID,
    MSG,
    PM_REMOVE,
    WM_HOTKEY,
    _parse_hotkey,
    default_shortcut,
    default_memo_shortcut,
    default_work_shortcut,
    default_doc_shortcut,
    is_startup_enabled,
    normalize_shortcut,
    set_startup_enabled,
)
from taskcalendar.excel_io import export_entries_to_excel, import_entries_from_excel
from taskcalendar import APP_VERSION
from taskcalendar.ui_common import memo_display_title, style_menu
from taskcalendar import fonts
from taskcalendar.fonts import font_family_css, scale_px
from taskcalendar.backup_io import backup_to_zip, restore_from_zip
from taskcalendar.models import AlertType, CalendarEntry, EntryType, Alarm, calculate_next_alarm_trigger
from taskcalendar.paths import asset_path, data_path
from taskcalendar.qt_dialogs import (
    EntryDialog,
    EntryViewDialog,
    SettingsDialog,
    AlarmManagerDialog,
    BackupRestoreFormatDialog,
    get_sticker_pixmap,
    CivilComplaintCalculatorDialog,
    WelcomeFeatureIntroDialog,
    ElidedLabel,
    MEMO_THEMES,
)
from taskcalendar.rich_text_edit import RichTextEdit
from taskcalendar.storage import EncryptedRepository
from taskcalendar.themes import THEMES
from taskcalendar.qt_styles import dialog_stylesheet, _shade
from taskcalendar.lunar import (
    get_lunar_date,
    get_solar_term,
    get_korean_holiday_name,
    get_korean_holidays_for_year,
    FIXED_KR_HOLIDAYS,
)

logger = logging.getLogger(__name__)
ALERT_BOX_WIDTH = 300
ALERT_BOX_HEIGHT = 300
CALENDAR_ENTRY_DRAG_MIME = "application/x-taskcalendar-entry-id"


def app_icon() -> QIcon:
    ico = asset_path("app_icon.ico")
    if ico.exists():
        return QIcon(str(ico))
    png = asset_path("app_icon.png")
    if png.exists():
        return QIcon(str(png))
    return QIcon()


class DraggableFrame(QFrame):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._drag_active = False
        self._drag_position = QPoint()
        self.main_window = None

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._drag_active = True
            self._drag_position = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            self.setCursor(Qt.SizeAllCursor)
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_active and event.buttons() == Qt.LeftButton:
            new_pos = event.globalPosition().toPoint() - self._drag_position
            parent = self.parentWidget()
            if parent:
                rect = parent.rect()
                new_pos.setX(max(0, min(new_pos.x(), rect.width() - self.width())))
                new_pos.setY(max(0, min(new_pos.y(), rect.height() - self.height())))
            self.move(new_pos)
            if self.main_window is not None:
                self.main_window._sticker_toolbar_manually_moved = True
                self.main_window._sticker_toolbar_pos = new_pos
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._drag_active = False
            self.unsetCursor()
            event.accept()
        else:
            super().mouseReleaseEvent(event)


class _HotkeySignal(QObject):
    triggered = Signal()


class QtGlobalHotkeyManager:
    def __init__(self, shortcut: str, callback, hotkey_id: int = HOTKEY_ID) -> None:
        self.hotkey_id = hotkey_id
        self.shortcut = normalize_shortcut(shortcut)
        self._signal = _HotkeySignal()
        self._signal.triggered.connect(callback)
        self._running = True
        self._request_queue: queue.Queue = queue.Queue()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=1.0)
        self.update_shortcut(self.shortcut)

    def update_shortcut(self, shortcut: str) -> bool:
        normalized = normalize_shortcut(shortcut)
        binding = _parse_hotkey(normalized)
        if binding is None:
            return False
        response: queue.Queue = queue.Queue(maxsize=1)
        self._request_queue.put(("register", binding, normalized, response))
        try:
            ok = bool(response.get(timeout=1.2))
        except queue.Empty:
            ok = False
        if ok:
            self.shortcut = normalized
        return ok

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._request_queue.put(("stop", None, None, None))
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)

    def _loop(self) -> None:
        user32 = ctypes.windll.user32
        user32.RegisterHotKey.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_uint]
        user32.RegisterHotKey.restype = ctypes.c_int
        user32.UnregisterHotKey.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.UnregisterHotKey.restype = ctypes.c_int

        registered = False
        self._ready.set()
        while self._running:
            try:
                while True:
                    action, binding, _shortcut, response = self._request_queue.get_nowait()
                    if action == "stop":
                        self._running = False
                        if response is not None:
                            response.put(True)
                        break
                    if action == "register":
                        if registered:
                            user32.UnregisterHotKey(None, self.hotkey_id)
                            registered = False
                        if binding is None:
                            if response is not None:
                                response.put(False)
                            continue
                        modifiers, vk = binding
                        ok = bool(user32.RegisterHotKey(None, self.hotkey_id, modifiers, vk))
                        registered = ok
                        if response is not None:
                            response.put(ok)
            except queue.Empty:
                pass

            msg = MSG()
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                if msg.message == WM_HOTKEY and int(msg.wParam) == self.hotkey_id:
                    try:
                        user32.AllowSetForegroundWindow(-1)
                    except Exception:
                        pass
                    self._signal.triggered.emit()
            time.sleep(0.03)

        if registered:
            user32.UnregisterHotKey(None, self.hotkey_id)


def app_stylesheet(p: dict[str, str]) -> str:
    is_dark = p.get("bg", "").lower() in ("#0a0c10", "#171b22") or p.get("text", "").lower() == "#f3f6fb"
    tip_bg = "#1E293B" if is_dark else "#FFFFFF"
    tip_fg = "#F8FAFC" if is_dark else "#0F172A"
    tip_border = "#475569" if is_dark else "#CBD5E1"
    return f"""
    QWidget {{
        font-family: {font_family_css()};
    }}
    QMainWindow {{
        background: {p['bg']};
        color: {p['text']};
        font-family: {font_family_css()};
        font-size: 13px;
    }}
    QLabel {{
        color: {p['text']};
    }}
    QFrame#panel {{
        background: {p['panel']};
        color: {p['text']};
        border: 1px solid {p['line']};
        border-radius: 10px;
    }}
    QFrame#calendarPanel, QFrame#sidebarPanel {{
        background: {p['panel']};
        color: {p['text']};
        border: none;
        border-radius: 0px;
    }}
    QPushButton#titleButton {{
        background: transparent;
        color: {p['text']};
        border: none;
        padding: 0px 2px;
        font-size: 22px;
        font-weight: 700;
    }}
    QPushButton#titleButton:hover {{
        color: {p['accent']};
    }}
    QFrame#softPanel {{
        background: {p['panel_alt']};
        color: {p['text']};
        border: 1px solid {p['line_soft']};
        border-radius: 10px;
    }}
    QFrame#donePanel {{
        background: {p.get('done_panel_qt', '#d7dce2')};
        color: {p['text']};
        border: 1px solid {p['line_soft']};
        border-radius: 10px;
    }}
    QLabel#title {{
        font-size: 28px;
        font-weight: 700;
        color: {p['text']};
    }}
    QLabel#sectionTitle {{
        font-size: 15px;
        font-weight: 700;
        color: {p['text']};
    }}
    QLabel#muted {{
        color: {p['muted']};
    }}
    QLineEdit {{
        background: {p['panel_alt']};
        color: {p['text']};
        border: 1px solid {p['line']};
        border-radius: 6px;
        padding: 4px 8px;
        font-size: 12px;
    }}
    QLineEdit:focus {{
        border: 1px solid {p['accent']};
    }}
    QPushButton#topbarButton {{
        background: {p['panel']};
        color: {p['text']};
        border: 1px solid {p['line']};
        border-radius: 6px;
        padding: 5px 10px;
    }}
    QPushButton#topbarButton:hover {{
        background: {p['panel_alt']};
    }}
    QPushButton#topbarButton:checked {{
        background: {p['accent_soft']};
        border: 1px solid {p['accent']};
        color: {p['text']};
    }}
    QPushButton#topbarButton:disabled {{
        background: {p['panel_alt']};
        border: 1px solid {p.get('line_soft', p['line'])};
        color: {p['muted']};
    }}
    QPushButton#primary {{
        background: {p['accent']};
        color: {p.get('button_text', '#ffffff')};
        border: 1px solid {p['accent']};
        border-radius: 6px;
        padding: 5px 10px;
        font-weight: 600;
    }}
    QLabel#topbarMuted {{
        color: {p['muted']};
        font-size: 11px;
        background: transparent;
    }}
    QSlider#topbarSlider::groove:horizontal {{
        height: 4px;
        background: {p['line']};
        border-radius: 2px;
    }}
    QSlider#topbarSlider::sub-page:horizontal {{
        background: {p['accent']};
        border-radius: 2px;
    }}
    QSlider#topbarSlider::handle:horizontal {{
        background: {p['accent']};
        width: 10px;
        height: 10px;
        margin: -4px 0px;
        border-radius: 5px;
    }}
    QPushButton:focus, QToolButton:focus {{
        outline: none;
    }}
    QToolTip {{
        background-color: {tip_bg};
        color: {tip_fg};
        border: 1px solid {tip_border};
        border-radius: 6px;
        padding: 6px 10px;
        font-family: {font_family_css()};
        font-size: 12px;
        font-weight: 500;
    }}
    QScrollBar:vertical {{
        background: transparent;
        width: 8px;
        margin: 4px 2px 4px 0px;
    }}
    QScrollBar::handle:vertical {{
        background: {p['line']};
        min-height: 24px;
        border-radius: 4px;
    }}
    QScrollBar::handle:vertical:hover {{
        background: {p['muted']};
    }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
        height: 0px;
    }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
        background: transparent;
    }}
    QSplitter#bodySplitter::handle:horizontal {{
        background: {p.get('line_soft', p['line'])};
        width: 1px;
    }}
    QSplitter#bodySplitter::handle:horizontal:hover {{
        background: {p.get('line_soft', 'rgba(0, 0, 0, 0.12)')};
        border-radius: 4px;
    }}
    QSplitter#bodySplitter::handle:horizontal:pressed {{
        background: {p['accent']};
        border-radius: 4px;
    }}
    QMessageBox {{
        background-color: {p['panel']};
        color: {p['text']};
    }}
    QMessageBox QLabel {{
        color: {p['text']};
        background-color: transparent;
    }}
    QMessageBox QPushButton {{
        background-color: {p['panel_alt']};
        color: {p['text']};
        border: 1px solid {p['line']};
        border-radius: 4px;
        padding: 4px 12px;
        min-width: 65px;
        height: 24px;
    }}
    QMessageBox QPushButton:hover {{
        background-color: {p.get('accent_soft', p['panel_alt'])};
        color: {p['accent']};
        border-color: {p['accent']};
    }}
    """


def day_cell_style(p: dict[str, str], in_month: bool, is_today: bool, is_selected: bool) -> str:
    bg = p["panel"] if in_month else p["panel_alt"]
    border_color = p["line"]
    if is_selected:
        bg = p.get("accent_soft", "#FFF7CC")
        border_color = p["accent"]
    return f"QFrame {{ background: {bg}; border: 1px solid {border_color}; }}"


def badge_style(p: dict[str, str], selected: bool) -> str:
    if selected:
        return f"background: {p['badge_selected_bg']}; color: {p['badge_selected_fg']}; border-radius: 8px; padding: 1px 6px;"
    return f"background: {p['badge_today_bg']}; color: {p['badge_today_fg']}; border-radius: 8px; padding: 1px 6px;"


def entry_chip_style(p: dict[str, str]) -> str:
    return "background: transparent; border: none; text-align: left; padding: 0px; margin: 0px;"


def text_view_style(p: dict[str, str]) -> str:
    return (
        f"background: {p['panel']};"
        f"color: {p['text']};"
        f"border: 1px solid {p['line_soft']};"
        "border-radius: 6px; padding: 5px;"
    )

def text_editor_style(p: dict[str, str]) -> str:
    return (
        f"QTextEdit {{ background: {p['panel']}; color: {p['text']}; border: 1px solid {p['line_soft']}; border-radius: 6px; padding: 5px; }}"
        f"QScrollBar:vertical {{ background: transparent; width: 8px; margin: 4px 2px 4px 0px; }}"
        f"QScrollBar::handle:vertical {{ background: {p['line']}; min-height: 24px; border-radius: 4px; }}"
        f"QScrollBar::handle:vertical:hover {{ background: {p['muted']}; }}"
        "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }"
        "QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }"
    )


class DayCell(QFrame):
    def __init__(self, parent, callback_select, callback_add, callback_move_entry) -> None:
        super().__init__(parent)
        self.callback_select = callback_select
        self.callback_add = callback_add
        self.callback_move_entry = callback_move_entry
        self.day_value: date | None = None

        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(0)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.setAcceptDrops(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 1, 0, 4)
        layout.setSpacing(2)

        # 날짜 줄은 높이를 고정한다: [오늘]·[선택] 표시가 붙어도 아래 일정이 밀려 내려가지 않게
        header_box = QWidget()
        header_box.setStyleSheet("background: transparent;")
        header = QHBoxLayout(header_box)
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(4)
        self.number_label = QLabel("")
        self.number_label.setStyleSheet("font-size: 11pt; background: transparent;")
        self.number_label.ensurePolished()
        self._header_h = max(18, self.number_label.sizeHint().height())
        header_box.setFixedHeight(self._header_h)
        header.addWidget(self.number_label)
        self.lunar_label = QLabel("")
        self.lunar_label.setStyleSheet("font-size: 8pt; background: transparent; border: none;")
        self.lunar_label.hide()
        header.addWidget(self.lunar_label)
        header.addStretch(1)
        self.badge_label = QLabel("")
        self.badge_label.setMaximumHeight(self._header_h)
        self.badge_label.hide()
        header.addWidget(self.badge_label, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(header_box)

        self.items_layout = QVBoxLayout()
        self.items_layout.setContentsMargins(0, 0, 0, 0)
        self.items_layout.setSpacing(1)
        layout.addLayout(self.items_layout)
        layout.addStretch(1)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if self.day_value is not None:
            self.callback_select(self.day_value)
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            child = self.childAt(event.position().toPoint())
            if isinstance(child, DraggableCalendarEntryChip) or (child is not None and isinstance(child.parent(), DraggableCalendarEntryChip)):
                return
            if self.day_value is not None and callable(self.callback_add):
                self.callback_add(self.day_value)
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def clear_items(self) -> None:
        while self.items_layout.count():
            item = self.items_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        payload = self._parse_drag_payload(event.mimeData())
        if payload is not None and self.day_value is not None:
            event.acceptProposedAction()
            return
        event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        payload = self._parse_drag_payload(event.mimeData())
        if payload is not None and self.day_value is not None:
            event.acceptProposedAction()
            return
        event.ignore()

    def dropEvent(self, event) -> None:  # noqa: N802
        payload = self._parse_drag_payload(event.mimeData())
        if payload is None or self.day_value is None:
            event.ignore()
            return
        entry_id = int(payload.get("entry_id", 0))
        source_day_text = str(payload.get("source_day", "")).strip()
        try:
            source_day = date.fromisoformat(source_day_text)
        except ValueError:
            event.ignore()
            return

        drop_pos = event.position().toPoint()
        chips: list[DraggableCalendarEntryChip] = []
        for i in range(self.items_layout.count()):
            w = self.items_layout.itemAt(i).widget()
            if isinstance(w, DraggableCalendarEntryChip):
                chips.append(w)

        target_id: int | None = None
        before = True

        if chips:
            matched = False
            for c in chips:
                geom = c.geometry()
                if drop_pos.y() < geom.center().y():
                    target_id = int(c.entry.entry_id) if c.entry.entry_id is not None else None
                    before = True
                    matched = True
                    break
            if not matched:
                target_id = int(chips[-1].entry.entry_id) if chips[-1].entry.entry_id is not None else None
                before = False

        if callable(self.callback_move_entry):
            moved = bool(self.callback_move_entry(entry_id, source_day, self.day_value, target_id, before))
            if moved:
                event.acceptProposedAction()
                return
        event.ignore()

    @staticmethod
    def _parse_drag_payload(mime_data: QMimeData) -> dict[str, object] | None:
        if not mime_data.hasFormat(CALENDAR_ENTRY_DRAG_MIME):
            return None
        raw = bytes(mime_data.data(CALENDAR_ENTRY_DRAG_MIME)).decode("utf-8", errors="ignore").strip()
        if not raw:
            return None
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(payload, dict):
            return None
        if "entry_id" not in payload or "source_day" not in payload:
            return None
        return payload


LINK_PREFIXES = ("[문서]", "[업무]")


def entry_link_kind(entry) -> str:
    """일정이 실제 문서나 업무와 연결돼 있으면 'doc' / 'work', 아니면 ''."""
    if getattr(entry, "linked_doc_id", None):
        return "doc"
    if getattr(entry, "linked_work_id", None):
        return "work"
    return ""


def strip_link_prefix(title: str) -> str:
    """연결 일정 제목 앞의 '[문서]'·'[업무]' 를 뗀다 (화면 표시용, 저장값은 그대로)."""
    text = (title or "").strip()
    changed = True
    while changed:
        changed = False
        for prefix in LINK_PREFIXES:
            if text.startswith(prefix):
                text = text[len(prefix):].lstrip()
                changed = True
    return text


def link_icon_path(kind: str) -> str:
    return str(asset_path("link_doc.svg" if kind == "doc" else "link_work.svg"))


class DraggableCalendarEntryChip(QFrame):
    def __init__(
        self,
        parent,
        entry: CalendarEntry,
        source_day: date,
        title_text: str,
        time_text: str,
        entry_fg: str,
        time_fg: str,
        on_edit,
        completed: bool = False,
        bg_color: str = "",
        on_reorder=None,
        on_context_menu=None,
    ) -> None:
        super().__init__(parent)
        self.entry = entry
        self.source_day = source_day
        self._on_edit = on_edit
        self._on_reorder = on_reorder
        self._on_context_menu = on_context_menu
        self._press_pos: QPoint | None = None
        self.setCursor(Qt.PointingHandCursor)
        self.setAcceptDrops(True)
        if getattr(entry, "linked_work_id", None):
            self.setToolTip(f"💼 [연결된 업무: {entry.title}]\n(마우스 우클릭 시 해당 업무로 바로 이동)")
        chip_bg = str(bg_color or "").strip()
        actual_entry_fg = entry_fg
        actual_time_fg = time_fg
        if chip_bg:
            self._base_style = f"background: {chip_bg}; border: none; border-radius: 4px;"
            try:
                c = chip_bg.lstrip("#")
                if len(c) == 6:
                    r, g, b = int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
                    lum = 0.299 * r + 0.587 * g + 0.114 * b
                    if lum > 140:
                        actual_entry_fg = "#111827"
                        actual_time_fg = "#1e3a8a"
                    else:
                        actual_entry_fg = "#f9fafb"
                        actual_time_fg = "#93c5fd"
            except Exception:
                pass
        else:
            self._base_style = "background: transparent; border: none; border-radius: 4px;"
        self.setStyleSheet(self._base_style)

        chip_layout = QHBoxLayout(self)
        chip_layout.setContentsMargins(3, 0, 3, 0)
        chip_layout.setSpacing(1)
        link_kind = entry_link_kind(entry)
        if link_kind:
            # 실제 문서·업무와 연결된 일정: 제목의 [문서] 글자 대신 작은 그림으로 표시
            link_lbl = QLabel()
            link_lbl.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            dpr = self.devicePixelRatioF() if hasattr(self, "devicePixelRatioF") else 1.0
            link_pix = QIcon(link_icon_path(link_kind)).pixmap(QSize(13, 13), dpr)
            link_lbl.setPixmap(link_pix)
            link_lbl.setFixedSize(15, 15)
            link_lbl.setStyleSheet("background: transparent; border: none;")
            link_lbl.setToolTip("문서와 연결된 일정" if link_kind == "doc" else "업무와 연결된 일정")
            chip_layout.addWidget(link_lbl)
        if entry.icon_type:
            pix = get_sticker_pixmap(entry.icon_type)
            if pix and not pix.isNull():
                icon_lbl = QLabel()
                icon_lbl.setAttribute(Qt.WA_TransparentForMouseEvents, True)
                icon_lbl.setPixmap(pix.scaled(15, 15, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
                icon_lbl.setStyleSheet("background: transparent; border: none; margin-right: 2px;")
                chip_layout.addWidget(icon_lbl)
        if time_text:
            time_label = QLabel(time_text)
            time_label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            strike = " text-decoration: line-through;" if completed else ""
            time_label.setStyleSheet(f"color: {actual_time_fg}; background: transparent; border: none;{strike}")
            chip_layout.addWidget(time_label)
        chip = QLabel(title_text)
        chip.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        chip.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        strike = " text-decoration: line-through;" if completed else ""
        chip.setStyleSheet(f"color: {actual_entry_fg}; background: transparent; border: none; padding: 0px; margin: 0px;{strike}")
        chip_layout.addWidget(chip, 1, Qt.AlignLeft)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._press_pos = event.globalPosition().toPoint()
            event.accept()
            return
        elif event.button() == Qt.RightButton:
            if callable(self._on_context_menu):
                self._on_context_menu(event.globalPosition().toPoint())
                event.accept()
                return
        event.ignore()

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        if callable(self._on_context_menu):
            self._on_context_menu(event.globalPos())
            event.accept()
            return
        super().contextMenuEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._press_pos is not None and (event.buttons() & Qt.LeftButton):
            distance = (event.globalPosition().toPoint() - self._press_pos).manhattanLength()
            if distance >= QApplication.startDragDistance():
                if self._start_drag():
                    self._press_pos = None
                    event.accept()
                    return
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        was_click = self._press_pos is not None
        self._press_pos = None
        event.accept()
        if was_click and event.button() == Qt.LeftButton:
            cell = self.parentWidget()
            if cell is not None and hasattr(cell, "callback_select") and callable(cell.callback_select) and self.source_day:
                cell.callback_select(self.source_day)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if callable(self._on_edit):
            self._on_edit()
        event.accept()

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        payload = DayCell._parse_drag_payload(event.mimeData())
        if payload is not None and self.entry.entry_id is not None:
            event.acceptProposedAction()
            return
        event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        payload = DayCell._parse_drag_payload(event.mimeData())
        if payload is not None and self.entry.entry_id is not None:
            event.acceptProposedAction()
            before = event.position().y() < (self.height() / 2.0)
            indicator = "border-top: 2px solid #10b981;" if before else "border-bottom: 2px solid #10b981;"
            self.setStyleSheet(f"{self._base_style} {indicator}")
            return
        event.ignore()

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self.setStyleSheet(self._base_style)
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802
        self.setStyleSheet(self._base_style)
        payload = DayCell._parse_drag_payload(event.mimeData())
        if payload is None or self.entry.entry_id is None:
            event.ignore()
            return
        entry_id = int(payload.get("entry_id", 0))
        source_day_text = str(payload.get("source_day", "")).strip()
        try:
            source_day = date.fromisoformat(source_day_text)
        except ValueError:
            event.ignore()
            return
        before = event.position().y() < (self.height() / 2.0)
        if callable(self._on_reorder):
            handled = self._on_reorder(entry_id, source_day, self.source_day, int(self.entry.entry_id), before)
            if handled is not False:
                event.acceptProposedAction()
                return
        event.ignore()

    def _start_drag(self) -> bool:
        if self.entry.entry_id is None:
            return False
        payload = {
            "entry_id": int(self.entry.entry_id),
            "source_day": self.source_day.isoformat(),
        }
        drag = QDrag(self)
        mime = QMimeData()
        mime.setData(CALENDAR_ENTRY_DRAG_MIME, json.dumps(payload).encode("utf-8"))
        drag.setMimeData(mime)
        pix = self.grab()
        if not pix.isNull():
            drag.setPixmap(pix)
            drag.setHotSpot(QPoint(pix.width() // 2, pix.height() // 2))
        drag.exec(Qt.DropAction.MoveAction | Qt.DropAction.CopyAction)
        return True


class EntryLabel(QLabel):
    def __init__(self, text: str, on_double_click, parent=None) -> None:
        super().__init__(text, parent)
        self._on_double_click = on_double_click
        self.setCursor(Qt.PointingHandCursor)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if callable(self._on_double_click):
            self._on_double_click()
        event.accept()


class ClickableLabel(QLabel):
    clicked = Signal()
    doubleClicked = Signal()

    def __init__(self, text: str = "", parent=None, is_elided: bool = True) -> None:
        super().__init__(parent)
        self.setCursor(Qt.PointingHandCursor)
        self._press_pos: QPoint | None = None
        self._is_elided = is_elided
        self._full_text = ""
        self.setWordWrap(False)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setMinimumWidth(0)
        if text:
            self.setText(text)

    def setText(self, text: str) -> None:
        self._full_text = str(text or "")
        if self._is_elided and not ("<" in self._full_text and ">" in self._full_text):
            self.setToolTip(self._full_text)
            self._apply_elide()
        else:
            super().setText(self._full_text)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        if self._is_elided:
            return QSize(20, super().minimumSizeHint().height())
        return super().minimumSizeHint()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._is_elided and not ("<" in self._full_text and ">" in self._full_text):
            self._apply_elide()

    def _apply_elide(self) -> None:
        width = max(0, self.contentsRect().width())
        if width <= 8:
            elided = ""
        else:
            elided = self.fontMetrics().elidedText(self._full_text, Qt.ElideRight, width)
        if elided != self.text():
            super().setText(elided)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._press_pos = event.globalPosition().toPoint()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self._press_pos is not None:
            dist = (event.globalPosition().toPoint() - self._press_pos).manhattanLength()
            if dist < QApplication.startDragDistance():
                try:
                    self.clicked.emit()
                except RuntimeError:
                    pass
            self._press_pos = None
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._press_pos = None
            event.accept()
            try:
                self.doubleClicked.emit()
            except RuntimeError:
                pass
            return
        super().mouseDoubleClickEvent(event)



class InkChipLabel(ClickableLabel):
    """작은 알약 표시 (달력 칸 '문서 N건'). 글자를 실제 잉크 기준으로 위아래 가운데에 그린다.

    QLabel 기본 그리기는 한글 글꼴에서 글자가 아래로 치우쳐 보여 직접 그린다.
    """

    def __init__(self, text: str, parent=None) -> None:
        super().__init__(text, parent, is_elided=False)
        self.chip_bg = QColor("#E4F1EC")
        self.chip_fg = QColor("#1F6F62")
        self.chip_hover = QColor("#1F6F62")
        self._hover = False
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def set_chip_colors(self, bg: str, fg: str, hover_border: str) -> None:
        self.chip_bg, self.chip_fg, self.chip_hover = QColor(bg), QColor(fg), QColor(hover_border)
        font = QFont(self.font())
        font.setPixelSize(11)
        font.setBold(True)
        self.setFont(font)
        self.setFixedWidth(QFontMetrics(font).horizontalAdvance(self.text()) + 16)
        self.update()

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        from taskcalendar.ui_common import draw_text_centered

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = rect.height() / 2
        p.setBrush(self.chip_bg)
        p.setPen(QPen(self.chip_hover, 1) if self._hover else Qt.PenStyle.NoPen)
        p.drawRoundedRect(rect, radius, radius)
        p.setFont(self.font())
        p.setPen(self.chip_fg)
        draw_text_centered(p, QFontMetrics(self.font()), rect, self.text())
        p.end()

class ClickableTextEdit(QTextEdit):
    clicked = Signal()
    doubleClicked = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setCursor(Qt.PointingHandCursor)
        self.viewport().setCursor(Qt.PointingHandCursor)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            event.accept()
            try:
                self.clicked.emit()
            except RuntimeError:
                pass
            return
        try:
            super().mousePressEvent(event)
        except RuntimeError:
            pass

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            event.accept()
            try:
                self.doubleClicked.emit()
            except RuntimeError:
                pass
            return
        try:
            super().mouseDoubleClickEvent(event)
        except RuntimeError:
            pass


_STICKER_V2_MANIFEST: dict | None = None


def sticker_v2_manifest() -> dict:
    """assets/stickers/v2/manifest.json — 스티커 v2 의 이름·분류·움직임 정보 (tools/sticker_v2_gen.py 가 만든다)."""
    global _STICKER_V2_MANIFEST
    if _STICKER_V2_MANIFEST is None:
        try:
            _STICKER_V2_MANIFEST = json.loads(asset_path("stickers", "v2", "manifest.json").read_text(encoding="utf-8"))
        except Exception:
            _STICKER_V2_MANIFEST = {"categories": [], "stickers": []}
    return _STICKER_V2_MANIFEST


class StickerItem(QLabel):
    def __init__(self, parent, sticker_id: str, on_press, on_drag) -> None:
        super().__init__(parent)
        self.sticker_id = sticker_id
        self._on_press = on_press
        self._on_drag = on_drag
        self._hovered = False
        self.highlight_color = QColor("#1F7A67")
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_Hover, True)
        self.setStyleSheet("background: transparent;")
        self.setCursor(Qt.OpenHandCursor)

    # 꾸미기 중(오버레이가 마우스를 받을 때)에만 호버가 들어온다: 어떤 스티커를 집을지 보이게 강조
    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        if not self._hovered:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        fill = QColor(self.highlight_color)
        fill.setAlpha(40)
        painter.setBrush(fill)
        pen_color = QColor(self.highlight_color)
        painter.setPen(pen_color)
        painter.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 6, 6)
        painter.end()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        self.setCursor(Qt.ClosedHandCursor)
        self._on_press(event, self.sticker_id)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        self._on_drag(event, self.sticker_id)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self.setCursor(Qt.OpenHandCursor)
        super().mouseReleaseEvent(event)


class MemoDragCard(QFrame):
    reordered = Signal(int, int, bool)
    clicked = Signal(int)
    _MIME_TYPE = "application/x-taskcalendar-memo-id"

    def __init__(
        self,
        parent,
        memo_id: int,
        drag_enabled: bool,
        mime_type: str | None = None,
        source_day: date | None = None,
    ) -> None:
        super().__init__(parent)
        self.memo_id = int(memo_id)
        self.drag_enabled = bool(drag_enabled)
        self._mime_type = mime_type or self._MIME_TYPE
        self.source_day = source_day
        self._press_pos: QPoint | None = None
        self._base_style = ""
        self.setAcceptDrops(self.drag_enabled)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if self.drag_enabled:
            if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.LeftButton:
                self._press_pos = event.globalPosition().toPoint()
            elif event.type() == QEvent.Type.MouseMove and self._press_pos is not None and (event.buttons() & Qt.LeftButton):
                distance = (event.globalPosition().toPoint() - self._press_pos).manhattanLength()
                if distance >= QApplication.startDragDistance():
                    self._start_drag()
                    self._press_pos = None
                    return True
            elif event.type() == QEvent.Type.MouseButtonRelease:
                self._press_pos = None
        return super().eventFilter(watched, event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if self.drag_enabled and event.button() == Qt.LeftButton:
            self._press_pos = event.globalPosition().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self.drag_enabled and self._press_pos is not None and (event.buttons() & Qt.LeftButton):
            distance = (event.globalPosition().toPoint() - self._press_pos).manhattanLength()
            if distance >= QApplication.startDragDistance():
                self._start_drag()
                self._press_pos = None
                event.accept()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        was_click = self._press_pos is not None
        self._press_pos = None
        super().mouseReleaseEvent(event)
        if was_click and self.drag_enabled and event.button() == Qt.LeftButton:
            self.clicked.emit(self.memo_id)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and hasattr(self, "_on_double_click") and callable(self._on_double_click):
            self._on_double_click()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        handler = getattr(self, "_on_context_menu", None)
        if callable(handler):
            handler(event.globalPos())
            event.accept()
            return
        super().contextMenuEvent(event)

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if self._is_valid_drag(event):
            event.acceptProposedAction()
            return
        event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if self._is_valid_drag(event):
            event.acceptProposedAction()
            if event.position().y() < (self.height() / 2.0):
                self.setStyleSheet(f"{self._base_style} border-top: 2px solid #2a9d8f;")
            else:
                self.setStyleSheet(f"{self._base_style} border-bottom: 2px solid #2a9d8f;")
            return
        event.ignore()

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self.setStyleSheet(self._base_style)
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802
        self.setStyleSheet(self._base_style)
        source_id = self._drag_source_id(event)
        if source_id is None or source_id == self.memo_id:
            event.ignore()
            return
        before = event.position().y() < (self.height() / 2.0)
        self.reordered.emit(int(source_id), int(self.memo_id), bool(before))
        event.acceptProposedAction()

    def _start_drag(self) -> None:
        drag = QDrag(self)
        mime = QMimeData()
        if self._mime_type == CALENDAR_ENTRY_DRAG_MIME:
            payload = {
                "entry_id": int(self.memo_id),
                "source_day": self.source_day.isoformat() if self.source_day else "",
            }
            mime.setData(CALENDAR_ENTRY_DRAG_MIME, json.dumps(payload).encode("utf-8"))
        else:
            mime.setData(self._mime_type, str(self.memo_id).encode("utf-8"))
        drag.setMimeData(mime)
        pix = self.grab()
        if not pix.isNull():
            drag.setPixmap(pix)
        drag.exec(Qt.DropAction.MoveAction)

    def _is_valid_drag(self, event) -> bool:
        if not self.drag_enabled:
            return False
        source_id = self._drag_source_id(event)
        return source_id is not None and source_id != self.memo_id

    def _drag_source_id(self, event) -> int | None:
        if self._mime_type == CALENDAR_ENTRY_DRAG_MIME:
            payload = DayCell._parse_drag_payload(event.mimeData())
            if payload and "entry_id" in payload:
                try:
                    return int(payload["entry_id"])
                except (ValueError, TypeError):
                    return None
            return None
        data = event.mimeData().data(self._mime_type)
        if not data:
            return None
        try:
            return int(bytes(data).decode("utf-8"))
        except (TypeError, ValueError):
            return None


class TodayScheduleButton(QPushButton):
    def __init__(self, parent=None) -> None:
        super().__init__("오늘 일정", parent)
        self._count = 0

    def set_count(self, count: int) -> None:
        self._count = max(0, int(count))
        self.updateGeometry()
        self.update()

    def sizeHint(self):  # noqa: N802
        hint = super().sizeHint()
        metrics = self.fontMetrics()
        prefix = "오늘 일정"
        suffix = f" {self._count}개" if self._count > 0 else ""
        text_w = metrics.horizontalAdvance(prefix + suffix)
        # keep horizontal padding generous to avoid clipping on different DPI
        min_w = text_w + 24
        if hint.width() < min_w:
            hint.setWidth(min_w)
        return hint

    def minimumSizeHint(self):  # noqa: N802
        return self.sizeHint()

    def paintEvent(self, event) -> None:  # noqa: N802
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.text = ""

        painter = QPainter(self)
        self.style().drawControl(QStyle.ControlElement.CE_PushButton, option, painter, self)

        rect = self.style().subElementRect(QStyle.SubElement.SE_PushButtonContents, option, self)
        metrics = painter.fontMetrics()

        prefix = "오늘 일정"
        count_text = f"{self._count}" if self._count > 0 else ""
        unit_text = "개" if self._count > 0 else ""
        gap = " "

        prefix_w = metrics.horizontalAdvance(prefix)
        gap_w = metrics.horizontalAdvance(gap) if count_text else 0

        bold_font = painter.font()
        bold_font.setBold(True)
        painter.setFont(bold_font)
        bold_metrics = painter.fontMetrics()
        count_w = bold_metrics.horizontalAdvance(count_text) if count_text else 0

        painter.setFont(self.font())
        unit_w = metrics.horizontalAdvance(unit_text) if unit_text else 0
        total_w = prefix_w + gap_w + count_w + unit_w

        x = rect.x() + max(0, (rect.width() - total_w) // 2)
        y = rect.y() + (rect.height() + metrics.ascent() - metrics.descent()) // 2

        normal_color = self.palette().color(self.foregroundRole())
        painter.setPen(normal_color)
        painter.drawText(x, y, prefix)

        if count_text:
            painter.setFont(bold_font)
            painter.setPen(QColor("#2E5AAC"))
            painter.drawText(x + prefix_w + gap_w, y, count_text)

            painter.setFont(self.font())
            painter.setPen(normal_color)
            painter.drawText(x + prefix_w + gap_w + count_w, y, unit_text)


class AlertToast(QWidget):
    closed = Signal(object)

    def __init__(self, palette: dict[str, str], title: str, detail: str) -> None:
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedSize(ALERT_BOX_WIDTH, ALERT_BOX_HEIGHT)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        panel = QFrame(self)
        panel.setObjectName("alertPanel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)
        app_label = QLabel("캘린더")
        app_label.setStyleSheet(f"color: {palette['accent']}; font-size: 11pt; font-weight: 700; background: transparent; border: none;")
        header.addWidget(app_label)
        header.addStretch(1)
        layout.addLayout(header)

        title_label = QLabel(title.strip() or "일정 알림")
        title_label.setWordWrap(True)
        title_label.setStyleSheet(f"color: {palette['text']}; font-size: 15pt; font-weight: 700; background: transparent; border: none;")
        layout.addWidget(title_label)

        detail_label = QLabel(detail.strip())
        detail_label.setWordWrap(True)
        detail_label.setStyleSheet(f"color: {palette['muted']}; font-size: 12pt; background: transparent; border: none;")
        layout.addWidget(detail_label)
        layout.addStretch(1)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(8)
        actions.addStretch(1)
        ok_btn = QPushButton("확인")
        ok_btn.setObjectName("topbarButton")
        ok_btn.clicked.connect(self.close)
        actions.addWidget(ok_btn)
        layout.addLayout(actions)

        root.addWidget(panel)
        self.setStyleSheet(
            f"QFrame#alertPanel {{ background: {palette['panel']}; border: 1px solid {palette['line']}; border-radius: 12px; }}"
        )

    def closeEvent(self, event) -> None:  # noqa: N802
        self.closed.emit(self)
        super().closeEvent(event)


class MemoTabCard(QFrame):
    """메모 탭의 카드 한 장. 클릭하면 메모를 열고, 오른쪽 클릭하면 메모 메뉴를 띄운다."""

    def __init__(self, on_click, on_context_menu, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._on_click = on_click
        self._on_context_menu = on_context_menu
        self.setObjectName("memoTabCard")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setCursor(Qt.PointingHandCursor)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self._on_click()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        self._on_context_menu(event.globalPos())
        event.accept()


class MemoBoardCard(QFrame):
    """메모 보드의 카드 = 바탕화면 메모와 같은 모양(색·서식·이미지·To-Do)의 작은 메모.

    - 제목·내용을 그 자리에서 고치면 잠시 뒤 자동 저장 (바탕화면에 떠 있는 메모 창에도 바로 반영)
    - 제목 줄에서 글자가 아닌 곳을 더블클릭 → 바탕화면 메모로 띄우기
    - 제목 줄 오른쪽: [항상 위에 고정] [– 접기] [× 바탕화면 메모 닫기] (바탕화면 메모와 같은 버튼)
    - 오른쪽 클릭 → 바탕화면 메모와 같은 메모 메뉴 (RichTextEdit 가 _show_memo_context_menu 를 찾아 부름)
    """

    SAVE_DELAY_MS = 700
    HEADER_H = 32

    def __init__(self, owner, entry: CalendarEntry, width: int, height: int, font_pt: int) -> None:
        super().__init__()
        self._owner = owner
        self.entry = entry
        self._loading = False
        self._floating = False
        self._collapsed = False
        self._font_pt = font_pt
        self._full_size = QSize(width, height)
        self.setObjectName("memoBoardCard")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFixedSize(width, height)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.header = QFrame()
        self.header.setObjectName("memoBoardHeader")
        self.header.setFixedHeight(self.HEADER_H)
        self.header.setToolTip("빈 곳을 더블클릭하면 바탕화면 메모로 띄웁니다")
        h = QHBoxLayout(self.header)
        h.setContentsMargins(8, 0, 4, 0)
        h.setSpacing(2)
        self.dot = QLabel("○")
        self.dot.setObjectName("memoBoardDot")
        h.addWidget(self.dot, 0, Qt.AlignVCenter)
        h.addSpacing(4)
        self.title_edit = QLineEdit()
        self.title_edit.setObjectName("memoBoardTitle")
        self.title_edit.setFrame(False)
        self.title_edit.textChanged.connect(self._schedule_save)
        self.title_edit.textChanged.connect(self._fit_title_width)
        h.addWidget(self.title_edit, 0, Qt.AlignVCenter)
        h.addStretch(1)  # 제목 글자 오른쪽 빈 곳 = 더블클릭으로 띄우는 자리
        self.tag = QLabel("")
        self.tag.setObjectName("memoBoardTag")
        h.addWidget(self.tag, 0, Qt.AlignVCenter)
        h.addSpacing(2)

        def _icon_btn(icon_name: str, tip: str) -> QPushButton:
            b = QPushButton()
            b.setObjectName("memoBoardIconBtn")
            b.setIcon(self._cached_icon(icon_name))
            b.setIconSize(QSize(12, 12))
            b.setFixedSize(22, 22)
            b.setCursor(Qt.PointingHandCursor)
            b.setToolTip(tip)
            h.addWidget(b, 0, Qt.AlignVCenter)
            return b

        self.pin_btn = _icon_btn("pin_inactive.svg", "항상 위에 고정")
        self.pin_btn.clicked.connect(lambda: self._owner._toggle_board_memo_pin(self))
        self.collapse_btn = _icon_btn("memo_minimize.svg", "메모 접기 / 펼치기")
        self.collapse_btn.clicked.connect(lambda: self._owner._toggle_board_memo_collapse(self))
        self.close_btn = _icon_btn("memo_close.svg", "메모 영구 삭제")
        self.close_btn.clicked.connect(lambda: self._owner._delete_board_memo(self))
        root.addWidget(self.header)

        self.body = RichTextEdit()
        self.body.setObjectName("memoBoardBody")
        self.body.setFrameShape(QFrame.NoFrame)
        self.body.setPlaceholderText("메모 내용을 입력하세요...")
        self.body.setTabChangesFocus(True)
        self.body.document().setDocumentMargin(2)
        self.body.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body_font = self.body.font()
        body_font.setPointSize(font_pt)
        self.body.setFont(body_font)
        self.body.textChanged.connect(self._schedule_save)
        self.body_wrap = QWidget()
        self.body_wrap.setObjectName("memoBoardBodyWrap")
        bw = QVBoxLayout(self.body_wrap)
        bw.setContentsMargins(8, 4, 4, 6)
        bw.addWidget(self.body)
        root.addWidget(self.body_wrap, 1)

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.timeout.connect(self.flush)

        for w in (self.header, self.tag, self.dot):
            w.installEventFilter(self)
        self.title_edit.installEventFilter(self)
        self.load(entry)

    # 상태 -----------------------------------------------------------------
    def is_editing(self) -> bool:
        return self._save_timer.isActive() or self.body.hasFocus() or self.title_edit.hasFocus()

    def load(self, entry: CalendarEntry) -> None:
        """DB 의 메모 내용으로 카드를 채운다 (편집 중이면 부르지 않는다)."""
        self.entry = entry
        self._loading = True
        try:
            title = (entry.title or "").strip()
            plain = MainWindow._memo_plain_text(entry)
            shown, from_body = memo_display_title(title, plain)
            self.title_edit.setText("" if from_body or title in ("제목 없음", "(제목 없음)") else title)
            self.title_edit.setPlaceholderText(shown if from_body else "제목")
            desc = entry.description or ""
            if desc.strip().startswith("<") or "<html" in desc.lower() or "<p" in desc.lower():
                self.body.setHtml(desc)
            else:
                self.body.setPlainText(desc)
            self.body.is_todo_mode = ("☐" in desc) or ("☑" in desc)
            stamp = entry.updated_at or entry.created_at
            self.setToolTip(f"수정: {stamp.strftime('%Y.%m.%d %H:%M')}" if stamp else "")
        finally:
            self._loading = False
        self._fit_title_width()
        self.apply_theme()

    def _fit_title_width(self, *_args) -> None:
        text = self.title_edit.text() or self.title_edit.placeholderText()
        fm = QFontMetrics(self.title_edit.font())
        max_w = max(60, self.width() - 130)
        self.title_edit.setFixedWidth(min(max_w, max(40, fm.horizontalAdvance(text) + 18)))

    def theme_key(self) -> str:
        key = getattr(self.entry, "bg_color", "") or ""
        return key if key in MEMO_THEMES else "yellow"

    def is_pinned(self) -> bool:
        return (getattr(self.entry, "icon_type", "") or "") == "floating"

    _ICON_CACHE: dict[str, QIcon] = {}

    @classmethod
    def _cached_icon(cls, icon_name: str) -> QIcon:
        icon = cls._ICON_CACHE.get(icon_name)
        if icon is None:
            icon = QIcon(str(asset_path(icon_name)))
            cls._ICON_CACHE[icon_name] = icon
        return icon

    def apply_theme(self) -> None:
        tkey = (self.theme_key(), self._floating, self._collapsed, self._font_pt)
        if getattr(self, "_applied_theme_key", None) != tkey:
            self._applied_theme_key = tkey
            th = MEMO_THEMES[tkey[0]]
            radius_bottom = "8px"
            self.setStyleSheet(f"""
                QFrame#memoBoardCard {{ background-color: {th['bg']}; border: 1px solid {th['border']}; border-radius: 8px; }}
                QFrame#memoBoardHeader {{ background-color: {th['header']}; border: none;
                    border-top-left-radius: 8px; border-top-right-radius: 8px;
                    border-bottom-left-radius: {radius_bottom if self._collapsed else '0px'};
                    border-bottom-right-radius: {radius_bottom if self._collapsed else '0px'}; }}
                QWidget#memoBoardBodyWrap {{ background: transparent; }}
                QLineEdit#memoBoardTitle {{ background: transparent; border: none; color: {th['text']};
                    font-size: 13px; font-weight: bold; padding: 0 2px; }}
                QLabel#memoBoardTag {{ color: {th['text']}; background: rgba(255,255,255,0.55);
                    border-radius: 8px; padding: 1px 8px; font-size: 11px; }}
                QLabel#memoBoardDot {{ color: {'#16a34a' if self._floating else th['text']}; font-size: 11px; font-weight: bold; }}
                QPushButton#memoBoardIconBtn {{ background: transparent; border: 1px solid transparent; border-radius: 4px; padding: 0; }}
                QPushButton#memoBoardIconBtn:hover {{ background: rgba(255,255,255,0.75); border-color: rgba(0,0,0,0.15); }}
                QTextEdit#memoBoardBody {{ background: transparent; border: none; color: {th['text']};
                    font-size: {self._font_pt}pt; }}
            """)
        self._update_header_state()

    def _update_header_state(self) -> None:
        hkey = (self._floating, self.is_pinned(), self._collapsed)
        if getattr(self, "_applied_header_key", None) == hkey:
            return
        self._applied_header_key = hkey
        self.dot.setText("●" if self._floating else "○")
        self.dot.setToolTip("바탕화면에 떠 있음" if self._floating else "바탕화면에 떠 있지 않음 (빈 곳 더블클릭으로 띄우기)")
        pinned = hkey[1]
        self.pin_btn.setIcon(self._cached_icon("pin_active.svg" if pinned else "pin_inactive.svg"))
        self.pin_btn.setToolTip("항상 위에 고정 해제" if pinned else "항상 위에 고정 (바탕화면에 띄울 때 다른 창 위에)")
        self.collapse_btn.setIcon(self._cached_icon("memo_maximize.svg" if self._collapsed else "memo_minimize.svg"))

    def set_floating(self, floating: bool, group_name: str = "") -> None:
        changed = (self._floating != floating) or (self.tag.text() != group_name)
        self._floating = floating
        self.tag.setText(group_name)
        self.tag.setVisible(bool(group_name))
        if changed:
            self.apply_theme()

    def set_collapsed(self, collapsed: bool) -> None:
        if self._collapsed == collapsed and getattr(self, "_collapse_initialized", False):
            return
        self._collapse_initialized = True
        self._collapsed = collapsed
        self.body_wrap.setVisible(not collapsed)
        if collapsed:
            self.setFixedSize(self._full_size.width(), self.HEADER_H + 2)
        else:
            self.setFixedSize(self._full_size)
        self.apply_theme()

    # 저장 -----------------------------------------------------------------
    def _schedule_save(self, *_args) -> None:
        if self._loading:
            return
        self._save_timer.start(self.SAVE_DELAY_MS)

    def flush(self) -> None:
        """미뤄 둔 저장을 바로 한다."""
        self._save_timer.stop()
        if self._loading or getattr(self, "_deleted", False) or self.entry is None or self.entry.entry_id is None:
            return
        title = self.title_edit.text().strip()
        plain = self.body.toPlainText().strip()
        description = self.body.toHtml() if plain else ""
        shown, from_body = memo_display_title(title, plain)
        self.title_edit.setPlaceholderText(shown if from_body else "제목")
        self._fit_title_width()
        old_title = (self.entry.title or "").strip()
        new_title = title or ("제목 없음" if (plain or old_title) else "")
        if new_title == old_title and description == (self.entry.description or ""):
            return
        from dataclasses import replace as _dc_replace

        updated = _dc_replace(self.entry, title=new_title, description=description)
        self._owner._save_board_memo(self, updated)

    # 이벤트 ---------------------------------------------------------------
    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.MouseButtonDblClick and obj is not self.title_edit:
            self._owner._open_board_memo_floating(self)
            return True
        if event.type() == QEvent.Type.ContextMenu:
            self._show_memo_context_menu(event.globalPos())
            return True
        return super().eventFilter(obj, event)

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        self._show_memo_context_menu(event.globalPos())
        event.accept()

    def _show_memo_context_menu(self, global_pos) -> None:
        self._owner._show_board_memo_menu(self, global_pos)


class MainWindow(QMainWindow):
    def __init__(self, repository: EncryptedRepository) -> None:
        super().__init__()
        self.repository = repository
        self.theme_name = self.repository.get_setting("theme", "warm")
        if self.theme_name not in THEMES:
            self.theme_name = "warm"
        self.palette = THEMES[self.theme_name]

        today = date.today()
        self.current_year = today.year
        self.current_month = today.month
        self.selected_day = today
        self.sidebar_mode = "day"
        self.day_cells: list[DayCell] = []
        self._sticker_store: dict[str, list[dict[str, object]]] = self._load_sticker_store()
        self._sticker_assets: dict[str, QPixmap] = self._load_sticker_assets()
        self._sticker_favorites: list[str] = self._load_sticker_pref_list("sticker_favorites_v1")
        self._sticker_recent: list[str] = self._load_sticker_pref_list("sticker_recent_v1")
        self._sticker_animation_assets: dict[str, dict[str, object]] = self._load_sticker_animation_assets()
        self._sticker_animation_state: dict[str, dict[str, float | int]] = {}
        self._sticker_anim_timer: QTimer | None = None
        self._sticker_animation_enabled = self.repository.get_setting("sticker_animation_enabled", "1") == "1"
        self.hide_completed_on_calendar = self.repository.get_setting("hide_completed_on_calendar", "1") == "1"
        self.show_task_count_on_calendar = self.repository.get_setting("show_task_count_on_calendar", "1") == "1"
        self.calendar_task_statuses = self._get_calendar_task_statuses()
        self.show_lunar_calendar = self.repository.get_setting("show_lunar_calendar", "1") == "1"
        self.lunar_display_frequency = self.repository.get_setting("lunar_display_frequency", "weekly")
        self.show_solar_terms = self.repository.get_setting("show_solar_terms", "1") == "1"
        self._action_icons: dict[str, QIcon] = self._load_action_icons()
        self._holidays_fixed, self._holidays_yearly = self._load_holidays()
        self.memo_title_only = self.repository.get_setting("memo_title_only", "1") == "1"
        self.calendar_sidebar_title_only = self.repository.get_setting("calendar_sidebar_title_only", "0") == "1"
        self._sidebar_visible = self.repository.get_setting("sidebar_visible", "1") == "1"
        self._topbar_visible = self.repository.get_setting("topbar_visible", "1") == "1"
        try:
            self._window_opacity_pct = int(self.repository.get_setting("window_opacity", "100") or "100")
        except (TypeError, ValueError):
            self._window_opacity_pct = 100
        self._window_opacity_pct = max(30, min(100, self._window_opacity_pct))
        self._always_on_top = self.repository.get_setting("always_on_top", "0") == "1"
        self._window_controls_visible = self.repository.get_setting("topbar_window_controls", "1") == "1"
        self.search_query = ""
        self.search_results: list[CalendarEntry] = []
        self._memo_card_widgets: dict[int, QWidget] = {}
        self._active_memo_dialogs: dict[int | str, EntryDialog] = {}
        self._active_group_dialogs: dict[str, QDialog] = {}
        self._last_active_memo_dlg: QDialog | None = None
        self._desktop_widget = None
        self._calendar_clicked_since_restore = False
        self._pending_scroll_memo_id: int | None = None
        self._sticker_widgets: dict[str, StickerItem] = {}
        self._sticker_edit_mode = False
        self._selected_sticker_id: str | None = None
        self._sticker_snapshot: dict[str, list[dict[str, object]]] | None = None
        self._drag_offset = QPoint(0, 0)
        self._pending_sticker_rebase_size: tuple[int, int, int, int] | None = None
        self._sticker_rebase_scheduled = False
        self._sticker_rebase_last_size: tuple[int, int] | None = None
        self._save_stickers_after_rebase = False
        self._sticker_toolbar_manually_moved = False
        self._sticker_toolbar_pos = QPoint(0, 0)
        self._last_calendar_item_capacity = 2
        self._did_initial_sticker_sync = False
        self._did_onboarding_check = False
        self._band_baseline_cell_h: int | None = None
        self._band_baseline_cell_w: int | None = None
        self._alert_timer: QTimer | None = None
        self._last_alert_check = datetime.now() - timedelta(seconds=70)
        self._shown_alert_keys: dict[str, datetime] = {}
        self._active_alert_boxes: list[AlertToast] = []
        self._force_exit = False
        self.tray_icon: QSystemTrayIcon | None = None
        self.hotkey_manager: QtGlobalHotkeyManager | None = None
        self.memo_hotkey_manager: QtGlobalHotkeyManager | None = None
        self.doc_hotkey_manager: QtGlobalHotkeyManager | None = None
        self.work_hotkey_manager: QtGlobalHotkeyManager | None = None
        self._sticker_nudge_shortcuts: list[QShortcut] = []
        self._calendar_nav_shortcuts: list[QShortcut] = []
        self._last_window_was_maximized = False
        self._last_normal_geometry = QRect(120, 120, 1024, 640)
        self._suspend_window_state_tracking = False
        self._calendar_rerender_pending = False
        self._window_state_dirty = False
        self._did_memo_restore = False
        self._current_applied_theme: str | None = None

        self.setWindowTitle(f"바로업무 {APP_VERSION} - 캘린더")
        self.setWindowIcon(app_icon())
        self.resize(1024, 640)
        self.setMinimumSize(980, 620)
        self._load_window_state()
        self._apply_initial_window_state()

        self._build()
        # 앱의 모든 펼침 메뉴를 같은 디자인으로 (테마를 바꾸면 다음에 뜰 때 새 색으로)
        from taskcalendar.ui_common import install_menu_styler

        install_menu_styler(QApplication.instance(), lambda: self.palette)
        self._apply_window_prefs()
        QApplication.instance().installEventFilter(self)
        self._setup_calendar_navigation_shortcuts()
        self._setup_sticker_nudge_shortcuts()
        self._sanitize_sticker_preferences()
        self._setup_tray_icon()
        self._setup_global_hotkey()
        self._setup_sticker_animation_timer()
        self._setup_alert_timer()
        self.refresh()
        self._perform_auto_backup()
        app_inst = QApplication.instance()
        if app_inst:
            app_inst.aboutToQuit.connect(self._on_app_about_to_quit)
            # 윈도우 종료/로그오프 신호를 받으면 강제 종료되기 전에 바로 저장한다.
            app_inst.commitDataRequest.connect(self._on_windows_session_ending)
        QTimer.singleShot(50, self._prewarm_work_manager)
        if self.repository.get_setting("desktop_widget_enabled", "0") == "1":
            QTimer.singleShot(150, lambda: self._toggle_desktop_widget(True))

    def showEvent(self, event) -> None:
        super().showEvent(event)
        try:
            from taskcalendar.desktop_services import set_native_window_icon
            set_native_window_icon(int(self.winId()))
        except Exception:
            pass

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if (
            event.type() == QEvent.Type.Resize
            and getattr(self, "memo_scroll", None) is not None
            and watched is self.memo_scroll.viewport()
        ):
            cols = self._memo_page_columns()
            if cols != getattr(self, "_memo_page_cols", 0) and self._current_page == "memo":
                QTimer.singleShot(0, self._render_memo_page)
        if hasattr(self, "sidebar_panel") and watched == self.sidebar_panel and event.type() == QEvent.Type.Resize:
            self._sync_topbar_sidebar_alignment()
        if (
            hasattr(self, "body_splitter")
            and watched == self.body_splitter.handle(1)
            and event.type() == QEvent.Type.MouseButtonDblClick
        ):
            default_w = self._memo_button_aligned_sidebar_width()
            total_w = sum(self.body_splitter.sizes())
            hw = self.body_splitter.handleWidth()
            self.body_splitter.setSizes([max(300, total_w - default_w - hw), default_w])
            self.repository.set_setting("sidebar_width", str(default_w))
            self._sync_topbar_sidebar_alignment()
            self._schedule_calendar_rerender()
            self._sync_sticker_overlay()
            return True
        if event.type() == QEvent.Type.MouseButtonPress:
            # 캘린더 창(또는 그 자식 위젯)을 클릭하면 메모/그룹 창 위로 올린다.
            # 이미 활성화된 창은 Windows가 클릭만으로 올려주지 않기 때문에 직접 처리한다.
            self._raise_calendar_over_memos(watched)
        if event.type() == QEvent.Type.KeyPress and self._handle_calendar_navigation_key(event):
            event.accept()
            return True
        if event.type() == QEvent.Type.Wheel and self._is_calendar_wheel_target(watched):
            delta_y = event.angleDelta().y()
            if delta_y > 0:
                self._change_month(-1)
                event.accept()
                return True
            if delta_y < 0:
                self._change_month(1)
                event.accept()
                return True
        return super().eventFilter(watched, event)

    def _build(self) -> None:
        root = QWidget()
        self.root_widget = root
        self.setCentralWidget(root)
        self.setStyleSheet(app_stylesheet(self.palette))
        self._apply_tooltip_palette()

        outer = QVBoxLayout(root)
        self.outer_layout = outer
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        from taskcalendar.ui_common import WindowSwitcherBar

        # 1줄째: 세 창 공통 전환 줄 [캘린더 | 문서 | 업무] ······ [기능] [설정]
        self.window_switcher = WindowSwitcherBar(
            self.palette, "calendar", self.switch_to_window, self.show_service_menu_at, self._open_settings
        )
        outer.addWidget(self.window_switcher)
        self._current_page = "calendar"
        self.memo_tab_button = self.window_switcher.tab_buttons["memo"]
        self.doc_button = self.window_switcher.tab_buttons["doc"]
        self.task_button = self.doc_button  # 호환성 유지
        self.work_button = self.window_switcher.tab_buttons["work"]
        self.service_button = self.window_switcher.service_button

        # 2줄째: 캘린더 전용 조작 줄
        topbar = QFrame()
        self.topbar = topbar
        topbar.setObjectName("panel")
        topbar_layout = QHBoxLayout(topbar)
        topbar_layout.setContentsMargins(12, 8, 12, 8)
        topbar_layout.setSpacing(6)

        left = QHBoxLayout()
        left.setSpacing(6)
        self.prev_button = self._top_button("", 34)
        self.prev_button.setIcon(QIcon(str(asset_path("chevron_left.svg"))))
        self.prev_button.setIconSize(QSize(14, 14))
        self.prev_button.setToolTip("이전 달")
        self.prev_button.clicked.connect(lambda: self._change_month(-1))

        self.year_button = QPushButton("")
        self.year_button.setObjectName("titleButton")
        self.year_button.setToolTip("연도 선택")
        self.year_button.clicked.connect(self._show_year_menu)

        self.month_button = QPushButton("")
        self.month_button.setObjectName("titleButton")
        self.month_button.setToolTip("월 선택")
        self.month_button.clicked.connect(self._show_month_menu)

        self.today_button = self._top_button("오늘")
        self.today_button.clicked.connect(self._go_today)
        self.next_button = self._top_button("", 34)
        self.next_button.setIcon(QIcon(str(asset_path("chevron_right.svg"))))
        self.next_button.setIconSize(QSize(14, 14))
        self.next_button.setToolTip("다음 달")
        self.next_button.clicked.connect(lambda: self._change_month(1))
        topbar_layout.addStretch(1)
        topbar_layout.addLayout(left)
        topbar_layout.addStretch(1)

        right = QHBoxLayout()
        right.setSpacing(6)

        # 투명도와 고정(핀)은 맨 위 띠 오른쪽 묶음의 맨 앞에 둔다.
        self._opacity_controls = QWidget()
        op_layout = QHBoxLayout(self._opacity_controls)
        op_layout.setContentsMargins(0, 0, 0, 0)
        op_layout.setSpacing(6)

        self._window_controls = QWidget()
        wc_layout = QHBoxLayout(self._window_controls)
        wc_layout.setContentsMargins(0, 0, 28, 0)
        wc_layout.setSpacing(6)

        self._opacity_label = QLabel("투명도")
        self._opacity_label.setObjectName("topbarMuted")
        op_layout.addWidget(self._opacity_label)

        self._opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self._opacity_slider.setObjectName("topbarSlider")
        self._opacity_slider.setRange(30, 100)
        self._opacity_slider.setFixedWidth(70)
        self._opacity_slider.setValue(int(self._window_opacity_pct))
        self._opacity_slider.setToolTip("창 투명도 조절")
        self._opacity_slider.valueChanged.connect(self._on_window_opacity_changed)
        op_layout.addWidget(self._opacity_slider)

        self._opacity_val_label = QLabel(f"{int(self._window_opacity_pct)}%")
        self._opacity_val_label.setObjectName("topbarMuted")
        self._opacity_val_label.setFixedWidth(32)
        op_layout.addWidget(self._opacity_val_label)

        self._pin_btn = self._top_button("", 28)
        self._pin_btn.setCheckable(True)
        self._pin_btn.setChecked(bool(self._always_on_top))
        self._pin_btn.setIconSize(QSize(14, 14))
        self._pin_btn.clicked.connect(self._on_pin_toggled)
        op_layout.addWidget(self._pin_btn)  # 고정(핀)은 투명도 바로 오른쪽


        self.topbar_actions_container = QWidget()
        tac_layout = QHBoxLayout(self.topbar_actions_container)
        tac_layout.setContentsMargins(0, 0, 0, 0)
        tac_layout.setSpacing(6)

        self.memo_button = self._top_button("메모")
        self.memo_button.clicked.connect(lambda: self._set_sidebar_mode("memo"))

        _legacy_work_button = self._top_button("업무")
        _legacy_work_button.setToolTip("업무 관리 및 인수인계 편람 (분류별 업무 편성, 에디터, 첨부파일, 엑셀형 시트)")
        _legacy_work_button.deleteLater()

        # 남은 공간을 먼저 밀어 넣고, [기능][설정] 을 오른쪽 끝에 붙인다.
        tac_layout.addStretch(1)

        # 민원계산기 버튼 (추후 보완 후 재오픈 예정)
        # self.complaint_button = self._top_button("민원계산기")
        # self.complaint_button.setToolTip("민원 처리기한 모의계산기 (법정 공휴일/근무시간 자동 산정)")
        # self.complaint_button.clicked.connect(self._open_complaint_calculator)
        # tac_layout.addWidget(self.complaint_button)

        self.service_menu = QMenu(self)
        style_menu(self.service_menu, self.palette)
        # 달력 인쇄·꾸미기는 캘린더 탭에서만 메뉴에 보인다 (_update_service_menu_for_page)
        self.action_print = self.service_menu.addAction("달력 인쇄")
        self.action_print.triggered.connect(lambda: (self.switch_to_window("calendar"), self._print_calendar_view()))
        self.action_decorate = self.service_menu.addAction("달력 꾸미기 (스티커)")
        self.action_decorate.triggered.connect(
            lambda: (self.switch_to_window("calendar"), self._enter_sticker_edit_mode())
        )
        self._service_calendar_separator = self.service_menu.addSeparator()
        action_alarm = self.service_menu.addAction("알람 설정")
        action_alarm.triggered.connect(self._open_alarm_settings)

        action_date_calc = self.service_menu.addAction("날짜 계산기")
        action_date_calc.triggered.connect(self._open_date_calculator)

        self.service_menu.addSeparator()
        action_desktop_widget = self.service_menu.addAction("바탕화면 달력 위젯")
        action_desktop_widget.triggered.connect(lambda: self._toggle_desktop_widget())

        self.topbar_collapse_btn = self._top_button("", 28)
        self.topbar_collapse_btn.setIcon(QIcon(str(asset_path("chevron_up.svg"))))
        self.topbar_collapse_btn.setIconSize(QSize(14, 14))
        self.topbar_collapse_btn.setToolTip("상단바 숨기기 (단축키: Ctrl+T)")
        self.topbar_collapse_btn.clicked.connect(self._toggle_topbar)

        right.addWidget(self.topbar_actions_container)
        topbar_layout.addLayout(right)
        # 조작 줄은 화면에 붙이지 않는다: 메모·투명도·고정·상단바 접기는 맨 위 띠로 옮기고,
        # 연·월 이동은 달력 제목 자리에 둔다. (상단바 숨기기는 맨 위 띠를 숨긴다)
        self._legacy_topbar = topbar
        self.memo_button.setToolTip("메모 목록 보기")
        self.memo_button.clicked.disconnect()
        self.memo_button.clicked.connect(lambda: self.switch_to_window("memo"))
        self.memo_button.hide()  # 메모는 맨 위 [메모] 탭이 대신한다
        self.memo_add_button = QPushButton("＋ 메모 추가")
        self.memo_add_button.setToolTip("새 메모 작성")
        self.memo_add_button.clicked.connect(self._add_memo_from_board)
        self.window_switcher.add_action(self.memo_add_button, "primary", "memo")
        self.memo_group_band_button = QPushButton("＋ 그룹 추가")
        self.memo_group_band_button.setToolTip(
            "메모 그룹 만들기 (그룹 칩을 오른쪽 클릭하면 바탕화면에 띄우기·이름 바꾸기·삭제)"
        )
        self.memo_group_band_button.clicked.connect(self._add_memo_group_from_board)
        self.window_switcher.add_action(self.memo_group_band_button, "secondary", "memo")
        self.window_switcher.add_leading(self._opacity_controls)
        self.window_switcher.add_trailing(self._window_controls)
        self.topbar = self.window_switcher

        self.topbar_expand_container = QWidget()
        topbar_exp_layout = QHBoxLayout(self.topbar_expand_container)
        topbar_exp_layout.setContentsMargins(0, 0, 0, 0)
        topbar_exp_layout.setSpacing(4)
        topbar_exp_layout.addStretch(1)

        tab_style = """
            QPushButton {
                font-size: 10px;
                font-weight: 500;
                color: #475569;
                background: #e2e8f0;
                border: 1px solid #cbd5e1;
                border-top: none;
                border-top-left-radius: 0px;
                border-top-right-radius: 0px;
                border-bottom-left-radius: 4px;
                border-bottom-right-radius: 4px;
                padding: 0px 10px;
            }
            QPushButton:hover {
                background: #cbd5e1;
                color: #0f172a;
            }
        """

        self.topbar_expand_btn = QPushButton("  상단바 표시")
        self.topbar_expand_btn.setIcon(QIcon(str(asset_path("chevron_down.svg"))))
        self.topbar_expand_btn.setIconSize(QSize(11, 11))
        self.topbar_expand_btn.setObjectName("topbarButton")
        self.topbar_expand_btn.setToolTip("상단바 다시 표시 (단축키: Ctrl+T)")
        self.topbar_expand_btn.setFixedHeight(18)
        self.topbar_expand_btn.setStyleSheet(tab_style)
        self.topbar_expand_btn.clicked.connect(self._toggle_topbar)
        topbar_exp_layout.addWidget(self.topbar_expand_btn)

        self.sidebar_expand_btn = QPushButton("  사이드바 표시")
        self.sidebar_expand_btn.setIcon(QIcon(str(asset_path("chevron_left.svg"))))
        self.sidebar_expand_btn.setIconSize(QSize(11, 11))
        self.sidebar_expand_btn.setObjectName("topbarButton")
        self.sidebar_expand_btn.setToolTip("우측 사이드바 다시 표시 (단축키: Ctrl+B)")
        self.sidebar_expand_btn.setFixedHeight(18)
        self.sidebar_expand_btn.setStyleSheet(tab_style)
        self.sidebar_expand_btn.clicked.connect(self._toggle_sidebar)
        topbar_exp_layout.addWidget(self.sidebar_expand_btn)
        self.topbar_expand_container.hide()
        outer.addWidget(self.topbar_expand_container)

        self.page_stack = QStackedWidget()
        self.page_stack.setObjectName("pageStack")
        outer.addWidget(self.page_stack, 1)
        self.calendar_page = QWidget()
        self.calendar_page.setObjectName("calendarPage")
        self.page_stack.addWidget(self.calendar_page)
        self._pages: dict[str, QWidget] = {"calendar": self.calendar_page}

        body = QHBoxLayout(self.calendar_page)
        self.body_layout = body
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        calendar_panel = QFrame()
        self.calendar_panel = calendar_panel
        calendar_panel.setObjectName("calendarPanel")
        calendar_layout = QVBoxLayout(calendar_panel)
        calendar_layout.setContentsMargins(12, 12, 12, 12)
        calendar_layout.setSpacing(8)

        # 연·월 이동은 가운데, 검색·[일정 추가]는 오른쪽. 좌우 칸 폭을 같게 해 가운데를 맞춘다.
        header_grid = QGridLayout()
        header_grid.setContentsMargins(0, 0, 0, 0)
        header_grid.setHorizontalSpacing(8)
        header_left = QHBoxLayout()
        header_left.setSpacing(8)
        nav = QHBoxLayout()
        nav.setSpacing(8)
        header = QHBoxLayout()
        header.setSpacing(8)
        header.addStretch(1)
        title_box = QVBoxLayout()
        title_box.setContentsMargins(0, 0, 0, 0)
        title_box.setSpacing(2)
        self.calendar_title = QLabel("")
        self.calendar_title.setObjectName("title")
        self.calendar_title.hide()  # 연·월은 아래 제목 버튼으로 표시 (누르면 연·월 선택)
        title_box.addWidget(self.calendar_title)
        header_left.addLayout(title_box)
        header_left.addStretch(1)
        nav.addWidget(self.prev_button)
        nav.addWidget(self.year_button)
        nav.addWidget(self.month_button)
        nav.addWidget(self.next_button)
        nav.addSpacing(4)
        nav.addWidget(self.today_button)
        search_wrap = QHBoxLayout()
        search_wrap.setContentsMargins(0, 0, 0, 0)
        search_wrap.setSpacing(6)
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("일정 검색 (Enter)")
        # 창이 좁으면 줄어들고(최소 120), 넓으면 240까지 늘어난다 (고정 폭이면 좁을 때 옆 버튼과 겹침)
        self.search_input.setMinimumWidth(120)
        self.search_input.setMaximumWidth(240)
        self.search_input.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.search_input.setClearButtonEnabled(True)
        self.search_input.returnPressed.connect(self._run_search)
        search_wrap.addWidget(self.search_input)
        self.search_button = QPushButton("검색")
        self.search_button.setObjectName("topbarButton")  # 강조(초록)는 [일정 추가] 하나만
        self.search_button.clicked.connect(self._run_search)
        search_wrap.addWidget(self.search_button)
        header.addLayout(search_wrap)
        # 인쇄·꾸미기는 [기능] 메뉴로 옮겼다 (다른 코드가 참조하므로 버튼은 만들되 화면에는 두지 않는다)
        self.print_button = self._top_button("인쇄")
        self.print_button.clicked.connect(self._print_calendar_view)
        self.print_button.hide()
        self.decorate_button = self._top_button("꾸미기")
        self.decorate_button.clicked.connect(self._enter_sticker_edit_mode)
        self.decorate_button.hide()
        self.header_add_button = QPushButton("＋ 일정 추가")
        self.header_add_button.setObjectName("primary")
        self.header_add_button.setToolTip("선택한 날짜에 일정 등록")
        self.header_add_button.clicked.connect(lambda: self._open_add_for_day(self.selected_day))
        header.addWidget(self.header_add_button)
        self.decorate_done_button = self._top_button("완료")
        self.decorate_done_button.clicked.connect(self._complete_sticker_edit_mode)
        self.decorate_done_button.hide()
        header.addWidget(self.decorate_done_button)
        self.decorate_cancel_button = self._top_button("취소")
        self.decorate_cancel_button.clicked.connect(self._cancel_sticker_edit_mode)
        self.decorate_cancel_button.hide()
        header.addWidget(self.decorate_cancel_button)
        # 상단 띠 버튼(M, 30px)과 같은 높이로 맞춘다
        for _w in (self.prev_button, self.next_button, self.today_button, self.search_input, self.search_button,
                   self.header_add_button, self.decorate_done_button, self.decorate_cancel_button):
            _w.setFixedHeight(30)
        header_grid.addLayout(header_left, 0, 0)
        header_grid.addLayout(nav, 0, 1)
        header_grid.addLayout(header, 0, 2)
        header_grid.setColumnStretch(0, 1)
        header_grid.setColumnStretch(2, 1)
        calendar_layout.addLayout(header_grid)

        # 꾸미기 패널: 달력 위에 떠 있는 카드. 머리(끌기·제목·취소·완료) / 스티커 격자 / 선택한 스티커 조절
        self.sticker_toolbar = DraggableFrame()
        self.sticker_toolbar.main_window = self
        self.sticker_toolbar.setObjectName("stickerToolbar")
        self.sticker_toolbar.setFixedWidth(272)
        # 달력과 배경색이 같아 구분되지 않으므로 그림자를 둔다 (테두리는 강조색)
        from PySide6.QtWidgets import QGraphicsDropShadowEffect

        _panel_shadow = QGraphicsDropShadowEffect(self.sticker_toolbar)
        _panel_shadow.setBlurRadius(28)
        _panel_shadow.setOffset(0, 6)
        _panel_shadow.setColor(QColor(0, 0, 0, 70))
        self.sticker_toolbar.setGraphicsEffect(_panel_shadow)
        panel_layout = QVBoxLayout(self.sticker_toolbar)
        panel_layout.setContentsMargins(14, 10, 14, 14)
        panel_layout.setSpacing(10)

        head_row = QHBoxLayout()
        head_row.setSpacing(6)
        drag_handle = QLabel("≡")
        drag_handle.setObjectName("stickerDragHandle")
        drag_handle.setCursor(Qt.SizeAllCursor)
        drag_handle.setToolTip("끌어서 옮기기")
        head_row.addWidget(drag_handle)
        sticker_title = QLabel("꾸미기")
        sticker_title.setObjectName("stickerPanelTitle")
        head_row.addWidget(sticker_title)
        head_row.addStretch(1)
        self.sticker_cancel_button = QPushButton("취소")
        self.sticker_cancel_button.setObjectName("stickerSecondaryButton")
        self.sticker_cancel_button.setToolTip("꾸미기 전 상태로 되돌리고 닫기")
        self.sticker_cancel_button.clicked.connect(self._cancel_sticker_edit_mode)
        head_row.addWidget(self.sticker_cancel_button)
        self.sticker_done_button = QPushButton("완료")
        self.sticker_done_button.setObjectName("stickerPrimaryButton")
        self.sticker_done_button.setToolTip("붙인 스티커를 저장하고 닫기")
        self.sticker_done_button.clicked.connect(self._complete_sticker_edit_mode)
        head_row.addWidget(self.sticker_done_button)
        panel_layout.addLayout(head_row)

        stickers_head = QHBoxLayout()
        stickers_label = QLabel("스티커 — 누르면 달력에 붙습니다")
        stickers_label.setObjectName("stickerSectionLabel")
        stickers_head.addWidget(stickers_label)
        stickers_head.addStretch(1)
        self.sticker_library_button = QPushButton("더보기")
        self.sticker_library_button.setObjectName("stickerLinkButton")
        self.sticker_library_button.setToolTip("전체 스티커·즐겨찾기·내 스티커 관리")
        self.sticker_library_button.clicked.connect(self._open_sticker_library)
        stickers_head.addWidget(self.sticker_library_button)
        panel_layout.addLayout(stickers_head)

        self.sticker_palette_host = QWidget()
        self.sticker_palette_layout = QGridLayout(self.sticker_palette_host)
        self.sticker_palette_layout.setContentsMargins(0, 0, 0, 0)
        self.sticker_palette_layout.setHorizontalSpacing(6)
        self.sticker_palette_layout.setVerticalSpacing(6)
        self.sticker_palette_buttons: list[QToolButton] = []
        panel_layout.addWidget(self.sticker_palette_host)

        divider = QFrame()
        divider.setObjectName("stickerDivider")
        divider.setFixedHeight(1)
        panel_layout.addWidget(divider)

        selected_label = QLabel("선택한 스티커 — 달력에서 스티커를 눌러 고릅니다")
        selected_label.setObjectName("stickerSectionLabel")
        panel_layout.addWidget(selected_label)

        size_row = QHBoxLayout()
        size_row.setSpacing(8)
        scale_label = QLabel("크기")
        scale_label.setObjectName("stickerFieldLabel")
        scale_label.setFixedWidth(30)
        size_row.addWidget(scale_label)
        self.sticker_scale_slider = QSlider(Qt.Horizontal)
        self.sticker_scale_slider.setObjectName("stickerScaleSlider")
        self.sticker_scale_slider.setRange(60, 360)
        self.sticker_scale_slider.setValue(100)
        self.sticker_scale_slider.valueChanged.connect(self._on_sticker_scale_changed)
        size_row.addWidget(self.sticker_scale_slider, 1)
        panel_layout.addLayout(size_row)

        action_row = QHBoxLayout()
        action_row.setSpacing(6)
        rotate_label = QLabel("회전")
        rotate_label.setObjectName("stickerFieldLabel")
        rotate_label.setFixedWidth(30)
        action_row.addWidget(rotate_label)
        rotate_left = QPushButton("↺ 왼쪽")
        rotate_left.setObjectName("stickerSecondaryButton")
        rotate_left.clicked.connect(lambda: self._rotate_selected_sticker(-15))
        action_row.addWidget(rotate_left)
        rotate_right = QPushButton("↻ 오른쪽")
        rotate_right.setObjectName("stickerSecondaryButton")
        rotate_right.clicked.connect(lambda: self._rotate_selected_sticker(15))
        action_row.addWidget(rotate_right)
        action_row.addStretch(1)
        delete_button = QPushButton("삭제")
        delete_button.setObjectName("stickerDangerButton")
        delete_button.clicked.connect(self._delete_selected_sticker)
        action_row.addWidget(delete_button)
        panel_layout.addLayout(action_row)

        # 예전 닫기(×) 버튼은 [취소]·[완료] 로 대신한다 (다른 코드가 참조할 수 있어 숨긴 채 둔다)
        self.sticker_close_button = QPushButton()
        self.sticker_close_button.hide()

        self.sticker_toolbar.hide()
        self._rebuild_sticker_palette_buttons()

        self.calendar_grid_widget = QWidget()
        self.calendar_grid_widget.setObjectName("calendarGridWidget")
        self.calendar_grid_widget.setAttribute(Qt.WA_StyledBackground, True)
        self.calendar_grid_widget.setStyleSheet("QWidget#calendarGridWidget { background: transparent; }")
        self.calendar_grid_widget.installEventFilter(self)
        self.calendar_grid = QGridLayout(self.calendar_grid_widget)
        self.calendar_grid.setContentsMargins(0, 0, 0, 0)
        self.calendar_grid.setHorizontalSpacing(0)
        self.calendar_grid.setVerticalSpacing(0)
        self.weekday_labels: list[QLabel] = []
        for col, text in enumerate(["일", "월", "화", "수", "목", "금", "토"]):
            label = QLabel(text)
            label.setAlignment(Qt.AlignCenter)
            label.installEventFilter(self)
            self.weekday_labels.append(label)
            self.calendar_grid.addWidget(label, 0, col)
            self.calendar_grid.setColumnStretch(col, 1)
        self.calendar_grid.setRowMinimumHeight(0, 28)
        for row in range(6):
            self.calendar_grid.setRowStretch(row + 1, 1)
            for col in range(7):
                cell = DayCell(self, self._select_day_by_date, self._open_add_for_day, self._move_calendar_entry)
                cell.installEventFilter(self)
                self.day_cells.append(cell)
                self.calendar_grid.addWidget(cell, row + 1, col)
        self.sticker_overlay = QWidget(self.calendar_grid_widget)
        self.sticker_overlay.setObjectName("stickerOverlay")
        self.sticker_overlay.setAttribute(Qt.WA_StyledBackground, True)
        self.sticker_overlay.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.sticker_overlay.setStyleSheet("QWidget#stickerOverlay { background: transparent; }")
        self.sticker_toolbar.setParent(self.root_widget)
        self.sticker_toolbar.setAttribute(Qt.WA_StyledBackground, True)
        self.sticker_toolbar.setStyleSheet(
            "background: #FFF6CC;"
            "border: 1px solid #E6D79A;"
            "border-radius: 10px;"
        )
        self.sticker_toolbar.hide()
        self.sticker_overlay.raise_()
        calendar_layout.addWidget(self.calendar_grid_widget, 1)

        self.sidebar_panel = QFrame()
        self.sidebar_panel.setObjectName("sidebarPanel")
        self.sidebar_panel.setMinimumWidth(341)
        self.sidebar_panel.setMaximumWidth(700)
        self.sidebar_panel.installEventFilter(self)
        sidebar_layout = QVBoxLayout(self.sidebar_panel)
        sidebar_layout.setContentsMargins(12, 12, 12, 12)
        sidebar_layout.setSpacing(10)

        info_card = QFrame()
        self.info_card = info_card
        info_card.setObjectName("panel")
        info_card.setFixedHeight(38)
        info_layout = QHBoxLayout(info_card)
        info_layout.setContentsMargins(10, 4, 10, 4)
        info_layout.setSpacing(6)
        self.info_title = QLabel("")
        info_layout.addWidget(self.info_title, 1)
        self.info_export_button = QPushButton("엑셀저장")
        self.info_export_button.setObjectName("topbarButton")
        self.info_export_button.setFixedHeight(30)
        self.info_export_button.clicked.connect(self._export_search_results_to_excel)
        self.info_export_button.hide()
        info_layout.addWidget(self.info_export_button)
        self.info_add_button = QPushButton("일정 추가")
        self.info_add_button.setObjectName("primary")
        self.info_add_button.setFixedHeight(30)
        self.info_add_button.clicked.connect(self._handle_add_button)
        info_layout.addWidget(self.info_add_button)
        self.info_group_button = QPushButton("그룹")
        self.info_group_button.setObjectName("topbarButton")
        self.info_group_button.setFixedHeight(30)
        self.info_group_button.setToolTip("플로팅 메모 그룹 관리")
        self.info_group_button.clicked.connect(self._handle_group_button)
        self.info_group_button.hide()
        info_layout.addWidget(self.info_group_button)


        sidebar_layout.addWidget(info_card)

        self.sidebar_scroll = QScrollArea()
        self.sidebar_scroll.setWidgetResizable(True)
        self.sidebar_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.sidebar_scroll.setFrameShape(QFrame.NoFrame)
        self.sidebar_scroll.setAttribute(Qt.WA_StyledBackground, True)
        self.sidebar_content = QWidget()
        self.sidebar_content.setAttribute(Qt.WA_StyledBackground, True)
        self.sidebar_layout = QVBoxLayout(self.sidebar_content)
        self.sidebar_layout.setContentsMargins(0, 0, 0, 0)
        self.sidebar_layout.setSpacing(8)
        self.sidebar_layout.addStretch(1)
        self.sidebar_scroll.setWidget(self.sidebar_content)
        sidebar_layout.addWidget(self.sidebar_scroll, 1)

        self.sidebar_expand_edge_btn = QPushButton()
        self.sidebar_expand_edge_btn.hide()

        self.body_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.body_splitter.setObjectName("bodySplitter")
        self.body_splitter.setHandleWidth(1)
        self.body_splitter.setChildrenCollapsible(False)
        from taskcalendar.ui_common import make_collapsed_strip, make_gutter

        self.sidebar_container = QWidget()
        sidebar_container_layout = QHBoxLayout(self.sidebar_container)
        sidebar_container_layout.setContentsMargins(0, 0, 0, 0)
        sidebar_container_layout.setSpacing(0)
        self.sidebar_gutter = make_gutter(self.palette, "▶", "사이드바 접기 (Ctrl+B)", self._toggle_sidebar)
        sidebar_container_layout.addWidget(self.sidebar_gutter)
        sidebar_container_layout.addWidget(self.sidebar_panel, 1)
        # 컨테이너도 사이드바 패널의 최소·최대 폭(+접기 기둥)을 따라야 끌어서 넓힐 때 빈 회색 틈이 생기지 않는다
        _gutter_w = self.sidebar_gutter.width() or 11
        self.sidebar_container.setMinimumWidth(self.sidebar_panel.minimumWidth() + _gutter_w)
        self.sidebar_container.setMaximumWidth(self.sidebar_panel.maximumWidth() + _gutter_w)
        self.sidebar_collapsed_strip = make_collapsed_strip(
            self.palette, "◀", "클릭하여 사이드바 펼치기 (Ctrl+B)", self._toggle_sidebar
        )
        self.sidebar_collapsed_strip.hide()

        self.body_splitter.addWidget(calendar_panel)
        self.body_splitter.addWidget(self.sidebar_container)
        self.body_splitter.setStretchFactor(0, 1)
        self.body_splitter.setStretchFactor(1, 0)
        self.body_splitter.splitterMoved.connect(self._on_sidebar_splitter_moved)

        handle = self.body_splitter.handle(1)
        if handle:
            handle.setCursor(Qt.CursorShape.SplitHCursor)
            handle.setToolTip("사이드바 크기 조절 (더블클릭 시 [메모] 버튼 정렬로 초기화)")
            handle.installEventFilter(self)

        body.addWidget(self.body_splitter, 1)
        body.addWidget(self.sidebar_collapsed_strip)
        self.memo_page = self._build_memo_page()
        self.page_stack.addWidget(self.memo_page)
        self._pages["memo"] = self.memo_page
        self._sync_sticker_overlay()
        self._apply_clickable_cursor()

        from PySide6.QtGui import QKeySequence, QShortcut
        # 캘린더 탭 전용 단축키 (문서·업무 탭의 에디터 단축키와 겹치지 않게 캘린더 화면에만 건다)
        self.shortcut_sidebar = QShortcut(QKeySequence("Ctrl+B"), self.calendar_page)
        self.shortcut_sidebar.setContext(Qt.WidgetWithChildrenShortcut)
        self.shortcut_sidebar.activated.connect(self._toggle_sidebar)
        self.shortcut_topbar = QShortcut(QKeySequence("Ctrl+T"), self.calendar_page)
        self.shortcut_topbar.setContext(Qt.WidgetWithChildrenShortcut)
        self.shortcut_topbar.activated.connect(self._toggle_topbar)

        self._apply_sidebar_visibility(self._sidebar_visible, save=False)
        self._apply_topbar_visibility(self._topbar_visible, save=False)

        # Silent auto-vacuum if fragmentation threshold is met.
        # Must run on the GUI thread: the repository's SQLite connection is created here,
        # and using it from another thread raises "SQLite objects created in a thread
        # can only be used in that same thread" (which silently aborted the vacuum).
        QTimer.singleShot(3000, self.repository.maybe_auto_vacuum)

    def _apply_clickable_cursor(self, root: QWidget | None = None) -> None:
        target = root or self
        for button in target.findChildren(QAbstractButton):
            button.setCursor(Qt.PointingHandCursor)

    def _apply_tooltip_palette(self) -> None:
        palette = QToolTip.palette()
        is_dark = getattr(self, "theme_name", "") == "dark" or self.palette.get("bg", "").lower() in ("#0a0c10", "#171b22")
        tip_bg = "#1E293B" if is_dark else "#FFFFFF"
        tip_fg = "#F8FAFC" if is_dark else "#0F172A"
        tip_border = "#475569" if is_dark else "#CBD5E1"
        bg_col = QColor(tip_bg)
        text_col = QColor(tip_fg)
        for group in (QPalette.Active, QPalette.Inactive, QPalette.Disabled):
            palette.setColor(group, QPalette.ToolTipBase, bg_col)
            palette.setColor(group, QPalette.ToolTipText, text_col)
            palette.setColor(group, QPalette.Window, bg_col)
            palette.setColor(group, QPalette.WindowText, text_col)
        QToolTip.setPalette(palette)
        app = QApplication.instance()
        if app:
            app.setStyleSheet(
                f"QToolTip {{ "
                f"background-color: {tip_bg}; "
                f"color: {tip_fg}; "
                f"border: 1px solid {tip_border}; "
                f"border-radius: 6px; "
                f"padding: 6px 10px; "
                f"font-family: {font_family_css()}; "
                f"font-size: 12px; "
                f"font-weight: 500; "
                f"}}"
            )

    def _setup_sticker_nudge_shortcuts(self) -> None:
        bindings = [
            ("Left", -1, 0),
            ("Right", 1, 0),
            ("Up", 0, -1),
            ("Down", 0, 1),
        ]
        for key, dx, dy in bindings:
            shortcut = QShortcut(QKeySequence(key), getattr(self, "calendar_page", self))
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(lambda dx=dx, dy=dy: self._nudge_selected_sticker(dx, dy))
            self._sticker_nudge_shortcuts.append(shortcut)

    def _setup_calendar_navigation_shortcuts(self) -> None:
        bindings = [
            ("Left", lambda: self._change_month(-1)),
            ("Right", lambda: self._change_month(1)),
            ("Ctrl+Up", lambda: self._change_year(1)),
            ("Ctrl+Down", lambda: self._change_year(-1)),
            ("PageUp", lambda: self._change_month(-1)),
            ("PageDown", lambda: self._change_month(1)),
        ]
        for key, callback in bindings:
            shortcut = QShortcut(QKeySequence(key), getattr(self, "calendar_page", self))
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(lambda cb=callback: self._handle_calendar_navigation(cb))
            self._calendar_nav_shortcuts.append(shortcut)

    def _handle_calendar_navigation(self, callback) -> None:
        if getattr(self, "_current_page", "calendar") != "calendar":
            return
        if self._sticker_edit_mode and self._selected_sticker_id:
            return
        focus_widget = QApplication.focusWidget()
        if isinstance(focus_widget, (QLineEdit, QTextEdit, QPlainTextEdit, QComboBox, QAbstractSpinBox, QDateEdit, QDateTimeEdit, QAbstractItemView)):
            return
        if callable(callback):
            callback()

    def _handle_calendar_navigation_key(self, event) -> bool:
        if not self.isActiveWindow():
            return False
        if getattr(self, "_current_page", "calendar") != "calendar":
            return False
        if self._sticker_edit_mode and self._selected_sticker_id:
            return False
        focus_widget = QApplication.focusWidget()
        if isinstance(focus_widget, (QLineEdit, QTextEdit, QPlainTextEdit, QComboBox, QAbstractSpinBox, QDateEdit, QDateTimeEdit, QAbstractItemView)):
            return False
        if event.modifiers() == Qt.KeyboardModifier.ControlModifier:
            if event.key() == Qt.Key_Up:
                self._change_year(1)
                return True
            if event.key() == Qt.Key_Down:
                self._change_year(-1)
                return True
        elif event.modifiers() == Qt.KeyboardModifier.NoModifier:
            if event.key() == Qt.Key_Left:
                self._change_month(-1)
                return True
            if event.key() == Qt.Key_Right:
                self._change_month(1)
                return True
            if event.key() == Qt.Key_Up:
                self._select_day_by_date(self.selected_day - timedelta(days=7))
                return True
            if event.key() == Qt.Key_Down:
                self._select_day_by_date(self.selected_day + timedelta(days=7))
                return True
            if event.key() == Qt.Key_PageUp:
                self._change_month(-1)
                return True
            if event.key() == Qt.Key_PageDown:
                self._change_month(1)
                return True
        return False

    def _top_button(self, text: str, width: int | None = None) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName("topbarButton")
        if width is not None:
            button.setFixedWidth(width)
        return button

    def _set_topmost_native(self, topmost: bool) -> None:
        try:
            hwnd = int(self.winId())
            user32 = ctypes.windll.user32
            user32.SetWindowPos.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint,
            ]
            HWND_TOPMOST = ctypes.c_void_p(-1)
            HWND_NOTOPMOST = ctypes.c_void_p(-2)
            SWP_NOMOVE = 0x0002
            SWP_NOSIZE = 0x0001
            SWP_NOACTIVATE = 0x0010
            user32.SetWindowPos(
                ctypes.c_void_p(hwnd),
                HWND_TOPMOST if topmost else HWND_NOTOPMOST,
                0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )
        except Exception:
            pass

    def _update_pin_btn(self) -> None:
        btn = getattr(self, "_pin_btn", None)
        if btn is None:
            return
        if getattr(self, "_always_on_top", False):
            btn.setIcon(QIcon(str(asset_path("pin_active.svg"))))
            btn.setToolTip("항상 위에 고정 해제")
        else:
            btn.setIcon(QIcon(str(asset_path("pin_inactive.svg"))))
            btn.setToolTip("항상 위에 고정")

    def _on_pin_toggled(self, checked: bool) -> None:
        self._always_on_top = bool(checked)
        self._set_topmost_native(self._always_on_top)
        self._update_pin_btn()
        self._persist_window_prefs()

    def _on_window_opacity_changed(self, value: int) -> None:
        self._window_opacity_pct = max(30, min(100, int(value)))
        self._apply_window_opacity(self._window_opacity_pct)
        if hasattr(self, "_opacity_val_label"):
            self._opacity_val_label.setText(f"{self._window_opacity_pct}%")
        self._persist_window_prefs()

    def _apply_window_opacity(self, percent: int) -> None:
        try:
            self.setWindowOpacity(max(0.3, min(1.0, percent / 100.0)))
        except Exception:
            pass

    def _persist_window_prefs(self) -> None:
        try:
            self.repository.set_setting("window_opacity", str(int(getattr(self, "_window_opacity_pct", 100))))
            self.repository.set_setting("always_on_top", "1" if getattr(self, "_always_on_top", False) else "0")
            self.repository.save()
        except Exception:
            pass

    def _apply_window_controls_visibility(self, visible: bool, save: bool = False) -> None:
        self._window_controls_visible = bool(visible)
        if hasattr(self, "_window_controls"):
            self._window_controls.setVisible(self._window_controls_visible)
            if hasattr(self, "_opacity_controls"):
                self._opacity_controls.setVisible(self._window_controls_visible)
        if save:
            try:
                self.repository.set_setting("topbar_window_controls", "1" if self._window_controls_visible else "0")
            except Exception:
                pass

    def _apply_window_prefs(self) -> None:
        if hasattr(self, "_opacity_slider"):
            self._opacity_slider.blockSignals(True)
            self._opacity_slider.setValue(int(getattr(self, "_window_opacity_pct", 100)))
            self._opacity_slider.blockSignals(False)
        if hasattr(self, "_opacity_val_label"):
            self._opacity_val_label.setText(f"{int(getattr(self, '_window_opacity_pct', 100))}%")
        if hasattr(self, "_pin_btn"):
            self._pin_btn.setChecked(bool(getattr(self, "_always_on_top", False)))
        self._apply_window_opacity(int(getattr(self, "_window_opacity_pct", 100)))
        self._set_topmost_native(bool(getattr(self, "_always_on_top", False)))
        self._update_pin_btn()
        if hasattr(self, "_window_controls"):
            self._window_controls.setVisible(bool(getattr(self, "_window_controls_visible", True)))
        if hasattr(self, "_opacity_controls"):
            self._opacity_controls.setVisible(bool(getattr(self, "_window_controls_visible", True)))

    def _setup_tray_icon(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = QSystemTrayIcon(self)
        tray.setIcon(app_icon())
        tray.setToolTip("캘린더")
        menu = QMenu(self)
        style_menu(menu, self.palette)
        open_action = menu.addAction("열기 / 숨기기")
        open_action.triggered.connect(self._toggle_window_visibility)
        menu.addSeparator()
        add_action = menu.addAction("새 일정 추가")
        add_action.triggered.connect(self._open_add_from_tray)
        add_memo_action = menu.addAction("새 메모 추가")
        add_memo_action.triggered.connect(self._open_add_memo_from_tray)
        add_doc_action = menu.addAction("새 문서 추가")
        add_doc_action.triggered.connect(self._open_add_doc_from_tray)
        add_work_action = menu.addAction("새 업무 추가")
        add_work_action.triggered.connect(self._open_add_work_from_tray)
        memo_open_action = menu.addAction("메모 열기")
        memo_open_action.triggered.connect(self._open_memo_from_tray)
        doc_open_action = menu.addAction("문서 관리 열기")
        doc_open_action.triggered.connect(self._open_document_from_tray)
        work_open_action = menu.addAction("업무 관리 열기")
        work_open_action.triggered.connect(self._open_work_from_tray)
        menu.addSeparator()
        self.act_desktop_widget = menu.addAction("바탕화면 달력 위젯")
        self.act_desktop_widget.setCheckable(True)
        self.act_desktop_widget.setChecked(self.repository.get_setting("desktop_widget_enabled", "0") == "1")
        self.act_desktop_widget.triggered.connect(lambda: self._toggle_desktop_widget())
        menu.addSeparator()
        settings_action = menu.addAction("환경설정")
        settings_action.triggered.connect(self._open_settings_from_tray)
        menu.addSeparator()
        quit_action = menu.addAction("종료")
        quit_action.triggered.connect(self._quit_from_tray)
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self.tray_icon = tray

    def _quit_from_tray(self) -> None:
        self._force_exit = True
        self._on_app_about_to_quit()
        self.close()
        app_inst = QApplication.instance()
        if app_inst:
            app_inst.quit()

    def _open_settings_from_tray(self) -> None:
        self._show_from_tray()
        self._open_settings("general")

    def _open_add_from_tray(self) -> None:
        self._show_from_tray()
        self._edit_entry(EntryType.SCHEDULE, None)

    def _open_add_memo_from_tray(self) -> None:
        self._edit_entry(EntryType.MEMO, None)

    def _open_add_doc_from_tray(self) -> None:
        """트레이에서 새 문서 등록 창 열기"""
        self._show_from_tray()
        self._edit_entry(EntryType.TASK, None)

    def _open_add_work_from_tray(self) -> None:
        """트레이에서 새 업무 등록 창 열기"""
        self._show_from_tray()
        self._open_work_manager()
        dlg = getattr(self, "_work_manager_dialog", None)
        if dlg is not None:
            QTimer.singleShot(200, dlg._on_add_new_sheet)

    def _open_memo_from_tray(self) -> None:
        """트레이에서 메모 화면으로 바로 이동"""
        self._show_from_tray()
        self.switch_to_window("memo")

    def _open_document_from_tray(self) -> None:
        """트레이에서 문서 관리 창 열기"""
        self._show_from_tray()
        self._open_task_manager()

    def _open_work_from_tray(self) -> None:
        """트레이에서 업무 관리 창 열기"""
        self._show_from_tray()
        self._open_work_manager()

    def _setup_alert_timer(self) -> None:
        timer = QTimer(self)
        timer.setInterval(1000)
        timer.timeout.connect(self._poll_alerts)
        self._alert_timer = timer
        # Initial pass shortly after startup so immediate-due items are caught.
        QTimer.singleShot(500, self._poll_alerts)
        timer.start()

    def _poll_alerts(self) -> None:
        now = datetime.now()
        check_from = self._last_alert_check
        self._last_alert_check = now

        self._poll_alarms(check_from, now)
        self._poll_reply_deadlines(now)

        keep_after = now - timedelta(days=2)
        self._shown_alert_keys = {k: v for k, v in self._shown_alert_keys.items() if v >= keep_after}
        targets = sorted({now.date(), (now + timedelta(days=1)).date()})
        for target_day in targets:
            for entry in self.repository.list_entries_for_day(target_day):
                if entry.entry_type == EntryType.MEMO:
                    continue
                if entry.alert_type != AlertType.POPUP:
                    continue
                if self._is_entry_completed_on_day(entry, target_day):
                    continue
                due_at = self._alert_due_datetime(entry, target_day)
                if due_at is None:
                    continue
                key = f"{entry.source_entry_id or entry.entry_id}:{target_day.isoformat()}:{entry.alert_offset}"
                if key in self._shown_alert_keys:
                    continue
                if check_from < due_at <= now:
                    self._shown_alert_keys[key] = now
                    self._show_alert(entry, target_day)

    def _poll_reply_deadlines(self, now: datetime) -> None:
        """문서 회신기한 알림. PC 가 꺼져 있어 놓친 알림도 다음 확인 때 함께 뜬다."""
        from taskcalendar import doc_reply

        # 알림 타이머는 1초마다 돌지만 회신기한은 30초에 한 번만 확인한다.
        last_check = getattr(self, "_last_reply_deadline_check", None)
        if last_check is not None and (now - last_check).total_seconds() < 30:
            return
        self._last_reply_deadline_check = now
        try:
            pending = doc_reply.collect_pending_alerts(self.repository, now)
        except Exception:
            logger.exception("reply deadline alert check failed")
            return
        if not pending:
            return
        if len(pending) > 3:
            # 여러 건이 밀려 있으면 한 번에 모아서 보여 준다.
            names = ", ".join(doc.title for doc, _ in pending[:3])
            self._show_text_alert(f"회신기한 알림 {len(pending)}건", f"{names} 외 {len(pending) - 3}건 · 문서 관리에서 확인하세요")
            return
        for doc, kind in pending:
            title, detail = doc_reply.alert_message(doc, kind)
            self._show_text_alert(title, detail)

    def _show_text_alert(self, title: str, detail: str) -> None:
        box = AlertToast(self.palette, title, detail)
        box.closed.connect(self._on_alert_box_closed)
        self._active_alert_boxes.append(box)
        box.show()
        self._reposition_alert_boxes()
        box.raise_()

    @staticmethod
    def _alert_due_datetime(entry: CalendarEntry, target_day: date) -> datetime | None:
        if entry.all_day or not entry.start_time:
            start_at = datetime.combine(target_day, datetime.min.time())
        else:
            try:
                hour, minute = (int(part) for part in entry.start_time.split(":", 1))
            except ValueError:
                return None
            start_at = datetime(target_day.year, target_day.month, target_day.day, hour, minute)
        offset_map = {
            "at_start": timedelta(),
            "30m": timedelta(minutes=30),
            "1h": timedelta(hours=1),
            "1d": timedelta(days=1),
        }
        return start_at - offset_map.get(entry.alert_offset, timedelta())

    def _show_alert(self, entry: CalendarEntry, target_day: date) -> None:
        detail = target_day.strftime("%Y.%m.%d")
        if entry.start_time:
            detail = f"{detail} {entry.start_time}"
        box = AlertToast(
            self.palette,
            f"일정 알림: {entry.title}",
            detail,
        )
        box.closed.connect(self._on_alert_box_closed)
        self._active_alert_boxes.append(box)
        box.show()
        self._reposition_alert_boxes()
        box.raise_()

    def _poll_alarms(self, check_from: datetime, now: datetime) -> None:
        targets = []
        d = check_from.date()
        while d <= now.date():
            targets.append(d)
            d += timedelta(days=1)

        try:
            alarms = self.repository.list_alarms()
        except Exception:
            return

        for alarm in alarms:
            if not alarm.enabled:
                continue

            for target_day in targets:
                trigger_dts = self._get_alarm_trigger_on_date(alarm, target_day)
                for trigger_dt in trigger_dts:
                    if check_from < trigger_dt <= now:
                        offset_map = {
                            "at_start": timedelta(),
                            "5m": timedelta(minutes=5),
                            "10m": timedelta(minutes=10),
                            "30m": timedelta(minutes=30),
                            "1h": timedelta(hours=1),
                        }
                        offset_delta = offset_map.get(alarm.alert_offset, timedelta())
                        occurrence_time = (trigger_dt + offset_delta).strftime("%H:%M")
                        
                        self._show_alarm_toast(alarm, target_day, occurrence_time)
                        
                        if not alarm.start_date and not alarm.repeat_days:
                            next_trig = calculate_next_alarm_trigger(alarm, now)
                            if next_trig is None:
                                alarm.enabled = False
                                self.repository.upsert_alarm(alarm)

    def _get_alarm_trigger_on_date(self, alarm: Alarm, d: date) -> list[datetime]:
        def parse_time(time_str: str) -> datetime_time | None:
            try:
                h, m = map(int, time_str.split(":"))
                return datetime_time(h, m)
            except Exception:
                return None

        def get_occurrence_times() -> list[datetime_time]:
            st = parse_time(alarm.alarm_time)
            if not st:
                return []
            if not alarm.hourly_repeat:
                return [st]
            et = parse_time(alarm.hourly_end_time)
            if not et:
                return [st]
            
            occurrences = []
            curr_dt = datetime.combine(date.today(), st)
            end_dt = datetime.combine(date.today(), et)
            interval_min = alarm.interval_minutes if alarm.interval_minutes > 0 else max(1, alarm.hourly_interval) * 60
            interval_min = max(1, interval_min)
            while curr_dt <= end_dt:
                occurrences.append(curr_dt.time())
                curr_dt += timedelta(minutes=interval_min)
            return occurrences

        occurrence_times = get_occurrence_times()
        if not occurrence_times:
            return []

        offset_map = {
            "at_start": timedelta(),
            "5m": timedelta(minutes=5),
            "10m": timedelta(minutes=10),
            "30m": timedelta(minutes=30),
            "1h": timedelta(hours=1),
        }
        offset_delta = offset_map.get(alarm.alert_offset, timedelta())

        if getattr(alarm, "exclude_holidays", False) and self._holiday_name_for_day(d):
            return []

        if not alarm.start_date and not alarm.repeat_days:
            created_at = alarm.created_at or datetime.now()
            today_date = created_at.date()
            tomorrow_date = today_date + timedelta(days=1)
            
            if d not in (today_date, tomorrow_date):
                return []
                
            triggers = []
            for t in occurrence_times:
                alarm_dt = datetime.combine(d, t)
                trigger_dt = alarm_dt - offset_delta
                if created_at < trigger_dt <= created_at + timedelta(days=1):
                    triggers.append(trigger_dt)
            return triggers

        if alarm.start_date and d < alarm.start_date:
            return []
        if alarm.end_date and d > alarm.end_date:
            return []

        if alarm.repeat_days:
            py_weekday = d.weekday()
            alarm_weekday = (py_weekday + 1) % 7
            if alarm_weekday not in alarm.repeat_days:
                return []

        triggers = []
        for t in occurrence_times:
            alarm_dt = datetime.combine(d, t)
            trigger_dt = alarm_dt - offset_delta
            triggers.append(trigger_dt)
        return triggers

    def _show_alarm_toast(self, alarm: Alarm, target_day: date, trigger_time: str) -> None:
        detail = target_day.strftime("%Y.%m.%d")
        if trigger_time:
            detail = f"{detail} {trigger_time}"
        box = AlertToast(
            self.palette,
            f"알람: {alarm.title}",
            detail,
        )
        box.closed.connect(self._on_alert_box_closed)
        self._active_alert_boxes.append(box)
        box.show()
        self._reposition_alert_boxes()
        box.raise_()

    def _open_alarm_settings(self) -> None:
        dialog = AlarmManagerDialog(self, self.repository)
        dialog.exec()

    def _open_date_calculator(self) -> None:
        from taskcalendar.date_calculator_dialog import DateCalculatorDialog
        dialog = DateCalculatorDialog(
            parent=self,
            holidays_fixed=self._holidays_fixed,
            holidays_yearly=self._holidays_yearly,
        )
        dialog.register_schedule_requested.connect(self._on_register_schedule_from_calc)
        dialog.exec()

    def _on_register_schedule_from_calc(self, data: dict) -> None:
        start_d = data.get("start_date") or date.today()
        end_d = data.get("end_date") or start_d
        title = data.get("title", "새 일정")
        desc = data.get("description", "")
        all_day = data.get("all_day", True)
        start_t = data.get("start_time", "09:00")
        end_t = data.get("end_time", "18:00")

        self.selected_day = start_d
        new_entry = CalendarEntry(
            entry_type=EntryType.SCHEDULE,
            title=title,
            description=desc,
            day=start_d,
            start_date=start_d,
            end_date=end_d,
            start_time=start_t,
            end_time=end_t,
            all_day=all_day,
            alert_type=AlertType.NONE,
            alert_offset="",
            icon_type="",
        )
        self._edit_entry(EntryType.SCHEDULE, new_entry)

    def _on_alert_box_closed(self, box: AlertToast) -> None:
        if box in self._active_alert_boxes:
            self._active_alert_boxes.remove(box)
        self._reposition_alert_boxes()

    def _reposition_alert_boxes(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        gap = 8
        offset = 0
        for box in reversed(self._active_alert_boxes):
            if not box.isVisible():
                continue
            size = box.frameGeometry().size()
            width = max(size.width(), ALERT_BOX_WIDTH)
            height = max(size.height(), ALERT_BOX_HEIGHT)
            x = area.x() + area.width() - width
            y = area.y() + area.height() - height - offset
            box.setGeometry(x, y, width, height)
            offset += height + gap

    def _setup_global_hotkey(self) -> None:
        cal_fallback = "Ctrl+Alt+S"
        memo_fallback = "Ctrl+Alt+M"
        default_cal = default_shortcut()
        default_memo = default_memo_shortcut()

        migrated_v2 = self.repository.get_setting("hotkey_migrated_v2", "0") == "1"

        stored_cal = self.repository.get_setting("toggle_shortcut", "").strip()
        stored_cal_norm = normalize_shortcut(stored_cal) if stored_cal else ""

        stored_memo = self.repository.get_setting("memo_toggle_shortcut", "").strip()
        stored_memo_norm = normalize_shortcut(stored_memo) if stored_memo else ""

        legacy_cal_defaults = {normalize_shortcut(cal_fallback), "CTRL+SHIFT+C", "CTRL+ALT+S", ""}
        legacy_memo_defaults = {normalize_shortcut(memo_fallback), "CTRL+SHIFT+M", "CTRL+ALT+M", ""}

        # If not yet migrated to F3/F4 and user is on legacy defaults:
        if not migrated_v2 and stored_cal_norm in legacy_cal_defaults:
            cal_candidates = [default_cal, cal_fallback]
        elif stored_cal_norm:
            cal_candidates = [stored_cal_norm, default_cal, cal_fallback]
        else:
            cal_candidates = [default_cal, cal_fallback]

        applied_cal: str | None = None
        try:
            self.hotkey_manager = QtGlobalHotkeyManager(cal_fallback, self._toggle_window_visibility, hotkey_id=HOTKEY_ID)
            for candidate in cal_candidates:
                if self.hotkey_manager.update_shortcut(candidate):
                    applied_cal = candidate
                    break
            if applied_cal is None:
                applied_cal = normalize_shortcut(cal_fallback)

            if stored_cal != applied_cal:
                self.repository.set_setting("toggle_shortcut", applied_cal)
        except Exception:  # pragma: no cover
            logger.exception("failed to initialize global hotkey")
            self.hotkey_manager = None
            applied_cal = default_cal

        # Determine memo candidates (must not duplicate applied_cal)
        if not migrated_v2 and stored_memo_norm in legacy_memo_defaults:
            raw_memo_candidates = [default_memo, memo_fallback]
        elif stored_memo_norm:
            raw_memo_candidates = [stored_memo_norm, default_memo, memo_fallback]
        else:
            raw_memo_candidates = [default_memo, memo_fallback]

        norm_applied_cal = normalize_shortcut(applied_cal) if applied_cal else ""
        memo_candidates = [
            c for c in raw_memo_candidates
            if normalize_shortcut(c) != norm_applied_cal
        ]
        if not memo_candidates:
            memo_candidates = [memo_fallback]

        applied_memo: str | None = None
        try:
            self.memo_hotkey_manager = QtGlobalHotkeyManager(memo_fallback, self._toggle_memos_visibility, hotkey_id=HOTKEY_MEMO_ID)
            for candidate in memo_candidates:
                if self.memo_hotkey_manager.update_shortcut(candidate):
                    applied_memo = candidate
                    break
            if applied_memo is None:
                applied_memo = normalize_shortcut(memo_fallback)

            if stored_memo != applied_memo:
                self.repository.set_setting("memo_toggle_shortcut", applied_memo)
        except Exception:
            logger.exception("failed to initialize memo global hotkey")
            self.memo_hotkey_manager = None

        # Determine doc candidates (must not duplicate cal or memo)
        doc_fallback = "Ctrl+Alt+D"
        default_doc = default_doc_shortcut()
        stored_doc = self.repository.get_setting("doc_toggle_shortcut", "").strip()
        stored_doc_norm = normalize_shortcut(stored_doc) if stored_doc else ""

        if stored_doc_norm:
            raw_doc_candidates = [stored_doc_norm, default_doc, doc_fallback]
        else:
            raw_doc_candidates = [default_doc, doc_fallback]

        used_hotkeys = {norm_applied_cal, normalize_shortcut(applied_memo or "")}
        doc_candidates = [
            c for c in raw_doc_candidates
            if normalize_shortcut(c) not in used_hotkeys
        ]
        if not doc_candidates:
            doc_candidates = [doc_fallback]

        applied_doc: str | None = None
        try:
            self.doc_hotkey_manager = QtGlobalHotkeyManager(doc_fallback, self._toggle_task_manager, hotkey_id=HOTKEY_DOC_ID)
            for candidate in doc_candidates:
                if self.doc_hotkey_manager.update_shortcut(candidate):
                    applied_doc = candidate
                    break
            if applied_doc is None:
                applied_doc = normalize_shortcut(doc_fallback)

            if stored_doc != applied_doc:
                self.repository.set_setting("doc_toggle_shortcut", applied_doc)
        except Exception:
            logger.exception("failed to initialize doc global hotkey")
            self.doc_hotkey_manager = None

        # Determine work candidates (must not duplicate cal, memo, or doc)
        work_fallback = "Ctrl+Alt+W"
        default_work = default_work_shortcut()
        stored_work = self.repository.get_setting("work_toggle_shortcut", "").strip()
        stored_work_norm = normalize_shortcut(stored_work) if stored_work else ""

        if stored_work_norm:
            raw_work_candidates = [stored_work_norm, default_work, work_fallback]
        else:
            raw_work_candidates = [default_work, work_fallback]

        used_hotkeys.add(normalize_shortcut(applied_doc or ""))
        work_candidates = [
            c for c in raw_work_candidates
            if normalize_shortcut(c) not in used_hotkeys
        ]
        if not work_candidates:
            work_candidates = [work_fallback]

        applied_work: str | None = None
        try:
            self.work_hotkey_manager = QtGlobalHotkeyManager(work_fallback, self._toggle_work_manager, hotkey_id=HOTKEY_WORK_ID)
            for candidate in work_candidates:
                if self.work_hotkey_manager.update_shortcut(candidate):
                    applied_work = candidate
                    break
            if applied_work is None:
                applied_work = normalize_shortcut(work_fallback)

            if stored_work != applied_work:
                self.repository.set_setting("work_toggle_shortcut", applied_work)
        except Exception:
            logger.exception("failed to initialize work global hotkey")
            self.work_hotkey_manager = None

        if not migrated_v2:
            self.repository.set_setting("hotkey_migrated_v2", "1")
        self.repository.save()

    def _is_window_in_foreground(self, win: QWidget) -> bool:
        if win is None or not win.isVisible() or win.isMinimized():
            return False
        if win.isActiveWindow():
            return True
        try:
            fg_hwnd = ctypes.windll.user32.GetForegroundWindow()
            if fg_hwnd and int(fg_hwnd) == int(win.winId()):
                return True
        except Exception:
            pass
        return False

    def _toggle_page(self, name: str) -> None:
        if self.current_page_name() == name and self.isVisible() and self._is_window_in_foreground(self):
            self.hide()
            QTimer.singleShot(0, self._maintain_memos_on_calendar_minimize)
            return
        self.switch_to_window(name)

    def _toggle_task_manager(self) -> None:
        self._toggle_page("doc")

    def _toggle_work_manager(self) -> None:
        self._toggle_page("work")

    def _toggle_window_visibility(self) -> None:
        # 다른 탭을 보고 있으면 숨기지 않고 캘린더 탭으로 돌아온다.
        if self.current_page_name() != "calendar" and self.isVisible() and not self.isMinimized():
            self.switch_to_window("calendar")
            return
        # 맨 앞에 있을 때만 숨김 (다른 창 뒤에 가려져 있으면 앞으로 올림)
        if self._is_window_in_foreground(self):
            self.hide()
            # 캘린더가 숨겨질 때 보던 메모가 다른 앱 뒤로 숨지 않도록 포그라운드 유지
            QTimer.singleShot(0, self._maintain_memos_on_calendar_minimize)
            return
        self._restore_window_state()

    def _toggle_memos_visibility(self) -> None:
        memos = list(getattr(self, "_active_memo_dialogs", {}).values())
        groups = list(getattr(self, "_active_group_dialogs", {}).values())
        all_dlgs = memos + groups
        if not all_dlgs:
            return

        any_visible = any(dlg.isVisible() for dlg in all_dlgs)
        if any_visible:
            for dlg in all_dlgs:
                dlg.hide()
        else:
            from taskcalendar.desktop_services import force_window_to_foreground
            for dlg in all_dlgs:
                dlg.show()
                dlg.raise_()
                dlg.activateWindow()
            try:
                force_window_to_foreground(int(all_dlgs[-1].winId()))
            except Exception:
                pass

    def _show_from_tray(self) -> None:
        self._restore_window_state()

    def _schedule_calendar_rerender(self) -> None:
        if self._calendar_rerender_pending:
            return
        self._calendar_rerender_pending = True
        QTimer.singleShot(0, self._rerender_calendar_after_resize)
        QTimer.singleShot(80, self._rerender_calendar_after_resize)

    def _rerender_calendar_after_resize(self) -> None:
        self._render_calendar()
        self._sync_sticker_overlay()
        if self._pending_sticker_rebase_size is not None:
            self._schedule_sticker_rebase()
        else:
            self._render_stickers()
        if getattr(self, "_desktop_widget", None) is not None and self._desktop_widget.isVisible():
            self._desktop_widget.refresh_calendar()
        self._calendar_rerender_pending = False

    def _remember_window_state(self) -> None:
        if self._suspend_window_state_tracking or self.isMinimized():
            return
        self._last_window_was_maximized = self.isMaximized()
        self._window_state_dirty = True
        if self._last_window_was_maximized:
            normal_geometry = self.normalGeometry()
            if normal_geometry.isValid() and not self._fills_screen(normal_geometry):
                self._last_normal_geometry = QRect(normal_geometry)
            return
        current_geometry = self.geometry()
        # 최대화로 바뀌는 도중에는 상태가 아직 '보통'인데 크기는 이미 화면 가득이라,
        # 그 크기를 '보통 크기'로 기억하면 최대화를 풀어도 화면 가득한 창이 된다.
        if current_geometry.isValid() and not self._fills_screen(current_geometry):
            self._last_normal_geometry = QRect(current_geometry)

    def _fills_screen(self, rect: QRect) -> bool:
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return False
        avail = screen.availableGeometry()
        # 화면의 90% 이상이면 '보통 크기'로 보기 어렵다 (최대화 크기이거나 예전에 잘못 저장된 값)
        return rect.width() >= avail.width() * 0.9 and rect.height() >= avail.height() * 0.9

    def _default_normal_geometry(self) -> QRect:
        screen = self.screen() or QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen is not None else QRect(0, 0, 1600, 900)
        # 80% 는 최대창과 거의 구분이 안 돼 3분의 2 정도로 연다 (1920×1080 → 약 1250×740)
        w = min(avail.width(), max(1100, int(avail.width() * 0.65)))
        h = min(avail.height(), max(700, int(avail.height() * 0.72)))
        return QRect(avail.x() + (avail.width() - w) // 2, avail.y() + (avail.height() - h) // 2, w, h)

    def _restore_window_state(self) -> None:
        from taskcalendar.desktop_services import force_window_to_foreground

        self._calendar_clicked_since_restore = False
        self._suspend_window_state_tracking = True
        if self._last_window_was_maximized:
            self.showMaximized()
        else:
            self.showNormal()
            if self._last_normal_geometry.isValid():
                self.setGeometry(self._last_normal_geometry)
        self.raise_()
        self.activateWindow()
        try:
            force_window_to_foreground(int(self.winId()))
        except Exception:
            pass
        QTimer.singleShot(0, self._finish_window_restore)

    def _finish_window_restore(self) -> None:
        self._suspend_window_state_tracking = False
        self._remember_window_state()

    def _load_window_state(self) -> None:
        raw = self.repository.get_setting("window_state_v1", "")
        if not raw:
            return
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return
        if not isinstance(data, dict):
            return
        try:
            x = int(data.get("x", self._last_normal_geometry.x()))
            y = int(data.get("y", self._last_normal_geometry.y()))
            w = int(data.get("w", self._last_normal_geometry.width()))
            h = int(data.get("h", self._last_normal_geometry.height()))
            maximized = bool(data.get("maximized", False))
        except (TypeError, ValueError):
            return
        if w < 980 or h < 620:
            return
        self._last_normal_geometry = QRect(x, y, w, h)
        if self._fills_screen(self._last_normal_geometry):
            # 예전에 최대화 크기가 '보통 크기'로 저장된 경우 → 화면의 80% 크기로 가운데 놓는다
            self._last_normal_geometry = self._default_normal_geometry()
        self._last_window_was_maximized = maximized
        self._window_state_dirty = False

    def _apply_initial_window_state(self) -> None:
        if self._last_normal_geometry.isValid():
            self.setGeometry(self._last_normal_geometry)
        if self._last_window_was_maximized:
            self.setWindowState(self.windowState() | Qt.WindowMaximized)

    def _fix_unmaximized_size(self) -> None:
        """최대화 상태로 처음 뜬 창은 Qt·Windows 가 '보통 크기'를 최대화 크기로 기억한다.
        그래서 최대화를 풀어도 화면 가득 남는다 → 그때는 기억해 둔 보통 크기로 되돌린다."""
        if self.isMaximized() or self.isMinimized() or self.isFullScreen():
            return
        if not self._fills_screen(self.geometry()):
            return
        geo = self._last_normal_geometry
        if not geo.isValid() or self._fills_screen(geo):
            geo = self._default_normal_geometry()
            self._last_normal_geometry = QRect(geo)
        self.setGeometry(geo)

    def _persist_window_state(self) -> None:
        if not self._window_state_dirty:
            return
        geo = self._last_normal_geometry if self._last_normal_geometry.isValid() else self.geometry()
        payload = {
            "x": int(geo.x()),
            "y": int(geo.y()),
            "w": int(geo.width()),
            "h": int(geo.height()),
            "maximized": bool(self._last_window_was_maximized),
        }
        self.repository.set_setting("window_state_v1", json.dumps(payload, ensure_ascii=False))
        self._window_state_dirty = False

    def _on_tray_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.Trigger:
            if self.isVisible() and not self.isMinimized():
                self.showMinimized()
            else:
                self._show_from_tray()

    def _sync_sticker_overlay(self) -> None:
        self.sticker_overlay.setGeometry(self.calendar_grid_widget.rect())
        self._position_sticker_toolbar()
        self.sticker_overlay.raise_()
        if self.sticker_toolbar.isVisible():
            self.sticker_toolbar.raise_()

    def _position_sticker_toolbar(self) -> None:
        if self.sticker_toolbar.parentWidget() is not self.root_widget:
            return
        desired_w = self.sticker_toolbar.sizeHint().width()
        height = self.sticker_toolbar.sizeHint().height()
        if self._sticker_toolbar_manually_moved:
            rect = self.root_widget.rect()
            x = max(0, min(self._sticker_toolbar_pos.x(), rect.width() - desired_w))
            y = max(0, min(self._sticker_toolbar_pos.y(), rect.height() - height))
            self.sticker_toolbar.setGeometry(x, y, desired_w, height)
            return
        grid = self.calendar_grid_widget
        top_right = grid.mapTo(self.root_widget, QPoint(grid.width(), 0))
        margin = 16
        x = max(0, top_right.x() - desired_w - margin)
        y = max(0, top_right.y() + 36)
        self.sticker_toolbar.setGeometry(x, y, desired_w, height)

    def _sticker_metrics(self) -> tuple[int, int, int, int]:
        overlay_w = max(1, self.sticker_overlay.width())
        overlay_h = max(1, self.sticker_overlay.height())
        if self.day_cells:
            tops: list[int] = []
            bottoms: list[int] = []
            for cell in self.day_cells:
                geo = cell.geometry()
                if not geo.isValid():
                    continue
                tops.append(geo.top())
                bottoms.append(geo.bottom())
            if tops and bottoms:
                body_top = max(1, min(tops))
                body_bottom = min(overlay_h - 1, max(bottoms))
                body_h = max(1, body_bottom - body_top + 1)
                return overlay_w, overlay_h, body_top, body_h
        header_h = 28
        if self.weekday_labels:
            header_h = max(1, self.weekday_labels[0].height())
        header_h = max(1, min(header_h, overlay_h - 1))
        body_h = max(1, overlay_h - header_h)
        return overlay_w, overlay_h, header_h, body_h

    def _cell_size_near_point(self, x: int, y: int) -> tuple[int, int]:
        """Return day-cell width/height near a given overlay point."""
        geo = self._cell_geometry_near_point(x, y)
        if geo is not None:
            return max(1, geo.width()), max(1, geo.height())
        overlay_w, _, _, body_h = self._sticker_metrics()
        return max(1, overlay_w // 7), max(1, body_h // 6)

    def _cell_geometry_near_point(self, x: int, y: int) -> QRect | None:
        if not self.day_cells:
            return None
        candidates = [cell.geometry() for cell in self.day_cells if cell.geometry().isValid()]
        if not candidates:
            return None
        px = int(x)
        py = int(y)
        for geo in candidates:
            if geo.contains(px, py):
                return geo
        return min(
            candidates,
            key=lambda g: abs(g.center().x() - px) + abs(g.center().y() - py),
        )

    def _capture_sticker_rebase_size(self) -> None:
        self._pending_sticker_rebase_size = self._sticker_metrics()

    def _apply_pending_sticker_rebase(self) -> None:
        if self._pending_sticker_rebase_size is None:
            return
        self._pending_sticker_rebase_size = None

    def _schedule_sticker_rebase(self) -> None:
        if self._sticker_rebase_scheduled:
            return
        self._sticker_rebase_scheduled = True
        self._sticker_rebase_last_size = None
        QTimer.singleShot(0, self._finalize_sticker_rebase)

    def _finalize_sticker_rebase(self) -> None:
        self._enforce_equal_calendar_cells()
        self._sync_sticker_overlay()
        current_size = (max(1, self.sticker_overlay.width()), max(1, self.sticker_overlay.height()))
        if self._sticker_rebase_last_size != current_size:
            self._sticker_rebase_last_size = current_size
            QTimer.singleShot(0, self._finalize_sticker_rebase)
            return
        self._sticker_rebase_scheduled = False
        self._sticker_rebase_last_size = None
        self._apply_pending_sticker_rebase()
        if self._save_stickers_after_rebase:
            self._save_stickers_after_rebase = False
            self._save_sticker_store()
        self._render_stickers()

    def _enforce_equal_calendar_cells(self) -> None:
        rect = self.calendar_grid_widget.contentsRect()
        if rect.width() <= 0 or rect.height() <= 0:
            return
        header_h = 28
        cell_h = max(1, (rect.height() - header_h) // 6)
        for col in range(7):
            self.calendar_grid.setColumnMinimumWidth(col, 20)
        self.calendar_grid.setRowMinimumHeight(0, header_h)
        for row in range(6):
            self.calendar_grid.setRowMinimumHeight(row + 1, cell_h)

    def _calendar_item_capacity(self) -> int:
        if not self.day_cells:
            return 2
        _, _, _body_top, body_h = self._sticker_metrics()
        cell_h = max(1, body_h // 6)
        # Top area for day number/badge + bottom padding
        usable = max(0, cell_h - 34)
        slots = usable // 20
        return max(1, min(8, int(slots)))

    def _month_key(self) -> str:
        return f"{self.current_year:04d}-{self.current_month:02d}"

    def _load_sticker_assets(self) -> dict[str, QPixmap]:
        assets: dict[str, QPixmap] = {}
        root = asset_path("stickers")
        for path in sorted(root.glob("*.png")):
            pixmap = QPixmap(str(path))
            if not pixmap.isNull():
                assets[f"builtin:{path.stem}"] = pixmap
        # 옛 기본 스티커: 이미 달력에 붙인 것은 계속 보이도록 불러오되, 목록·팔레트에는 내놓지 않는다.
        self._legacy_sticker_keys: set[str] = set()
        for path in sorted((root / "legacy").glob("*.png")):
            pixmap = QPixmap(str(path))
            if not pixmap.isNull():
                assets[f"builtin:{path.stem}"] = pixmap
                self._legacy_sticker_keys.add(f"builtin:{path.stem}")
        # 스티커 v2
        for item in sticker_v2_manifest().get("stickers", []):
            pixmap = QPixmap(str(root / "v2" / f"{item['name']}.png"))
            if not pixmap.isNull():
                assets[f"builtin:{item['name']}"] = pixmap
        user_root = self._user_sticker_dir()
        user_root.mkdir(parents=True, exist_ok=True)
        for path in sorted(user_root.glob("*.png")):
            pixmap = QPixmap(str(path))
            if not pixmap.isNull():
                assets[f"user:{path.stem}"] = pixmap
        return assets

    @staticmethod
    def _sticker_display_name(asset_name: str) -> str:
        name = asset_name.split(":", 1)[1] if ":" in asset_name else asset_name
        for item in sticker_v2_manifest().get("stickers", []):
            if item["name"] == name:
                return item["label"]
        if name == "blue_box":
            return "파란 박스"
        if name == "mint_box":
            return "민트 박스"
        if name == "gold_box":
            return "골드 박스"
        if name == "orange_line":
            return "주황선"
        if name == "chevron_left_red":
            return "<"
        if name == "chevron_right_red":
            return ">"
        return name

    @staticmethod
    def _compact_name(text: str, max_len: int = 12) -> str:
        value = str(text or "").strip()
        if len(value) <= max_len:
            return value
        return value[: max(1, max_len - 3)] + "..."

    @staticmethod
    def _base_builtin_sticker_names() -> list[str]:
        return [
            "v2_deadline_flag",
            "v2_important",
            "v2_done_check",
            "v2_meeting",
            "v2_business_trip",
            "v2_vacation",
            "v2_meal",
            "v2_tea_time",
            "v2_cheers",
            "v2_birthday_cake",
            "v2_heart",
            "v2_highlighter_yellow",
        ]

    def _default_sticker_keys(self) -> list[str]:
        return [f"builtin:{name}" for name in self._base_builtin_sticker_names()]

    def _user_sticker_dir(self) -> Path:
        return data_path("stickers_user")

    def _load_sticker_pref_list(self, key: str) -> list[str]:
        raw = self.repository.get_setting(key, "[]")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if not isinstance(parsed, list):
            return []
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in parsed:
            value = str(item or "").strip()
            if not value or value in seen:
                continue
            seen.add(value)
            cleaned.append(value)
        return cleaned

    def _save_sticker_preferences(self) -> None:
        self.repository.set_setting("sticker_favorites_v1", json.dumps(self._sticker_favorites, ensure_ascii=False))
        self.repository.set_setting("sticker_recent_v1", json.dumps(self._sticker_recent, ensure_ascii=False))
        self.repository.save()

    def _sanitize_sticker_preferences(self) -> None:
        valid = set(self._sticker_assets.keys()) - getattr(self, "_legacy_sticker_keys", set())
        seen_fav: set[str] = set()
        self._sticker_favorites = [name for name in self._sticker_favorites if name in valid and not (name in seen_fav or seen_fav.add(name))]
        seen_recent: set[str] = set()
        self._sticker_recent = [name for name in self._sticker_recent if name in valid and not (name in seen_recent or seen_recent.add(name))]

    def _resolve_sticker_asset_name(self, asset_name: str) -> str | None:
        name = str(asset_name or "").strip()
        if not name:
            return None
        if name in self._sticker_assets:
            return name
        if ":" not in name:
            builtin = f"builtin:{name}"
            if builtin in self._sticker_assets:
                return builtin
            user = f"user:{name}"
            if user in self._sticker_assets:
                return user
        return None

    def _is_hidden_sticker(self, name: str) -> bool:
        return name in getattr(self, "_legacy_sticker_keys", set())

    def _quick_sticker_keys(self, limit: int = 8) -> list[str]:
        result: list[str] = []
        seen: set[str] = set()
        ordered = self._sticker_favorites + self._sticker_recent + self._default_sticker_keys()
        for name in ordered:
            if name not in self._sticker_assets or name in seen or self._is_hidden_sticker(name):
                continue
            seen.add(name)
            result.append(name)
            if len(result) >= limit:
                return result
        for name in sorted(self._sticker_assets.keys()):
            if name in seen or self._is_hidden_sticker(name):
                continue
            result.append(name)
            if len(result) >= limit:
                break
        return result

    def _clear_layout_widgets(self, layout: QHBoxLayout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _rebuild_sticker_palette_buttons(self) -> None:
        if not hasattr(self, "sticker_palette_layout"):
            return
        self._clear_layout_widgets(self.sticker_palette_layout)
        self.sticker_palette_buttons = []
        for name in self._quick_sticker_keys(12):  # 패널 격자 2줄(6×2)
            pix = self._sticker_assets.get(name)
            if pix is None:
                continue
            preview = self._quick_palette_preview_pixmap(name, pix)
            button = QToolButton()
            button.setObjectName("stickerChip")
            button.setIcon(QIcon(preview))
            button.setIconSize(preview.size())
            button.setFixedSize(34, 34)
            button.setToolTip(self._sticker_display_name(name))
            button.clicked.connect(lambda checked=False, n=name: self._add_sticker(n))
            index = len(self.sticker_palette_buttons)
            self.sticker_palette_buttons.append(button)
            self.sticker_palette_layout.addWidget(button, index // 6, index % 6)

    def _quick_palette_preview_pixmap(self, asset_name: str, source: QPixmap) -> QPixmap:
        size = 24
        key = asset_name.split(":", 1)[1] if ":" in asset_name else asset_name

        # Dedicated simplified set for small quick palette chips.
        if key in {"blue_box", "mint_box", "gold_box", "orange_line", "chevron_left_red", "chevron_right_red"}:
            pix = QPixmap(size, size)
            pix.fill(Qt.transparent)
            painter = QPainter(pix)
            painter.setRenderHint(QPainter.Antialiasing, False)
            if key == "orange_line":
                color = QColor(225, 66, 66, 255)
                painter.fillRect(2, size - 4, size - 4, 2, color)
            elif key == "chevron_left_red":
                color = QColor(225, 66, 66, 255)
                for i in range(6):
                    painter.fillRect(10 - i, 4 + i, 3, 3, color)
                    painter.fillRect(5 + i, 9 + i, 3, 3, color)
            elif key == "chevron_right_red":
                color = QColor(225, 66, 66, 255)
                for i in range(6):
                    painter.fillRect(5 + i, 4 + i, 3, 3, color)
                    painter.fillRect(10 - i, 9 + i, 3, 3, color)
            else:
                if key == "blue_box":
                    color = QColor(0, 146, 230, 255)
                elif key == "gold_box":
                    color = QColor(232, 151, 44, 255)
                else:
                    color = QColor(34, 165, 123, 255)
                painter.fillRect(2, 2, size - 4, 1, color)
                painter.fillRect(2, size - 3, size - 4, 1, color)
                painter.fillRect(2, 2, 1, size - 4, color)
                painter.fillRect(size - 3, 2, 1, size - 4, color)
            painter.end()
            return pix

        return source.scaled(size, size, Qt.KeepAspectRatio, Qt.SmoothTransformation)

    def _toggle_sticker_favorite(self, name: str, checked: bool) -> bool:
        if checked:
            if name not in self._sticker_favorites and len(self._sticker_favorites) >= 8:
                return False
            self._sticker_favorites = [name] + [item for item in self._sticker_favorites if item != name]
        else:
            self._sticker_favorites = [item for item in self._sticker_favorites if item != name]
        self._sanitize_sticker_preferences()
        self._save_sticker_preferences()
        self._rebuild_sticker_palette_buttons()
        return True

    def _add_stickers_from_png_files(self) -> int:
        filenames, _ = QFileDialog.getOpenFileNames(self, "PNG 가져오기", "", "PNG 이미지 (*.png)")
        if not filenames:
            return 0
        user_root = self._user_sticker_dir()
        user_root.mkdir(parents=True, exist_ok=True)
        imported = 0
        for source in filenames:
            src = Path(source)
            if src.suffix.lower() != ".png":
                continue
            target = user_root / src.name
            index = 2
            while target.exists():
                target = user_root / f"{src.stem}_{index}.png"
                index += 1
            try:
                shutil.copy2(src, target)
            except OSError:
                continue
            imported += 1
        if imported:
            self._sticker_assets = self._load_sticker_assets()
            self._sanitize_sticker_preferences()
            self._rebuild_sticker_palette_buttons()
            self._render_stickers()
            self._save_sticker_preferences()
        return imported

    @staticmethod
    def _is_user_sticker_asset(asset_name: str) -> bool:
        return str(asset_name or "").startswith("user:")

    def _remove_user_sticker_asset(self, asset_name: str) -> bool:
        if not self._is_user_sticker_asset(asset_name):
            return False
        try:
            sticker_name = asset_name.split(":", 1)[1]
            target = self._user_sticker_dir() / f"{sticker_name}.png"
            if target.exists():
                target.unlink()

            for month_key, month_items in list(self._sticker_store.items()):
                if not isinstance(month_items, list):
                    self._sticker_store[month_key] = []
                    continue
                cleaned: list[dict[str, object]] = []
                for item in month_items:
                    if not isinstance(item, dict):
                        continue
                    raw_asset = str(item.get("asset", "")).strip()
                    resolved = self._resolve_sticker_asset_name(raw_asset)
                    if resolved == asset_name:
                        continue
                    cleaned.append(item)
                self._sticker_store[month_key] = cleaned

            if self._selected_sticker() is None:
                self._selected_sticker_id = None

            self._sticker_assets.pop(asset_name, None)
            self._sticker_favorites = [name for name in self._sticker_favorites if name != asset_name]
            self._sticker_recent = [name for name in self._sticker_recent if name != asset_name]
            self._sanitize_sticker_preferences()
            self._save_sticker_preferences()
            self._save_sticker_store()
            self._rebuild_sticker_palette_buttons()
            self._render_stickers()
            return True
        except Exception:
            logger.exception("remove user sticker failed: %s", asset_name)
            return False

    def _sticker_library_order(self) -> list[str]:
        seen: set[str] = set()
        ordered: list[str] = []
        v2_order = [f"builtin:{item['name']}" for item in sticker_v2_manifest().get("stickers", [])]
        for name in self._sticker_favorites + self._sticker_recent + self._default_sticker_keys() + v2_order + sorted(self._sticker_assets.keys()):
            if name in seen or name not in self._sticker_assets or self._is_hidden_sticker(name):
                continue
            seen.add(name)
            ordered.append(name)
        return ordered

    def _open_sticker_library(self) -> None:
        if not self._sticker_assets:
            QMessageBox.information(self, "안내", "스티커 이미지가 없습니다.")
            return

        from taskcalendar.ui_common import style_button

        p = self.palette
        dialog = QDialog(self)
        dialog.setWindowTitle("스티커 설정")
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.resize(720, 560)
        dialog.setStyleSheet(
            dialog_stylesheet(p)
            + f"""
            QDialog {{ background: {p['panel']}; }}
            QScrollArea, QScrollArea > QWidget > QWidget {{ background: {p['panel']}; border: none; }}
            QLabel#stickerLibTitle {{ color: {p['text']}; font-size: 15px; font-weight: 700; }}
            QLabel#stickerLibHint {{ color: {p['muted']}; font-size: 12px; }}
            QFrame#stickerCard {{
                background: {p['panel']};
                border: 1px solid {p.get('line_soft', p['line'])};
                border-radius: 10px;
            }}
            QFrame#stickerCard:hover {{ border: 1px solid {p['accent']}; background: {p['accent_soft']}; }}
            QToolButton#stickerCardImage {{ background: transparent; border: none; border-radius: 8px; padding: 4px; }}
            QLabel#stickerCardName {{ color: {p['text']}; font-size: 12px; background: transparent; border: none; }}
            QToolButton#favoriteToggle {{
                background: transparent;
                color: {p['muted']};
                border: 1px solid {p.get('line_soft', p['line'])};
                border-radius: 6px;
                padding: 2px 6px;
                font-size: 11px;
            }}
            QToolButton#favoriteToggle:hover {{ border-color: {p['accent']}; color: {p['accent']}; }}
            QToolButton#favoriteToggle:checked {{
                background: {p['accent_soft']};
                border-color: {p['accent']};
                color: {p['accent']};
                font-weight: 700;
            }}
            QPushButton#stickerDeleteButton {{
                background: transparent;
                color: {p['danger']};
                border: 1px solid {p.get('line_soft', p['line'])};
                border-radius: 6px;
                padding: 2px 6px;
                font-size: 11px;
            }}
            QPushButton#stickerDeleteButton:hover {{ border-color: {p['danger']}; }}
            QPushButton#stickerCatTab {{
                background: transparent;
                color: {p['muted']};
                border: 1px solid {p.get('line_soft', p['line'])};
                border-radius: 14px;
                padding: 3px 12px;
                font-size: 12px;
            }}
            QPushButton#stickerCatTab:hover {{ color: {p['accent']}; border-color: {p['accent']}; }}
            QPushButton#stickerCatTab:checked {{
                background: {p['accent']};
                color: {p.get('button_text', '#FFFFFF')};
                border-color: {p['accent']};
                font-weight: 700;
            }}
            """
        )

        root = QVBoxLayout(dialog)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title_lbl = QLabel("스티커")
        title_lbl.setObjectName("stickerLibTitle")
        title_box.addWidget(title_lbl)
        hint_lbl = QLabel("그림을 누르면 달력에 붙습니다 · ★ 즐겨찾기한 스티커는 꾸미기 패널 맨 앞에 나옵니다 (최대 8개)")
        hint_lbl.setObjectName("stickerLibHint")
        title_box.addWidget(hint_lbl)
        top.addLayout(title_box, 1)
        import_btn = QPushButton("PNG 가져오기")
        import_btn.setToolTip("내 PNG 이미지를 스티커로 추가")
        style_button(import_btn, p, "secondary", "M")
        top.addWidget(import_btn, 0, Qt.AlignTop)
        root.addLayout(top)

        # 분류 탭: 전체 / v2 분류들 / 내 스티커
        category_of: dict[str, str] = {
            f"builtin:{item['name']}": item["category"] for item in sticker_v2_manifest().get("stickers", [])
        }
        tabs = [("all", "전체")] + [(c["id"], c["label"]) for c in sticker_v2_manifest().get("categories", [])]
        tabs.append(("mine", "내 스티커"))
        current_cat = {"id": "all"}
        tab_buttons: dict[str, QPushButton] = {}
        # 탭이 많아 한 줄이면 잘리므로 6개씩 두 줄로 놓는다 (알약 모양 버튼)
        tab_grid = QGridLayout()
        tab_grid.setContentsMargins(0, 0, 0, 0)
        tab_grid.setHorizontalSpacing(6)
        tab_grid.setVerticalSpacing(6)
        per_row = 6
        for idx, (cat_id, cat_label) in enumerate(tabs):
            tab_btn = QPushButton(cat_label)
            tab_btn.setObjectName("stickerCatTab")
            tab_btn.setCheckable(True)
            tab_btn.setChecked(cat_id == "all")
            tab_btn.setFixedHeight(28)
            tab_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            tab_grid.addWidget(tab_btn, idx // per_row, idx % per_row)
            tab_buttons[cat_id] = tab_btn
        root.addLayout(tab_grid)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        panel = QWidget()
        grid = QGridLayout(panel)
        grid.setContentsMargins(2, 2, 2, 2)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)
        columns = 5

        def _in_current_category(name: str) -> bool:
            cat = current_cat["id"]
            if cat == "all":
                return True
            if cat == "mine":
                return name.startswith("user:")
            return category_of.get(name) == cat

        def _rebuild_library_cards() -> None:
            while grid.count():
                item = grid.takeAt(0)
                widget = item.widget()
                if widget is not None:
                    widget.hide()  # 지워지기 전까지 남아 겹쳐 보이지 않게
                    widget.deleteLater()

            visible_names = [n for n in self._sticker_library_order() if _in_current_category(n)]
            if not visible_names:
                empty = QLabel("이 분류에는 스티커가 없습니다. 'PNG 가져오기' 로 내 스티커를 추가할 수 있습니다."
                               if current_cat["id"] == "mine" else "이 분류에는 스티커가 없습니다.")
                empty.setObjectName("stickerLibHint")
                grid.addWidget(empty, 0, 0, 1, columns)
            for idx, name in enumerate(visible_names):
                pix = self._sticker_assets[name]
                display = self._sticker_display_name(name)
                card = QFrame()
                card.setObjectName("stickerCard")
                card.setFixedWidth(118)
                card_layout = QVBoxLayout(card)
                card_layout.setContentsMargins(8, 10, 8, 8)
                card_layout.setSpacing(6)

                btn = QToolButton()
                btn.setObjectName("stickerCardImage")
                btn.setIcon(QIcon(pix))
                btn.setIconSize(pix.size().boundedTo(QSize(56, 56)))
                btn.setFixedSize(68, 68)
                btn.setToolTip(f"{display} — 눌러서 달력에 붙이기")
                btn.clicked.connect(lambda checked=False, n=name: (self._add_sticker(n), dialog.accept()))
                card_layout.addWidget(btn, 0, Qt.AlignHCenter)

                label = QLabel(self._compact_name(display, 11))
                label.setObjectName("stickerCardName")
                label.setToolTip(display)
                label.setAlignment(Qt.AlignCenter)
                card_layout.addWidget(label)

                fav = QToolButton()
                fav.setObjectName("favoriteToggle")
                fav.setCheckable(True)
                fav.setChecked(name in self._sticker_favorites)
                fav.setText("★ 즐겨찾기" if fav.isChecked() else "☆ 즐겨찾기")
                fav.setToolTip("꾸미기 패널 맨 앞에 표시")
                fav.setFixedHeight(24)

                def _on_fav_toggled(checked: bool, n: str = name, b: QToolButton = fav) -> None:
                    if checked and not self._toggle_sticker_favorite(n, True):
                        b.blockSignals(True)
                        b.setChecked(False)
                        b.blockSignals(False)
                        QMessageBox.information(dialog, "안내", "즐겨찾기는 최대 8개까지 가능합니다.")
                    elif not checked:
                        self._toggle_sticker_favorite(n, False)
                    b.setText("★ 즐겨찾기" if b.isChecked() else "☆ 즐겨찾기")

                fav.toggled.connect(_on_fav_toggled)

                action_row = QHBoxLayout()
                action_row.setContentsMargins(0, 0, 0, 0)
                action_row.setSpacing(4)
                action_row.addStretch(1)
                action_row.addWidget(fav)

                if self._is_user_sticker_asset(name):
                    delete_btn = QPushButton("삭제")
                    delete_btn.setObjectName("stickerDeleteButton")
                    delete_btn.setFixedHeight(24)

                    def _delete_user_sticker(checked: bool = False, n: str = name) -> None:
                        shown = self._sticker_display_name(n)
                        reply = QMessageBox.question(
                            dialog,
                            "삭제 확인",
                            f"'{shown}' 스티커를 삭제할까요?\n달력에 배치한 항목도 함께 제거됩니다.",
                            QMessageBox.Yes | QMessageBox.No,
                            QMessageBox.No,
                        )
                        if reply != QMessageBox.Yes:
                            return
                        if not self._remove_user_sticker_asset(n):
                            QMessageBox.warning(self, "실패", "스티커 삭제에 실패했습니다.")
                            return
                        _rebuild_library_cards()

                    delete_btn.clicked.connect(_delete_user_sticker)
                    action_row.addWidget(delete_btn)

                action_row.addStretch(1)
                card_layout.addLayout(action_row)
                grid.addWidget(card, idx // columns, idx % columns)
            grid.setRowStretch(grid.rowCount(), 1)

        def _import_and_refresh() -> None:
            imported = self._add_stickers_from_png_files()
            if imported <= 0:
                return
            _rebuild_library_cards()
            QMessageBox.information(self, "완료", f"{imported}개 PNG를 추가했습니다.")

        def _select_category(cat_id: str) -> None:
            current_cat["id"] = cat_id
            for cid, b in tab_buttons.items():
                b.setChecked(cid == cat_id)
            _rebuild_library_cards()
            scroll.verticalScrollBar().setValue(0)

        for cat_id, b in tab_buttons.items():
            b.clicked.connect(lambda _=False, c=cat_id: _select_category(c))

        import_btn.clicked.connect(_import_and_refresh)
        _rebuild_library_cards()

        scroll.setWidget(panel)
        root.addWidget(scroll, 1)

        close_btn = QPushButton("닫기")
        style_button(close_btn, p, "secondary", "M")
        close_btn.clicked.connect(dialog.reject)
        close_row = QHBoxLayout()
        close_row.addStretch(1)
        close_row.addWidget(close_btn)
        root.addLayout(close_row)

        self._apply_clickable_cursor(dialog)
        dialog.exec()

    def _load_sticker_animation_assets(self) -> dict[str, dict[str, object]]:
        animations: dict[str, dict[str, object]] = {}
        sheet_path = asset_path("stickers", "sprites", "bunny_flap", "bunny_flap_sheet.png")
        sheet = QPixmap(str(sheet_path))
        if not sheet.isNull():
            frame_count = 8
            frame_w = sheet.width() // frame_count if frame_count else 0
            frame_h = sheet.height()
            if frame_w > 0 and frame_h > 0:
                animations["bunny"] = {
                    "sheet": sheet,
                    "frame_count": frame_count,
                    "frame_w": frame_w,
                    "frame_h": frame_h,
                    "frame_ms": 120,
                    "pause_ms": 5000,
                    "pause_frame": 0,
                    "restart_frame": 0,
                }
        cat_sheet_path = asset_path("stickers", "sprites", "cat_blink", "cat_blink_sheet.png")
        cat_sheet = QPixmap(str(cat_sheet_path))
        if not cat_sheet.isNull():
            frame_count = 8
            frame_w = cat_sheet.width() // frame_count if frame_count else 0
            frame_h = cat_sheet.height()
            if frame_w > 0 and frame_h > 0:
                animations["cat"] = {
                    "sheet": cat_sheet,
                    "frame_count": frame_count,
                    "frame_w": frame_w,
                    "frame_h": frame_h,
                    "frame_ms": 110,
                    "pause_ms": 5000,
                    "pause_frame": 0,
                    "restart_frame": 0,
                }
        clover_sheet_path = asset_path("stickers", "sprites", "clover_join", "clover_join_sheet.png")
        clover_sheet = QPixmap(str(clover_sheet_path))
        if not clover_sheet.isNull():
            frame_count = 12
            frame_w = clover_sheet.width() // frame_count if frame_count else 0
            frame_h = clover_sheet.height()
            if frame_w > 0 and frame_h > 0:
                animations["clover"] = {
                    "sheet": clover_sheet,
                    "frame_count": frame_count,
                    "frame_w": frame_w,
                    "frame_h": frame_h,
                    "frame_ms": 110,
                    "pause_ms": 8000,
                    "pause_frame": frame_count - 1,
                    "restart_frame": 0,
                }
        heart_sheet_path = asset_path("stickers", "sprites", "heart_beat", "heart_beat_sheet.png")
        heart_sheet = QPixmap(str(heart_sheet_path))
        if not heart_sheet.isNull():
            frame_count = 10
            frame_w = heart_sheet.width() // frame_count if frame_count else 0
            frame_h = heart_sheet.height()
            if frame_w > 0 and frame_h > 0:
                animations["heart_pink"] = {
                    "sheet": heart_sheet,
                    "frame_count": frame_count,
                    "frame_w": frame_w,
                    "frame_h": frame_h,
                    "frame_ms": 95,
                    "pause_ms": 5000,
                    "pause_frame": frame_count - 1,
                    "restart_frame": 0,
                }
        coffee_sheet_path = asset_path("stickers", "sprites", "coffee_steam", "coffee_steam_sheet.png")
        coffee_sheet = QPixmap(str(coffee_sheet_path))
        if not coffee_sheet.isNull():
            frame_count = 10
            frame_w = coffee_sheet.width() // frame_count if frame_count else 0
            frame_h = coffee_sheet.height()
            if frame_w > 0 and frame_h > 0:
                animations["coffee_time"] = {
                    "sheet": coffee_sheet,
                    "frame_count": frame_count,
                    "frame_w": frame_w,
                    "frame_h": frame_h,
                    "frame_ms": 120,
                    "pause_ms": 2600,
                    "pause_frame": frame_count - 1,
                    "restart_frame": 0,
                }
        for item in sticker_v2_manifest().get("stickers", []):
            if not item.get("animated"):
                continue
            name = item["name"]
            sheet = QPixmap(str(asset_path("stickers", "v2", "sprites", name, f"{name}_sheet.png")))
            if sheet.isNull():
                continue
            frame_count = 8
            frame_w = sheet.width() // frame_count
            if frame_w <= 0 or sheet.height() <= 0:
                continue
            animations[name] = {
                "sheet": sheet,
                "frame_count": frame_count,
                "frame_w": frame_w,
                "frame_h": sheet.height(),
                "frame_ms": 130,
                "pause_ms": 2400,
                "pause_frame": int(item.get("still", 0)),
                "restart_frame": 0,
            }
        return animations

    def _setup_sticker_animation_timer(self) -> None:
        if not self._sticker_animation_assets:
            return
        timer = QTimer(self)
        timer.setInterval(100)
        timer.timeout.connect(self._tick_sticker_animations)
        self._sticker_anim_timer = timer
        timer.start()

    def _tick_sticker_animations(self) -> None:
        if not self._sticker_animation_enabled:
            return
        if not self.isVisible():
            return
        if not self._current_stickers():
            return
        self._render_stickers()

    def _animated_sticker_base(self, sticker_id: str, asset_name: str) -> QPixmap | None:
        if not self._sticker_animation_enabled:
            return None
        animation_key = asset_name.split(":", 1)[1] if asset_name.startswith("builtin:") else asset_name
        config = self._sticker_animation_assets.get(animation_key)
        if config is None:
            return None
        sheet = config["sheet"]
        frame_count = int(config["frame_count"])
        frame_w = int(config["frame_w"])
        frame_h = int(config["frame_h"])
        frame_ms = float(config["frame_ms"]) / 1000.0
        pause_ms = float(config["pause_ms"]) / 1000.0
        pause_frame = int(config.get("pause_frame", 0))
        restart_frame = int(config.get("restart_frame", 0))
        pause_frame = max(0, min(frame_count - 1, pause_frame))
        restart_frame = max(0, min(frame_count - 1, restart_frame))
        now = time.monotonic()
        state = self._sticker_animation_state.get(sticker_id)
        if state is None:
            state = {"frame": restart_frame, "next_at": now + frame_ms, "paused_until": 0.0}
            self._sticker_animation_state[sticker_id] = state
        else:
            frame = int(state.get("frame", 0))
            next_at = float(state.get("next_at", now + frame_ms))
            paused_until = float(state.get("paused_until", 0.0))
            while now >= next_at:
                if paused_until > now:
                    next_at = paused_until
                    break
                if paused_until > 0.0 and now >= paused_until:
                    paused_until = 0.0
                    frame = restart_frame
                    next_at = now + frame_ms
                    break
                frame += 1
                if frame >= frame_count:
                    frame = pause_frame
                    paused_until = now + pause_ms
                    next_at = paused_until
                    break
                next_at = now + frame_ms
            state["frame"] = frame
            state["next_at"] = next_at
            state["paused_until"] = paused_until
        frame_index = max(0, min(frame_count - 1, int(state["frame"])))
        x = frame_index * frame_w
        return sheet.copy(x, 0, frame_w, frame_h)

    @staticmethod
    def _is_band_sticker(asset_name: str) -> bool:
        key = asset_name.split(":", 1)[1] if ":" in asset_name else asset_name
        return key in {"blue_box", "mint_box", "gold_box", "orange_line"}

    @staticmethod
    def _is_box_sticker(asset_name: str) -> bool:
        key = asset_name.split(":", 1)[1] if ":" in asset_name else asset_name
        return key in {"blue_box", "mint_box", "gold_box"}

    @staticmethod
    def _is_outline_only_box(asset_name: str) -> bool:
        key = asset_name.split(":", 1)[1] if ":" in asset_name else asset_name
        return key in {"blue_box", "mint_box", "gold_box"}

    @staticmethod
    def _is_bottom_line_band(asset_name: str) -> bool:
        key = asset_name.split(":", 1)[1] if ":" in asset_name else asset_name
        return key == "orange_line"

    @staticmethod
    def _outline_box_edge_color(asset_name: str) -> QColor:
        key = asset_name.split(":", 1)[1] if ":" in asset_name else asset_name
        if key == "blue_box":
            return QColor(0, 146, 230, 255)
        if key == "gold_box":
            return QColor(232, 151, 44, 255)
        return QColor(34, 165, 123, 255)

    @staticmethod
    def _is_left_anchor_sticker(asset_name: str) -> bool:
        return MainWindow._is_band_sticker(asset_name)

    @staticmethod
    def _band_height_ratio(asset_name: str) -> float:
        key = asset_name.split(":", 1)[1] if ":" in asset_name else asset_name
        if key == "orange_line":
            return 0.34
        return 1.0

    def _band_target_height_px(self, asset_name: str, cell_h: int) -> int:
        if self._is_outline_only_box(asset_name):
            # Keep mint outline box height exactly aligned with calendar cell height.
            return cell_h
        if self._is_bottom_line_band(asset_name):
            # Keep orange line band height same as box stickers.
            return cell_h
        ratio = self._band_height_ratio(asset_name)
        baseline = self._band_baseline_cell_h or cell_h
        # Startup window cell height is the baseline.
        if cell_h <= baseline:
            return int(cell_h * ratio)
        base = baseline * ratio
        extra = (cell_h - baseline) * ratio * 0.82
        return int(base + extra)

    def _band_target_day_width_px(self, asset_name: str, cell_w: int) -> int:
        if self._is_outline_only_box(asset_name):
            # Keep mint outline box aligned to real calendar cell width while resizing.
            return cell_w
        if self._is_bottom_line_band(asset_name):
            # Keep orange line width behavior same as box stickers.
            return cell_w
        # Box stickers should grow with window size, but a bit less aggressively.
        if not self._is_box_sticker(asset_name):
            return cell_w
        baseline = self._band_baseline_cell_w or cell_w
        if cell_w <= baseline:
            return cell_w
        return int(baseline + (cell_w - baseline) * 0.68)

    @staticmethod
    def _band_cap_width_px(asset_name: str, cell_h: int) -> int:
        key = asset_name.split(":", 1)[1] if ":" in asset_name else asset_name
        if key == "mint_box":
            return max(2, min(8, int(cell_h * 0.06)))
        if key == "orange_line":
            return max(8, min(16, int(cell_h * 0.22)))
        return max(12, min(24, int(cell_h * 0.34)))

    @staticmethod
    def _band_width_days(asset_name: str, scale: int) -> float:
        key = asset_name.split(":", 1)[1] if ":" in asset_name else asset_name
        if key == "orange_line":
            # Match box sticker scaling range.
            max_days = 7.0
        else:
            max_days = 7.0
        t = (max(60, min(360, int(scale))) - 100.0) / 260.0
        t = max(-0.2, min(1.0, t))
        days = 1.0 + (max_days - 1.0) * t
        return max(0.8, min(max_days, days))

    def _band_vertical_lift_px(self, cell_h: int) -> int:
        baseline = self._band_baseline_cell_h or cell_h
        threshold = baseline + 10
        # Lift only after growing beyond baseline.
        if cell_h <= threshold:
            return 0
        return max(0, min(24, int((cell_h - threshold) * 0.26)))

    @staticmethod
    def _box_band_colors(asset_name: str) -> tuple[QColor, QColor, QColor]:
        key = asset_name.split(":", 1)[1] if ":" in asset_name else asset_name
        if key == "blue_box":
            return QColor(38, 150, 255, 34), QColor(0, 146, 230, 220), QColor(170, 225, 255, 180)
        if key == "mint_box":
            return QColor(52, 199, 152, 34), QColor(34, 165, 123, 220), QColor(189, 245, 226, 180)
        # gold_box
        return QColor(255, 191, 66, 34), QColor(232, 151, 44, 220), QColor(255, 234, 174, 180)

    def _render_box_band_pixmap(self, asset_name: str, target_w: int, target_h: int) -> QPixmap:
        pix = QPixmap(max(1, target_w), max(1, target_h))
        pix.fill(Qt.transparent)
        fill_color, border_color, hi_color = self._box_band_colors(asset_name)
        painter = QPainter(pix)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)

        radius = max(8.0, min(16.0, target_h * 0.22))
        if self._is_outline_only_box(asset_name):
            # Mint box: transparent interior + crisp 1px rectangular outline.
            # Structure is effectively left / center / right:
            # - left, right: vertical 1px edges
            # - center: only top/bottom 1px lines stretch horizontally
            border = QColor(34, 165, 123, 255)
            painter.setRenderHint(QPainter.Antialiasing, False)
            painter.setBrush(Qt.NoBrush)
            w = pix.width()
            h = pix.height()
            painter.fillRect(0, 0, w, 1, border)          # top
            painter.fillRect(0, h - 1, w, 1, border)      # bottom
            painter.fillRect(0, 0, 1, h, border)          # left
            painter.fillRect(w - 1, 0, 1, h, border)      # right
            painter.end()
            return pix

        border_w = 2.0
        inset = border_w / 2.0
        rect = pix.rect().adjusted(int(inset), int(inset), -int(inset) - 1, -int(inset) - 1)
        painter.setPen(QColor(border_color))
        painter.setBrush(QColor(fill_color))
        painter.drawRoundedRect(rect, radius, radius)

        inner_margin = max(2.0, min(6.0, target_h * 0.10))
        inner_rect = rect.adjusted(int(inner_margin), int(inner_margin), -int(inner_margin), -int(inner_margin))
        painter.setBrush(Qt.NoBrush)
        painter.setPen(hi_color)
        painter.drawRoundedRect(inner_rect, max(4.0, radius - inner_margin), max(4.0, radius - inner_margin))
        painter.end()
        return pix

    @staticmethod
    def _band_src_cap_width_px(asset_name: str, src_w: int, src_h: int) -> int:
        key = asset_name.split(":", 1)[1] if ":" in asset_name else asset_name
        if key == "mint_box":
            # Keep a very thin edge region so center stretch preserves crisp 1px lines.
            return max(2, min(src_w // 2 - 1, 6))
        if key in {"blue_box", "mint_box", "gold_box"}:
            # 640x150 base images: straight edge starts around this split.
            return max(16, min(src_w // 2 - 1, 36))
        if key == "orange_line":
            # 640x90 base image with small rounded ends.
            return max(10, min(src_w // 2 - 1, 26))
        return max(12, min(src_w // 2 - 1, int(src_h * 0.30)))

    def _stretch_band_pixmap(self, base: QPixmap, target_w: int, target_h: int, cap_dst_w: int, asset_name: str) -> QPixmap:
        if target_w <= 0 or target_h <= 0:
            return QPixmap()
        if self._is_bottom_line_band(asset_name):
            result = QPixmap(target_w, target_h)
            result.fill(Qt.transparent)
            painter = QPainter(result)
            edge = QColor(225, 66, 66, 255)
            line_h = min(2, max(1, target_h))
            painter.fillRect(0, target_h - line_h, target_w, line_h, edge)
            painter.end()
            return result
        if base.isNull():
            return QPixmap()
        if self._is_outline_only_box(asset_name):
            result = QPixmap(target_w, target_h)
            result.fill(Qt.transparent)
            painter = QPainter(result)
            edge = self._outline_box_edge_color(asset_name)
            painter.fillRect(0, 0, target_w, 1, edge)
            painter.fillRect(0, target_h - 1, target_w, 1, edge)
            painter.fillRect(0, 0, 1, target_h, edge)
            painter.fillRect(target_w - 1, 0, 1, target_h, edge)
            painter.end()
            return result
        src_w = base.width()
        src_h = base.height()
        if src_w < 6 or src_h < 6:
            return base.scaled(target_w, target_h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)

        src_cap = self._band_src_cap_width_px(asset_name, src_w, src_h)
        src_cap = max(2, min(src_w // 2 - 1, src_cap))
        mid_w = src_w - (src_cap * 2)
        if mid_w <= 0:
            return base.scaled(target_w, target_h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)

        # Keep end-caps visually stable by matching horizontal scale to vertical scale.
        uniform_cap = int(round(src_cap * (target_h / max(1, src_h))))
        cap_dst = max(2, uniform_cap)
        cap_dst = min(cap_dst, cap_dst_w)
        cap_dst = min(cap_dst, max(1, (target_w // 2) - 1))
        # Keep enough center width so right cap does not get visually squeezed.
        min_mid = 8
        if target_w - (cap_dst * 2) < min_mid:
            cap_dst = max(1, (target_w - min_mid) // 2)
        mid_dst_w = target_w - (cap_dst * 2)
        if mid_dst_w <= 0:
            return base.scaled(target_w, target_h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)

        result = QPixmap(target_w, target_h)
        result.fill(Qt.transparent)
        painter = QPainter(result)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)

        left_src = QRect(0, 0, src_cap, src_h)
        mid_src = QRect(src_cap, 0, mid_w, src_h)
        right_src = QRect(src_w - src_cap, 0, src_cap, src_h)

        left_dst = QRect(0, 0, cap_dst, target_h)
        mid_dst = QRect(cap_dst, 0, mid_dst_w, target_h)
        right_dst = QRect(target_w - cap_dst, 0, cap_dst, target_h)

        painter.drawPixmap(left_dst, base, left_src)
        painter.drawPixmap(mid_dst, base, mid_src)
        painter.drawPixmap(right_dst, base, right_src)
        painter.end()
        return result

    def _load_action_icons(self) -> dict[str, QIcon]:
        mapping = {
            "complete": asset_path("action_complete.svg"),
            "cancel": asset_path("action_cancel.svg"),
            "edit": asset_path("action_edit.svg"),
            "save": asset_path("action_save.svg"),
            "delete": asset_path("action_delete.svg"),
        }
        icons: dict[str, QIcon] = {}
        for key, path in mapping.items():
            if not path.exists():
                png_path = path.with_suffix(".png")
                if png_path.exists():
                    path = png_path
                else:
                    continue
            icon = QIcon(str(path))
            if not icon.isNull():
                icons[key] = icon
        return icons

    def _load_holidays(self) -> tuple[dict[str, str], dict[str, str]]:
        path = data_path("holidays_kr.json")
        should_copy = not path.exists()
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    yearly = raw.get("yearly", {})
                    # "2030-02-03" (Lunar New Year 2030) and "2026-09-25" (Chuseok 2026) check for completeness
                    if "2030-02-03" not in yearly or "2026-09-25" not in yearly:
                        should_copy = True
            except Exception:
                should_copy = True

        if should_copy:
            path.parent.mkdir(parents=True, exist_ok=True)
            copied = False
            # 1. First attempt: asset_path("holidays_kr.json")
            try:
                asset_hols = asset_path("holidays_kr.json")
                if asset_hols.exists():
                    shutil.copy2(asset_hols, path)
                    copied = True
            except Exception:
                pass

            # 2. Second attempt: packaged data directory
            if not copied and getattr(sys, "frozen", False):
                try:
                    meipass = getattr(sys, "_MEIPASS", "")
                    if meipass:
                        packaged_path = Path(meipass) / "data" / "holidays_kr.json"
                        if packaged_path.exists():
                            shutil.copy2(packaged_path, path)
                            copied = True
                except Exception:
                    pass

            # 3. Third attempt: dynamically generate comprehensive holidays using lunar module
            if not copied:
                try:
                    gen_yearly = {}
                    for y in range(2020, 2036):
                        for d, n in get_korean_holidays_for_year(y).items():
                            gen_yearly[d.isoformat()] = n
                    gen_fixed = {f"{m:02d}-{d:02d}": n for (m, d), n in FIXED_KR_HOLIDAYS.items()}
                    path.write_text(
                        json.dumps({"fixed": gen_fixed, "yearly": gen_yearly}, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    copied = True
                except Exception:
                    pass
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}, {}
        fixed: dict[str, str] = {}
        yearly: dict[str, str] = {}
        if isinstance(raw, dict):
            if isinstance(raw.get("fixed"), dict) or isinstance(raw.get("yearly"), dict):
                fixed_raw = raw.get("fixed", {})
                yearly_raw = raw.get("yearly", {})
                if isinstance(fixed_raw, dict):
                    for key, value in fixed_raw.items():
                        if isinstance(key, str) and isinstance(value, str) and len(key.strip()) == 5:
                            fixed[key.strip()] = value.strip()
                if isinstance(yearly_raw, dict):
                    for key, value in yearly_raw.items():
                        if isinstance(key, str) and isinstance(value, str) and len(key.strip()) == 10:
                            yearly[key.strip()] = value.strip()
            else:
                # Backward compatibility: flat map with either YYYY-MM-DD or MM-DD keys.
                for key, value in raw.items():
                    if not (isinstance(key, str) and isinstance(value, str)):
                        continue
                    token = key.strip()
                    if len(token) == 10:
                        yearly[token] = value.strip()
                    elif len(token) == 5:
                        fixed[token] = value.strip()
        elif isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    continue
                day = str(item.get("date", "")).strip()
                name = str(item.get("name", "")).strip()
                if day and name:
                    if len(day) == 10:
                        yearly[day] = name
                    elif len(day) == 5:
                        fixed[day] = name
        return fixed, yearly

    def _holiday_name_for_day(self, target_day: date) -> str:
        iso = target_day.isoformat()
        if iso in self._holidays_yearly:
            return self._holidays_yearly[iso]
        mmdd = target_day.strftime("%m-%d")
        if mmdd in self._holidays_fixed:
            return self._holidays_fixed[mmdd]
        # Dynamic fallback from lunar module (guarantees holidays like Chuseok/Seollal always show)
        try:
            dyn = get_korean_holiday_name(target_day)
            if dyn:
                return dyn
        except Exception:
            pass
        return ""

    def _load_sticker_store(self) -> dict[str, list[dict[str, object]]]:
        raw = self.repository.get_setting("sticker_layout_v1", "{}")
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                clean: dict[str, list[dict[str, object]]] = {}
                for key, value in parsed.items():
                    if isinstance(key, str) and isinstance(value, list):
                        clean[key] = [item for item in value if isinstance(item, dict)]
                return clean
        except json.JSONDecodeError:
            pass
        return {}

    def _save_sticker_store(self) -> None:
        self.repository.set_setting("sticker_layout_v1", json.dumps(self._sticker_store, ensure_ascii=False))
        self.repository.save()

    def _current_stickers(self) -> list[dict[str, object]]:
        return self._sticker_store.setdefault(self._month_key(), [])

    def _enter_sticker_edit_mode(self) -> None:
        if not self._sticker_assets:
            QMessageBox.information(self, "안내", "스티커 이미지가 없습니다.")
            return
        self._capture_sticker_rebase_size()
        self._sticker_snapshot = json.loads(json.dumps(self._sticker_store, ensure_ascii=False))
        self._sticker_edit_mode = True
        self._selected_sticker_id = None
        self.print_button.setEnabled(False)
        self.decorate_button.setEnabled(False)
        self.header_add_button.setEnabled(False)
        self.action_decorate.setEnabled(False)
        self.decorate_button.setToolTip("꾸미는 중입니다 — 꾸미기 패널에서 [완료] 또는 [취소]")
        self.sticker_toolbar.show()
        self.sticker_toolbar.raise_()
        self._position_sticker_toolbar()
        self.sticker_overlay.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        self._schedule_sticker_rebase()

    def _complete_sticker_edit_mode(self) -> None:
        self._capture_sticker_rebase_size()
        self._sticker_edit_mode = False
        self._sticker_snapshot = None
        self._selected_sticker_id = None
        self.decorate_done_button.hide()
        self.decorate_cancel_button.hide()
        self.print_button.setEnabled(True)
        self.decorate_button.setEnabled(True)
        self.header_add_button.setEnabled(True)
        self.action_decorate.setEnabled(True)
        self.decorate_button.setToolTip("")
        self.sticker_toolbar.hide()
        self.sticker_overlay.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        # Persist immediately so scale/rotation/position is not lost on quick app exit.
        self._save_sticker_store()
        self._save_stickers_after_rebase = False
        self._schedule_sticker_rebase()

    def _cancel_sticker_edit_mode(self) -> None:
        self._capture_sticker_rebase_size()
        if self._sticker_snapshot is not None:
            self._sticker_store = json.loads(json.dumps(self._sticker_snapshot, ensure_ascii=False))
        self._sticker_edit_mode = False
        self._selected_sticker_id = None
        self._sticker_snapshot = None
        self.decorate_done_button.hide()
        self.decorate_cancel_button.hide()
        self.print_button.setEnabled(True)
        self.decorate_button.setEnabled(True)
        self.header_add_button.setEnabled(True)
        self.action_decorate.setEnabled(True)
        self.decorate_button.setToolTip("")
        self.sticker_toolbar.hide()
        self.sticker_overlay.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._schedule_sticker_rebase()

    def _on_sticker_close_clicked(self) -> None:
        has_changes = False
        if self._sticker_snapshot is not None:
            has_changes = (json.dumps(self._sticker_store, sort_keys=True) != 
                           json.dumps(self._sticker_snapshot, sort_keys=True))
        
        if has_changes:
            msg = QMessageBox(self)
            msg.setWindowModality(Qt.WindowModality.WindowModal)
            msg.setWindowTitle("변경사항 저장")
            msg.setText("스티커 변경사항이 있습니다. 저장하시겠습니까?")
            msg.setIcon(QMessageBox.Question)
            msg.setStandardButtons(QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel)
            
            yes_btn = msg.button(QMessageBox.Yes)
            no_btn = msg.button(QMessageBox.No)
            cancel_btn = msg.button(QMessageBox.Cancel)
            if yes_btn: yes_btn.setText("저장")
            if no_btn: no_btn.setText("저장 안 함")
            if cancel_btn: cancel_btn.setText("취소")
            
            ret = msg.exec()
            if ret == QMessageBox.Yes:
                self._complete_sticker_edit_mode()
            elif ret == QMessageBox.No:
                self._cancel_sticker_edit_mode()
            else:
                return
        else:
            self._complete_sticker_edit_mode()

    def _add_sticker(self, name: str) -> None:
        resolved_name = self._resolve_sticker_asset_name(name)
        if not self._sticker_edit_mode or resolved_name is None:
            return
        self._sticker_recent = [resolved_name] + [item for item in self._sticker_recent if item != resolved_name]
        self._sticker_recent = self._sticker_recent[:20]
        self._sanitize_sticker_preferences()
        self._save_sticker_preferences()
        self._rebuild_sticker_palette_buttons()
        items = self._current_stickers()
        safe_id_key = resolved_name.replace(":", "_")
        item = {
            "id": f"{safe_id_key}_{len(items)+1}_{self.current_year}{self.current_month}",
            "asset": resolved_name,
            "x": 0.5,
            "y": 0.5,
            "scale": 100,
            "angle": 0,
        }
        if self._is_left_anchor_sticker(resolved_name):
            item["anchor"] = "left"
        items.append(item)
        self._selected_sticker_id = str(item["id"])
        self.sticker_scale_slider.setValue(100)
        self._render_stickers()

    def _selected_sticker(self) -> dict[str, object] | None:
        if not self._selected_sticker_id:
            return None
        for item in self._current_stickers():
            if str(item.get("id", "")) == self._selected_sticker_id:
                return item
        return None

    def _on_sticker_scale_changed(self, value: int) -> None:
        if not self._sticker_edit_mode:
            return
        item = self._selected_sticker()
        if item is None:
            return
        item["scale"] = max(60, min(360, int(value)))
        self._render_stickers()

    def _rotate_selected_sticker(self, delta: int) -> None:
        if not self._sticker_edit_mode:
            return
        item = self._selected_sticker()
        if item is None:
            return
        angle = int(item.get("angle", 0))
        item["angle"] = (angle + delta) % 360
        self._render_stickers()

    def _delete_selected_sticker(self) -> None:
        if not self._sticker_edit_mode or not self._selected_sticker_id:
            return
        self._sticker_store[self._month_key()] = [
            item for item in self._current_stickers() if str(item.get("id", "")) != self._selected_sticker_id
        ]
        self._selected_sticker_id = None
        self._render_stickers()

    def _nudge_selected_sticker(self, dx: int, dy: int) -> bool:
        if not self._sticker_edit_mode:
            return False
        item = self._selected_sticker()
        if item is None:
            return False
        width = max(1, self.sticker_overlay.width())
        height = max(1, self.sticker_overlay.height())
        asset_name = self._resolve_sticker_asset_name(str(item.get("asset", "")))
        left_anchor = bool(asset_name and self._is_left_anchor_sticker(asset_name) and str(item.get("anchor", "")) == "left")

        if left_anchor:
            current_x = int(round(max(0.0, min(1.0, float(item.get("x", 0.0)))) * width))
            widget = self._sticker_widgets.get(str(item.get("id", "")))
            widget_w = widget.width() if widget is not None else 0
            max_left = max(0, width - widget_w)
            next_x = max(0, min(max_left, current_x + int(dx)))
            item["x"] = next_x / width
        else:
            current_x = int(round(max(0.0, min(1.0, float(item.get("x", 0.5)))) * width))
            next_x = max(0, min(width, current_x + int(dx)))
            item["x"] = next_x / width

        current_y = int(round(max(0.0, min(1.0, float(item.get("y", 0.5)))) * height))
        next_y = max(0, min(height, current_y + int(dy)))
        item["y"] = next_y / height
        if asset_name and self._is_bottom_line_band(asset_name):
            geo = self._cell_geometry_near_point(next_x, next_y)
            if geo is not None:
                rel = (next_y - geo.top()) / max(1, geo.height())
                item["cell_y_ratio"] = max(0.0, min(1.0, float(rel)))
        self._render_stickers()
        return True

    def _on_sticker_press(self, event, sticker_id: str) -> None:
        if not self._sticker_edit_mode:
            return
        self._selected_sticker_id = sticker_id
        widget = self._sticker_widgets.get(sticker_id)
        if widget is not None:
            self._drag_offset = event.position().toPoint()
            widget.raise_()
        item = self._selected_sticker()
        if item is not None:
            self.sticker_scale_slider.blockSignals(True)
            self.sticker_scale_slider.setValue(int(item.get("scale", 100)))
            self.sticker_scale_slider.blockSignals(False)
        self._render_stickers()

    def _on_sticker_drag(self, event, sticker_id: str) -> None:
        if not self._sticker_edit_mode or sticker_id != self._selected_sticker_id:
            return
        item = self._selected_sticker()
        if item is None:
            return
        widget = self._sticker_widgets.get(sticker_id)
        if widget is None:
            return
        width = max(1, self.sticker_overlay.width())
        height = max(1, self.sticker_overlay.height())
        asset_name = self._resolve_sticker_asset_name(str(item.get("asset", "")))
        left_anchor = bool(asset_name and self._is_left_anchor_sticker(asset_name) and str(item.get("anchor", "")) == "left")
        if left_anchor:
            pos = widget.mapToParent(event.position().toPoint() - self._drag_offset)
            max_left = max(0, width - widget.width())
            px = max(0, min(max_left, pos.x()))
            item["x"] = px / width
            py = pos.y() + (widget.height() // 2)
        else:
            pos = widget.mapToParent(event.position().toPoint() - self._drag_offset + QPoint(widget.width() // 2, widget.height() // 2))
            px = max(0, min(width, pos.x()))
            item["x"] = px / width
            py = pos.y()
        py = max(0, min(height, py))
        item["y"] = py / height
        if asset_name and self._is_bottom_line_band(asset_name):
            geo = self._cell_geometry_near_point(px, py)
            if geo is not None:
                rel = (py - geo.top()) / max(1, geo.height())
                item["cell_y_ratio"] = max(0.0, min(1.0, float(rel)))
        self._render_stickers()

    def _render_stickers(self) -> None:
        overlay_w = max(1, self.sticker_overlay.width())
        overlay_h = max(1, self.sticker_overlay.height())
        current_ids: set[str] = set()
        month_items = self._current_stickers()
        _, _, _body_top, body_h = self._sticker_metrics()
        cell_w = max(1, overlay_w // 7)
        cell_h = max(1, body_h // 6)
        cell_min = max(1, min(cell_w, cell_h))
        base_icon = max(28, min(200, int(cell_min * 0.52)))

        for item in month_items:
            sticker_id = str(item.get("id", ""))
            asset_name = self._resolve_sticker_asset_name(str(item.get("asset", "")))
            if not sticker_id or asset_name is None:
                continue
            item["asset"] = asset_name
            current_ids.add(sticker_id)
            base = self._animated_sticker_base(sticker_id, asset_name) or self._sticker_assets[asset_name]
            scale = max(60, min(360, int(item.get("scale", 100))))
            angle = int(item.get("angle", 0)) % 360
            x = int(round(max(0.0, min(1.0, float(item.get("x", 0.5)))) * overlay_w))
            y = int(round(max(0.0, min(1.0, float(item.get("y", 0.5)))) * overlay_h))
            cell_geo = self._cell_geometry_near_point(x, y)
            if cell_geo is None:
                local_cell_w, local_cell_h = self._cell_size_near_point(x, y)
            else:
                local_cell_w, local_cell_h = max(1, cell_geo.width()), max(1, cell_geo.height())

            if self._is_band_sticker(asset_name):
                width_days = self._band_width_days(asset_name, scale)
                day_w = self._band_target_day_width_px(asset_name, local_cell_w)
                band_w = int(round(day_w * width_days))
                band_h = self._band_target_height_px(asset_name, local_cell_h)
                target_w = max(24, min(overlay_w, band_w))
                target_h = max(18, min(overlay_h, band_h))
                if self._is_box_sticker(asset_name):
                    if self._is_outline_only_box(asset_name):
                        cap_dst_w = self._band_cap_width_px(asset_name, local_cell_h)
                        pix = self._stretch_band_pixmap(
                            base,
                            target_w,
                            target_h,
                            cap_dst_w,
                            asset_name,
                        )
                    else:
                        pix = self._render_box_band_pixmap(asset_name, target_w, target_h)
                else:
                    cap_dst_w = self._band_cap_width_px(asset_name, local_cell_h)
                    pix = self._stretch_band_pixmap(
                        base,
                        target_w,
                        target_h,
                        cap_dst_w,
                        asset_name,
                    )
            else:
                icon_size = max(20, min(600, int(base_icon * (scale / 100))))
                pix = base.scaled(icon_size, icon_size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                if angle:
                    pix = pix.transformed(QTransform().rotate(float(angle)), Qt.SmoothTransformation)

            widget = self._sticker_widgets.get(sticker_id)
            if widget is None:
                widget = StickerItem(self.sticker_overlay, sticker_id, self._on_sticker_press, self._on_sticker_drag)
                self._sticker_widgets[sticker_id] = widget
            widget.setPixmap(pix)
            widget.resize(pix.size())
            widget.highlight_color = QColor(self.palette["accent"])
            widget.setToolTip(self._sticker_display_name(asset_name) if self._sticker_edit_mode else "")
            left_anchor = bool(self._is_left_anchor_sticker(asset_name) and str(item.get("anchor", "")) == "left")
            if self._is_left_anchor_sticker(asset_name) and "anchor" not in item:
                # Backward compatibility: legacy band stickers stored center anchor.
                center_x = max(0.0, min(1.0, float(item.get("x", 0.5))))
                left_x = max(0.0, min(1.0, center_x - (widget.width() / 2.0) / max(1, overlay_w)))
                item["x"] = left_x
                item["anchor"] = "left"
                left_anchor = True
            if self._is_band_sticker(asset_name):
                if self._is_outline_only_box(asset_name):
                    # Keep outline boxes locked to calendar row boundaries on resize.
                    if cell_geo is not None:
                        y = cell_geo.top() + (widget.height() // 2)
                    else:
                        y -= (self._band_vertical_lift_px(local_cell_h) // 2) + 1
                elif self._is_bottom_line_band(asset_name):
                    # Orange line: keep Y anchored to row-relative position while resizing.
                    if cell_geo is not None:
                        raw_ratio = item.get("cell_y_ratio")
                        if raw_ratio is None:
                            inferred = (y - cell_geo.top()) / max(1, local_cell_h)
                            y_ratio = max(0.0, min(1.0, float(inferred)))
                            item["cell_y_ratio"] = y_ratio
                        else:
                            y_ratio = max(0.0, min(1.0, float(raw_ratio)))
                        y = cell_geo.top() + int(round(local_cell_h * y_ratio))
                    else:
                        y -= (self._band_vertical_lift_px(local_cell_h) // 2) + 1
                else:
                    y -= self._band_vertical_lift_px(local_cell_h)
            if left_anchor:
                max_left = max(0, overlay_w - widget.width())
                widget.move(max(0, min(max_left, x)), y - widget.height() // 2)
            else:
                widget.move(x - widget.width() // 2, y - widget.height() // 2)
            if self._sticker_edit_mode and sticker_id == self._selected_sticker_id:
                if self._is_outline_only_box(asset_name) or self._is_bottom_line_band(asset_name):
                    widget.setStyleSheet("background: transparent; border: none;")
                else:
                    widget.setStyleSheet(f"background: transparent; border: 2px dashed {self.palette['accent']};")
            else:
                widget.setStyleSheet("background: transparent; border: none;")
            widget.show()
            widget.raise_()

        if self._selected_sticker_id and self._selected_sticker_id in self._sticker_widgets:
            self._sticker_widgets[self._selected_sticker_id].raise_()

        for sticker_id, widget in list(self._sticker_widgets.items()):
            if sticker_id in current_ids:
                continue
            widget.deleteLater()
            self._sticker_widgets.pop(sticker_id, None)
            self._sticker_animation_state.pop(sticker_id, None)

    def refresh(self, force_theme: bool = False) -> None:
        if self.theme_name not in THEMES:
            self.theme_name = "warm"
        self.palette = THEMES[self.theme_name]
        if self.sidebar_mode == "search" and self.search_query:
            self.search_results = self._search_calendar_entries(self.search_query)

        theme_changed = (self.theme_name != getattr(self, "_current_applied_theme", None)) or force_theme
        if theme_changed:
            self.setStyleSheet(app_stylesheet(self.palette))
            self._apply_tooltip_palette()
            if getattr(self, "_task_manager_dialog", None) is not None and self._task_manager_dialog.isVisible():
                self._task_manager_dialog.apply_palette(self.palette)
            if getattr(self, "_work_manager_dialog", None) is not None:
                self._work_manager_dialog.apply_palette(self.palette)
            if getattr(self, "_desktop_widget", None) is not None and self._desktop_widget.isVisible():
                self._desktop_widget.apply_theme()
            sp = self.palette
            self.sticker_toolbar.setStyleSheet(f"""
                QFrame#stickerToolbar {{
                    background: {sp['panel']};
                    border: 2px solid {sp['accent']};
                    border-radius: 12px;
                }}
                QLabel {{ background: transparent; border: none; }}
                QLabel#stickerDragHandle {{ color: {sp['muted']}; font-size: 14px; font-weight: bold; }}
                QLabel#stickerPanelTitle {{ color: {sp['text']}; font-size: 14px; font-weight: 700; }}
                QLabel#stickerSectionLabel {{ color: {sp['muted']}; font-size: 11px; }}
                QLabel#stickerFieldLabel {{ color: {sp['text']}; font-size: 12px; }}
                QFrame#stickerDivider {{ background: {sp.get('line_soft', sp['line'])}; border: none; }}
                QToolButton#stickerChip {{
                    background: {sp['panel_alt']};
                    border: 1px solid {sp.get('line_soft', sp['line'])};
                    border-radius: 8px;
                    padding: 0px;
                }}
                QToolButton#stickerChip:hover {{ background: {sp['accent_soft']}; border-color: {sp['accent']}; }}
                QPushButton#stickerPrimaryButton {{
                    background: {sp['accent']}; color: {sp.get('button_text', '#FFFFFF')};
                    border: 1px solid {sp['accent']}; border-radius: 6px; padding: 4px 12px; font-weight: 600;
                }}
                QPushButton#stickerSecondaryButton {{
                    background: {sp['panel']}; color: {sp['text']};
                    border: 1px solid {sp['line']}; border-radius: 6px; padding: 4px 10px;
                }}
                QPushButton#stickerSecondaryButton:hover {{ background: {sp['panel_alt']}; border-color: {sp['accent']}; }}
                QPushButton#stickerLinkButton {{
                    background: transparent; color: {sp['accent']}; border: none; padding: 0px 2px; font-weight: 600;
                }}
                QPushButton#stickerLinkButton:hover {{ text-decoration: underline; }}
                QPushButton#stickerDangerButton {{
                    background: {sp['panel']}; color: {sp.get('danger', '#C0392B')};
                    border: 1px solid {sp.get('danger', '#C0392B')}; border-radius: 6px; padding: 4px 12px;
                }}
                QPushButton#stickerDangerButton:hover {{ background: {sp['panel_alt']}; }}
                QSlider#stickerScaleSlider::groove:horizontal {{
                    background: {sp.get('line_soft', sp['line'])}; height: 4px; border-radius: 2px;
                }}
                QSlider#stickerScaleSlider::sub-page:horizontal {{ background: {sp['accent']}; border-radius: 2px; }}
                QSlider#stickerScaleSlider::handle:horizontal {{
                    background: {sp['panel']}; border: 2px solid {sp['accent']};
                    width: 12px; margin: -6px 0; border-radius: 8px;
                }}
            """)
            self.sidebar_scroll.setStyleSheet(
                f"QScrollArea {{ background: {self.palette['panel']}; border: none; }}"
                f"QScrollArea > QWidget > QWidget {{ background: {self.palette['panel']}; }}"
            )
            self.sidebar_content.setStyleSheet(f"background: {self.palette['panel']};")
            self.calendar_grid_widget.setStyleSheet("QWidget#calendarGridWidget { background: transparent; }")
            if hasattr(self, "info_title"):
                self.info_title.setStyleSheet(f"font-size: 13px; font-weight: bold; color: {self.palette['text']}; background: transparent; border: none;")
            if hasattr(self, "info_add_button"):
                self.info_add_button.setStyleSheet(f"background: {self.palette['accent']}; color: {self.palette['button_text']}; border: none; border-radius: 4px; padding: 1px 8px; font-size: 12px; font-weight: bold;")
            if hasattr(self, "info_group_button"):
                self.info_group_button.setStyleSheet(f"background: {self.palette['panel_alt']}; color: {self.palette['text']}; border: 1px solid {self.palette['line']}; border-radius: 4px; padding: 1px 6px; font-size: 12px;")
            if hasattr(self, "info_export_button"):
                self.info_export_button.setStyleSheet(f"background: {self.palette['panel_alt']}; color: {self.palette['text']}; border: 1px solid {self.palette['line']}; border-radius: 4px; padding: 1px 6px; font-size: 12px;")
            if hasattr(self, "window_switcher"):
                self.window_switcher.apply_palette(self.palette)
            if hasattr(self, "sidebar_close_btn"):
                self.sidebar_close_btn.setStyleSheet(f"background: {self.palette['panel_alt']}; color: {self.palette['text']}; border: 1px solid {self.palette['line']}; border-radius: 4px; padding: 0px;")
            if hasattr(self, "search_input"):
                self.search_input.setStyleSheet(
                    f"background: {self.palette['panel_alt']}; color: {self.palette['text']};"
                    f"border: 1px solid {self.palette['line']}; border-radius: 6px; padding: 4px 8px; font-size: 12px;"
                )
            for idx, label in enumerate(self.weekday_labels):
                if idx == 0:
                    color = self.palette["danger"]
                elif idx == 6:
                    color = self.palette["info"]
                else:
                    color = self.palette["text"]
                label.setStyleSheet(
                    f"background: {self.palette['panel_alt']}; color: {color};"
                    f"border: 1px solid {self.palette['line']}; padding: 4px 0 3px 0;"
                    f"font-size: 12px; font-weight: bold;"
                )
            self._current_applied_theme = self.theme_name
        self.year_button.setText(f"{self.current_year}년")
        self.month_button.setText(f"{self.current_month}월")
        self.calendar_title.setText(f"{self.current_year}년 {self.current_month}월")
        self._enforce_equal_calendar_cells()
        self._render_calendar()
        self._render_sidebar()
        self._sync_sticker_overlay()
        self._render_stickers()
        self._apply_clickable_cursor()
        if getattr(self, "_work_manager_dialog", None) is not None and self._work_manager_dialog.isVisible():
            self._work_manager_dialog._refresh_work_schedules_list()
        if getattr(self, "_desktop_widget", None) is not None and self._desktop_widget.isVisible():
            self._desktop_widget.refresh_calendar()

    def _get_calendar_task_statuses(self) -> list[str]:
        from taskcalendar.qt_task_manager import get_calendar_task_statuses
        return get_calendar_task_statuses(self.repository)

    def _create_task_count_badge(self, target_day: date, tasks: list[CalendarEntry]) -> QWidget:
        count = len(tasks)
        badge = InkChipLabel(f"문서 {count}건")
        badge.setCursor(Qt.PointingHandCursor)
        badge.setFixedHeight(18)

        is_dark = self.theme_name == "dark"
        # 작은 알약: 스킨의 강조색 옅은 바탕 + 강조색 글씨 (스킨마다 어울리는 색)
        line_c = self.palette.get("line", "#D9D2C3")
        muted_c = self.palette.get("muted", "#6B7280")
        accent_c = self.palette.get("accent", "#1F6F62")
        accent_soft_c = self.palette.get("accent_soft", "#E4F1EC")
        chip_bg = accent_soft_c
        if target_day in (getattr(self, "selected_day", None), date.today()):
            # 선택·오늘 칸은 바탕이 이미 강조색이라 알약을 흰(패널) 바탕으로 띄운다
            chip_bg = self.palette.get("panel", "#FFFFFF")

        panel_col = "#1E293B" if is_dark else "#FFFFFF"
        text_main = "#F8FAFC" if is_dark else "#0F172A"
        text_muted = self.palette.get("muted", "#667085")
        accent_col = accent_c
        line_col = "#475569" if is_dark else "#CBD5E1"

        badge.set_chip_colors(chip_bg, accent_c, accent_c)
        badge.setStyleSheet(f"""
            QLabel {{ background: transparent; border: none; padding: 0px; margin: 0px; }}
            QToolTip {{
                background-color: {panel_col};
                color: {text_main};
                border: 1px solid {line_col};
                border-radius: 6px;
                padding: 6px 10px;
                font-family: {font_family_css()};
                font-size: 12px;
                font-weight: 500;
            }}
        """)

        html_lines = [
            f"<div style=\"font-family: {font_family_css()}; font-size: {scale_px(12)}px; color: {text_main}; white-space: nowrap;\">",
            f"<div style=\"font-weight: bold; font-size: {scale_px(12)}px; margin-bottom: 4px; white-space: nowrap;\"><nobr>{target_day.strftime('%Y-%m-%d')} 문서 {count}건</nobr></div>",
            f"<hr style=\"border: none; border-top: 1px solid {line_col}; margin: 4px 0 6px 0;\">",
            f"<div style=\"font-size: {scale_px(11.5)}px; line-height: 150%; white-space: nowrap;\">",
        ]
        for t in tasks[:10]:
            clean_title = " ".join((t.title or "").split())
            if len(clean_title) > 65:
                clean_title = clean_title[:62] + "..."
            cat_html = f"<b style=\"color: {accent_col};\">[{t.memo_group}]</b> " if t.memo_group else ""
            author_html = f" <span style=\"color: {text_muted};\">({t.assignee})</span>" if t.assignee else ""
            st_html = f" - <span style=\"font-weight: 600;\">{t.status}</span>" if t.status else ""
            html_lines.append(f"<nobr>• {cat_html}{clean_title}{author_html}{st_html}</nobr><br>")
        if count > 10:
            html_lines.append(f"<nobr><span style=\"color: {text_muted};\">외 {count - 10}건...</span></nobr><br>")
        html_lines.append("</div>")
        html_lines.append(f"<div style=\"font-size: 10.5px; color: {text_muted}; margin-top: 6px; white-space: nowrap;\"><nobr>(누르면 문서 탭에서 이 문서들을 골라 보여 줍니다)</nobr></div>")
        html_lines.append("</div>")
        badge.setToolTip("".join(html_lines))

        ids = [t.entry_id for t in tasks if t.entry_id]

        def _on_badge_clicked(day=target_day, ids=ids):
            self.selected_day = day
            self.sidebar_mode = "day"
            self._render_sidebar()
            self._open_task_manager()
            # 그날 문서들을 문서 목록에서 한꺼번에 골라 둔다
            tm = getattr(self, "_task_manager_dialog", None)
            if tm is not None and hasattr(tm, "select_and_highlight_tasks"):
                try:
                    tm.reload_tasks()
                    tm.select_and_highlight_tasks(ids)
                except Exception:
                    logger.exception("Failed to select the day's documents")

        badge.clicked.connect(_on_badge_clicked)
        return badge

    def _render_calendar(self) -> None:
        entries = self.repository.list_entries_for_month(self.current_year, self.current_month)
        item_capacity = self._calendar_item_capacity()
        self._last_calendar_item_capacity = item_capacity
        grouped: dict[date, list[CalendarEntry]] = {}
        for entry in entries:
            if entry.entry_type != EntryType.TASK and entry.day and self.hide_completed_on_calendar and self._is_entry_completed_on_day(entry, entry.day):
                continue
            if entry.day:
                grouped.setdefault(entry.day, []).append(entry)

        allowed_task_statuses = set(self._get_calendar_task_statuses())

        cal = calendar.Calendar(firstweekday=6)
        weeks = cal.monthdatescalendar(self.current_year, self.current_month)
        while len(weeks) < 6:
            last_day = weeks[-1][-1]
            weeks.append([last_day.fromordinal(last_day.toordinal() + offset + 1) for offset in range(7)])
        flat_days = [item for week in weeks[:6] for item in week]

        for index, current_day in enumerate(flat_days):
            cell = self.day_cells[index]
            cell.clear_items()
            cell.day_value = current_day
            in_month = current_day.month == self.current_month
            is_today = current_day == date.today()
            is_selected = current_day == self.selected_day
            holiday_name = self._holiday_name_for_day(current_day)
            cell_style = day_cell_style(self.palette, in_month, is_today, is_selected)
            if getattr(cell, "_applied_style", None) != cell_style:
                cell.setStyleSheet(cell_style)
                cell._applied_style = cell_style
            cell.number_label.setText(str(current_day.day))

            if holiday_name:
                num_style = f"font-size: 11pt; font-weight: bold; color: {self.palette['danger']}; background: transparent; border: none;"
            elif current_day.weekday() == 6:
                num_style = f"font-size: 11pt; font-weight: bold; color: {self.palette['danger']}; background: transparent; border: none;"
            elif current_day.weekday() == 5:
                num_style = f"font-size: 11pt; font-weight: bold; color: {self.palette['info']}; background: transparent; border: none;"
            else:
                color = self.palette.get("badge_selected_fg", self.palette["text"]) if is_selected else (self.palette["text"] if in_month else self.palette["muted"])
                weight = "bold" if in_month else "500"
                num_style = f"font-size: 11pt; font-weight: {weight}; color: {color}; background: transparent; border: none;"
            if getattr(cell.number_label, "_applied_style", None) != num_style:
                cell.number_label.setStyleSheet(num_style)
                cell.number_label._applied_style = num_style

            solar_term = get_solar_term(current_day) if getattr(self, "show_solar_terms", True) else ""
            show_lunar = getattr(self, "show_lunar_calendar", True)
            lunar_freq = getattr(self, "lunar_display_frequency", "all")
            raw_lunar = get_lunar_date(current_day) if show_lunar else None
            lunar_info = None

            if raw_lunar:
                show_today = False
                if lunar_freq == "all":
                    show_today = True
                elif lunar_freq == "weekly":
                    show_today = (current_day.weekday() == 6)
                elif lunar_freq == "monthly_1st":
                    show_today = (current_day.day == 1)
                elif lunar_freq == "lunar_1st":
                    show_today = (raw_lunar.day == 1)
                elif lunar_freq == "lunar_1st_15th":
                    show_today = (raw_lunar.day in (1, 15))
                elif lunar_freq == "ten_days":
                    show_today = (current_day.day in (1, 11, 21))
                else:
                    show_today = True

                if show_today:
                    lunar_info = raw_lunar

            num_tip_parts = [current_day.strftime("%Y-%m-%d")]
            if holiday_name:
                num_tip_parts.append(holiday_name)
            if solar_term:
                num_tip_parts.append(f"24절기: {solar_term}")
            if raw_lunar:
                leap_pfx = "윤" if raw_lunar.is_leap else ""
                num_tip_parts.append(f"음력 {leap_pfx}{raw_lunar.month}월 {raw_lunar.day}일")
            cell.number_label.setToolTip(" | ".join(num_tip_parts))

            label_parts = []
            tooltip_parts = []

            if solar_term:
                label_parts.append(solar_term)
                tooltip_parts.append(f"24절기: {solar_term}")

            if lunar_info:
                leap_prefix = "윤" if lunar_info.is_leap else ""
                label_parts.append(f"{leap_prefix}{lunar_info.month}.{lunar_info.day}")
                tooltip_parts.append(f"음력 {leap_prefix}{lunar_info.month}월 {lunar_info.day}일")

            if label_parts:
                cell.lunar_label.setText(" ".join(label_parts))
                if solar_term:
                    term_color = self.palette.get("accent", "#10b981") if self.theme_name == "dark" else self.palette.get("success", "#10b981")
                    lunar_style = f"font-size: 8pt; font-weight: bold; color: {term_color}; background: transparent; border: none;"
                else:
                    lunar_color = self.palette.get("badge_selected_fg", self.palette["muted"]) if is_selected else self.palette["muted"]
                    lunar_style = f"font-size: 8pt; font-weight: 500; color: {lunar_color}; background: transparent; border: none;"
                if getattr(cell.lunar_label, "_applied_style", None) != lunar_style:
                    cell.lunar_label.setStyleSheet(lunar_style)
                    cell.lunar_label._applied_style = lunar_style
                cell.lunar_label.setToolTip(" / ".join(tooltip_parts))
                cell.lunar_label.show()
            else:
                cell.lunar_label.hide()

            badge_text = "오늘" if is_today else "선택" if is_selected else ""
            if badge_text:
                cell.badge_label.setText(badge_text)
                b_style = badge_style(self.palette, badge_text == "선택")
                if getattr(cell.badge_label, "_applied_style", None) != b_style:
                    cell.badge_label.setStyleSheet(b_style)
                    cell.badge_label._applied_style = b_style
                cell.badge_label.show()
            else:
                cell.badge_label.hide()

            day_entries = grouped.get(current_day, [])
            schedule_entries = [e for e in day_entries if e.entry_type != EntryType.TASK]
            task_entries = [e for e in day_entries if e.entry_type == EntryType.TASK]
            filtered_tasks = [t for t in task_entries if (t.status or "등록") in allowed_task_statuses]

            show_task_count = getattr(self, "show_task_count_on_calendar", True) and len(filtered_tasks) > 0

            slots_for_entries = item_capacity
            entry_fg = self.palette.get("badge_selected_fg", self.palette.get("entry_text", self.palette["text"])) if is_selected else self.palette.get("entry_text", self.palette["text"])
            more_fg = self.palette.get("badge_selected_fg", self.palette.get("more_text", self.palette["muted"])) if is_selected else self.palette.get("more_text", self.palette["muted"])
            if holiday_name:
                holiday_label = QLabel(holiday_name)
                holiday_label.setStyleSheet(f"color: {self.palette['danger']}; font-size: 9pt; font-weight: bold; background: transparent; border: none;")
                cell.items_layout.addWidget(holiday_label, 0, Qt.AlignLeft)
                slots_for_entries = max(0, item_capacity - 1)

            # 업무 건수 배지가 표시되면 슬롯 1개 차감하여 배치
            available_schedule_slots = max(0, slots_for_entries - (1 if show_task_count else 0))

            if show_task_count:
                task_badge = self._create_task_count_badge(current_day, filtered_tasks)
                cell.items_layout.addWidget(task_badge, 0, Qt.AlignLeft)

            # Prefer showing one more real item instead of a lone "+1건" marker.
            if len(schedule_entries) == available_schedule_slots + 1:
                available_schedule_slots += 1
            on_reorder = lambda s_id, s_day, t_day, t_id, b: self._move_calendar_entry(s_id, s_day, t_day, t_id, b)
            for entry in schedule_entries[:available_schedule_slots]:
                edit_entry = lambda e=entry: self._edit_entry(e.entry_type, e)
                completed_on_day = self._is_entry_completed_on_day(entry, current_day)
                chip = DraggableCalendarEntryChip(
                    cell,
                    entry,
                    current_day,
                    self._entry_title_text(entry),
                    f"[{entry.start_time}] " if entry.start_time else "",
                    entry_fg,
                    self.palette["info"],
                    edit_entry,
                    completed_on_day,
                    entry.bg_color,
                    on_reorder,
                    on_context_menu=lambda pos, e=entry: self._show_schedule_context_menu(e, pos),
                )
                cell.items_layout.addWidget(chip, 0, Qt.AlignLeft)
            if len(schedule_entries) > available_schedule_slots:
                more = QLabel(f"+{len(schedule_entries) - available_schedule_slots}건")
                more.setStyleSheet(
                    f"background: transparent; border: none; font-size: 9pt; font-weight: bold; color: {more_fg};"
                )
                cell.items_layout.addWidget(more)

    def _debounced_render_sidebar(self, delay_ms: int = 50) -> None:
        if not hasattr(self, "_sidebar_render_timer"):
            self._sidebar_render_timer = QTimer(self)
            self._sidebar_render_timer.setSingleShot(True)
            self._sidebar_render_timer.timeout.connect(self._render_sidebar)
        self._sidebar_render_timer.start(delay_ms)

    def _render_sidebar(self) -> None:
        if getattr(self, "_current_page", "calendar") == "memo":
            self._render_memo_page()
        while self.sidebar_layout.count() > 1:
            item = self.sidebar_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        self._memo_card_widgets.clear()
        self.info_title.setStyleSheet(f"font-size: 13px; font-weight: bold; color: {self.palette['text']}; background: transparent; border: none;")

        if self.sidebar_mode == "search":
            self.info_add_button.hide()
            self.info_group_button.hide()
            self.info_export_button.show()
            self.info_title.setText(f"검색결과 {len(self.search_results)}건")
            if not self.search_results:
                self.sidebar_layout.insertWidget(0, self._empty_label("검색 결과가 없습니다."))
                return
            for entry in self.search_results:
                self.sidebar_layout.insertWidget(self.sidebar_layout.count() - 1, self._search_result_row(entry))
            return

        if self.sidebar_mode == "memo":
            self.info_export_button.hide()
            self.info_add_button.show()
            self.info_group_button.show()
            items = self._ordered_memos(self.repository.list_memos())
            self.info_title.setText(f"메모 {len(items)}개")
            self.info_add_button.setText("메모 추가")
            if not items:
                self.sidebar_layout.insertWidget(0, self._empty_label("등록된 메모가 없습니다."))
                return
            for entry in items:
                card = self._sidebar_card(entry)
                self.sidebar_layout.insertWidget(self.sidebar_layout.count() - 1, card)
                if entry.entry_id is not None:
                    self._memo_card_widgets[int(entry.entry_id)] = card
            if self._pending_scroll_memo_id is not None:
                target = self._memo_card_widgets.get(self._pending_scroll_memo_id)
                self._pending_scroll_memo_id = None
                if target is not None:
                    QTimer.singleShot(0, lambda w=target: self.sidebar_scroll.ensureWidgetVisible(w, 0, 8))
            return
        self.info_export_button.hide()
        self.info_add_button.hide()  # 일정 추가는 달력 머리의 [＋ 일정 추가] 하나로
        self.info_group_button.hide()

        self.info_title.setText(self.selected_day.strftime("%Y.%m.%d"))
        self.info_add_button.setText("일정 추가")
        items = [e for e in self.repository.list_entries_for_day(self.selected_day) if e.entry_type != EntryType.TASK]
        if not items:
            self.sidebar_layout.insertWidget(0, self._empty_label("등록된 일정이 없습니다."))
            return
        for entry in items:
            self.sidebar_layout.insertWidget(self.sidebar_layout.count() - 1, self._sidebar_card(entry))

    def _search_calendar_entries(self, query: str) -> list[CalendarEntry]:
        """캘린더 검색은 일정만 찾는다 (메모는 메모 탭, 문서는 문서 탭에서 각각 검색)."""
        found = self.repository.search_entries(query, limit=1000)
        return [e for e in found if e.entry_type == EntryType.SCHEDULE][:200]

    def _search_result_row(self, entry: CalendarEntry) -> QWidget:
        row = QFrame()
        row.setObjectName("panel")
        row_layout = QVBoxLayout(row)
        row_layout.setContentsMargins(10, 8, 10, 8)
        row_layout.setSpacing(4)

        if entry.entry_type == EntryType.MEMO:
            tag_color = self.palette.get("icon_important", "#ffd166")
            tag_html = f'<span style="color: {tag_color}; font-weight: bold;">[메모]</span>'
            headline_html = f"{tag_html} {(entry.title or '메모').strip()}"
        else:
            anchor = entry.start_date or entry.day or date.today()
            if entry.entry_type == EntryType.SCHEDULE:
                tag_color = self.palette.get("info", "#8ab6ff")
                tag_text = "[일정]"
            else:
                tag_color = self.palette.get("work", "#8b78f1")
                tag_text = "[업무]"
            tag_html = f'<span style="color: {tag_color}; font-weight: bold;">{tag_text}</span>'
            headline_html = f"{tag_html} {anchor.strftime('%Y.%m.%d')}"
            
        title_lbl = ClickableLabel()
        title_lbl.setText(headline_html)
        title_lbl.setStyleSheet(f"color: {self.palette['text']}; background: transparent; border: none; font-size: 13px; font-weight: 600;")
        title_lbl.clicked.connect(lambda e=entry: self._open_search_result(e))
        row_layout.addWidget(title_lbl)

        shown_title = ""
        if entry.entry_type != EntryType.MEMO:
            # 일정 제목 줄: 문서·업무와 연결된 일정은 [문서] 글자 대신 그림
            import html as _html

            link_kind = entry_link_kind(entry)
            shown_title = strip_link_prefix(entry.title or "") if link_kind else (entry.title or "").strip()
            if shown_title:
                icon_html = ""
                if link_kind:
                    icon_url = QUrl.fromLocalFile(link_icon_path(link_kind)).toString()
                    icon_html = f'<img src="{icon_url}" width="13" height="13" style="vertical-align: middle;">&nbsp;'
                name_lbl = ClickableLabel(f"{icon_html}{_html.escape(shown_title)}", is_elided=False)
                name_lbl.setWordWrap(True)
                name_lbl.setStyleSheet(f"color: {self.palette['text']}; background: transparent; border: none; font-size: 12px;")
                name_lbl.clicked.connect(lambda e=entry: self._open_search_result(e))
                row_layout.addWidget(name_lbl)

        desc_core = strip_link_prefix(entry.description or "") if entry_link_kind(entry) else (entry.description or "")
        if entry.description and desc_core.strip() and desc_core.strip() != shown_title:
            if entry.description.strip().startswith("<"):
                from PySide6.QtGui import QTextDocument
                doc = QTextDocument()
                doc.setHtml(entry.description)
                plain_desc = doc.toPlainText()
            else:
                plain_desc = entry.description
            preview = " ".join(plain_desc.splitlines()).strip()
            if len(preview) > 70:
                preview = preview[:70].rstrip() + "..."
            detail = QLabel(preview)
            detail.setObjectName("muted")
            detail.setWordWrap(True)
            detail.setStyleSheet(f"color: {self.palette['muted']}; background: transparent; border: none;")
            row_layout.addWidget(detail)

        return row

    def _open_search_result(self, entry: CalendarEntry) -> None:
        if entry.entry_type == EntryType.MEMO:
            self._memo_page_scroll_to = entry.entry_id
            self.switch_to_window("memo")
            return
        target = entry.start_date or entry.day or date.today()
        self.current_year = target.year
        self.current_month = target.month
        self.selected_day = target
        self.sidebar_mode = "day"
        self.refresh()

    def _entry_body_text(self, entry: CalendarEntry) -> str:
        """일정 본문에서 제목과 중복되는 첫 줄을 제거한 표시용 본문."""
        text = entry.description or ""
        if entry.entry_type == EntryType.MEMO or text.strip().startswith("<"):
            return text
        lines = text.splitlines()
        title = (entry.title or "").strip()
        first = lines[0].strip() if lines else ""
        same_as_title = bool(title) and (
            first == title or (bool(entry_link_kind(entry)) and strip_link_prefix(first) == strip_link_prefix(title))
        )
        if same_as_title:
            return "\n".join(lines[1:]).lstrip("\n")
        return text

    # ── 메모 탭 ────────────────────────────────────────────────────

    def _build_memo_page(self) -> QWidget:
        page = QFrame()
        page.setObjectName("memoPage")
        page.setAttribute(Qt.WA_StyledBackground, True)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 12, 16, 0)
        layout.setSpacing(10)

        head = QHBoxLayout()
        head.setSpacing(8)
        self.memo_page_title = QLabel("메모")
        self.memo_page_title.setObjectName("memoPageTitle")
        _title_font = QFont(self.memo_page_title.font())
        _title_font.setPixelSize(15)
        _title_font.setWeight(QFont.Weight.Bold)
        self.memo_page_title.setFixedWidth(QFontMetrics(_title_font).horizontalAdvance("메모 999 / 999개") + 4)
        head.addWidget(self.memo_page_title)
        self.memo_chip_bar = QWidget()
        self.memo_chip_layout = QHBoxLayout(self.memo_chip_bar)
        self.memo_chip_layout.setContentsMargins(8, 0, 0, 0)
        self.memo_chip_layout.setSpacing(6)
        head.addWidget(self.memo_chip_bar)
        head.addStretch(1)
        self.memo_search_input = QLineEdit()
        self.memo_search_input.setPlaceholderText("메모 검색 (Enter)")
        self.memo_search_input.setClearButtonEnabled(True)
        self.memo_search_input.setMinimumWidth(140)
        self.memo_search_input.setMaximumWidth(260)
        self.memo_search_input.setFixedHeight(30)
        self.memo_search_input.returnPressed.connect(self._run_memo_search)
        # 검색어를 다 지우면 바로 전체 목록으로
        self.memo_search_input.textChanged.connect(lambda t: self._run_memo_search() if not t.strip() else None)
        head.addWidget(self.memo_search_input)
        self.memo_search_button = QPushButton("검색")
        self.memo_search_button.setObjectName("topbarButton")
        self.memo_search_button.setFixedHeight(30)
        self.memo_search_button.setCursor(Qt.PointingHandCursor)
        self.memo_search_button.clicked.connect(self._run_memo_search)
        head.addWidget(self.memo_search_button)
        layout.addLayout(head)

        self.memo_scroll = QScrollArea()
        self.memo_scroll.setObjectName("memoScroll")
        self.memo_scroll.setWidgetResizable(True)
        self.memo_scroll.setFrameShape(QFrame.NoFrame)
        self.memo_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.memo_grid_host = QWidget()
        self.memo_grid_host.setObjectName("memoGridHost")
        self.memo_grid_host.setContextMenuPolicy(Qt.CustomContextMenu)
        self.memo_grid_host.customContextMenuRequested.connect(self._show_memo_board_empty_menu)
        host_layout = QVBoxLayout(self.memo_grid_host)
        host_layout.setContentsMargins(0, 0, 0, 16)
        host_layout.setSpacing(0)
        self.memo_grid = QGridLayout()
        self.memo_grid.setContentsMargins(0, 0, 0, 0)
        self.memo_grid.setHorizontalSpacing(12)
        self.memo_grid.setVerticalSpacing(12)
        host_layout.addLayout(self.memo_grid)
        host_layout.addStretch(1)
        self.memo_scroll.setWidget(self.memo_grid_host)
        self.memo_scroll.viewport().installEventFilter(self)
        layout.addWidget(self.memo_scroll, 1)

        self._memo_page_group = ""  # "" = 전체
        self._memo_query = ""
        self._memo_page_scroll_to = None
        self._memo_page_cols = 0
        return page

    def _memo_page_columns(self) -> int:
        scroll = getattr(self, "memo_scroll", None)
        width = scroll.viewport().width() if scroll is not None else 0
        card_w = self._memo_card_size()[0]
        return max(1, min(6, (width + 12) // (card_w + 12)))

    MEMO_BOARD_SCALE = 0.68

    def _memo_card_size(self) -> tuple[int, int]:
        """보드 카드 크기 = 새 메모 기본 크기(설정 → 메모 기본 크기)의 약 2/3, 모든 카드 같은 크기."""
        raw = self.repository.get_setting("memo_default_size", "380,360") or "380,360"
        try:
            w_str, h_str = raw.split(",")
            base_w, base_h = max(180, int(w_str)), max(150, int(h_str))
        except Exception:
            base_w, base_h = 380, 360
        return max(200, int(base_w * self.MEMO_BOARD_SCALE)), max(160, int(base_h * self.MEMO_BOARD_SCALE))

    def _memo_is_collapsed(self, entry_id: int) -> bool:
        """접힘 상태는 바탕화면 메모와 보드가 함께 쓴다 (메모 창이 저장하는 memo_collapsed_{id})."""
        dlg = self._active_memo_dialogs.get(int(entry_id))
        if dlg is not None and dlg.isVisible():
            return bool(getattr(dlg, "_is_collapsed", False))
        return self.repository.get_setting(f"memo_collapsed_{int(entry_id)}", "0") == "1"

    def _memo_font_pt(self) -> int:
        try:
            return max(8, int(self.repository.get_setting("memo_default_font_size", "11") or 11))
        except Exception:
            return 11

    # 보드 카드 동작 -------------------------------------------------------
    def _save_board_memo(self, card: "MemoBoardCard", updated: CalendarEntry) -> None:
        saved = self.repository.upsert_entry(updated)
        self.repository.save()
        card.entry = saved
        if hasattr(self, "_update_group_dialog_memos"):
            self._update_group_dialog_memos(saved)
        self._push_memo_to_floating(saved)

    def _push_memo_to_floating(self, saved: CalendarEntry) -> None:
        """보드에서 고친 제목·내용을 바탕화면 메모 창에 그대로 옮긴다 (그 창에서 쓰고 있으면 건드리지 않음)."""
        dlg = self._active_memo_dialogs.get(int(saved.entry_id)) if saved.entry_id is not None else None
        if dlg is None or not dlg.isVisible() or dlg.isActiveWindow():
            return
        try:
            if getattr(dlg, "entry", None) is not None:
                dlg.entry.title = saved.title
                dlg.entry.description = saved.description
            title_input = getattr(dlg, "title_input", None)
            desc_input = getattr(dlg, "description_input", None)
            plain_desc = self._memo_plain_text(saved)
            shown, from_body = memo_display_title((saved.title or "").strip(), plain_desc)
            shown_title = "" if from_body or (saved.title or "").strip() in ("제목 없음", "(제목 없음)") else (saved.title or "").strip()
            if title_input is not None:
                title_input.blockSignals(True)
                if title_input.text() != shown_title:
                    title_input.setText(shown_title)
                title_input.setPlaceholderText(shown if from_body else "메모 제목")
                title_input.blockSignals(False)
                if hasattr(dlg, "_update_title_input_width"):
                    dlg._update_title_input_width()
            if desc_input is not None:
                desc_input.blockSignals(True)
                if (saved.description or "").strip():
                    desc_input.setHtml(saved.description)
                else:
                    desc_input.clear()
                desc_input.is_todo_mode = ("☐" in (saved.description or "")) or ("☑" in (saved.description or ""))
                desc_input.blockSignals(False)
        except Exception:
            logger.exception("Failed to push board memo to floating window")

    def _delete_board_memo(self, card: "MemoBoardCard") -> None:
        """카드의 [×] / 메뉴 [메모 삭제]: 영구 삭제할지 묻고 지운다 (떠 있는 메모 창도 함께 닫힘)."""
        card.flush()
        entry = card.entry
        shown_title = memo_display_title(entry.title, self._memo_plain_text(entry))[0]
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("메모 삭제")
        box.setText(f"'{shown_title}' 메모를 영구 삭제할까요?")
        box.setInformativeText("삭제한 메모는 되돌릴 수 없습니다.")
        btn_delete = box.addButton("영구 삭제", QMessageBox.DestructiveRole)
        btn_cancel = box.addButton("취소", QMessageBox.RejectRole)
        box.setDefaultButton(btn_cancel)
        box.exec()
        if box.clickedButton() is not btn_delete:
            return
        card._deleted = True
        self._delete_entry(entry, confirmed=True)

    def _toggle_board_memo_pin(self, card: "MemoBoardCard") -> None:
        """[항상 위에 고정]: 바탕화면 메모가 떠 있으면 바로 적용, 아니면 다음에 띄울 때 적용되게 저장."""
        new_pinned = not card.is_pinned()
        dlg = self._active_memo_dialogs.get(int(card.entry.entry_id)) if card.entry.entry_id is not None else None
        if dlg is not None and dlg.isVisible() and hasattr(dlg, "_toggle_floating"):
            card.flush()
            dlg._toggle_floating(new_pinned)  # 창이 저장까지 한다
            fresh = self.repository.get_entry(int(card.entry.entry_id))
            if fresh is not None:
                card.entry = fresh
            card.apply_theme()
            return
        self._set_board_memo_field(card, icon_type="floating" if new_pinned else "")

    def _toggle_board_memo_collapse(self, card: "MemoBoardCard") -> None:
        """[–]: 제목 줄만 남게 접기 / 펼치기. 바탕화면에 떠 있는 메모 창도 함께 접힌다."""
        eid = int(card.entry.entry_id)
        new_state = not self._memo_is_collapsed(eid)
        if new_state:
            card.flush()
        dlg = self._active_memo_dialogs.get(eid)
        if dlg is not None and dlg.isVisible() and hasattr(dlg, "_toggle_collapse"):
            if bool(getattr(dlg, "_is_collapsed", False)) != new_state:
                dlg._toggle_collapse()  # 창이 접고, 상태도 저장하고, 보드에 알려 준다
        else:
            self.repository.set_setting(f"memo_collapsed_{eid}", "1" if new_state else "0")
        card.set_collapsed(new_state)

    def _on_floating_memo_collapse_changed(self, entry_id, collapsed: bool) -> None:
        """바탕화면 메모 창에서 접거나 펼치면 보드 카드도 같이."""
        try:
            card = getattr(self, "_memo_board_cards", {}).get(int(entry_id))
        except (TypeError, ValueError):
            return
        if card is not None and card._collapsed != collapsed:
            if collapsed:
                card.flush()
            card.set_collapsed(collapsed)

    def _open_board_memo_floating(self, card: "MemoBoardCard") -> None:
        """제목 줄 더블클릭: 바탕화면 메모로 띄운다 (이미 떠 있으면 앞으로)."""
        card.flush()
        self._edit_entry(EntryType.MEMO, card.entry)
        self._debounced_render_memo_page(80)

    def _toggle_board_memo_floating(self, card: "MemoBoardCard") -> None:
        card.flush()
        self._toggle_memo_floating(card.entry)
        self._debounced_render_memo_page(80)

    def _set_board_memo_field(self, card: "MemoBoardCard", **fields) -> None:
        """색상·그룹처럼 보드 메뉴에서 바꾸는 값: 저장하고, 떠 있는 메모 창에도 바로 반영."""
        from dataclasses import replace as _dc_replace

        card.flush()
        saved = self.repository.upsert_entry(_dc_replace(card.entry, **fields))
        self.repository.save()
        card.entry = saved
        dlg = self._active_memo_dialogs.get(int(saved.entry_id)) if saved.entry_id is not None else None
        if dlg is not None and getattr(dlg, "entry", None) is not None:
            for key, value in fields.items():
                setattr(dlg.entry, key, value)
            if "bg_color" in fields and hasattr(dlg, "_apply_memo_theme"):
                dlg._apply_memo_theme(fields["bg_color"])
        if "memo_group" in fields:
            self._refresh_all_group_dialogs()
        else:
            self._update_group_dialog_memos(saved)
        card.load(saved)
        self._render_memo_page()

    def _toggle_board_memo_todo(self, card: "MemoBoardCard") -> None:
        card.body.toggle_todo_style()
        card.flush()

    def _show_board_memo_menu(self, card: "MemoBoardCard", global_pos: QPoint) -> None:
        """바탕화면 메모의 오른쪽 클릭 메뉴와 같은 메뉴 (창에만 해당하는 투명도·항상 위 등은 뺌)."""
        entry = card.entry
        menu = QMenu(self)
        style_menu(menu, self.palette)
        menu.addAction("새 메모 추가").triggered.connect(self._add_memo_from_board)
        menu.addAction("새 그룹 추가...").triggered.connect(self._add_memo_group_from_board)
        menu.addSeparator()

        gid = entry.memo_group or ""
        grp = self.repository.get_memo_group(gid) if gid else None
        if grp:
            menu.addAction(f"소속 그룹 열기 ({grp.get('title', '그룹')})").triggered.connect(
                lambda: (self._open_memo_group(gid), self._render_memo_page())
            )
        menu.addAction("모든 메모 열기").triggered.connect(lambda: (self._open_all_memos(), self._render_memo_page()))
        menu.addAction("모든 메모 닫기").triggered.connect(lambda: (self._close_all_memos(), self._render_memo_page()))
        menu.addSeparator()

        group_menu = menu.addMenu("그룹 지정 / 이동")
        none_act = group_menu.addAction("그룹 없음 (지정 해제)")
        none_act.setCheckable(True)
        none_act.setChecked(not gid)
        none_act.triggered.connect(lambda: self._set_board_memo_field(card, memo_group=""))
        groups = self.repository.list_memo_groups()
        if groups:
            group_menu.addSeparator()
            for g in groups:
                g_id = str(g.get("id", ""))
                act = group_menu.addAction(str(g.get("title", "그룹")))
                act.setCheckable(True)
                act.setChecked(g_id == gid)
                act.triggered.connect(lambda _=False, t=g_id: self._set_board_memo_field(card, memo_group=t))
        group_menu.addSeparator()
        group_menu.addAction("새 그룹 생성 및 이동...").triggered.connect(
            lambda: (self._create_new_memo_group(assign_memo_id=int(entry.entry_id), open_on_desktop=False),
                     self._render_memo_page())
        )

        color_menu = menu.addMenu("메모 색상 변경")
        current_theme = card.theme_key()
        for key, th in MEMO_THEMES.items():
            act = color_menu.addAction(th["name"])
            act.setCheckable(True)
            act.setChecked(key == current_theme)
            act.triggered.connect(lambda _=False, k=key: self._set_board_memo_field(card, bg_color=k))

        is_todo = getattr(card.body, "is_todo_mode", False)
        todo_act = menu.addAction("To-Do 스타일로 변경" if not is_todo else "일반 텍스트로 변경")
        todo_act.setCheckable(True)
        todo_act.setChecked(is_todo)
        todo_act.triggered.connect(lambda: self._toggle_board_memo_todo(card))
        menu.addSeparator()

        menu.addAction("바탕화면에서 닫기" if card._floating else "바탕화면에 띄우기").triggered.connect(
            lambda: self._toggle_board_memo_floating(card)
        )
        menu.addAction("메모로 보고서 만들기").triggered.connect(lambda: self._create_report_from_memo(card.entry))
        menu.addSeparator()
        menu.addAction("메모 삭제").triggered.connect(lambda: self._delete_board_memo(card))
        menu.exec(global_pos)

    @staticmethod
    def _memo_plain_text(entry: CalendarEntry) -> str:
        text = entry.description or ""
        if "<" in text and ">" in text:
            from PySide6.QtGui import QTextDocument

            doc = QTextDocument()
            doc.setHtml(text)
            text = doc.toPlainText()
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        title = (entry.title or "").strip()
        if lines and title and lines[0] == title:
            lines = lines[1:]
        return "\n".join(lines)

    def _render_memo_page(self, *, force: bool = False) -> None:
        if not hasattr(self, "memo_grid"):
            return
        from taskcalendar.fonts import ui_font_scale

        p = self.palette
        accent = p.get("accent", "#2563EB")
        line = p.get("line_soft", p.get("line", "#E2E8F0"))
        muted = p.get("muted", "#64748B")
        pal_key = (tuple(sorted((str(k), str(v)) for k, v in p.items())), ui_font_scale())

        groups = self.repository.list_memo_groups()
        group_titles = {str(g.get("id", "")): str(g.get("title", "그룹")) for g in groups if g.get("id")}
        if self._memo_page_group and self._memo_page_group not in group_titles:
            self._memo_page_group = ""

        items = self._ordered_memos(self.repository.list_memos())
        total = len(items)
        query = self._memo_query.lower()
        # 아직 저장 전(제목·내용이 비어 있는) 새 메모 창 → '작성 중' 카드로 맨 뒤에 보여 준다
        drafts = []
        if not query:
            for key, dlg in list(self._active_memo_dialogs.items()):
                if isinstance(key, str) and key.startswith("new_") and dlg is not None and dlg.isVisible():
                    draft_group = getattr(getattr(dlg, "entry", None), "memo_group", "") or ""
                    if not self._memo_page_group or draft_group == self._memo_page_group:
                        drafts.append(dlg)
        if self._memo_page_group:
            items = [e for e in items if (e.memo_group or "") == self._memo_page_group]
        if query:
            items = [
                e for e in items
                if query in (e.title or "").lower() or query in self._memo_plain_text(e).lower()
            ]

        cols = self._memo_page_columns() if (items or drafts) else 1
        width, height = self._memo_card_size()
        font_pt = self._memo_font_pt()

        # 변경 사항이 전혀 없으면 탭 전환 시 0ms 즉시 반환
        open_groups = tuple(
            gid for gid in group_titles
            if (gdlg := self._active_group_dialogs.get(gid)) is not None and gdlg.isVisible()
        )
        items_sig = tuple(
            (
                int(e.entry_id) if e.entry_id is not None else -1,
                e.title,
                e.updated_at,
                getattr(e, "bg_color", ""),
                e.memo_group,
                len(e.description or ""),
                (dlg := self._active_memo_dialogs.get(int(e.entry_id))) is not None and dlg.isVisible() if e.entry_id is not None else False,
                self._memo_is_collapsed(int(e.entry_id)) if e.entry_id is not None else False,
            )
            for e in items
        )
        render_sig = (
            pal_key,
            tuple(group_titles.items()),
            open_groups,
            self._memo_page_group,
            query,
            total,
            cols,
            width,
            height,
            font_pt,
            items_sig,
            tuple(id(d) for d in drafts),
            self._memo_page_scroll_to,
        )
        if not force and getattr(self, "_last_memo_render_sig", None) == render_sig:
            return
        self._last_memo_render_sig = render_sig

        self.memo_page.setUpdatesEnabled(False)
        try:
            if getattr(self, "_memo_page_style_key", None) != pal_key:
                self._memo_page_style_key = pal_key
                self.memo_page.setStyleSheet(f"""
                    QFrame#memoPage, QWidget#memoGridHost {{ background: {p['panel']}; }}
                    QScrollArea#memoScroll {{ background: {p['panel']}; border: none; }}
                    QLabel#memoPageTitle {{ color: {p['text']}; font-size: 15px; font-weight: 700; background: transparent; }}
                    QFrame#memoTabCard {{ background: {p.get('panel', '#FFFFFF')}; border: 1px solid {line}; border-radius: 10px; }}
                    QFrame#memoTabCard:hover {{ border: 1px solid {accent}; }}
                    QLabel {{ background: transparent; border: none; }}
                    QLineEdit {{ border: 1px solid {p.get('line', '#CBD5E0')}; border-radius: 6px; padding: 0 8px;
                                 background: {p.get('panel_alt', p['panel'])}; color: {p['text']}; }}
                    QLineEdit:focus {{ border: 1px solid {accent}; }}
                """)

            # 그룹 칩: 전체 + 플로팅 그룹들 (그룹이 있을 때만)
            while self.memo_chip_layout.count():
                item = self.memo_chip_layout.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.hide()
                    w.deleteLater()
            chips = ([("", "전체")] + list(group_titles.items())) if group_titles else []
            for gid, title in chips:
                gdlg = self._active_group_dialogs.get(gid) if gid else None
                is_open = gdlg is not None and gdlg.isVisible()
                chip = QPushButton(f"● {title}" if is_open else title)
                chip.setCursor(Qt.PointingHandCursor)
                if gid:
                    chip.setToolTip(
                        ("바탕화면에 떠 있음. " if is_open else "")
                        + "오른쪽 클릭: 바탕화면에 띄우기·이름 바꾸기·삭제"
                    )
                    chip.setContextMenuPolicy(Qt.CustomContextMenu)
                    chip.customContextMenuRequested.connect(
                        lambda pos, g=gid, c=chip: self._show_memo_chip_menu(g, c.mapToGlobal(pos))
                    )
                chip.setFixedHeight(26)
                active = gid == self._memo_page_group
                chip.setStyleSheet(f"""
                    QPushButton {{
                        background: {accent if active else 'transparent'};
                        color: {'#FFFFFF' if active else muted};
                        border: 1px solid {accent if active else line};
                        border-radius: 13px; padding: 0 12px; font-size: 12px;
                        font-weight: {600 if active else 500};
                    }}
                    QPushButton:hover {{ border: 1px solid {accent}; color: {'#FFFFFF' if active else accent}; }}
                """)
                chip.clicked.connect(lambda _=False, g=gid: self._set_memo_page_group(g))
                self.memo_chip_layout.addWidget(chip)

            # 항상 '메모 보이는 수 / 전체 수개' 로 쓰고 폭을 고정해, 검색·그룹을 바꿔도 옆 칩이 밀리지 않게 한다
            self.memo_page_title.setText(f"메모 {len(items)} / {total}개")

            board_cards = set(getattr(self, "_memo_board_cards", {}).values())
            while self.memo_grid.count():
                item = self.memo_grid.takeAt(0)
                w = item.widget()
                if w is None:
                    continue
                if w in board_cards:
                    continue  # 재사용 (아래에서 다시 배치)
                w.hide()
                w.deleteLater()

            if not items and not drafts:
                for card in board_cards:
                    card.flush()
                    card.hide()
                    card.deleteLater()
                self._memo_board_cards = {}
                msg = "검색 결과가 없습니다." if query else "등록된 메모가 없습니다.  위의 [＋ 메모 추가] 로 새 메모를 만들어 보세요."
                empty = QLabel(msg)
                empty.setAlignment(Qt.AlignCenter)
                empty.setStyleSheet(f"color: {muted}; font-size: 13px; padding: 48px 0;")
                self.memo_grid.addWidget(empty, 0, 0, 1, 6)
                self._memo_page_cols = 1
                return

            self._memo_page_cols = cols
            for c in range(7):
                self.memo_grid.setColumnStretch(c, 0)
            self.memo_grid.setColumnStretch(cols, 1)  # 카드 크기는 고정, 남는 폭은 오른쪽으로
            cards_by_id = getattr(self, "_memo_board_cards", {})
            alive: dict[int, MemoBoardCard] = {}
            target_card = None
            cards: list[QWidget] = []
            for entry in items:
                eid = int(entry.entry_id)
                card = cards_by_id.get(eid)
                if card is not None and card._full_size != QSize(width, height):
                    card.flush()
                    card.hide()
                    card.deleteLater()
                    card = None
                entry_sig = (entry.title, entry.updated_at, getattr(entry, "bg_color", ""), entry.memo_group, entry.description)
                if card is None:
                    card = MemoBoardCard(self, entry, width, height, font_pt)
                    card._loaded_entry_sig = entry_sig
                elif not card.is_editing() and getattr(card, "_loaded_entry_sig", None) != entry_sig:
                    card.load(entry)
                    card._loaded_entry_sig = entry_sig
                dlg = self._active_memo_dialogs.get(eid)
                # 그룹은 위쪽 그룹 칩으로 보므로 카드 제목 줄에는 표시하지 않는다
                card.set_floating(dlg is not None and dlg.isVisible())
                card.set_collapsed(self._memo_is_collapsed(eid))
                alive[eid] = card
                cards.append(card)
                if self._memo_page_scroll_to is not None and entry.entry_id == self._memo_page_scroll_to:
                    target_card = card
            for eid, card in cards_by_id.items():
                if eid not in alive:
                    card.flush()
                    card.hide()
                    card.deleteLater()
            self._memo_board_cards = alive
            draft_cards = [self._memo_draft_card(dlg) for dlg in drafts]
            for dc in draft_cards:
                dc.setFixedSize(width, height)
            cards.extend(draft_cards)
            seen = getattr(self, "_memo_seen_drafts", set())
            fresh = [card for dlg, card in zip(drafts, draft_cards) if id(dlg) not in seen]
            self._memo_seen_drafts = {id(dlg) for dlg in drafts}
            if fresh and target_card is None:
                target_card = fresh[-1]  # 방금 만든 새 메모가 보이도록 (처음 한 번만)
            for idx, card in enumerate(cards):
                self.memo_grid.addWidget(card, idx // cols, idx % cols, Qt.AlignTop | Qt.AlignLeft)
                card.show()
            if target_card is not None:
                self._memo_page_scroll_to = None
                QTimer.singleShot(0, lambda w=target_card: self.memo_scroll.ensureWidgetVisible(w, 0, 12))
        finally:
            self.memo_page.setUpdatesEnabled(True)

    def _debounced_render_memo_page(self, delay_ms: int = 150) -> None:
        """메모가 저장될 때 불린다. 메모 탭을 보고 있을 때만 잠시 뒤 다시 그린다."""
        if self.current_page_name() != "memo":
            return
        if not hasattr(self, "_memo_page_timer"):
            self._memo_page_timer = QTimer(self)
            self._memo_page_timer.setSingleShot(True)
            self._memo_page_timer.timeout.connect(self._render_memo_page)
        self._memo_page_timer.start(delay_ms)

    def _memo_draft_card(self, dlg) -> QWidget:
        p = self.palette
        muted = p.get("muted", "#64748B")

        def _focus(d=dlg):
            d.show()
            d.raise_()
            d.activateWindow()

        card = MemoTabCard(_focus, lambda _pos: None)
        card.setToolTip("작성 중인 새 메모 (제목이나 내용을 쓰면 저장됩니다)")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(6)
        top = QHBoxLayout()
        top.setSpacing(6)
        dot = QLabel("●")
        dot.setStyleSheet("color: #16a34a; font-size: 12px; font-weight: bold;")
        top.addWidget(dot, 0, Qt.AlignVCenter)
        title_text = ""
        try:
            title_text = dlg.title_input.text().strip()
        except Exception:
            pass
        title = QLabel(title_text or "새 메모")
        title.setTextFormat(Qt.PlainText)
        title.setStyleSheet(f"color: {p['text']}; font-size: 13px; font-weight: 700;")
        title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        top.addWidget(title, 1)
        tag = QLabel("작성 중")
        tag.setStyleSheet(
            f"color: {p.get('accent', '#2563EB')}; font-size: 11px; font-weight: 600;"
            f" background: {p.get('accent_soft', p.get('panel_alt', '#EEF2FF'))}; border-radius: 8px; padding: 1px 8px;"
        )
        top.addWidget(tag, 0, Qt.AlignVCenter)
        lay.addLayout(top)
        body = QLabel("바탕화면의 메모 창에 내용을 쓰면 여기에 저장됩니다.")
        body.setWordWrap(True)
        body.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        body.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        body.setStyleSheet(f"color: {muted}; font-size: 12px;")
        lay.addWidget(body, 1)
        card.setStyleSheet(
            f"QFrame#memoTabCard {{ border: 1px dashed {p.get('accent', '#2563EB')}; border-radius: 10px; }}"
        )
        return card

    def _run_memo_search(self) -> None:
        self._memo_query = self.memo_search_input.text().strip()
        self._render_memo_page()

    def _add_memo_from_board(self) -> None:
        """[＋ 메모 추가]: 메모 탭에서 그룹을 보고 있으면 그 그룹에 새 메모를 만든다."""
        gid = self._memo_page_group if self.current_page_name() == "memo" else ""
        if gid:
            self._edit_entry(EntryType.MEMO, CalendarEntry(entry_type=EntryType.MEMO, title="", memo_group=gid))
        else:
            self._edit_entry(EntryType.MEMO, None)

    def _add_memo_group_from_board(self) -> None:
        """[＋ 그룹 추가]: 이름을 받아 그룹을 만들고, 메모 보드를 그 그룹으로 바꾼다 (바탕화면에는 띄우지 않음)."""
        before = {str(g.get("id", "")) for g in self.repository.list_memo_groups()}
        self._create_new_memo_group(open_on_desktop=False)
        added = [str(g.get("id", "")) for g in self.repository.list_memo_groups() if str(g.get("id", "")) not in before]
        if added:
            self._memo_page_group = added[-1]
        self._render_memo_page()

    def _show_memo_board_empty_menu(self, pos: QPoint) -> None:
        """메모 보드 빈 공간 우클릭 시 컨텍스트 메뉴 표시."""
        child = self.memo_grid_host.childAt(pos)
        w = child
        while w is not None and w is not self.memo_grid_host:
            if isinstance(w, MemoBoardCard):
                return
            w = w.parentWidget()
        menu = QMenu(self)
        style_menu(menu, self.palette)
        menu.addAction("새 메모 추가").triggered.connect(self._add_memo_from_board)
        menu.addAction("새 메모 그룹 추가").triggered.connect(self._add_memo_group_from_board)

        cards = list(getattr(self, "_memo_board_cards", {}).values())
        if cards:
            menu.addSeparator()
            any_expanded = any(not c._collapsed for c in cards)
            any_collapsed = any(c._collapsed for c in cards)
            if any_expanded:
                menu.addAction("모든 메모 접기").triggered.connect(lambda: self._set_all_board_memos_collapsed(True))
            if any_collapsed:
                menu.addAction("모든 메모 펼치기").triggered.connect(lambda: self._set_all_board_memos_collapsed(False))

        open_floats = [
            dlg for dlg in list(self._active_memo_dialogs.values())
            if dlg is not None and dlg.isVisible()
        ]
        if open_floats:
            menu.addSeparator()
            menu.addAction(f"바탕화면 메모 모두 닫기 ({len(open_floats)}개)").triggered.connect(
                self._close_all_floating_memos_from_board
            )

        menu.addSeparator()
        menu.addAction("새로고침").triggered.connect(lambda: self._render_memo_page(force=True))
        menu.exec(self.memo_grid_host.mapToGlobal(pos))

    def _set_all_board_memos_collapsed(self, collapsed: bool) -> None:
        cards = list(getattr(self, "_memo_board_cards", {}).values())
        if not cards:
            return
        for card in cards:
            eid = getattr(card.entry, "entry_id", None)
            if eid is not None:
                eid_int = int(eid)
                if collapsed:
                    card.flush()
                dlg = self._active_memo_dialogs.get(eid_int)
                if dlg is not None and dlg.isVisible() and hasattr(dlg, "_toggle_collapse"):
                    if bool(getattr(dlg, "_is_collapsed", False)) != collapsed:
                        dlg._toggle_collapse()
                else:
                    self.repository.set_setting(f"memo_collapsed_{eid_int}", "1" if collapsed else "0")
                card.set_collapsed(collapsed)
        self.repository.save()
        self._render_memo_page(force=True)

    def _close_all_floating_memos_from_board(self) -> None:
        for dlg in list(self._active_memo_dialogs.values()):
            if dlg is not None and dlg.isVisible():
                try:
                    dlg.close()
                except Exception:
                    pass
        self._render_memo_page(force=True)

    def _show_memo_chip_menu(self, gid: str, global_pos: QPoint) -> None:
        grp = self.repository.get_memo_group(gid)
        if not grp:
            return
        dlg = self._active_group_dialogs.get(gid)
        is_open = dlg is not None and dlg.isVisible()
        menu = QMenu(self)
        style_menu(menu, self.palette)
        if is_open:
            menu.addAction("바탕화면에서 닫기").triggered.connect(lambda: self._close_memo_group_window(gid))
        else:
            menu.addAction("바탕화면에 띄우기").triggered.connect(
                lambda: (self._open_memo_group(gid), self._render_memo_page())
            )
        menu.addSeparator()
        menu.addAction("이름 바꾸기…").triggered.connect(lambda: self._rename_memo_group(gid))
        menu.addAction("그룹 삭제").triggered.connect(lambda: self._delete_memo_group_from_board(gid))
        menu.exec(global_pos)

    def _close_memo_group_window(self, gid: str) -> None:
        dlg = self._active_group_dialogs.get(gid)
        if dlg is not None:
            dlg.close()
        self._render_memo_page()

    def _rename_memo_group(self, gid: str) -> None:
        grp = self.repository.get_memo_group(gid)
        if not grp:
            return
        input_dlg = QInputDialog(self)
        input_dlg.setWindowTitle("그룹 이름 바꾸기")
        input_dlg.setLabelText("새 그룹 이름:")
        input_dlg.setTextValue(str(grp.get("title", "")))
        input_dlg.setOkButtonText("확인")
        input_dlg.setCancelButtonText("취소")
        input_dlg.setStyleSheet(dialog_stylesheet(self.palette))
        if not input_dlg.exec():
            return
        new_title = input_dlg.textValue().strip()
        if not new_title:
            return
        self.repository.upsert_memo_group({"id": gid, "title": new_title})
        dlg = self._active_group_dialogs.get(gid)
        if dlg is not None and hasattr(dlg, "title_input"):
            dlg.title_input.setText(new_title)  # 떠 있는 그룹 창 제목도 함께
        self._render_memo_page()

    def _delete_memo_group_from_board(self, gid: str) -> None:
        grp = self.repository.get_memo_group(gid)
        if not grp:
            return
        title = str(grp.get("title", "그룹"))
        if QMessageBox.question(
            self,
            "그룹 삭제",
            f"'{title}' 그룹을 삭제할까요?\n\n(그룹에 속한 메모는 지워지지 않고 그룹 지정만 해제됩니다.)",
        ) != QMessageBox.Yes:
            return
        dlg = self._active_group_dialogs.get(gid)
        if dlg is not None:
            dlg.close()  # 먼저 닫아야 닫힐 때 저장되면서 그룹이 다시 생기지 않는다
        self.repository.delete_memo_group(gid, delete_memos=False)
        if self._memo_page_group == gid:
            self._memo_page_group = ""
        self._refresh_all_group_dialogs()
        self.refresh()
        self._render_memo_page()

    def _set_memo_page_group(self, gid: str) -> None:
        self._memo_page_group = gid
        self._render_memo_page()

    def _sidebar_card(self, entry: CalendarEntry) -> QWidget:
        is_completed = self._is_entry_completed_on_day(entry, self.selected_day)
        hide_memo_body = (entry.entry_type == EntryType.MEMO and getattr(self, "memo_title_only", True))
        hide_cal_body = (entry.entry_type != EntryType.MEMO and getattr(self, "calendar_sidebar_title_only", False))
        hide_body = hide_memo_body or hide_cal_body
        card: QFrame
        is_memo = (self.sidebar_mode == "memo" and entry.entry_type == EntryType.MEMO)
        is_day_entry = (self.sidebar_mode == "day" and entry.entry_type != EntryType.MEMO)
        drag_enabled = (is_memo or is_day_entry) and entry.entry_id is not None
        if drag_enabled and entry.entry_id is not None:
            card = MemoDragCard(
                self.sidebar_content,
                int(entry.entry_id),
                True,
                mime_type=MemoDragCard._MIME_TYPE if is_memo else CALENDAR_ENTRY_DRAG_MIME,
                source_day=self.selected_day if is_day_entry else None,
            )
            if is_memo:
                card._on_double_click = lambda e=entry: self._open_entry_view(e)
                card._on_context_menu = lambda pos, e=entry: self._show_memo_card_context_menu(e, pos)
                card.clicked.connect(lambda _id, e=entry: self._open_entry_view(e))
                card.reordered.connect(self._on_memo_card_reordered)
            else:
                card._on_double_click = lambda e=entry: self._edit_entry(e.entry_type, e)
                card._on_context_menu = lambda pos, e=entry: self._show_schedule_context_menu(e, pos)
                card.reordered.connect(
                    lambda s_id, t_id, before: self._move_calendar_entry(
                        s_id, self.selected_day, self.selected_day, t_id, before
                    )
                )
        else:
            card = QFrame()
        card.setObjectName("donePanel" if is_completed else "panel")
        card.setAttribute(Qt.WA_StyledBackground, True)
        if is_completed:
            card.setStyleSheet(
                f"background: {self.palette.get('done_panel_qt', '#d7dce2')}; border: 1px solid {self.palette['line_soft']}; border-radius: 10px;"
            )
        if isinstance(card, MemoDragCard):
            card._base_style = card.styleSheet()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(10, 9, 10, 9)
        layout.setSpacing(6)

        # 일정/업무 카드 상단에 제목을 별도 줄로 표시 (본문 표시 모드에서도 클릭한 항목이 명확히 보이도록)
        if entry.entry_type != EntryType.MEMO and not hide_cal_body:
            link_kind = entry_link_kind(entry)
            if link_kind:
                import html as _html

                shown = _html.escape(strip_link_prefix(entry.title or ""))
                icon_url = QUrl.fromLocalFile(link_icon_path(link_kind)).toString()
                title_label = ClickableLabel(
                    f'<img src="{icon_url}" width="14" height="14" style="vertical-align: middle;">&nbsp;{shown}',
                    is_elided=False,
                )
            else:
                title_label = ClickableLabel(entry.title or "")
            title_label.setWordWrap(True)
            title_label.setToolTip(entry.title or "")
            title_label.setStyleSheet(
                f"color: {self.palette['text']}; font-size: 13px; font-weight: 600; "
                "background: transparent; border: none;"
            )
            title_label.clicked.connect(lambda e=entry: self._open_entry_view(e))
            layout.addWidget(title_label)

        lead = f"⭐ [{entry.start_time}]" if entry.start_time else ("[종일]" if entry.all_day else "")
        details: list[str] = []
        if entry.start_time:
            pass
        elif entry.all_day:
            pass
        if entry.recurrence_enabled:
            details.append("반복")
        if entry.assignee:
            details.append(f"담당: {entry.assignee}")
        if entry.status and entry.status != "완료":
            details.append(f"상태: {entry.status}")
        if getattr(entry, "linked_work_id", None):
            link_tag = "업무연동" if getattr(entry, "linked_work_type", "work") == "work" else "분류연동"
            details.append(f"💼 {link_tag}")
        meta_row = QWidget()
        meta_row.setStyleSheet("background: transparent; border: none;")
        meta_layout = QHBoxLayout(meta_row)
        meta_layout.setContentsMargins(0, 0, 0, 0)
        meta_layout.setSpacing(4)
        # 달력 칩과 같은 배경색을 카드에서도 확인할 수 있도록 색상 표시
        if entry.entry_type != EntryType.MEMO and str(entry.bg_color).startswith("#"):
            color_dot = QLabel()
            color_dot.setFixedSize(10, 10)
            color_dot.setStyleSheet(
                f"background: {entry.bg_color}; border: 1px solid {self.palette.get('line', '#cbd5e1')}; border-radius: 5px;"
            )
            meta_layout.addWidget(color_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        if entry.entry_type == EntryType.MEMO:
            left_col = QWidget()
            left_col.setStyleSheet("background: transparent; border: none;")
            left_col_layout = QHBoxLayout(left_col)
            left_col_layout.setContentsMargins(0, 0, 0, 0)
            left_col_layout.setSpacing(6)
            left_col_layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)

            # 바탕화면 플로팅(열림) 상태 확인
            is_floating = False
            dlg = None
            if entry.entry_id is not None:
                dlg = self._active_memo_dialogs.get(int(entry.entry_id))
                if dlg is not None and dlg.isVisible():
                    is_floating = True

            # 플로팅 상태 인디케이터 버튼 (클릭 시 플로팅 토글)
            status_btn = QToolButton()
            status_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            status_dot = "●" if is_floating else "○"
            dot_color = "#16a34a" if is_floating else "#94a3b8"
            tip_text = "바탕화면에 플로팅 중 (클릭하면 닫힙니다)" if is_floating else "바탕화면에서 닫힘 (클릭하면 플로팅됩니다)"
            status_btn.setText(status_dot)
            status_btn.setToolTip(tip_text)
            status_btn.setStyleSheet(f"""
                QToolButton {{
                    color: {dot_color};
                    font-size: 11px;
                    font-weight: bold;
                    background: transparent;
                    border: none;
                    padding: 0px;
                    margin: 0px;
                }}
                QToolButton:hover {{
                    color: {'#15803d' if is_floating else '#64748b'};
                }}
            """)
            status_btn.setFixedSize(16, 16)
            status_btn.clicked.connect(lambda _chk=False, e=entry: self._toggle_memo_floating(e))
            left_col_layout.addWidget(status_btn, 0, Qt.AlignmentFlag.AlignVCenter)

            left_text = (entry.title or "메모").strip()
            left_label = ElidedLabel(left_text)
            left_label.setStyleSheet(f"color: {self.palette['text']}; font-size: 13px; background: transparent; border: none;")
            left_label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            left_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            left_label.setMinimumWidth(0)
            left_col_layout.addWidget(left_label, 1)

            # 플로팅 중일 때 명확한 배지 표시
            if is_floating:
                is_pinned = getattr(dlg, "_is_floating", False) or (entry.icon_type == "floating")
                badge_text = "📌 플로팅" if is_pinned else "플로팅"
                floating_badge = QLabel(badge_text)
                floating_badge.setStyleSheet(
                    "background: #dcfce7; color: #15803d; border: 1px solid #86efac; "
                    "border-radius: 4px; padding: 1px 5px; font-size: 10px; font-weight: bold;"
                )
                floating_badge.setToolTip("바탕화면에 플로팅되어 표시 중입니다 (클릭 시 닫기)")
                floating_badge.setCursor(Qt.CursorShape.PointingHandCursor)
                floating_badge.mousePressEvent = lambda ev, e=entry: self._toggle_memo_floating(e) if ev.button() == Qt.LeftButton else None
                left_col_layout.addWidget(floating_badge, 0, Qt.AlignmentFlag.AlignVCenter)

            reg_date_str = ""
            if entry.created_at:
                reg_date_str = entry.created_at.strftime("%Y.%m.%d %H:%M")
            elif entry.day:
                reg_date_str = entry.day.strftime("%Y.%m.%d")
            elif entry.start_date:
                reg_date_str = entry.start_date.strftime("%Y.%m.%d")

            if reg_date_str:
                date_label = QLabel(reg_date_str)
                date_label.setStyleSheet(f"color: {self.palette.get('muted', '#64748b')}; font-size: 11px; background: transparent; border: none;")
                date_label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
                left_col_layout.addWidget(date_label, 0, Qt.AlignmentFlag.AlignVCenter)

            meta_layout.addWidget(left_col, 1)
        else:
            if hide_cal_body:
                lead_parts = [part for part in [lead, entry.title, *details] if part]
                left_text = "  ".join(lead_parts).strip() or entry.title or "일정"
            else:
                left_text = "  ".join([part for part in [lead, *details] if part]).strip()
            left_label = ClickableLabel(left_text)
            left_label.clicked.connect(lambda e=entry: self._open_entry_view(e))
            left_label.setObjectName("muted" if not hide_cal_body else "")
            left_label.setStyleSheet(
                f"color: {self.palette['text'] if hide_cal_body else self.palette['muted']}; "
                f"font-size: 13px; font-weight: {'500' if hide_cal_body else 'normal'}; "
                "background: transparent; border: none;"
            )
            left_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            left_label.setMinimumWidth(0)
            meta_layout.addWidget(left_label, 1)


        actions_wrap = QWidget()
        actions_wrap.setStyleSheet("background: transparent;")
        actions = QHBoxLayout(actions_wrap)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(4)
        actions.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
        action_btn_style = (
            "QToolButton { background: transparent; border: none; padding: 0px; margin: 0px; border-radius: 10px; }"
            "QToolButton:hover { background: rgba(0, 0, 0, 0.06); }"
            "QToolButton:pressed { margin-top: 1px; }"
        )
        if entry.entry_type != EntryType.MEMO:
            complete = QToolButton()
            complete.setAutoRaise(False)
            complete.setCursor(Qt.CursorShape.PointingHandCursor)
            complete.setToolTip("완료 취소" if is_completed else "완료")
            complete.setText("")
            icon_key = "cancel" if is_completed else "complete"
            if icon_key in self._action_icons:
                complete.setIcon(self._action_icons[icon_key])
                complete.setIconSize(QSize(48, 20))
            complete.setFixedSize(48, 22)
            complete.setStyleSheet(action_btn_style)
            complete.clicked.connect(lambda _checked=False, e=entry: self._toggle_complete(e))
            actions.addWidget(complete)
        if entry.entry_type != EntryType.MEMO:
            edit = QToolButton()
            edit.setAutoRaise(False)
            edit.setCursor(Qt.CursorShape.PointingHandCursor)
            edit.setToolTip("수정")
            edit.setText("")
            if "edit" in self._action_icons:
                edit.setIcon(self._action_icons["edit"])
                edit.setIconSize(QSize(48, 20))
            edit.setFixedSize(48, 22)
            edit.setStyleSheet(action_btn_style)
            edit.clicked.connect(lambda _checked=False, e=entry: self._edit_entry(e.entry_type, e))
            actions.addWidget(edit)
        delete = QToolButton()
        delete.setAutoRaise(False)
        delete.setCursor(Qt.CursorShape.PointingHandCursor)
        delete.setToolTip("메모 삭제" if entry.entry_type == EntryType.MEMO else "삭제")
        delete.setText("")
        if entry.entry_type == EntryType.MEMO:
            delete.setIcon(QIcon(str(asset_path("memo_close.svg"))))
            delete.setIconSize(QSize(11, 11))
            delete.setFixedSize(20, 20)
            delete.setStyleSheet(
                "QToolButton { background: transparent; border: none; padding: 0px; margin: 0px; border-radius: 4px; }"
                "QToolButton:hover { background: rgba(0, 0, 0, 0.08); }"
                "QToolButton:pressed { margin-top: 1px; }"
            )
        else:
            if "delete" in self._action_icons:
                delete.setIcon(self._action_icons["delete"])
                delete.setIconSize(QSize(48, 20))
            delete.setFixedSize(48, 22)
            delete.setStyleSheet(action_btn_style)
        delete.clicked.connect(lambda _checked=False, e=entry: self._delete_entry(e))
        actions.addWidget(delete)

        if entry.entry_type == EntryType.MEMO:
            actions_wrap.setFixedSize(20, 20)
        else:
            actions_wrap.setFixedSize(48 * 3 + 4 * 2, 22)
        actions_wrap.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

        meta_layout.addWidget(actions_wrap, 0, Qt.AlignVCenter | Qt.AlignRight)
        layout.addWidget(meta_row)

        if entry.description and not hide_body:
            body_text = self._entry_body_text(entry)
        if entry.description and not hide_body and body_text.strip():  # 제목과 같은 내용뿐이면 본문 칸을 띄우지 않음
            desc = ClickableTextEdit()
            desc.setReadOnly(True)
            if body_text.strip().startswith("<"):
                desc.setHtml(body_text)
                target_h = 190
            else:
                desc.setPlainText(body_text)
                line_h = max(14, desc.fontMetrics().lineSpacing())
                line_count = max(1, body_text.count("\n") + 1)
                target_h = min(190, line_h * line_count + 16)
            desc.setLineWrapMode(QTextEdit.WidgetWidth)
            desc.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
            desc.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            desc.setMaximumHeight(190)
            desc.setFixedHeight(target_h)
            desc.setMinimumWidth(0)
            desc.setStyleSheet(text_editor_style(self.palette))
            if entry.entry_type == EntryType.MEMO:
                desc.doubleClicked.connect(lambda e=entry: self._open_entry_view(e))
            else:
                desc.clicked.connect(lambda e=entry: self._open_entry_view(e))
            layout.addWidget(desc)

        if entry.attachments and not hide_body:
            attach_block = QWidget()
            attach_block.setStyleSheet("background: transparent; border: none;")
            attach_block_layout = QVBoxLayout(attach_block)
            attach_block_layout.setContentsMargins(0, 0, 0, 0)
            attach_block_layout.setSpacing(1)

            attach_head = QLabel(f"첨부파일 {len(entry.attachments)}건")
            attach_head.setObjectName("muted")
            attach_head.setContentsMargins(0, 0, 0, 0)
            attach_head.setStyleSheet("background: transparent; border: none;")
            attach_block_layout.addWidget(attach_head)
            for attachment in entry.attachments:
                row_widget = QWidget()
                row_widget.setStyleSheet("background: transparent; border: none;")
                row_layout = QHBoxLayout(row_widget)
                row_layout.setContentsMargins(0, 0, 0, 0)
                row_layout.setSpacing(2)
                row_layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)
                full_name = self._attachment_display_name(attachment)
                name_label = QLabel(self._attachment_elided_text(full_name))
                name_label.setToolTip(full_name)
                name_label.setWordWrap(False)
                name_label.setStyleSheet("background: transparent; border: none;")
                name_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
                name_label.setMinimumWidth(0)
                row_layout.addWidget(name_label, 1)
                down = QToolButton()
                down.setCursor(Qt.CursorShape.PointingHandCursor)
                down.setToolTip("저장")
                down.setText("")
                if "save" in self._action_icons:
                    down.setIcon(self._action_icons["save"])
                    down.setIconSize(QSize(48, 20))
                down.setFixedSize(48, 22)
                down.setStyleSheet(action_btn_style)
                down.clicked.connect(lambda _checked=False, a=attachment: self._download_attachment(a))
                row_layout.addWidget(down)
                remove = QToolButton()
                remove.setCursor(Qt.CursorShape.PointingHandCursor)
                remove.setToolTip("삭제")
                remove.setText("")
                if "delete" in self._action_icons:
                    remove.setIcon(self._action_icons["delete"])
                    remove.setIconSize(QSize(48, 20))
                remove.setFixedSize(48, 22)
                remove.setStyleSheet(action_btn_style)
                remove.clicked.connect(lambda _checked=False, e=entry, a=attachment: self._remove_attachment(e, a))
                row_layout.addWidget(remove)
                attach_block_layout.addWidget(row_widget)

            layout.addWidget(attach_block)

        # 한 줄짜리 카드(제목 줄을 따로 두지 않는 메모·제목만 보기)만 40px 로 고정한다.
        # 일정 카드는 제목 줄 + 정보 줄이 있어 40px 에 넣으면 겹친다 → 내용 높이에 맞춤.
        has_title_row = entry.entry_type != EntryType.MEMO and not hide_cal_body
        if not has_title_row and (hide_body or (not entry.description and not entry.attachments)):
            card.setFixedHeight(40)


        return card

    def _empty_label(self, text: str) -> QLabel:
        label = QLabel((text or "").replace("업습니다", "없습니다").rstrip("."))
        label.setObjectName("muted")
        label.setAlignment(Qt.AlignCenter)
        label.setStyleSheet(
            f"border: 1px dashed {self.palette['line_soft']}; color: {self.palette['muted']};"
            f"font-size: 13px; font-weight: 500;"
            f"background: {self.palette['panel_alt']}; padding: 18px 10px; border-radius: 8px;"
        )
        return label

    def _handle_add_button(self) -> None:
        if self.sidebar_mode == "memo":
            self._edit_entry(EntryType.MEMO, None)
        else:
            self._edit_entry(EntryType.SCHEDULE, None)

    def _handle_group_button(self, anchor=None) -> None:
        if not isinstance(anchor, QWidget):
            anchor = self.info_group_button
        menu = QMenu(self)
        style_menu(menu, self.palette)
        new_act = menu.addAction("새 플로팅 그룹 만들기…")
        new_act.triggered.connect(lambda: self._create_new_memo_group())

        groups = self.repository.list_memo_groups()
        if groups:
            menu.addSeparator()
            for grp in groups:
                gid = grp.get("id", "")
                gtitle = grp.get("title", "그룹")
                is_open = gid in self._active_group_dialogs and self._active_group_dialogs[gid].isVisible()
                icon = "📂" if is_open else "📁"
                status_icon = "🟢" if is_open else "⚪"
                act = menu.addAction(f"{gtitle}\t열림" if is_open else gtitle)
                act.setToolTip("바탕화면에 열려 있음 (클릭 시 활성화)" if is_open else "바탕화면에 열기")
                act.triggered.connect(lambda _=False, g=gid: self._open_memo_group(g))

        menu.exec(anchor.mapToGlobal(QPoint(0, anchor.height())))

    def _show_memo_card_context_menu(self, entry: CalendarEntry, global_pos: QPoint) -> None:
        menu = QMenu(self)
        style_menu(menu, self.palette)

        open_act = menu.addAction("메모 열기")
        open_act.triggered.connect(lambda _=False, e=entry: self._open_entry_view(e))

        is_open = entry.entry_id is not None and int(entry.entry_id) in self._active_memo_dialogs
        if is_open:
            close_act = menu.addAction("메모 닫기")
            close_act.triggered.connect(lambda _=False, e=entry: self._close_memo_entry(e))

        menu.addSeparator()
        open_all_act = menu.addAction("모든 메모 열기")
        open_all_act.triggered.connect(self._open_all_memos)
        close_all_act = menu.addAction("모든 메모 닫기")
        close_all_act.triggered.connect(self._close_all_memos)

        menu.addSeparator()
        report_act = menu.addAction("메모로 보고서 만들기")
        report_act.triggered.connect(lambda _=False, e=entry: self._create_report_from_memo(e))

        menu.addSeparator()
        edit_act = menu.addAction("메모 수정")
        edit_act.triggered.connect(lambda _=False, e=entry: self._edit_entry(EntryType.MEMO, e))
        del_act = menu.addAction("메모 삭제")
        del_act.triggered.connect(lambda _=False, e=entry: self._delete_entry(e))

        menu.exec(global_pos)

    def _create_report_from_memo(self, entry: CalendarEntry) -> None:
        """선택한 메모의 제목과 본문을 가지고 업무관리자의 '메모로 보고서 만들기' 창을 바로 호출"""
        self._open_work_manager()
        dlg = getattr(self, "_work_manager_dialog", None)
        if dlg is not None:
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
            dlg.open_memo_to_report_dialog(
                initial_title=str(getattr(entry, "title", "") or ""),
                initial_memo_text=str(getattr(entry, "description", "") or ""),
            )

    def _show_schedule_context_menu(self, entry: CalendarEntry, global_pos: QPoint) -> None:
        menu = QMenu(self)
        style_menu(menu, self.palette)

        linked_doc_id = getattr(entry, "linked_doc_id", None)
        has_work_link = bool(getattr(entry, "linked_work_id", None)) or (
            bool(entry.title) and (entry.title.startswith("[문서]") or entry.title.startswith("[업무]"))
        )
        if linked_doc_id:
            doc_act = menu.addAction("관련 문서로 가기")
            doc_act.triggered.connect(lambda _=False, d=linked_doc_id: self.open_linked_document(d))
            menu.addSeparator()
        elif has_work_link:
            is_folder = getattr(entry, "linked_work_type", "work") == "folder"
            is_doc = bool(entry.title) and entry.title.startswith("[문서]")
            if is_folder:
                work_label = "해당 업무 분류(폴더)로 바로 가기"
            elif is_doc:
                work_label = "해당 문서로 바로 가기"
            else:
                work_label = "해당 업무로 바로 가기"
            work_act = menu.addAction(work_label)
            work_act.triggered.connect(lambda _=False, e=entry: self.open_linked_work(
                e.linked_work_id,
                getattr(e, "linked_work_type", "work") or "work",
                title=e.title or "",
            ))
            menu.addSeparator()

        edit_act = menu.addAction("일정 수정")
        edit_act.triggered.connect(lambda _=False, e=entry: self._edit_entry(e.entry_type, e))
        del_act = menu.addAction("일정 삭제")
        del_act.triggered.connect(lambda _=False, e=entry: self._delete_entry(e))

        menu.exec(global_pos)

    def open_linked_document(self, doc_id: int | None) -> None:
        """회신 일정에 연결된 문서를 [문서] 탭으로 이동해 찾아 선택·강조 표시한다."""
        doc = self.repository.get_entry(int(doc_id)) if doc_id else None
        if doc is None:
            QMessageBox.information(self, "관련 문서", "연결된 문서를 찾을 수 없습니다. (삭제되었을 수 있습니다)")
            return
        self._open_task_manager()
        dlg = getattr(self, "_task_manager_dialog", None)
        if dlg is not None:
            dlg.select_and_highlight_task(doc.entry_id)

    def open_linked_work(self, work_id: int | None, work_type: str = "work", title: str = "") -> None:
        """연결된 업무 또는 분류 폴더로 WorkManager를 열고 해당 항목 선택"""
        self._open_work_manager()
        dlg = getattr(self, "_work_manager_dialog", None)
        if dlg is not None:
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
            dlg.select_work_item_or_category(work_id, work_type, title=title)

    def register_schedule_from_work(
        self,
        title: str,
        description: str = "",
        work_id: int | None = None,
        work_type: str = "work",
        target_day: date | None = None,
    ) -> CalendarEntry | None:
        """업무 관리자에서 요청된 일정 등록 다이얼로그 호출 및 저장"""
        from taskcalendar.qt_dialogs import EntryDialog
        if target_day is None:
            target_day = self.selected_day or date.today()

        entry = CalendarEntry(
            entry_type=EntryType.SCHEDULE,
            title=title,
            description=description or title,
            day=target_day,
            start_date=target_day,
            end_date=target_day,
            all_day=True,
            icon_type="",
            linked_work_id=work_id,
            linked_work_type=work_type,
        )
        owner = self._work_manager_dialog if (getattr(self, "_work_manager_dialog", None) and self._work_manager_dialog.isVisible()) else self
        dialog = EntryDialog(owner, EntryType.SCHEDULE, target_day, entry)
        if dialog.exec():
            res = dialog.result
            if res:
                res.linked_work_id = work_id
                res.linked_work_type = work_type
                saved = self.repository.upsert_entry(res)
                self.repository.save()
                self.refresh()
                return saved
        return None

    def _close_memo_entry(self, entry: CalendarEntry) -> None:
        if entry.entry_id is None:
            return
        dlg = self._active_memo_dialogs.get(int(entry.entry_id))
        if dlg is not None:
            dlg.close()

    def _toggle_memo_floating(self, entry: CalendarEntry) -> None:
        if not entry or entry.entry_id is None:
            return
        key = int(entry.entry_id)
        dlg = self._active_memo_dialogs.get(key)
        if dlg is not None and dlg.isVisible():
            dlg.close()
        else:
            self._edit_entry(EntryType.MEMO, entry)
        self._debounced_render_sidebar(50)

    def _open_all_memos(self) -> None:
        memos = self._ordered_memos(self.repository.list_memos())
        if not memos:
            return
        self._batch_updating_memos = True
        last_dlg = None
        try:
            for memo in memos:
                self._edit_entry(EntryType.MEMO, memo)
                if memo.entry_id:
                    dlg = self._active_memo_dialogs.get(int(memo.entry_id))
                    if dlg:
                        last_dlg = dlg
        finally:
            self._batch_updating_memos = False
        if last_dlg:
            last_dlg.activateWindow()
        self._sync_open_memo_ids(persist=True)
        self._refresh_all_group_dialogs(status_only=True)
        if hasattr(self, "_render_sidebar"):
            self._render_sidebar()

    def _close_all_memos(self) -> None:
        if not self._active_memo_dialogs:
            return
        self._batch_updating_memos = True
        try:
            for dlg in list(self._active_memo_dialogs.values()):
                if dlg is not None:
                    dlg.hide()
                    dlg.close()
        finally:
            self._batch_updating_memos = False
        self._sync_open_memo_ids(persist=True)
        self._refresh_all_group_dialogs(status_only=True)
        if hasattr(self, "_render_sidebar"):
            self._render_sidebar()

    @staticmethod
    def _entry_chip_text(entry: CalendarEntry) -> str:
        icon = MainWindow._entry_icon(entry)
        base = f"{entry.start_time} {entry.title}".strip() if entry.start_time else entry.title
        return f"{icon} {base}".strip() if icon else base

    @staticmethod
    def _entry_title_text(entry: CalendarEntry) -> str:
        icon = MainWindow._entry_icon(entry)
        title = strip_link_prefix(entry.title) if entry_link_kind(entry) else entry.title
        return f"{icon} {title}".strip() if icon else title

    @staticmethod
    def _entry_icon(entry: CalendarEntry) -> str:
        if not entry.icon_type:
            return ""
        if entry.icon_type.startswith(("custom:", "built_in:")) or entry.icon_type.endswith(".png"):
            return ""
        legacy = {
            "anniversary": "🎂",
            "important": "⭐",
            "coffee": "☕",
            "meal": "🍚",
            "meeting": "👥",
            "floating": "",
        }
        if entry.icon_type in legacy:
            return legacy[entry.icon_type]
        return entry.icon_type

    @staticmethod
    def _is_entry_completed_on_day(entry: CalendarEntry, target_day: date) -> bool:
        if entry.recurrence_enabled:
            return target_day.isoformat() in entry.completed_dates
        return entry.status == "완료"

    def _set_sidebar_mode(self, mode: str) -> None:
        if not self._sidebar_visible:
            self._apply_sidebar_visibility(True, save=True)
        self.sidebar_mode = mode
        self.refresh()

    def _toggle_sidebar(self) -> None:
        self._apply_sidebar_visibility(not self._sidebar_visible, save=True)

    def _sync_topbar_sidebar_alignment(self) -> None:
        if not hasattr(self, "topbar_actions_container") or not hasattr(self, "info_card"):
            return
        natural_w = 315
        if getattr(self, "_sidebar_visible", True) and hasattr(self, "sidebar_panel") and self.sidebar_panel.isVisible():
            target_w = max(natural_w, self.info_card.width())
            self.topbar_actions_container.setFixedWidth(target_w)
            if hasattr(self, "_window_controls") and self._window_controls.layout():
                self._window_controls.layout().setContentsMargins(0, 0, 0, 0)
        else:
            self.topbar_actions_container.setFixedWidth(natural_w)
            if hasattr(self, "_window_controls") and self._window_controls.layout():
                self._window_controls.layout().setContentsMargins(0, 0, 0, 0)

    def _memo_button_aligned_sidebar_width(self) -> int:
        return 341

    def _get_saved_sidebar_width(self) -> int:
        try:
            val = self.repository.get_setting("sidebar_width")
            if val:
                w = int(val)
                if 341 <= w <= 700:
                    return w
        except Exception:
            pass
        return 341

    def _on_sidebar_splitter_moved(self, pos: int, index: int) -> None:
        # 사이드바를 최대 폭보다 넓게 끌면 남는 칸이 회색으로 비므로, 최대 폭에서 멈추고 나머지는 달력에 준다.
        container = getattr(self, "sidebar_container", None)
        if container is not None and container.isVisible():
            sizes = self.body_splitter.sizes()
            max_w = container.maximumWidth()
            if len(sizes) == 2 and sizes[1] > max_w:
                self.body_splitter.blockSignals(True)
                self.body_splitter.setSizes([sum(sizes) - max_w, max_w])
                self.body_splitter.blockSignals(False)
        if hasattr(self, "sidebar_panel") and self.sidebar_panel.isVisible():
            w = self.sidebar_panel.width()
            if 341 <= w <= 700:
                self.repository.set_setting("sidebar_width", str(w))
        self._sync_topbar_sidebar_alignment()
        self._schedule_calendar_rerender()
        self._sync_sticker_overlay()

    def _apply_sidebar_visibility(self, visible: bool, save: bool = True) -> None:
        self._sidebar_visible = visible
        if hasattr(self, "sidebar_container"):
            self.sidebar_container.setVisible(visible)
        elif hasattr(self, "sidebar_panel"):
            self.sidebar_panel.setVisible(visible)
        if hasattr(self, "sidebar_collapsed_strip"):
            self.sidebar_collapsed_strip.setVisible(not visible)
        if hasattr(self, "sidebar_expand_btn"):
            # 사이드바는 오른쪽 끝의 얇은 띠로 다시 펼치므로 상단 '사이드바 표시' 탭은 쓰지 않는다.
            self.sidebar_expand_btn.setVisible(False)
        if hasattr(self, "topbar_sidebar_btn"):
            self.topbar_sidebar_btn.setIcon(QIcon(str(asset_path("chevron_right.svg" if visible else "chevron_left.svg"))))
            self.topbar_sidebar_btn.setToolTip("우측 사이드바 숨기기 (단축키: Ctrl+B)" if visible else "우측 사이드바 표시 (단축키: Ctrl+B)")
        if hasattr(self, "sidebar_expand_edge_btn"):
            self.sidebar_expand_edge_btn.setVisible(False)

        self._update_expand_container_visibility()
        self._apply_panel_margins()
        if visible and hasattr(self, "body_splitter"):
            total_w = sum(self.body_splitter.sizes())
            if total_w > 0:
                saved_w = self._get_saved_sidebar_width() + self._sidebar_gutter_width()
                hw = self.body_splitter.handleWidth()
                self.body_splitter.setSizes([max(300, total_w - saved_w - hw), saved_w])
        self._sync_topbar_sidebar_alignment()
        if save and hasattr(self, "repository"):
            self.repository.set_setting("sidebar_visible", "1" if visible else "0")
            self.repository.save()
        self._schedule_calendar_rerender()
        self._sync_sticker_overlay()

    def _toggle_topbar(self) -> None:
        self._apply_topbar_visibility(not self._topbar_visible, save=True)

    def _apply_panel_margins(self) -> None:
        if not hasattr(self, "outer_layout"):
            return
        # 바깥 여백 없이 창 끝까지 붙인다 (구분은 얇은 경계선으로만)
        self.outer_layout.setContentsMargins(0, 0, 0, 0)
        self.outer_layout.setSpacing(0)
        if hasattr(self, "body_layout"):
            self.body_layout.setContentsMargins(0, 0, 0, 0)
            self.body_layout.setSpacing(0)

    def _apply_topbar_visibility(self, visible: bool, save: bool = True) -> None:
        self._topbar_visible = visible
        if hasattr(self, "topbar"):
            self.topbar.setVisible(visible)
        if hasattr(self, "window_switcher"):
            self.window_switcher.setVisible(visible)
        if hasattr(self, "topbar_expand_btn"):
            self.topbar_expand_btn.setVisible(not visible)

        self._update_expand_container_visibility()
        self._apply_panel_margins()
        if save and hasattr(self, "repository"):
            self.repository.set_setting("topbar_visible", "1" if visible else "0")
            self.repository.save()
        self._schedule_calendar_rerender()
        self._sync_sticker_overlay()

    def _update_expand_container_visibility(self) -> None:
        if not hasattr(self, "topbar_expand_container"):
            return
        topbar_hidden = not getattr(self, "_topbar_visible", True)
        sidebar_hidden = not getattr(self, "_sidebar_visible", True)
        if hasattr(self, "topbar_expand_btn"):
            self.topbar_expand_btn.setVisible(topbar_hidden)
        if hasattr(self, "sidebar_expand_btn"):
            self.sidebar_expand_btn.setVisible(False)
        self.topbar_expand_container.setVisible(topbar_hidden)

    def _run_search(self) -> None:
        query = self.search_input.text().strip()
        if not query:
            self.search_query = ""
            self.search_results = []
            self.sidebar_mode = "day"
            self.refresh()
            return
        if not self._sidebar_visible:
            self._apply_sidebar_visibility(True, save=True)
        self.search_query = query
        self.search_results = self._search_calendar_entries(query)
        self.sidebar_mode = "search"
        self.refresh()

    def _print_calendar_view(self) -> None:
        if self._sticker_edit_mode:
            QMessageBox.information(self, "인쇄", "꾸미기 모드를 종료한 뒤 인쇄해 주세요.")
            return
        button_states = [
            (self.print_button, self.print_button.isVisible()),
            (self.decorate_button, self.decorate_button.isVisible()),
        ]
        if hasattr(self, "search_input"):
            button_states.append((self.search_input, self.search_input.isVisible()))
        if hasattr(self, "search_button"):
            button_states.append((self.search_button, self.search_button.isVisible()))
        for button, _visible in button_states:
            button.hide()
        self.calendar_panel.update()
        QApplication.processEvents()
        try:
            printer = QPrinter(QPrinter.HighResolution)
            printer.setDocName(f"taskcalendar_{self.current_year}_{self.current_month:02d}")
            printer.setPageOrientation(QPageLayout.Orientation.Landscape)
            preview = QPrintPreviewDialog(printer, self)
            preview.setWindowModality(Qt.WindowModality.WindowModal)
            preview.setWindowTitle("인쇄 미리보기")
            preview.paintRequested.connect(self._render_calendar_for_print)
            self._configure_print_preview_dialog(preview)
            preview.exec()
        finally:
            for button, was_visible in button_states:
                if was_visible:
                    button.show()
                else:
                    button.hide()
            self.calendar_panel.update()

    def _configure_print_preview_dialog(self, preview: QPrintPreviewDialog) -> None:
        width = max(980, int(self.width() * 0.9))
        height = max(720, int(self.height() * 0.9))
        preview.setMinimumSize(900, 650)
        preview.resize(width, height)

        def _apply_default_zoom() -> None:
            widget = preview.findChild(QPrintPreviewWidget)
            if widget is None:
                return
            try:
                widget.setViewMode(QPrintPreviewWidget.ViewMode.SinglePageView)
            except Exception:
                pass
            try:
                widget.setZoomMode(QPrintPreviewWidget.ZoomMode.FitToWidth)
                return
            except Exception:
                pass
            try:
                widget.fitInView()
            except Exception:
                pass

        QTimer.singleShot(0, _apply_default_zoom)
        QTimer.singleShot(120, _apply_default_zoom)

    def _render_calendar_for_print(self, printer: QPrinter) -> None:
        source = self.calendar_panel
        if source.width() <= 0 or source.height() <= 0:
            return

        painter = QPainter(printer)
        if not painter.isActive():
            return
        try:
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.setRenderHint(QPainter.TextAntialiasing, True)
            painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
            viewport = painter.viewport()
            painter.fillRect(viewport, Qt.white)

            margin = 12
            target_rect = QRect(
                viewport.x() + margin,
                viewport.y() + margin,
                max(1, viewport.width() - (margin * 2)),
                max(1, viewport.height() - (margin * 2)),
            )

            try:
                scale = min(
                    target_rect.width() / max(1, source.width()),
                    target_rect.height() / max(1, source.height()),
                )
                target_w = int(source.width() * scale)
                target_h = int(source.height() * scale)
                x = target_rect.x() + max(0, (target_rect.width() - target_w) // 2)
                y = target_rect.y() + max(0, (target_rect.height() - target_h) // 2)
                painter.save()
                painter.translate(x, y)
                painter.scale(scale, scale)
                source.render(painter, QPoint(0, 0))
                painter.restore()
            except Exception:
                # Fallback: raster snapshot draw with simple target rect mapping.
                painter.resetTransform()
                snapshot = source.grab()
                if snapshot.isNull():
                    return
                sw = max(1.0, snapshot.width() / max(1.0, snapshot.devicePixelRatio()))
                sh = max(1.0, snapshot.height() / max(1.0, snapshot.devicePixelRatio()))
                scale = min(target_rect.width() / sw, target_rect.height() / sh)
                draw_w = int(sw * scale)
                draw_h = int(sh * scale)
                x = target_rect.x() + max(0, (target_rect.width() - draw_w) // 2)
                y = target_rect.y() + max(0, (target_rect.height() - draw_h) // 2)
                painter.drawPixmap(QRect(x, y, draw_w, draw_h), snapshot)
        finally:
            painter.end()

    def _default_export_dir(self) -> Path:
        output_dir = data_path("exports")
        output_dir.mkdir(parents=True, exist_ok=True)
        return output_dir

    def _ask_export_path(self, default_filename: str) -> Path | None:
        default_path = self._default_export_dir() / default_filename
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "엑셀 저장",
            str(default_path),
            "Excel Files (*.xlsx)",
        )
        if not file_path:
            return None
        target = Path(file_path)
        if target.suffix.lower() != ".xlsx":
            target = target.with_suffix(".xlsx")
        return target

    def _export_entries_with_picker(
        self,
        entries: list[CalendarEntry],
        default_filename: str,
        include_settings: bool = False,
    ) -> None:
        if not entries:
            QMessageBox.information(self, "엑셀 저장", "저장할 데이터가 없습니다.")
            return
        file_path = self._ask_export_path(default_filename)
        if file_path is None:
            return
        try:
            settings_to_export = None
            if include_settings:
                self._flush_current_settings_to_repository()
                settings_to_export = self.repository.get_all_settings()
            count = export_entries_to_excel(file_path, entries, settings=settings_to_export)
        except RuntimeError as exc:
            QMessageBox.warning(self, "엑셀 기능", str(exc))
            return
        except Exception as exc:
            logger.exception("excel export failed")
            QMessageBox.critical(self, "엑셀 저장 실패", f"엑셀 저장 중 오류가 발생했습니다.\n{exc}")
            return
        QMessageBox.information(self, "엑셀 저장", f"{count}건을 저장했습니다.\n{file_path}")

    def _export_search_results_to_excel(self) -> None:
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        self._export_entries_with_picker(self.search_results, f"taskcalendar_search_{stamp}.xlsx", include_settings=False)

    def _export_all_entries_to_excel(self) -> None:
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        entries = self.repository.list_all_entries()
        self._export_entries_with_picker(entries, f"taskcalendar_all_{stamp}.xlsx", include_settings=True)

    def _import_all_entries_from_excel(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "엑셀 불러오기",
            str(self._default_export_dir()),
            "Excel Files (*.xlsx)",
        )
        if not file_path:
            return
        if QMessageBox.question(
            self,
            "엑셀 불러오기",
            "현재 일정/업무/메모 데이터를 엑셀 파일 내용으로 교체합니다.\n계속할까요?",
        ) != QMessageBox.Yes:
            return
        try:
            imported, imported_settings = import_entries_from_excel(Path(file_path))
            count = self.repository.replace_all_entries(imported)
            self.repository.set_setting("memo_order_v1", "[]")
            if imported_settings:
                self._reload_and_apply_all_settings(companion_settings=imported_settings)
            else:
                self.repository.save()
                self.refresh()
        except RuntimeError as exc:
            QMessageBox.warning(self, "엑셀 기능", str(exc))
            return
        except Exception as exc:
            logger.exception("excel import failed")
            QMessageBox.critical(self, "엑셀 불러오기 실패", f"엑셀 불러오기 중 오류가 발생했습니다.\n{exc}")
            return

        self.search_query = ""
        self.search_results = []
        self.sidebar_mode = "day"
        self.refresh()
        msg = f"{count}건을 불러왔습니다."
        if imported_settings:
            msg += f"\n(환경설정 {len(imported_settings)}개 항목도 함께 복원되었습니다)"
        QMessageBox.information(self, "엑셀 불러오기", msg)

    def _export_data_flow(self) -> None:
        dialog = BackupRestoreFormatDialog(self, mode="export")
        if not dialog.exec():
            return

        fmt = dialog.selected_format
        if fmt == "xlsx":
            self._export_all_entries_to_excel()
        else:
            stamp = datetime.now().strftime("%Y%m%d_%H%M")
            include_attachments = getattr(dialog, "include_attachments", False)
            default_name = f"taskcalendar_full_backup_{stamp}.zip" if include_attachments else f"taskcalendar_backup_{stamp}.zip"
            default_path = self._default_export_dir() / default_name
            file_path, _ = QFileDialog.getSaveFileName(
                self,
                "데이터 내보내기 (ZIP)",
                str(default_path),
                "ZIP Backup Files (*.zip)",
            )
            if not file_path:
                return
            try:
                self._flush_current_settings_to_repository()
                backup_to_zip(
                    self.repository.db_path,
                    self.repository.attachments_root,
                    Path(file_path),
                    settings_dict=self.repository.get_all_settings(),
                    plain_db_bytes=self.repository.connection.serialize(),
                    include_attachments=include_attachments,
                )
                msg = "백업 파일이 성공적으로 저장되었습니다."
                if not include_attachments:
                    msg += "\n\n• 초경량 고속 백업: 캘린더, 메모, 문서, 업무관리 본문/서식 및 환경설정이 백업되었습니다.\n(첨부파일은 PC 폴더에 보존되어 있어 복원 시 자동으로 연결됩니다)"
                else:
                    msg += "\n\n• 전체 통합 백업: 캘린더, 메모, 문서, 업무관리(본문/서식/첨부), 브라우저 메모 등 data/ 폴더 일체가 ZIP 파일로 압축 저장되었습니다."
                QMessageBox.information(self, "데이터 내보내기 완료", f"{msg}\n\n저장 위치:\n{file_path}")
            except Exception as exc:
                logger.exception("zip backup failed")
                QMessageBox.critical(self, "데이터 내보내기 실패", f"백업 중 오류가 발생했습니다.\n{exc}")

    def _flush_current_settings_to_repository(self) -> None:
        """Flushes all current in-memory UI preferences to the repository and saves."""
        try:
            self.repository.set_setting("theme", getattr(self, "theme_name", "warm"))
            self.repository.set_setting("sidebar_visible", "1" if getattr(self, "_sidebar_visible", True) else "0")
            self.repository.set_setting("topbar_visible", "1" if getattr(self, "_topbar_visible", True) else "0")
            self.repository.set_setting("hide_completed_on_calendar", "1" if getattr(self, "hide_completed_on_calendar", True) else "0")
            self.repository.set_setting("show_task_count_on_calendar", "1" if getattr(self, "show_task_count_on_calendar", True) else "0")
            if hasattr(self, "calendar_task_statuses") and self.calendar_task_statuses is not None:
                self.repository.set_setting("calendar_task_statuses", json.dumps(self.calendar_task_statuses, ensure_ascii=False))
            self.repository.set_setting("show_lunar_calendar", "1" if getattr(self, "show_lunar_calendar", True) else "0")
            self.repository.set_setting("lunar_display_frequency", getattr(self, "lunar_display_frequency", "all"))
            self.repository.set_setting("show_solar_terms", "1" if getattr(self, "show_solar_terms", True) else "0")
            self.repository.set_setting("sticker_animation_enabled", "1" if getattr(self, "_sticker_animation_enabled", True) else "0")
            self.repository.set_setting("memo_title_only", "1" if getattr(self, "memo_title_only", True) else "0")
            self.repository.set_setting("window_opacity", str(int(getattr(self, "_window_opacity_pct", 100))))
            self.repository.set_setting("always_on_top", "1" if getattr(self, "_always_on_top", False) else "0")
            self.repository.set_setting("topbar_window_controls", "1" if getattr(self, "_window_controls_visible", True) else "0")
            self._remember_window_state()
            self._persist_window_state()
            if getattr(self, "_memos_restored", False):
                self._sync_open_memo_ids(persist=True)
                self._sync_open_group_ids(persist=True)
            self.repository.save()
        except Exception:
            pass

    def _apply_ui_font(self) -> None:
        """저장된 글꼴 패밀리/크기 배율을 앱 전체에 적용한다."""
        family = self.repository.get_setting("ui_font_family", fonts.DEFAULT_FAMILY)
        scale = self.repository.get_setting("ui_font_scale", fonts.DEFAULT_SCALE)
        fonts.set_ui_font(family, scale)
        self.setStyleSheet(app_stylesheet(self.palette))
        self._apply_tooltip_palette()
        # 이미 만들어진 위젯의 인라인 스타일시트(글자 크기)도 새 배율로 다시 적용
        fonts.reapply_widget_styles()
        # 열려 있는 메모/그룹 창은 위젯 글꼴을 직접 갱신해야 새 글꼴이 반영된다
        for dlg in list(getattr(self, "_active_memo_dialogs", {}).values()) + list(
            getattr(self, "_active_group_dialogs", {}).values()
        ):
            if dlg is None:
                continue
            try:
                for child in dlg.findChildren(QWidget):
                    child_font = child.font()
                    if child_font.family() != fonts.ui_font_family():
                        child_font.setFamily(fonts.ui_font_family())
                        child.setFont(child_font)
            except Exception:
                pass
        # 바탕화면 달력 위젯에도 새 폰트 및 배율 적용
        if getattr(self, "_desktop_widget", None) is not None and self._desktop_widget.isVisible():
            self._desktop_widget.apply_theme()
            self._desktop_widget.refresh_calendar()

    def _reload_and_apply_all_settings(self, companion_settings: dict[str, str] | None = None) -> None:
        """
        Reloads all user preferences from the repository and companion settings JSON,
        and applies them to the UI immediately. Ensures full backward compatibility.
        """
        if companion_settings and isinstance(companion_settings, dict):
            for k, v in companion_settings.items():
                self.repository.set_setting(k, str(v))

        # 1. Theme
        stored_theme = self.repository.get_setting("theme", "warm")
        if stored_theme in THEMES:
            self.theme_name = stored_theme
            self.palette = THEMES[self.theme_name]
            self.setStyleSheet(app_stylesheet(self.palette))
            self._apply_tooltip_palette()
            if getattr(self, "_task_manager_dialog", None) is not None:
                self._task_manager_dialog.apply_palette(self.palette)
            if getattr(self, "_work_manager_dialog", None) is not None:
                self._work_manager_dialog.apply_palette(self.palette)

        # 1b. 글꼴 (패밀리/크기 배율)
        self._apply_ui_font()

        # 2. Lunar & Display preferences
        self.hide_completed_on_calendar = self.repository.get_setting("hide_completed_on_calendar", "1") == "1"
        self.show_task_count_on_calendar = self.repository.get_setting("show_task_count_on_calendar", "1") == "1"
        self.calendar_task_statuses = self._get_calendar_task_statuses()
        self.show_lunar_calendar = self.repository.get_setting("show_lunar_calendar", "1") == "1"
        self.lunar_display_frequency = self.repository.get_setting("lunar_display_frequency", "weekly")
        self.show_solar_terms = self.repository.get_setting("show_solar_terms", "1") == "1"
        self.memo_title_only = self.repository.get_setting("memo_title_only", "1") == "1"
        self._sticker_animation_enabled = self.repository.get_setting("sticker_animation_enabled", "1") == "1"

        # 3. Sidebar & Topbar visibility
        self._sidebar_visible = self.repository.get_setting("sidebar_visible", "1") == "1"
        self._topbar_visible = self.repository.get_setting("topbar_visible", "1") == "1"
        self._apply_sidebar_visibility(self._sidebar_visible, save=False)
        self._apply_topbar_visibility(self._topbar_visible, save=False)

        # 3b. Window opacity & always-on-top
        try:
            self._window_opacity_pct = int(self.repository.get_setting("window_opacity", "100") or "100")
        except (TypeError, ValueError):
            self._window_opacity_pct = 100
        self._window_opacity_pct = max(30, min(100, self._window_opacity_pct))
        self._always_on_top = self.repository.get_setting("always_on_top", "0") == "1"
        self._window_controls_visible = self.repository.get_setting("topbar_window_controls", "1") == "1"
        self._apply_window_prefs()

        # 4. Stickers
        self._sticker_store = self._load_sticker_store()
        self._sticker_favorites = self._load_sticker_pref_list("sticker_favorites_v1")
        self._sticker_recent = self._load_sticker_pref_list("sticker_recent_v1")

        # 5. Global Hotkeys
        try:
            if self.hotkey_manager is not None:
                self.hotkey_manager.stop()
                self.hotkey_manager = None
            if self.memo_hotkey_manager is not None:
                self.memo_hotkey_manager.stop()
                self.memo_hotkey_manager = None
            if self.doc_hotkey_manager is not None:
                self.doc_hotkey_manager.stop()
                self.doc_hotkey_manager = None
            if self.work_hotkey_manager is not None:
                self.work_hotkey_manager.stop()
                self.work_hotkey_manager = None
            self._setup_global_hotkey()
        except Exception:
            pass

        # 6. Window State
        try:
            self._load_window_state()
            self._apply_initial_window_state()
        except Exception:
            pass

        # 7. Close currently open memo & group dialogs and reopen based on restored DB
        for dlg in list(self._active_memo_dialogs.values()):
            try:
                dlg.close()
            except Exception:
                pass
        self._active_memo_dialogs.clear()

        for dlg in list(getattr(self, "_active_group_dialogs", {}).values()):
            try:
                dlg.close()
            except Exception:
                pass
        getattr(self, "_active_group_dialogs", {}).clear()

        try:
            self._restore_open_memos()
        except Exception:
            pass

        # 8. Save & Refresh UI
        self.repository.save()
        self.refresh()

    def _import_data_flow(self) -> None:
        dialog = BackupRestoreFormatDialog(self, mode="import")
        if not dialog.exec():
            return

        fmt = dialog.selected_format
        if fmt == "xlsx":
            self._import_all_entries_from_excel()
        else:
            file_path, _ = QFileDialog.getOpenFileName(
                self,
                "데이터 가져오기 (ZIP)",
                str(self._default_export_dir()),
                "ZIP Backup Files (*.zip)",
            )
            if not file_path:
                return

            reply = QMessageBox.warning(
                self,
                "데이터 복원 확인",
                "경고: 백업 파일의 데이터로 복원하시겠습니까?\n\n"
                "• 캘린더 일정, 메모, 문서관리, 업무관리 본문/서식 및 환경설정이 백업 시점의 상태로 복원됩니다.\n"
                "• 백업 파일에 첨부파일이 포함되어 있으면 첨부파일도 함께 복원됩니다.\n\n"
                "계속 진행하시겠습니까?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return

            try:
                extracted_settings = restore_from_zip(Path(file_path), self.repository.db_path, self.repository.attachments_root)
                self.repository.reload_database()
                self._reload_and_apply_all_settings(companion_settings=extracted_settings)
                self.search_query = ""
                self.search_results = []
                self.sidebar_mode = "day"
                self.refresh()
                QMessageBox.information(self, "데이터 복원 완료", "백업 데이터(캘린더, 메모, 문서, 업무관리, 설정)가 성공적으로 복원되었습니다.")
            except Exception as exc:
                logger.exception("zip restore failed")
                QMessageBox.critical(self, "데이터 가져오기 실패", f"복원 중 오류가 발생했습니다.\n{exc}")

    def _optimize_database_flow(self) -> None:
        try:
            deleted_files, freed_bytes = self.repository.cleanup_orphan_attachments()
            db_freed = self.repository.vacuum()

            freed_kb = round(freed_bytes / 1024, 1)
            db_freed_kb = round(db_freed / 1024, 1)

            msg = (
                "데이터베이스 및 저장공간 최적화가 완료되었습니다!\n\n"
                f"• DB 공간 압축 회수: {db_freed_kb} KB\n"
                f"• 미사용 고아 첨부파일 정리: {deleted_files}개 ({freed_kb} KB)\n"
                f"• 인덱스 최적화 완료"
            )
            QMessageBox.information(self, "최적화 완료", msg)
        except Exception as exc:
            logger.exception("database optimization failed")
            QMessageBox.warning(self, "최적화 오류", f"최적화 작업 중 오류가 발생했습니다.\n{exc}")

    def _restore_auto_backup_flow(self) -> None:
        backup_dir = self.repository.db_path.parent / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)

        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "복원할 백업 파일 선택 (taskcalendar_backup_*.db.enc / *.sqlite.bak / *.zip)",
            str(backup_dir),
            "모든 지원 백업 (*.db.enc *.sqlite.bak *.zip);;암호화 백업 (*.db.enc);;SQLite 백업 (*.sqlite.bak);;ZIP 백업 (*.zip);;All Files (*.*)",
        )
        if not file_path:
            return

        target_path = Path(file_path)
        if target_path.suffix.lower() == ".zip":
            # Delegate to zip restore flow
            try:
                extracted_settings = restore_from_zip(target_path, self.repository.db_path, self.repository.attachments_root)
                self.repository.reload_database()
                self._reload_and_apply_all_settings(companion_settings=extracted_settings)
                self.search_query = ""
                self.search_results = []
                self.sidebar_mode = "day"
                self.refresh()
                QMessageBox.information(self, "데이터 복원", "ZIP 백업 데이터 및 환경설정이 성공적으로 복원되었습니다.")
            except Exception as exc:
                logger.exception("zip backup restore failed")
                QMessageBox.critical(self, "복원 실패", f"ZIP 복원 중 오류가 발생했습니다.\n{exc}")
            return

        try:
            from taskcalendar.storage import unprotect_bytes, protect_bytes, _can_deserialize_sqlite_blob
            import sqlite3
            import shutil

            db_path = target_path
            raw = db_path.read_bytes()

            # 1. Try to obtain plain SQLite bytes
            plain = None
            if _can_deserialize_sqlite_blob(raw):
                plain = raw
            else:
                try:
                    candidate_plain = unprotect_bytes(raw)
                    if _can_deserialize_sqlite_blob(candidate_plain):
                        plain = candidate_plain
                except Exception:
                    pass

                # If direct decrypt failed, check for companion .sqlite.bak or database_latest.sqlite.bak
                if plain is None:
                    companion_sqlite = db_path.with_name(db_path.name.replace(".db.enc", ".sqlite.bak"))
                    if not companion_sqlite.exists():
                        companion_sqlite = backup_dir / "database_latest.sqlite.bak"
                    if companion_sqlite.exists():
                        c_raw = companion_sqlite.read_bytes()
                        if _can_deserialize_sqlite_blob(c_raw):
                            plain = c_raw

            if plain is None:
                QMessageBox.critical(
                    self,
                    "복원 실패",
                    "파일 복호화에 실패했습니다.\n"
                    "다른 PC/계정에서 생성된 백업 파일이거나 암호화 키가 다릅니다.\n\n"
                    "백업 폴더에 .sqlite.bak 또는 ZIP 백업 파일이 있는지 확인해 주세요."
                )
                return

            # 2. Test SQLite structure and count entries
            conn = sqlite3.connect(":memory:")
            try:
                conn.deserialize(plain)
                conn.row_factory = sqlite3.Row
                cur = conn.cursor()
                cur.execute("SELECT count(*) FROM entries")
                count = cur.fetchone()[0]
            except Exception as exc:
                QMessageBox.critical(
                    self,
                    "복원 실패",
                    f"유효한 SQLite 데이터베이스가 아닙니다.\n"
                    f"파일 내용이 손상되었을 수 있습니다.\n\n"
                    f"상세 오류: {exc}"
                )
                return

            # 3. Confirmation dialog
            reply = QMessageBox.warning(
                self,
                "백업 복원",
                f"선택한 백업 파일에서 복원을 진행하시겠습니까?\n\n"
                f"- 복원 대상: {db_path.name}\n"
                f"- 일정/메모 건수: {count}건\n\n"
                f"※ 주의: 현재 입력되어 있는 모든 데이터 및 환경설정이 복원본으로 적용됩니다.\n"
                f"(기존 데이터는 복원 직전 백업본으로 안전하게 보관됩니다.)",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return

            # 4. Backup current DB and apply restored DB (re-encrypted for current machine/user)
            current_db = self.repository.db_path
            current_bak = current_db.with_name("taskcalendar.db.enc.backup_before_restore")

            if current_db.exists():
                shutil.copy2(current_db, current_bak)

            try:
                encrypted_for_current = protect_bytes(plain)
            except Exception:
                encrypted_for_current = plain

            current_db.write_bytes(encrypted_for_current)
            try:
                current_db.with_suffix(current_db.suffix + ".bak").write_bytes(encrypted_for_current)
            except Exception:
                pass

            # Check companion settings file
            companion_settings = None
            companion_settings_path = db_path.with_name(
                db_path.name.replace(".db.enc", ".settings.json").replace(".sqlite.bak", ".settings.json")
            )
            if not companion_settings_path.exists():
                companion_settings_path = backup_dir / "settings_latest.json"
            if companion_settings_path.exists():
                try:
                    companion_settings = json.loads(companion_settings_path.read_text(encoding="utf-8"))
                except Exception:
                    companion_settings = None

            # Reload repository and apply all settings
            self.repository.reload_database()
            self._reload_and_apply_all_settings(companion_settings=companion_settings)
            self.search_query = ""
            self.search_results = []
            self.sidebar_mode = "day"
            self.refresh()

            msg = f"성공적으로 데이터와 환경설정을 복원했습니다!\n일정/메모 {count}건을 로드했습니다."
            if companion_settings:
                msg += f"\n(환경설정 {len(companion_settings)}개 항목 복원 완료)"
            QMessageBox.information(self, "복원 완료", msg)

        except Exception as exc:
            logger.exception("auto backup restore failed")
            QMessageBox.critical(self, "오류", f"데이터 복원 중 예상치 못한 오류가 발생했습니다.\n{exc}")


    def _on_memo_title_only_toggled(self, checked: bool) -> None:
        self.memo_title_only = bool(checked)
        self.repository.set_setting("memo_title_only", "1" if checked else "0")
        self.repository.save()
        if self.sidebar_mode == "memo":
            self._render_sidebar()

    def _load_memo_order_ids(self) -> list[int]:
        raw = self.repository.get_setting("memo_order_v1", "[]")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if not isinstance(parsed, list):
            return []
        result: list[int] = []
        seen: set[int] = set()
        for item in parsed:
            try:
                value = int(item)
            except (TypeError, ValueError):
                continue
            if value <= 0 or value in seen:
                continue
            seen.add(value)
            result.append(value)
        return result

    def _save_memo_order_ids(self, memo_ids: list[int], persist: bool) -> None:
        clean: list[int] = []
        seen: set[int] = set()
        for item in memo_ids:
            value = int(item)
            if value <= 0 or value in seen:
                continue
            seen.add(value)
            clean.append(value)
        self.repository.set_setting("memo_order_v1", json.dumps(clean, ensure_ascii=False))
        if persist:
            self.repository.save()

    def _ordered_memos(self, items: list[CalendarEntry]) -> list[CalendarEntry]:
        ordered_ids = self._load_memo_order_ids()
        by_id = {int(entry.entry_id): entry for entry in items if entry.entry_id is not None}
        result: list[CalendarEntry] = []
        used: set[int] = set()
        for memo_id in ordered_ids:
            entry = by_id.get(int(memo_id))
            if entry is None:
                continue
            result.append(entry)
            used.add(int(memo_id))
        for entry in items:
            if entry.entry_id is None:
                continue
            entry_id = int(entry.entry_id)
            if entry_id in used:
                continue
            result.append(entry)
            used.add(entry_id)
        return result

    def _on_memo_card_reordered(self, source_id: int, target_id: int, before: bool) -> None:
        items = self._ordered_memos(self.repository.list_memos())
        ids = [int(entry.entry_id) for entry in items if entry.entry_id is not None]
        if source_id not in ids or target_id not in ids:
            return
        ids.remove(source_id)
        target_index = ids.index(target_id)
        insert_index = target_index if before else target_index + 1
        ids.insert(insert_index, source_id)
        self._save_memo_order_ids(ids, persist=True)
        if self.sidebar_mode == "memo":
            self._render_sidebar()
        for grp_dlg in getattr(self, "_active_group_dialogs", {}).values():
            if grp_dlg and grp_dlg.isVisible():
                grp_dlg.refresh_memos()

    def _select_day_by_date(self, selected_day: date) -> None:
        if self.selected_day == selected_day and self.sidebar_mode == "day":
            return
        self.selected_day = selected_day
        if self.selected_day.year != self.current_year or self.selected_day.month != self.current_month:
            self.current_year = self.selected_day.year
            self.current_month = self.selected_day.month
        self.sidebar_mode = "day"
        self.refresh()

    def _open_add_for_day(self, selected_day: date) -> None:
        self.selected_day = selected_day
        self.sidebar_mode = "day"
        self.refresh()
        self._edit_entry(EntryType.SCHEDULE, None)

    def _move_calendar_entry(
        self,
        entry_id: int,
        source_day: date,
        target_day: date,
        target_entry_id: int | None = None,
        before: bool = True,
    ) -> bool:
        entry = self.repository.get_entry(int(entry_id))
        if entry is None:
            return False
        if entry.entry_type == EntryType.MEMO:
            return False

        if source_day == target_day and target_entry_id == entry_id:
            return True

        if source_day != target_day:
            if entry.recurrence_enabled or (entry.source_entry_id is not None and entry.source_entry_id != entry.entry_id):
                QMessageBox.information(self, "안내", "반복 일정은 아직 드래그 이동을 지원하지 않습니다.")
                return False

            delta_days = (target_day - source_day).days
            if entry.day is not None:
                entry.day = entry.day + timedelta(days=delta_days)
            if entry.start_date is not None:
                entry.start_date = entry.start_date + timedelta(days=delta_days)
            if entry.end_date is not None:
                entry.end_date = entry.end_date + timedelta(days=delta_days)

            self.repository.upsert_entry(entry)

            # Remove from source_day order
            src_order = self.repository.get_day_order(source_day)
            if entry_id in src_order:
                src_order.remove(entry_id)
                self.repository.set_day_order(source_day, src_order)

        # Update order on target_day
        entries_on_target = self.repository.list_entries_for_day(target_day)
        target_ids = [int(e.entry_id) for e in entries_on_target if e.entry_id is not None]
        if entry_id not in target_ids:
            target_ids.append(entry_id)

        existing_order = self.repository.get_day_order(target_day)
        ordered_ids = [eid for eid in existing_order if eid in target_ids]
        for eid in target_ids:
            if eid not in ordered_ids:
                ordered_ids.append(eid)

        if entry_id in ordered_ids:
            ordered_ids.remove(entry_id)

        if target_entry_id is not None and target_entry_id in ordered_ids:
            idx = ordered_ids.index(target_entry_id)
            insert_pos = idx if before else idx + 1
            ordered_ids.insert(insert_pos, entry_id)
        else:
            if before:
                ordered_ids.insert(0, entry_id)
            else:
                ordered_ids.append(entry_id)

        self.repository.set_day_order(target_day, ordered_ids)
        self.repository.save()
        self.selected_day = target_day
        self.sidebar_mode = "day"
        self.refresh()
        return True

    def _change_month(self, delta: int) -> None:
        month = self.current_month + delta
        year = self.current_year
        if month < 1:
            month = 12
            year -= 1
        elif month > 12:
            month = 1
            year += 1
        self.current_year = year
        self.current_month = month
        self.selected_day = date(year, month, 1)
        self.refresh()

    def _change_year(self, delta: int) -> None:
        year = self.current_year + delta
        self.current_year = year
        self.selected_day = date(year, self.current_month, 1)
        self.refresh()

    def _is_calendar_wheel_target(self, widget: QObject | None) -> bool:
        current = widget
        while current is not None:
            if current is self.calendar_grid_widget:
                return True
            current = current.parent()
        return False

    def _show_year_menu(self) -> None:
        menu = QMenu(self)
        style_menu(menu, self.palette)
        for year in range(self.current_year - 3, self.current_year + 3):
            action = QAction(f"{year}년", self)
            action.triggered.connect(lambda checked=False, y=year: self._set_year(y))
            menu.addAction(action)
        menu.exec(self.year_button.mapToGlobal(QPoint(0, self.year_button.height())))

    def _show_month_menu(self) -> None:
        menu = QMenu(self)
        style_menu(menu, self.palette)
        for month in range(1, 13):
            action = QAction(f"{month}월", self)
            action.triggered.connect(lambda checked=False, m=month: self._set_month(m))
            menu.addAction(action)
        menu.exec(self.month_button.mapToGlobal(QPoint(0, self.month_button.height())))

    def _set_year(self, year: int) -> None:
        self.current_year = year
        self.selected_day = date(self.current_year, self.current_month, 1)
        self.refresh()

    def _set_month(self, month: int) -> None:
        self.current_month = month
        self.selected_day = date(self.current_year, self.current_month, 1)
        self.refresh()

    def _go_today(self) -> None:
        today = date.today()
        self.current_year = today.year
        self.current_month = today.month
        self.selected_day = today
        self.sidebar_mode = "day"
        self.refresh()

    def _open_complaint_calculator(self) -> None:
        dlg = CivilComplaintCalculatorDialog(self, holidays_fixed=self._holidays_fixed, holidays_yearly=self._holidays_yearly)
        if dlg.exec() and dlg.schedule_data:
            data = dlg.schedule_data
            start_d = data.get("start_date")
            if start_d:
                self.selected_day = start_d
            new_entry = CalendarEntry(
                entry_type=EntryType.SCHEDULE,
                title=data.get("title", "[민원] 처리 마감"),
                description=data.get("description", data.get("title", "[민원] 처리 마감")),
                day=start_d or date.today(),
                start_date=start_d,
                end_date=data.get("end_date"),
                start_time=data.get("start_time", "09:00"),
                end_time=data.get("end_time", "18:00"),
                all_day=False,
                alert_type=AlertType.POPUP,
                alert_offset="1h",
                icon_type="",
            )
            self._edit_entry(EntryType.SCHEDULE, new_entry)

    def _open_settings(self, initial_tab: str | None = None) -> None:
        # 탭 윗줄의 [설정]은 지금 보고 있는 탭(캘린더·메모·문서·업무)의 설정 화면을 연다
        if not isinstance(initial_tab, str) or not initial_tab:
            initial_tab = {"calendar": "calendar", "memo": "memo", "doc": "doc", "work": "work"}.get(
                self.current_page_name(), "general"
            )
        # 환경설정은 캘린더 창에만 모달이라 업무/문서 화면의 [설정]은 계속 눌린다.
        # 이미 열려 있으면 새로 띄우지 않고 기존 창을 앞으로 가져온다.
        open_dialog = getattr(self, "_settings_dialog", None)
        if open_dialog is not None:
            open_dialog.raise_()
            open_dialog.activateWindow()
            return
        if not isinstance(initial_tab, str):
            initial_tab = "general"  # clicked(bool) 시그널로 호출된 경우
        from taskcalendar.qt_task_manager import get_task_statuses, get_calendar_task_statuses
        available_statuses = get_task_statuses(self.repository)
        current_cal_task_statuses = get_calendar_task_statuses(self.repository)

        current_auto_start = is_startup_enabled()
        self.repository.set_setting("auto_start", "1" if current_auto_start else "0")
        dialog = SettingsDialog(
            self,
            self.theme_name,
            self.repository.get_setting("toggle_shortcut", default_shortcut()),
            current_auto_start,
            self._sticker_animation_enabled,
            self.hide_completed_on_calendar,
            self.repository.get_setting("auto_backup_enabled", "1") != "0",
            int(self.repository.get_setting("auto_backup_interval_days", "1")),
            int(self.repository.get_setting("auto_backup_keep_count", "5")),
            self.repository.db_path,
            current_memo_shortcut=self.repository.get_setting("memo_toggle_shortcut", default_memo_shortcut()),
            current_doc_shortcut=self.repository.get_setting("doc_toggle_shortcut", default_doc_shortcut()),
            current_work_shortcut=self.repository.get_setting("work_toggle_shortcut", default_work_shortcut()),
            initial_tab=initial_tab,
            show_lunar_calendar=self.show_lunar_calendar,
            show_solar_terms=self.show_solar_terms,
            lunar_display_frequency=self.lunar_display_frequency,
            memo_default_color=self.repository.get_setting("memo_default_color", "random"),
            memo_show_attachment_bar=self.repository.get_setting("memo_show_attachment_bar", "1") != "0",
            memo_default_floating=self.repository.get_setting("memo_default_floating", "0") == "1",
            memo_default_opacity=int(self.repository.get_setting("memo_default_opacity", "100")),
            memo_default_size=self.repository.get_setting("memo_default_size", "380,360"),
            memo_default_font_size=int(self.repository.get_setting("memo_default_font_size", "11")),
            memo_title_only=getattr(self, "memo_title_only", True),
            memo_expand_anchor=self.repository.get_setting("memo_expand_anchor", "right"),
            show_window_controls=getattr(self, "_window_controls_visible", True),
            show_task_count_on_calendar=getattr(self, "show_task_count_on_calendar", True),
            available_task_statuses=available_statuses,
            calendar_task_statuses=current_cal_task_statuses,
            calendar_sidebar_title_only=getattr(self, "calendar_sidebar_title_only", False),
            ui_font_family=self.repository.get_setting("ui_font_family", fonts.DEFAULT_FAMILY),
            ui_font_scale=self.repository.get_setting("ui_font_scale", fonts.DEFAULT_SCALE),
            work_copy_attachments_default=self.repository.get_setting("work_copy_attachments_default", "1") != "0",
            work_delete_attachments_default=self.repository.get_setting("work_delete_attachments_default", "1") != "0",
            work_default_cycle=self.repository.get_setting("work_default_cycle", "수시"),
            task_strikeout_completed=self.repository.get_setting("task_strikeout_completed", "1") == "1",
            desktop_widget_enabled=self.repository.get_setting("desktop_widget_enabled", "0") == "1",
            desktop_widget_pinned=self.repository.get_setting("desktop_widget_pinned", "1") == "1",
            desktop_widget_locked=self.repository.get_setting("desktop_widget_locked", "0") == "1",
            desktop_widget_opacity=int(self.repository.get_setting("desktop_widget_opacity", "85")),
        )
        self._settings_dialog = dialog
        dialog.apply_requested.connect(lambda: self._apply_settings_result(dialog.result))
        try:
            accepted = dialog.exec()
        finally:
            self._settings_dialog = None
        if accepted and dialog.result is not None:
            action = str(dialog.result.get("action", "apply"))
            if action == "export_data":
                self._export_data_flow()
                return
            if action == "import_data":
                self._import_data_flow()
                return
            if action == "restore_auto_backup":
                self._restore_auto_backup_flow()
                return
            if action == "optimize_database":
                self._optimize_database_flow()
                return
            if action == "reload_holidays":
                self._holidays_fixed, self._holidays_yearly = self._load_holidays()
                self.refresh()
                return
            self._apply_settings_result(dialog.result)

    def _apply_settings_result(self, result: dict) -> None:
        """환경설정 값(SettingsDialog.result)을 프로그램에 반영한다. [확인]과 [적용]이 함께 쓴다."""
        new_shortcut = str(result["shortcut"])
        if self.hotkey_manager is not None and not self.hotkey_manager.update_shortcut(new_shortcut):
            QMessageBox.warning(self, "단축키 오류", "해당 캘린더 단축키를 다른 프로그램에서 사용 중이오니, 다른 단축키로 변경해 주세요.")
            return
        new_memo_shortcut = str(result.get("memo_shortcut", default_memo_shortcut()))
        if self.memo_hotkey_manager is not None and not self.memo_hotkey_manager.update_shortcut(new_memo_shortcut):
            QMessageBox.warning(self, "단축키 오류", "해당 메모 단축키를 다른 프로그램에서 사용 중이오니, 다른 단축키로 변경해 주세요.")
            return
        new_doc_shortcut = str(result.get("doc_shortcut", default_doc_shortcut()))
        if self.doc_hotkey_manager is not None and not self.doc_hotkey_manager.update_shortcut(new_doc_shortcut):
            QMessageBox.warning(self, "단축키 오류", "해당 문서 단축키를 다른 프로그램에서 사용 중이오니, 다른 단축키로 변경해 주세요.")
            return
        new_work_shortcut = str(result.get("work_shortcut", default_work_shortcut()))
        if self.work_hotkey_manager is not None and not self.work_hotkey_manager.update_shortcut(new_work_shortcut):
            QMessageBox.warning(self, "단축키 오류", "해당 업무 단축키를 다른 프로그램에서 사용 중이오니, 다른 단축키로 변경해 주세요.")
            return
        self.theme_name = str(result["theme"])
        self.repository.set_setting("theme", self.theme_name)
        self.repository.set_setting("toggle_shortcut", new_shortcut)
        self.repository.set_setting("memo_toggle_shortcut", new_memo_shortcut)
        self.repository.set_setting("doc_toggle_shortcut", new_doc_shortcut)
        self.repository.set_setting("work_toggle_shortcut", new_work_shortcut)
        requested_auto_start = bool(result["auto_start"])
        applied = set_startup_enabled(requested_auto_start)
        current_auto_start = is_startup_enabled()
        self.repository.set_setting("auto_start", "1" if current_auto_start else "0")
        self._sticker_animation_enabled = bool(result.get("sticker_animation_enabled", True))
        self.repository.set_setting("sticker_animation_enabled", "1" if self._sticker_animation_enabled else "0")
        self.hide_completed_on_calendar = bool(result.get("hide_completed_on_calendar", True))
        self.repository.set_setting("hide_completed_on_calendar", "1" if self.hide_completed_on_calendar else "0")
        self.show_task_count_on_calendar = bool(result.get("show_task_count_on_calendar", True))
        self.repository.set_setting("show_task_count_on_calendar", "1" if self.show_task_count_on_calendar else "0")
        if "calendar_task_statuses" in result:
            self.calendar_task_statuses = list(result["calendar_task_statuses"])
            self.repository.set_setting("calendar_task_statuses", json.dumps(self.calendar_task_statuses, ensure_ascii=False))
        self.show_lunar_calendar = bool(result.get("show_lunar_calendar", True))
        self.repository.set_setting("show_lunar_calendar", "1" if self.show_lunar_calendar else "0")
        self.lunar_display_frequency = str(result.get("lunar_display_frequency", "weekly"))
        self.repository.set_setting("lunar_display_frequency", self.lunar_display_frequency)
        self.show_solar_terms = bool(result.get("show_solar_terms", True))
        self.repository.set_setting("show_solar_terms", "1" if self.show_solar_terms else "0")
        new_cal_title_only = bool(result.get("calendar_sidebar_title_only", False))
        self.repository.set_setting("calendar_sidebar_title_only", "1" if new_cal_title_only else "0")
        if getattr(self, "calendar_sidebar_title_only", False) != new_cal_title_only:
            self.calendar_sidebar_title_only = new_cal_title_only
            if hasattr(self, "_render_sidebar") and getattr(self, "sidebar_mode", "") == "day":
                self._render_sidebar()
            
        # Memo Settings
        self.repository.set_setting("memo_default_color", str(result.get("memo_default_color", "random")))
        self.repository.set_setting("memo_show_attachment_bar", "1" if result.get("memo_show_attachment_bar", True) else "0")
        self.repository.set_setting("memo_default_floating", "1" if result.get("memo_default_floating", False) else "0")
        self.repository.set_setting("memo_default_opacity", str(result.get("memo_default_opacity", 100)))
        self.repository.set_setting("memo_default_size", str(result.get("memo_default_size", "380,360")))
        self.repository.set_setting("memo_default_font_size", str(result.get("memo_default_font_size", 11)))
        new_title_only = bool(result.get("memo_title_only", True))
        self.repository.set_setting("memo_title_only", "1" if new_title_only else "0")
        new_anchor = str(result.get("memo_expand_anchor", "right"))
        self.repository.set_setting("memo_expand_anchor", new_anchor)
        is_right_anchor = (new_anchor == "right")
        for dlg in list(getattr(self, "_active_memo_dialogs", {}).values()):
            if dlg is not None:
                dlg._expand_anchor_right = is_right_anchor
        for gdlg in list(getattr(self, "_active_group_dialogs", {}).values()):
            if gdlg is not None:
                gdlg._expand_anchor_right = is_right_anchor
        self._apply_window_controls_visibility(bool(result.get("show_window_controls", True)), save=True)
        if getattr(self, "memo_title_only", True) != new_title_only:
            self.memo_title_only = new_title_only
            if hasattr(self, "_render_sidebar") and getattr(self, "sidebar_mode", "") == "memo":
                self._render_sidebar()

        auto_bk_enabled = bool(result.get("auto_backup_enabled", True))
        self.repository.set_setting("auto_backup_enabled", "1" if auto_bk_enabled else "0")
        self.repository.set_setting("auto_backup_interval_days", str(result.get("auto_backup_interval_days", 1)))
        self.repository.set_setting("auto_backup_keep_count", str(result.get("auto_backup_keep_count", 5)))

        # 글꼴 설정
        old_font_family = self.repository.get_setting("ui_font_family", fonts.DEFAULT_FAMILY)
        old_font_scale = self.repository.get_setting("ui_font_scale", fonts.DEFAULT_SCALE)
        new_font_family = str(result.get("ui_font_family", old_font_family)) or fonts.DEFAULT_FAMILY
        new_font_scale = str(result.get("ui_font_scale", old_font_scale)) or fonts.DEFAULT_SCALE
        self.repository.set_setting("ui_font_family", new_font_family)
        self.repository.set_setting("ui_font_scale", new_font_scale)
        font_changed = (new_font_family != old_font_family) or (new_font_scale != old_font_scale)

        # 업무(Work) 설정
        if "doc_reply_settings" in result:
            from taskcalendar import doc_reply
            doc_reply.save_settings(self.repository, result["doc_reply_settings"])
        if "work_copy_attachments_default" in result:
            self.repository.set_setting("work_copy_attachments_default", "1" if result["work_copy_attachments_default"] else "0")
        if "work_delete_attachments_default" in result:
            self.repository.set_setting("work_delete_attachments_default", "1" if result["work_delete_attachments_default"] else "0")
        if "work_default_cycle" in result:
            self.repository.set_setting("work_default_cycle", str(result["work_default_cycle"]))
        if "task_strikeout_completed" in result:
            new_strike = bool(result["task_strikeout_completed"])
            self.repository.set_setting("task_strikeout_completed", "1" if new_strike else "0")
            if getattr(self, "_task_manager_dialog", None) is not None:
                if hasattr(self._task_manager_dialog, "update_settings"):
                    self._task_manager_dialog.update_settings()

        if "desktop_widget_enabled" in result:
            new_widget_enabled = bool(result["desktop_widget_enabled"])
            new_pinned = bool(result.get("desktop_widget_pinned", True))
            new_locked = bool(result.get("desktop_widget_locked", False))
            new_opacity = int(result.get("desktop_widget_opacity", 85))

            self.repository.set_setting("desktop_widget_enabled", "1" if new_widget_enabled else "0")
            self.repository.set_setting("desktop_widget_pinned", "1" if new_pinned else "0")
            self.repository.set_setting("desktop_widget_locked", "1" if new_locked else "0")
            self.repository.set_setting("desktop_widget_opacity", str(new_opacity))

            if getattr(self, "_desktop_widget", None) is not None:
                self._desktop_widget.is_pinned = new_pinned
                self._desktop_widget.is_locked = new_locked
                self._desktop_widget.opacity_pct = new_opacity
                self._desktop_widget.btn_lock.setText("🔒" if new_locked else "🔓")
                if hasattr(self._desktop_widget, "slider_opacity"):
                    self._desktop_widget.slider_opacity.setValue(new_opacity)
                self._desktop_widget.apply_theme()
                self._desktop_widget.refresh_calendar()
                self._desktop_widget._apply_desktop_zorder()

            self._toggle_desktop_widget(new_widget_enabled)

        if not self._sticker_animation_enabled:
            self._sticker_animation_state.clear()
        self.repository.save()
        if font_changed:
            self._apply_ui_font()
        if not applied or current_auto_start != requested_auto_start:
            QMessageBox.warning(
                self,
                "자동 시작 설정",
                "윈도우 자동 시작 설정 적용에 실패했습니다.\n보안 정책 또는 권한을 확인해 주세요.",
            )
        self._holidays_fixed, self._holidays_yearly = self._load_holidays()
        self.refresh()
        if getattr(self, "_work_manager_dialog", None) is not None:
            self._work_manager_dialog.apply_palette(self.palette)

    def switch_to_window(self, name: str) -> None:
        """맨 위 탭 전환: 'calendar' / 'memo' / 'doc' / 'work' 화면을 아래에 보여 주고 창을 앞으로 가져온다."""
        from taskcalendar.ui_common import WINDOW_TITLES

        if name not in WINDOW_TITLES:
            name = "calendar"
        page = self._ensure_page(name)
        if page is None:
            name, page = "calendar", self.calendar_page
        if name != "calendar" and getattr(self, "_sticker_edit_mode", False):
            self._complete_sticker_edit_mode()
        self._current_page = name
        self.page_stack.setCurrentWidget(page)
        self.window_switcher.set_active(name)
        self._update_service_menu_for_page(name)
        self.setWindowTitle(f"바로업무 {APP_VERSION} - {WINDOW_TITLES[name]}")
        if name == "doc":
            page.apply_palette(self.palette)
            page.reload_tasks()
        elif name == "work":
            page.apply_palette(self.palette)
            if hasattr(page, "_refresh_work_documents_list"):
                page._refresh_work_documents_list()
        elif name == "memo":
            self._render_memo_page()
        self._bring_main_window_forward()

    def _update_service_menu_for_page(self, name: str) -> None:
        """[부가기능] 버튼과 메뉴는 캘린더 탭에서만 보인다 (메모·문서·업무 탭에서는 버튼을 숨김)."""
        on_calendar = name == "calendar"
        self.window_switcher.service_button.setVisible(on_calendar)
        for act in (getattr(self, "action_print", None), getattr(self, "action_decorate", None),
                    getattr(self, "_service_calendar_separator", None)):
            if act is not None:
                act.setVisible(on_calendar)

    def _bring_main_window_forward(self) -> None:
        if self.isMinimized() or not self.isVisible():
            self._restore_window_state()
            return
        self.raise_()
        self.activateWindow()
        try:
            from taskcalendar.desktop_services import force_window_to_foreground

            force_window_to_foreground(int(self.winId()))
        except Exception:
            pass

    def _ensure_page(self, name: str) -> QWidget | None:
        """탭 페이지를 처음 필요할 때 만든다 (문서·업무는 예전 창을 그대로 넣는다)."""
        page = self._pages.get(name)
        if page is not None:
            return page
        from taskcalendar.ui_common import embed_window_page

        try:
            if name == "doc":
                from taskcalendar.qt_task_manager import TaskManagerDialog

                page = TaskManagerDialog(None, self.repository, self)
                self._task_manager_dialog = page
            elif name == "work":
                from taskcalendar.qt_work_manager import WorkManagerDialog

                page = WorkManagerDialog(None, self.repository, self)
                self._work_manager_dialog = page
            else:
                return None
        except Exception:
            logger.exception("Failed to create %s page", name)
            return None
        embed_window_page(page, self.window_switcher, name)
        if name == "work":
            # 업무 화면 윗줄 오른쪽의 [전체화면(F12)] [부가 기능 ▾] [저장(S)] 를 맨 위 띠의 [설정] 왼쪽으로
            for attr, kind in (("btn_fullscreen", "secondary"), ("btn_extra_features", "secondary"),
                               ("btn_save_work", "primary")):
                btn = getattr(page, attr, None)
                if btn is not None:
                    self.window_switcher.add_action(btn, kind, "work")
            if getattr(page, "_right_tools_group", None) is not None:
                page._right_tools_group.hide()
            # 업무 화면이 테마·전체화면 전환 때 이 버튼들에 자기 스타일을 다시 입히면 높이(30px)가 풀리므로,
            # 그 뒤에 맨 위 띠 규격을 다시 입힌다.
            import types

            band = self.window_switcher
            for meth in ("_apply_theme_styles", "_set_editor_fullscreen"):
                orig = getattr(page, meth, None)
                if orig is None:
                    continue

                def _wrapped(_self, *a, _orig=orig, **k):
                    result = _orig(*a, **k)
                    band.apply_palette(band._palette)
                    if hasattr(_self, "_sync_bottom_bar_visibility"):
                        _self._sync_bottom_bar_visibility()  # 열린 문서가 없으면 빈 탭 줄 숨김
                    return result

                setattr(page, meth, types.MethodType(_wrapped, page))
            if hasattr(page, "_sync_bottom_bar_visibility"):
                page._sync_bottom_bar_visibility()
        self.page_stack.addWidget(page)
        self._pages[name] = page
        return page

    def current_page_name(self) -> str:
        return getattr(self, "_current_page", "calendar")

    def show_service_menu_at(self, button) -> None:
        """다른 창의 [기능] 버튼에서도 같은 기능 메뉴를 그 버튼 아래에 띄운다."""
        try:
            style_menu(self.service_menu, self.palette)
            self.service_menu.exec(button.mapToGlobal(QPoint(0, button.height() + 2)))
        except Exception:
            logger.exception("Failed to show service menu")

    def _sidebar_gutter_width(self) -> int:
        gutter = getattr(self, "sidebar_gutter", None)
        return gutter.width() if gutter is not None else 0

    def _show_service_menu(self) -> None:
        """부가 기능 버튼 클릭 시 드롭다운 팝업 메뉴 표시"""
        try:
            pos = self.service_button.mapToGlobal(QPoint(0, self.service_button.height() + 2))
            style_menu(self.service_menu, self.palette)
            self.service_menu.exec(pos)
        except Exception:
            logger.exception("Failed to show service menu")

    def _open_task_manager(self) -> None:
        """[문서] 탭으로 이동"""
        self.switch_to_window("doc")

    def _prewarm_work_manager(self) -> None:
        """가벼운 문서·메모 탭을 먼저 준비하고, 무거운 업무(WebEngine) 탭은 1.5초 뒤 지연 로딩한다."""
        QTimer.singleShot(150, self._prewarm_doc_page)
        QTimer.singleShot(350, self._prewarm_memo_page)
        QTimer.singleShot(1500, self._prewarm_work_page)

    def _prewarm_work_page(self) -> None:
        try:
            if "work" not in self._pages:
                self._ensure_page("work")
        except Exception:
            logger.debug("Failed to prewarm work manager")

    def _prewarm_doc_page(self) -> None:
        try:
            if "doc" not in self._pages:
                self._ensure_page("doc")
        except Exception:
            logger.debug("Failed to prewarm doc page")

    def _prewarm_memo_page(self) -> None:
        try:
            if not getattr(self, "_memo_board_cards", None):
                self._render_memo_page()
        except Exception:
            logger.debug("Failed to prewarm memo page")

    def _open_work_manager(self) -> None:
        """[업무] 탭으로 이동"""
        self.switch_to_window("work")

    def _toggle_desktop_widget(self, enable: bool | None = None) -> None:
        """바탕화면 달력 위젯(DesktopCal 모드) 켜기 / 끄기 토글"""
        try:
            from taskcalendar.qt_desktop_widget import DesktopCalendarWidget

            if getattr(self, "_desktop_widget", None) is None:
                self._desktop_widget = DesktopCalendarWidget(self)

            if enable is None:
                should_show = not self._desktop_widget.isVisible()
            else:
                should_show = bool(enable)

            if should_show:
                self._desktop_widget.show()
                self._desktop_widget.refresh_calendar()
                self.repository.set_setting("desktop_widget_enabled", "1")
                if getattr(self._desktop_widget, "is_pinned", True):
                    self._desktop_widget._apply_desktop_zorder()
            else:
                self._desktop_widget.hide()
                self.repository.set_setting("desktop_widget_enabled", "0")

            self._flush_repository_save()
            self._update_desktop_widget_actions()
        except Exception:
            logger.exception("Failed to toggle desktop widget")

    def _update_desktop_widget_actions(self) -> None:
        """트레이 및 메뉴의 위젯 체크박스 상태 동기화"""
        is_enabled = self.repository.get_setting("desktop_widget_enabled", "0") == "1"
        if getattr(self, "act_desktop_widget", None) is not None:
            self.act_desktop_widget.setChecked(is_enabled)

    def receive_external_entry(self, data: dict) -> None:
        """Handle data received from Chrome extension via IPC protocol."""
        try:
            from taskcalendar.desktop_services import force_window_to_foreground

            logger.info(f"[receive_external_entry] Received: {data}")
            action = data.get("action", "add")
            # 모든 외부 신호(등록, 백업, 가져오기 등) 수신 시 창을 즉시 정상화 및 포그라운드로 복원
            if self.isMinimized() or not self.isVisible():
                self._restore_window_state()
            else:
                if self.isMaximized():
                    self.showMaximized()
                else:
                    self.show()
                self.raise_()
                self.activateWindow()
            force_window_to_foreground(int(self.winId()))

            if action == "sync_memos":
                # 브라우저 확장 프로그램에서 전달된 페이지 메모 데이터 work/browser/page_memos.json에 저장 및 병합
                try:
                    raw_json = data.get("data", "")
                    if raw_json:
                        parsed = json.loads(raw_json)
                        from taskcalendar import work_files
                        memos_to_merge = []
                        if isinstance(parsed, list):
                            memos_to_merge = parsed
                        elif isinstance(parsed, dict):
                            if "memos" in parsed and isinstance(parsed["memos"], list):
                                memos_to_merge = parsed["memos"]
                            elif "pages" in parsed and isinstance(parsed["pages"], dict):
                                for p_key, page in parsed["pages"].items():
                                    p_url = page.get("url") or p_key
                                    p_title = page.get("title", "")
                                    for m in page.get("memos", []):
                                        m_copy = dict(m)
                                        if "url" not in m_copy:
                                            m_copy["url"] = p_url
                                        if "title" not in m_copy or not m_copy["title"]:
                                            m_copy["title"] = p_title
                                        if "content" not in m_copy and "text" in m_copy:
                                            m_copy["content"] = m_copy["text"]
                                        memos_to_merge.append(m_copy)
                        # taskcalendar:// 주소는 아무 웹페이지나 열 수 있으므로, 기존 메모를 덮어쓰기 전에 사용자 확인을 받는다.
                        from PySide6.QtWidgets import QMessageBox
                        sites = sorted({str(m.get("url", ""))[:80] for m in memos_to_merge if m.get("url")})
                        site_lines = "\n".join(f"• {s}" for s in sites[:5]) + ("\n…" if len(sites) > 5 else "")
                        answer = QMessageBox.question(
                            self,
                            "브라우저 메모 저장 확인",
                            f"브라우저에서 페이지 메모 {len(memos_to_merge)}건을 바로업무에 저장하려고 합니다.\n"
                            f"같은 메모가 있으면 내용이 바뀝니다.\n\n{site_lines}\n\n"
                            "메모 관리 화면에서 직접 [바로업무(work/browser)로 백업]을 누른 경우에만 '예'를 선택하세요.",
                            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                            QMessageBox.StandardButton.No,
                        )
                        if answer != QMessageBox.StandardButton.Yes:
                            logger.info("[receive_external_entry] Browser memo sync declined by user")
                            return
                        added, updated = work_files.merge_browser_memos(memos_to_merge, overwrite_existing=True)
                        bm_path = work_files.browser_memos_path()
                        logger.info(f"[receive_external_entry] Synced browser memos -> {bm_path} (+{added}, ~{updated})")
                        if getattr(self, "tray_icon", None):
                            self.tray_icon.showMessage(
                                "바로업무 브라우저 메모 백업",
                                f"페이지 메모 {len(memos_to_merge)}건이 바로업무(work/browser)에 저장되었습니다.",
                            )
                        from PySide6.QtWidgets import QMessageBox
                        QMessageBox.information(
                            self,
                            "브라우저 메모 백업 완료",
                            f"브라우저 페이지 메모 {len(memos_to_merge)}건이 바로업무에 안전하게 저장되었습니다.\n\n"
                            f"• 새로 추가: {added}건\n"
                            f"• 내용 갱신: {updated}건\n"
                            f"• 저장 파일: work/browser/page_memos.json",
                        )
                except Exception as ex:
                    logger.warning(f"[receive_external_entry] Failed to sync browser memos: {ex}")
                return
            elif action != "add":
                logger.warning(f"[receive_external_entry] Unknown action: {action}")
                return

            entry_type_str = data.get("type", "schedule")
            title = data.get("title", "").strip()
            desc = data.get("desc", "").strip()
            url = data.get("url", "").strip()
            date_str = data.get("date", "").strip()
            author = data.get("author", "").strip()
            department = data.get("department", "").strip() or data.get("dept", "").strip()
            category = data.get("category", "").strip()

            # Build description: numbered fields without emoji icons
            desc_parts = []
            idx = 1
            # 제목은 제목 칸에 들어가므로 내용에 다시 적지 않는다
            if department:
                desc_parts.append(f"{idx}. 부서: {department}")
                idx += 1
            if author:
                desc_parts.append(f"{idx}. 기안자: {author}")
                idx += 1
            if category:
                desc_parts.append(f"{idx}. 분류: {category}")
                idx += 1
            if desc:
                desc_parts.append(f"{idx}. 내용:\n{desc}")
                idx += 1
            if url:
                desc_parts.append(f"{idx}. 출처: {url}")
                idx += 1
            full_desc = "\n".join(desc_parts) if desc_parts else ""

            if entry_type_str == "memo":
                entry_type = EntryType.MEMO
                # 메모 등록: 메모 제목을 날짜로, 제목(웹페이지 제목)을 내용으로 배치
                memo_title = title or date_str or "메모"
                memo_desc = desc or ""
                if date_str and not desc and title != date_str:
                    memo_title = date_str
                    memo_desc = title
                elif not memo_desc and title and title != date_str:
                    memo_desc = title

                entry = CalendarEntry(
                    entry_type=entry_type,
                    title=memo_title,
                    description=memo_desc,
                )
                self._edit_entry(entry_type, entry, force_top=True)
            elif entry_type_str == "task":
                entry_type = EntryType.TASK
                status = data.get("status", "").strip() or "등록"
                target_day = self.selected_day
                if date_str:
                    try:
                        from datetime import date as dt_date
                        target_day = dt_date.fromisoformat(date_str)
                    except ValueError:
                        pass

                task_desc = desc
                if url:
                    task_desc = f"{desc}\n\n출처: {url}".strip() if desc else f"출처: {url}"

                task_entry = CalendarEntry(
                    entry_type=entry_type,
                    title=title or "온나라/웹 등록 업무",
                    description=task_desc,
                    day=target_day,
                    start_date=target_day,
                    assignee=author,
                    department=department,
                    memo_group=category or "일반",
                    status=status,
                )
                deadline_str = str(data.get("deadline", "")).strip()
                if deadline_str:
                    try:
                        from datetime import date as dt_date
                        task_entry.reply_due = dt_date.fromisoformat(deadline_str)
                    except ValueError:
                        pass
                self._edit_entry(entry_type, task_entry, force_top=True)
            else:
                entry_type = EntryType.SCHEDULE
                target_day = self.selected_day
                if date_str:
                    try:
                        from datetime import date as dt_date
                        target_day = dt_date.fromisoformat(date_str)
                    except ValueError:
                        pass

                all_day_param = data.get("all_day", "1")
                is_all_day = str(all_day_param).lower() not in ("0", "false") if all_day_param is not None else True

                entry = CalendarEntry(
                    entry_type=entry_type,
                    title=title or "크롬에서 등록",
                    description=full_desc,
                    day=target_day,
                    start_date=target_day,
                    all_day=is_all_day,
                )
                self._edit_entry(entry_type, entry, force_top=True)

        except Exception:
            logger.exception("[receive_external_entry] Failed to process external entry")

    def _edit_entry(self, entry_type: EntryType, entry: CalendarEntry | None, restore_mode: bool = False, force_top: bool = False) -> None:
        try:
            logger.info(f"[_edit_entry CALLED] entry_type={entry_type}, entry_id={entry.entry_id if entry else None}, title={entry.title if entry else None}, restore_mode={restore_mode}, force_top={force_top}")
            edit_entry = entry
            if entry and entry.source_entry_id and entry.source_entry_id != entry.entry_id:
                edit_entry = self.repository.get_entry(entry.source_entry_id) or entry

            if entry_type == EntryType.TASK or (edit_entry and edit_entry.entry_type == EntryType.TASK):
                from taskcalendar.qt_task_manager import TaskEditDialog
                all_tasks = [e for e in self.repository.list_all_entries() if e.entry_type == EntryType.TASK]
                known_authors = [t.assignee for t in all_tasks if t.assignee]
                known_depts = [t.department for t in all_tasks if getattr(t, "department", "")]
                dlg = TaskEditDialog(self, self.repository, edit_entry, known_authors, known_depts=known_depts)
                if force_top:
                    from taskcalendar.desktop_services import force_window_to_foreground
                    QTimer.singleShot(50, lambda d=dlg: force_window_to_foreground(int(d.winId())))
                if dlg.exec() == QDialog.Accepted:
                    self.repository.save()
                    self.refresh()
                    if hasattr(self, "_task_manager_dialog") and self._task_manager_dialog and self._task_manager_dialog.isVisible():
                        self._task_manager_dialog.reload_tasks()
                return
            if entry_type == EntryType.MEMO:
                if edit_entry and edit_entry.entry_id is not None:
                    key = int(edit_entry.entry_id)
                    if key in self._active_memo_dialogs:
                        existing_dlg = self._active_memo_dialogs.get(key)
                        if existing_dlg is not None:
                            logger.info(f"[_edit_entry] Reusing existing memo dialog for key={key}")
                            existing_dlg.show()
                            existing_dlg.raise_()
                            if not getattr(self, "_batch_updating_memos", False):
                                existing_dlg.activateWindow()
                                self._debounced_render_sidebar(50)
                            self._last_active_memo_dlg = existing_dlg
                            if force_top:
                                from taskcalendar.desktop_services import force_window_to_foreground
                                QTimer.singleShot(50, lambda d=existing_dlg: force_window_to_foreground(int(d.winId())))
                            return
                        self._active_memo_dialogs.pop(key, None)
                else:
                    key = f"new_{uuid4().hex}"

                logger.info(f"[_edit_entry] Creating new memo EntryDialog key={key}")
                dialog = EntryDialog(self, entry_type, self.selected_day, edit_entry, restore_mode=restore_mode)
                dialog._active_key = key
                self._active_memo_dialogs[key] = dialog
                dialog.show()
                dialog.raise_()
                if not restore_mode and not getattr(self, "_batch_updating_memos", False):
                    dialog.activateWindow()
                self._last_active_memo_dlg = dialog
                if force_top:
                    from taskcalendar.desktop_services import force_window_to_foreground
                    QTimer.singleShot(50, lambda d=dialog: force_window_to_foreground(int(d.winId())))
                if not getattr(self, "_batch_updating_memos", False):
                    self._sync_open_memo_ids(persist=True)
                    self._refresh_all_group_dialogs(status_only=True)
                    self._debounced_render_sidebar(50)
                return
            logger.info(f"[_edit_entry] Creating modal EntryDialog for schedule/task: {edit_entry.entry_id if edit_entry else 'new'}")
            dialog = EntryDialog(self, entry_type, self.selected_day, edit_entry)
            if force_top:
                from taskcalendar.desktop_services import force_window_to_foreground
                QTimer.singleShot(50, lambda d=dialog: force_window_to_foreground(int(d.winId())))
            if not dialog.exec() or dialog.result is None:
                return
            if edit_entry and edit_entry.entry_id:
                dialog.result.entry_id = edit_entry.entry_id
            saved = self.repository.upsert_entry(dialog.result)
            if entry_type == EntryType.MEMO and saved.entry_id is not None:
                ids = [int(entry.entry_id) for entry in self._ordered_memos(self.repository.list_memos()) if entry.entry_id is not None]
                # 새 메모는 맨 뒤에 (이미 목록에 섞여 있으면 빼서 뒤로 옮긴다)
                ids = [i for i in ids if i != int(saved.entry_id)]
                ids.append(int(saved.entry_id))
                self._save_memo_order_ids(ids, persist=False)
            self.repository.save()
            self.refresh()
        except Exception as exc:  # pragma: no cover
            logger.exception("edit_entry failed")
            QMessageBox.critical(self, "오류", f"일정 처리 중 오류가 발생했습니다.\n{exc}")

    def _open_entry_view(self, entry: CalendarEntry) -> None:
        try:
            logger.info(f"[_open_entry_view CALLED] entry_id={entry.entry_id}, type={entry.entry_type}, title={entry.title}")
            view_entry = entry
            # 반복 일정의 발생일은 클릭한 날짜 그대로 보여주고, 수정 시에는 _edit_entry가 원본(시리즈)으로 연결한다.
            if view_entry.entry_type == EntryType.MEMO:
                self._edit_entry(EntryType.MEMO, view_entry)
                return
            if view_entry.entry_type == EntryType.TASK:
                self._edit_entry(EntryType.TASK, view_entry)
                return
            entry_type = EntryType.SCHEDULE if view_entry.entry_type == EntryType.TASK else view_entry.entry_type
            logger.info(f"[_open_entry_view] Opening modal EntryViewDialog for {view_entry.entry_id}")
            dialog = EntryViewDialog(
                self,
                entry_type,
                view_entry,
                on_download_attachment=self._download_attachment,
                on_edit_entry=lambda e: self._edit_entry(e.entry_type, e),
            )
            dialog.exec()
        except Exception as exc:  # pragma: no cover
            logger.exception("open_entry_view failed")
            QMessageBox.critical(self, "오류", f"보기 창을 여는 중 오류가 발생했습니다.\n{exc}")

    def _delete_entry(self, entry: CalendarEntry, confirmed: bool = False) -> None:
        target_id = entry.source_entry_id or entry.entry_id
        if not target_id:
            return
        if not confirmed and QMessageBox.question(self, "삭제 확인", f"'{entry.title}' 항목을 삭제할까요?") != QMessageBox.Yes:
            return
        board_card = getattr(self, "_memo_board_cards", {}).get(int(target_id))
        if board_card is not None:
            board_card._deleted = True  # 지워진 메모를 카드가 다시 저장하지 않게
        self.repository.delete_entry(target_id)
        if entry.entry_type == EntryType.MEMO:
            ids = [memo_id for memo_id in self._load_memo_order_ids() if memo_id != int(target_id)]
            self._save_memo_order_ids(ids, persist=False)
            setattr(self, "_batch_updating_memos", True)
            try:
                for k in [target_id, int(target_id)]:
                    if hasattr(self, "_active_memo_dialogs") and k in self._active_memo_dialogs:
                        dlg = self._active_memo_dialogs.pop(k)
                        try:
                            setattr(dlg, "_is_deleted", True)
                            dlg.close()
                        except Exception:
                            pass
            finally:
                setattr(self, "_batch_updating_memos", False)
            self._sync_open_memo_ids(persist=False)
        self.repository.save()
        if entry.entry_type == EntryType.MEMO:
            self._render_sidebar()
        else:
            self.refresh()
        if hasattr(self, "_refresh_all_group_dialogs"):
            try:
                self._refresh_all_group_dialogs()
            except Exception:
                pass

    def _debounced_save_repository(self, delay_ms: int = 400) -> None:
        if not hasattr(self, "_repo_save_timer"):
            self._repo_save_timer = QTimer(self)
            self._repo_save_timer.setSingleShot(True)
            self._repo_save_timer.timeout.connect(self._flush_repository_save)
        self._repo_save_timer.start(delay_ms)

    def _flush_repository_save(self) -> None:
        if hasattr(self, "_repo_save_timer") and self._repo_save_timer.isActive():
            self._repo_save_timer.stop()
        if hasattr(self, "repository"):
            self.repository.save()

    def _sync_open_memo_ids(self, persist: bool = True, immediate: bool = False) -> None:
        open_ids: list[str] = []
        for k, dlg in list(self._active_memo_dialogs.items()):
            if dlg is not None and dlg.entry and dlg.entry.entry_id is not None:
                open_ids.append(str(dlg.entry.entry_id))
                if hasattr(dlg, "_save_memo_geometry"):
                    dlg._save_memo_geometry(persist=False)
                else:
                    curr_geo = dlg.geometry()
                    w_val = getattr(dlg, "_expanded_width", curr_geo.width())
                    h_val = getattr(dlg, "_expanded_height", curr_geo.height())
                    self.repository.set_setting(f"memo_geo_{dlg.entry.entry_id}", f"{curr_geo.x()},{curr_geo.y()},{w_val},{h_val}")
                    self.repository.set_setting(f"memo_collapsed_{dlg.entry.entry_id}", "1" if getattr(dlg, "_is_collapsed", False) else "0")
                    if hasattr(dlg, "attachment_bar"):
                        self.repository.set_setting(f"memo_show_attach_{dlg.entry.entry_id}", "1" if dlg.attachment_bar.isVisible() else "0")
        logger.info(f"[_sync_open_memo_ids] open_ids={open_ids}, persist={persist}, immediate={immediate}")
        self.repository.set_setting("open_memo_ids", ",".join(open_ids))
        if persist:
            if immediate:
                self._flush_repository_save()
            else:
                self._debounced_save_repository(400)

    def _restore_open_memos(self) -> None:
        self._memos_restored = True
        raw = self.repository.get_setting("open_memo_ids", "")
        if raw:
            try:
                ids = [int(x) for x in raw.split(",") if x.strip()]
            except Exception:
                ids = []
            for memo_id in ids:
                entry = self.repository.get_entry(memo_id)
                if entry and entry.entry_type == EntryType.MEMO:
                    self._edit_entry(EntryType.MEMO, entry, restore_mode=True)
        self._restore_open_groups()
        self._raise_memos_above_calendar()
        QTimer.singleShot(100, self._raise_memos_above_calendar)

    def _raise_memos_above_calendar(self) -> None:
        memos = list(getattr(self, "_active_memo_dialogs", {}).values())
        groups = list(getattr(self, "_active_group_dialogs", {}).values())
        all_dlgs = memos + groups
        if not all_dlgs:
            return
        user32 = None
        try:
            user32 = ctypes.windll.user32
        except Exception:
            pass

        for dlg in all_dlgs:
            if dlg and dlg.isVisible():
                dlg.raise_()
                if user32 and hasattr(dlg, "winId"):
                    try:
                        hwnd = int(dlg.winId())
                        is_floating = getattr(dlg, "_is_floating", False)
                        target_z = ctypes.c_void_p(-1) if is_floating else ctypes.c_void_p(0)
                        SWP_NOMOVE = 0x0002
                        SWP_NOSIZE = 0x0001
                        SWP_NOACTIVATE = 0x0010
                        user32.SetWindowPos(
                            ctypes.c_void_p(hwnd),
                            target_z,
                            0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
                        )
                    except Exception:
                        pass

    def _set_memos_topmost(self, topmost: bool) -> None:
        """메모/그룹 창을 임시로 최상위로 올리거나(캘린더 숨김) 원래 상태로 되돌린다.

        캘린더를 숨기면 Windows가 다음 창(다른 앱)을 활성화하면서 그 창이 메모 위로 올라온다.
        숨기기 직전에 메모를 최상위로 만들어 두면 다른 창에 가려지지 않아 깜박이지 않는다.
        이미 '항상 위에 고정'된 창은 건드리지 않는다.
        """
        try:
            user32 = ctypes.windll.user32
            user32.SetWindowPos.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint,
            ]
            user32.SetWindowPos.restype = ctypes.c_int
        except Exception:
            return

        SWP_NOMOVE = 0x0002
        SWP_NOSIZE = 0x0001
        SWP_NOACTIVATE = 0x0010
        target_z = ctypes.c_void_p(-1) if topmost else ctypes.c_void_p(-2)

        dialogs = list(getattr(self, "_active_memo_dialogs", {}).values())
        dialogs += list(getattr(self, "_active_group_dialogs", {}).values())
        for dlg in dialogs:
            if dlg is None or not dlg.isVisible():
                continue
            if getattr(dlg, "_is_floating", False):
                continue
            try:
                hwnd = int(dlg.winId())
            except Exception:
                continue
            if not hwnd:
                continue
            try:
                user32.SetWindowPos(
                    ctypes.c_void_p(hwnd),
                    target_z,
                    0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
                )
            except Exception:
                pass

    def _raise_calendar_over_memos(self, watched) -> None:
        """캘린더 창 클릭 시 캘린더를 메모/그룹 창 위로 올린다(메모 창은 건드리지 않는다)."""
        widget = watched if isinstance(watched, QWidget) else None
        if widget is None:
            return
        if widget is not self and not self.isAncestorOf(widget):
            return

        # 캘린더를 숨긴 동안 임시로 최상위로 둔 메모가 남아 있으면 먼저 원래대로 되돌린다.
        # (그러지 않으면 최상위 메모 아래로 내려가 캘린더를 올려도 가려진 채로 남는다)
        self._set_memos_topmost(False)
        self._calendar_clicked_since_restore = True

        SWP_NOMOVE = 0x0002
        SWP_NOSIZE = 0x0001
        SWP_NOACTIVATE = 0x0010
        try:
            user32 = ctypes.windll.user32
            user32.SetWindowPos.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint,
            ]
            user32.SetWindowPos.restype = ctypes.c_int
            user32.SetWindowPos(
                ctypes.c_void_p(int(self.winId())),
                ctypes.c_void_p(0),
                0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )
        except Exception:
            pass

    def _maintain_memos_on_calendar_minimize(self) -> None:
        """캘린더 최소화/숨김 시 활성 메모가 다른 외부 프로그램 창 뒤로 숨지 않도록 포그라운드 및 최상단 유지"""
        visible_memos = [
            dlg for dlg in list(getattr(self, "_active_memo_dialogs", {}).values()) + list(getattr(self, "_active_group_dialogs", {}).values())
            if dlg and dlg.isVisible()
        ]
        if not visible_memos:
            return

        target_dlg = getattr(self, "_last_active_memo_dlg", None)
        if target_dlg not in visible_memos:
            target_dlg = visible_memos[-1]

        try:
            from taskcalendar.desktop_services import force_window_to_foreground
            force_window_to_foreground(int(target_dlg.winId()))
        except Exception:
            target_dlg.raise_()
            target_dlg.activateWindow()

        try:
            user32 = ctypes.windll.user32
            SWP_NOMOVE = 0x0002
            SWP_NOSIZE = 0x0001
            SWP_NOACTIVATE = 0x0010
            for dlg in visible_memos:
                if dlg is not target_dlg:
                    try:
                        h = int(dlg.winId())
                        user32.SetWindowPos(ctypes.c_void_p(h), ctypes.c_void_p(0), 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
                    except Exception:
                        pass
        except Exception:
            pass

    def _keep_calendar_below_memos(self) -> None:
        """메모/그룹 창은 표시 상태/위치를 그대로 둔 채, 캘린더 창만 그 아래로 내린다.

        Windows는 캘린더를 활성화할 때 z-순서를 메모 위로 올린다. 이때 메모를 다시 올리는 대신
        캘린더만 아래로 내리면 메모 창이 사라졌다 나타나는 깜박임이 생기지 않는다.
        (이미 최상단인 메모는 SetWindowPos가 사실상 무변화라 화면에 영향이 없다.)
        """
        self._raise_memos_above_calendar()
        GWL_EXSTYLE = -20
        WS_EX_TOPMOST = 0x00000008
        GW_CHILD = 5
        GW_HWNDNEXT = 2
        SWP_NOMOVE = 0x0002
        SWP_NOSIZE = 0x0001
        SWP_NOACTIVATE = 0x0010

        try:
            user32 = ctypes.windll.user32
        except Exception:
            return

        memo_hwnds: set[int] = set()
        dialogs = list(getattr(self, "_active_memo_dialogs", {}).values())
        dialogs += list(getattr(self, "_active_group_dialogs", {}).values())
        for dlg in dialogs:
            if dlg is None or not dlg.isVisible():
                continue
            try:
                hwnd = int(dlg.winId())
            except Exception:
                continue
            if not hwnd:
                continue
            # 항상 위로 고정된 창은 어차피 캘린더보다 위에 있으므로 대상에서 제외한다.
            if user32.GetWindowLongW(ctypes.c_void_p(hwnd), GWL_EXSTYLE) & WS_EX_TOPMOST:
                continue
            memo_hwnds.add(hwnd)
        if not memo_hwnds:
            return

        try:
            user32.GetWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            user32.GetWindow.restype = ctypes.c_void_p
            user32.GetDesktopWindow.restype = ctypes.c_void_p
            user32.SetWindowPos.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint,
            ]
            user32.SetWindowPos.restype = ctypes.c_int

            # 데스크톱 z-체인을 앞에서 뒤로 훑어 가장 아래에 있는 메모 창을 찾는다.
            lowest = 0
            hwnd = user32.GetWindow(user32.GetDesktopWindow(), GW_CHILD)
            while hwnd:
                if hwnd in memo_hwnds:
                    lowest = hwnd
                hwnd = user32.GetWindow(hwnd, GW_HWNDNEXT)
            if not lowest:
                return

            user32.SetWindowPos(
                ctypes.c_void_p(int(self.winId())),
                ctypes.c_void_p(lowest),
                0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )
        except Exception:
            pass

    def _open_memo_group(self, group_id: str) -> QDialog | None:
        from taskcalendar.qt_dialogs import FloatingGroupDialog
        if not hasattr(self, "_active_group_dialogs"):
            self._active_group_dialogs = {}

        if group_id in self._active_group_dialogs:
            dlg = self._active_group_dialogs[group_id]
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
            self._last_active_memo_dlg = dlg
            return dlg

        grp = self.repository.get_memo_group(group_id)
        if not grp:
            grp = {"id": group_id, "title": "새 그룹", "color": "yellow", "view_mode": "list"}
            self.repository.upsert_memo_group(grp)

        dlg = FloatingGroupDialog(self, grp)
        self._active_group_dialogs[group_id] = dlg
        dlg.show()
        dlg.raise_()
        self._last_active_memo_dlg = dlg
        self._sync_open_group_ids(persist=True)
        return dlg

    def _create_new_memo_group(
        self, title: str = "", assign_memo_id: int | None = None, open_on_desktop: bool = True
    ) -> QDialog | None:
        try:
            if not title:
                input_dlg = QInputDialog(self)
                input_dlg.setWindowTitle("새 메모 그룹")
                input_dlg.setLabelText("새 그룹 이름을 입력하세요:")
                input_dlg.setTextValue("새 그룹")
                input_dlg.setOkButtonText("확인")
                input_dlg.setCancelButtonText("취소")
                input_dlg.setStyleSheet(dialog_stylesheet(self.palette))
                if not input_dlg.exec():
                    return None
                title = input_dlg.textValue().strip()
                if not title:
                    return None

            grp = {"title": title, "color": "yellow", "view_mode": "list"}
            saved_grp = self.repository.upsert_memo_group(grp)
            gid = saved_grp.get("id", "")

            if assign_memo_id is not None:
                entry = self.repository.get_entry(assign_memo_id)
                if entry:
                    entry.memo_group = gid
                    self.repository.upsert_entry(entry)
                    self.repository.save()
                    if assign_memo_id in self._active_memo_dialogs:
                        memo_dlg = self._active_memo_dialogs[assign_memo_id]
                        if hasattr(memo_dlg, "entry"):
                            memo_dlg.entry.memo_group = gid

            if not open_on_desktop:
                self._refresh_all_group_dialogs()
                return None
            dlg = self._open_memo_group(gid)
            self._refresh_all_group_dialogs()
            return dlg
        except Exception:
            logger.exception("failed to create new memo group")
            return None

    def _refresh_all_group_dialogs(self, status_only: bool = False) -> None:
        if getattr(self, "_batch_updating_memos", False):
            return
        if not hasattr(self, "_active_group_dialogs"):
            return
        for dlg in list(self._active_group_dialogs.values()):
            if dlg and dlg.isVisible():
                if status_only and hasattr(dlg, "update_open_statuses"):
                    dlg.update_open_statuses()
                else:
                    dlg.refresh_memos()

    def _update_group_dialog_memos(self, entry) -> None:
        if entry is None or getattr(entry, "entry_id", None) is None:
            return
        if getattr(self, "_batch_updating_memos", False):
            return
        if not hasattr(self, "_active_group_dialogs"):
            return
        for dlg in list(self._active_group_dialogs.values()):
            if dlg and dlg.isVisible() and hasattr(dlg, "update_memo_content"):
                dlg.update_memo_content(entry)

    def _sync_open_group_ids(self, persist: bool = True, immediate: bool = False) -> None:
        if not hasattr(self, "_active_group_dialogs"):
            return
        open_ids = []
        for gid, dlg in list(self._active_group_dialogs.items()):
            if dlg and dlg.isVisible():
                open_ids.append(gid)
                if hasattr(dlg, "_save_group_state"):
                    dlg._save_group_state()
        self.repository.set_setting("open_group_ids", ",".join(open_ids))
        if persist:
            if immediate:
                self._flush_repository_save()
            else:
                self._debounced_save_repository(400)

    def _restore_open_groups(self) -> None:
        raw = self.repository.get_setting("open_group_ids", "")
        if not raw:
            return
        gids = [x.strip() for x in raw.split(",") if x.strip()]
        for gid in gids:
            if self.repository.get_memo_group(gid):
                self._open_memo_group(gid)

    def _toggle_complete(self, entry: CalendarEntry) -> None:
        target_id = entry.source_entry_id or entry.entry_id
        if not target_id:
            return
        base_entry = self.repository.get_entry(target_id)
        if base_entry is None:
            return
        if base_entry.recurrence_enabled and entry.day:
            day_key = entry.day.isoformat()
            completed = set(base_entry.completed_dates)
            if day_key in completed:
                completed.remove(day_key)
            else:
                completed.add(day_key)
            base_entry.completed_dates = sorted(completed)
        else:
            base_entry.status = "" if base_entry.status == "완료" else "완료"
        self.repository.upsert_entry(base_entry)
        self.repository.save()
        self.refresh()

    def _remove_attachment(self, entry: CalendarEntry, stored_path: str) -> None:
        if QMessageBox.question(self, "첨부 삭제", "선택한 첨부파일을 일정에서 제거할까요?") != QMessageBox.Yes:
            return
        target_id = entry.source_entry_id or entry.entry_id
        if not target_id:
            return
        base_entry = self.repository.get_entry(target_id)
        if base_entry is None:
            return
        base_entry.attachments = [item for item in base_entry.attachments if item != stored_path]
        self.repository.upsert_entry(base_entry)
        self.repository.save()
        self.refresh()

    def _download_attachment(self, stored_path: str) -> None:
        source = self.repository.resolve_attachment_path(stored_path)
        if not source.exists() or not source.is_file():
            QMessageBox.critical(self, "오류", "첨부파일 원본을 찾을 수 없습니다.")
            return
        target, _ = QFileDialog.getSaveFileName(self, "첨부파일 저장", source.name)
        if not target:
            return
        try:
            shutil.copy2(source, target)
        except OSError as exc:
            QMessageBox.critical(self, "오류", f"파일 저장 중 오류가 발생했습니다.\n{exc}")
            return
        QMessageBox.information(self, "완료", "첨부파일을 저장했습니다.")

    def _attachment_display_name(self, stored_path: str) -> str:
        filename = self.repository.resolve_attachment_path(stored_path).name
        parts = filename.split("_", 2)
        if len(parts) == 3 and len(parts[0]) == 6 and len(parts[1]) == 8:
            return parts[2]
        return filename

    @staticmethod
    def _attachment_elided_text(name: str, max_len: int = 20) -> str:
        text = str(name or "")
        if len(text) <= max_len:
            return text
        return text[: max(1, max_len - 3)] + "..."

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        # 최대화/복원 중의 크기 변경은 창 상태가 바뀐 뒤에 기록한다
        QTimer.singleShot(0, self._remember_window_state)
        self._sync_topbar_sidebar_alignment()
        self._enforce_equal_calendar_cells()
        self._schedule_calendar_rerender()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._did_onboarding_check:
            self._did_onboarding_check = True
            QTimer.singleShot(120, self._maybe_show_onboarding_tip)
        if not self._did_memo_restore:
            self._did_memo_restore = True
            QTimer.singleShot(250, self._restore_open_memos)
        if self._did_initial_sticker_sync:
            return
        self._did_initial_sticker_sync = True
        # First-show pass: ensure layout is settled before final sticker scaling/render.
        QTimer.singleShot(0, self._stabilize_first_layout)

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            if self.isMinimized():
                # 캘린더가 최소화될 때 작업 중이던 메모가 다른 외부 프로그램 창 뒤로 숨지 않도록 포그라운드 유지
                QTimer.singleShot(0, self._maintain_memos_on_calendar_minimize)
                QTimer.singleShot(50, self._maintain_memos_on_calendar_minimize)
            if not self.isMaximized() and not self.isMinimized():
                QTimer.singleShot(0, self._fix_unmaximized_size)
            QTimer.singleShot(0, self._remember_window_state)
            self._schedule_calendar_rerender()
        QTimer.singleShot(80, self._stabilize_first_layout)

    def _maybe_show_onboarding_tip(self) -> None:
        self.show_feature_intro_dialog(force=False)

    def show_feature_intro_dialog(self, force: bool = False) -> None:
        is_dismissed = self.repository.get_setting("feature_intro_dismissed_v2", "0") == "1"
        if is_dismissed and not force:
            return

        dialog = WelcomeFeatureIntroDialog(self, is_dismissed=is_dismissed)
        def _on_finished(result: int) -> None:
            if dialog.is_dismissed_checked():
                self.repository.set_setting("feature_intro_dismissed_v2", "1")
                self.repository.save()
            else:
                self.repository.set_setting("feature_intro_dismissed_v2", "0")
                self.repository.save()
            if dialog.open_settings_requested:
                QTimer.singleShot(100, lambda: self._open_settings("general"))

        dialog.finished.connect(_on_finished)
        dialog.show()

    def _stabilize_first_layout(self) -> None:
        if hasattr(self, "body_splitter") and getattr(self, "_sidebar_visible", True) and not getattr(self, "_splitter_layout_stabilized", False):
            self._splitter_layout_stabilized = True
            total_w = sum(self.body_splitter.sizes())
            if total_w > 0:
                saved_w = self._get_saved_sidebar_width() + self._sidebar_gutter_width()
                hw = self.body_splitter.handleWidth()
                self.body_splitter.setSizes([max(300, total_w - saved_w - hw), saved_w])
        self._sync_topbar_sidebar_alignment()
        self._enforce_equal_calendar_cells()
        self._sync_sticker_overlay()
        self._capture_band_baseline()
        self._render_stickers()

    def _capture_band_baseline(self, force: bool = False) -> None:
        if self._band_baseline_cell_h is not None and self._band_baseline_cell_w is not None and not force:
            return
        body_w, _, _, body_h = self._sticker_metrics()
        self._band_baseline_cell_w = max(1, body_w // 7)
        self._band_baseline_cell_h = max(1, body_h // 6)

    def _on_windows_session_ending(self, _session_manager=None) -> None:
        # 윈도우는 종료 신호 후 몇 초 안에 프로세스를 강제로 끝낼 수 있으므로 여기서 먼저 저장한다.
        try:
            self._flush_current_settings_to_repository()
        except Exception:
            pass
        try:
            self._flush_repository_save()
        except Exception:
            pass
        try:
            self.repository.write_exit_backup("windows_session_ending")
        except Exception:
            pass
        try:
            self.repository.diag_snapshot("windows_session_ending", verify=True)
        except Exception:
            pass

    def _on_app_about_to_quit(self) -> None:
        if getattr(self, "_already_handled_quit", False):
            return
        self._already_handled_quit = True
        self._is_app_quitting = True
        try:
            self._remember_window_state()
            self._persist_window_state()
            self._sync_open_memo_ids(persist=True, immediate=True)
            self._sync_open_group_ids(persist=True, immediate=True)
            if hasattr(self, "sidebar_panel") and self.sidebar_panel.isVisible():
                w = self.sidebar_panel.width()
                if 220 <= w <= 700:
                    self.repository.set_setting("sidebar_width", str(w))
            self.repository.set_setting("sidebar_visible", "1" if getattr(self, "_sidebar_visible", True) else "0")
            self.repository.set_setting("topbar_visible", "1" if getattr(self, "_topbar_visible", True) else "0")
            self.repository.set_setting("window_opacity", str(int(getattr(self, "_window_opacity_pct", 100))))
            self.repository.set_setting("always_on_top", "1" if getattr(self, "_always_on_top", False) else "0")
            self.repository.set_setting("topbar_window_controls", "1" if getattr(self, "_window_controls_visible", True) else "0")
            for k, dlg in list(self._active_memo_dialogs.items()):
                try:
                    dlg.close()
                except Exception:
                    pass
            for k, dlg in list(getattr(self, "_active_group_dialogs", {}).items()):
                try:
                    dlg.close()
                except Exception:
                    pass
            if getattr(self, "_work_manager_dialog", None) is not None:
                try:
                    self._work_manager_dialog.close()
                except Exception:
                    pass
            if getattr(self, "_task_manager_dialog", None) is not None:
                try:
                    self._task_manager_dialog.close()
                except Exception:
                    pass
            if getattr(self, "_desktop_widget", None) is not None:
                try:
                    self._desktop_widget.close()
                except Exception:
                    pass
            self._flush_repository_save()
            self.repository.write_exit_backup("app_quit")
            # 종료 시 마지막 저장이 디스크에 정상 기록됐는지 다시 읽어 확인(유실 원인 추적용)
            self.repository.diag_snapshot("quit_save_done", verify=True)
        except Exception:
            try:
                self.repository.diag_snapshot("quit_save_exception", verify=False)
            except Exception:
                pass

    def closeEvent(self, event) -> None:  # noqa: N802
        if getattr(self, "_already_handled_quit", False) or getattr(self, "_is_app_quitting", False):
            super().closeEvent(event)
            return
        if self.tray_icon is not None and not self._force_exit:
            self._remember_window_state()
            self._persist_window_state()
            self._sync_open_memo_ids(persist=True, immediate=True)
            self._sync_open_group_ids(persist=True, immediate=True)
            self.repository.set_setting("sidebar_visible", "1" if getattr(self, "_sidebar_visible", True) else "0")
            self.repository.set_setting("topbar_visible", "1" if getattr(self, "_topbar_visible", True) else "0")
            self.repository.set_setting("window_opacity", str(int(getattr(self, "_window_opacity_pct", 100))))
            self.repository.set_setting("always_on_top", "1" if getattr(self, "_always_on_top", False) else "0")
            self.repository.set_setting("topbar_window_controls", "1" if getattr(self, "_window_controls_visible", True) else "0")
            self._flush_repository_save()
            self.hide()
            # 캘린더 창이 닫힐 때(트레이 숨김), 띄워둔 메모들이 다른 외부 창 뒤로 가려지지 않도록 포그라운드 유지
            QTimer.singleShot(0, self._maintain_memos_on_calendar_minimize)
            QTimer.singleShot(50, self._maintain_memos_on_calendar_minimize)
            event.ignore()
            return
        self._on_app_about_to_quit()
        if self._alert_timer is not None:
            self._alert_timer.stop()
            self._alert_timer = None
        if self._sticker_anim_timer is not None:
            self._sticker_anim_timer.stop()
            self._sticker_anim_timer = None
        for box in list(self._active_alert_boxes):
            try:
                box.close()
            except Exception:
                pass
        self._active_alert_boxes.clear()
        if self.hotkey_manager is not None:
            self.hotkey_manager.stop()
            self.hotkey_manager = None
        if self.memo_hotkey_manager is not None:
            self.memo_hotkey_manager.stop()
            self.memo_hotkey_manager = None
        if self.doc_hotkey_manager is not None:
            self.doc_hotkey_manager.stop()
            self.doc_hotkey_manager = None
        if self.work_hotkey_manager is not None:
            self.work_hotkey_manager.stop()
            self.work_hotkey_manager = None
        if self.tray_icon is not None:
            self.tray_icon.hide()
        super().closeEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if self._sticker_edit_mode and self._selected_sticker_id:
            step = 1
            if event.key() == Qt.Key_Left and self._nudge_selected_sticker(-step, 0):
                event.accept()
                return
            if event.key() == Qt.Key_Right and self._nudge_selected_sticker(step, 0):
                event.accept()
                return
            if event.key() == Qt.Key_Up and self._nudge_selected_sticker(0, -step):
                event.accept()
                return
            if event.key() == Qt.Key_Down and self._nudge_selected_sticker(0, step):
                event.accept()
                return
        super().keyPressEvent(event)

    def _perform_auto_backup(self) -> None:
        try:
            enabled = self.repository.get_setting("auto_backup_enabled", "1") != "0"
            if not enabled:
                return

            interval_days = int(self.repository.get_setting("auto_backup_interval_days", "1"))
            if interval_days <= 0:
                interval_days = 1
            keep_count = int(self.repository.get_setting("auto_backup_keep_count", "5"))
            last_backup = self.repository.get_setting("last_auto_backup_time", "")

            # Ensure all current in-memory UI preferences are flushed and saved before backup
            self._flush_current_settings_to_repository()

            db_path = self.repository.db_path
            backup_dir = db_path.parent / "backups"

            from taskcalendar.backup_io import run_auto_backup_db

            new_stamp = run_auto_backup_db(
                db_path,
                backup_dir,
                interval_days,
                keep_count,
                last_backup,
                settings_dict=self.repository.get_all_settings(),
                plain_db_bytes=self.repository.connection.serialize(),
            )
            if new_stamp:
                self.repository.set_setting("last_auto_backup_time", new_stamp)
                self.repository.save()
        except Exception as exc:
            logger.exception("auto_backup execution failed")
