from __future__ import annotations

from taskcalendar.fonts import font_family_css
from taskcalendar.paths import asset_path
from taskcalendar.themes import THEMES


def _add_korean_button_box(dlg) -> None:
    """Relabel a QInputDialog's native OK/Cancel buttons into Korean.

    Qt resets the button texts from the platform locale every time the dialog
    is shown, so the labels are re-applied from a queued callback as well as
    immediately. The native row is kept (removing it does not survive show()).
    """
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QDialogButtonBox

    labels = {
        QDialogButtonBox.StandardButton.Ok: "확인",
        QDialogButtonBox.StandardButton.Cancel: "취소",
    }

    def apply() -> None:
        for box in dlg.findChildren(QDialogButtonBox):
            for std, text in labels.items():
                btn = box.button(std)
                if btn is not None:
                    btn.setText(text)
        dlg.adjustSize()

    apply()
    QTimer.singleShot(0, apply)
    return None


def get_input_text(parent, title: str, label: str, *args, text: str = "", **kwargs) -> tuple[str, bool]:
    """QInputDialog.getText() with Korean OK/Cancel buttons.

    Mirrors the original signature, so ``QLineEdit.EchoMode`` and the default
    text can be passed positionally exactly as before::

        get_input_text(parent, "제목", "라벨", QLineEdit.Normal, "초깃값")

    Qt renders the built-in dialog's buttons from the platform locale, so an
    English Windows shows "OK / Cancel" even in a Korean app. We relabel the
    native buttons so they stay Korean everywhere.
    """
    from PySide6.QtWidgets import QInputDialog

    dlg = QInputDialog(parent)
    dlg.setWindowTitle(title)

    echo_mode = None
    for a in args:
        if isinstance(a, int):
            echo_mode = a
        elif isinstance(a, str):
            text = a
    if echo_mode is not None and hasattr(dlg, "setTextEchoMode"):
        try:
            from PySide6.QtWidgets import QLineEdit
            dlg.setTextEchoMode(QLineEdit.EchoMode(echo_mode))
        except Exception:
            pass

    dlg.setLabelText(label)
    dlg.setTextValue(text)
    for key, value in kwargs.items():
        if hasattr(dlg, key):
            setattr(dlg, key, value)

    _add_korean_button_box(dlg)

    if dlg.exec() != QInputDialog.DialogCode.Accepted:
        return "", False
    return dlg.textValue(), True


def get_input_int(parent, title: str, label: str, *args, value: int = 0,
                  minimum: int = 0, maximum: int = 99, step: int = 1, **kwargs) -> tuple[int, bool]:
    """QInputDialog.getInt() with Korean OK/Cancel buttons.

    Mirrors the original positional signature (value, min, max, step).
    """
    from PySide6.QtWidgets import QInputDialog

    defaults = [value, minimum, maximum, step]
    names = ["value", "minimum", "maximum", "step"]
    for i, a in enumerate(args[:4]):
        if isinstance(a, int):
            defaults[i] = a
    value, minimum, maximum, step = defaults

    dlg = QInputDialog(parent)
    dlg.setWindowTitle(title)
    dlg.setLabelText(label)
    dlg.setIntStep(step if step > 0 else 1)
    # QInputDialog 에는 setValue() 가 없어 IntRange 로 초기값을 함께 지정한다.
    dlg.setIntRange(minimum, maximum)
    dlg.setIntValue(value)

    _add_korean_button_box(dlg)

    if dlg.exec() != QInputDialog.DialogCode.Accepted:
        return value, False
    return dlg.intValue(), True


def resolve_palette(source) -> dict[str, str]:
    """Return a full skin palette for a dialog.

    Accepts a widget (reads its ``palette`` attribute) or a palette dict.
    Falls back to the light theme so dialogs never crash when the parent
    is ``None`` (e.g. the headless entry-dialog bridge).
    """
    palette = getattr(source, "palette", None)
    if isinstance(palette, dict) and palette.get("bg"):
        return palette
    if isinstance(source, dict) and source.get("bg"):
        return source
    return THEMES["light"]


def _shade(hex_color: str, factor: float) -> str:
    """Darken (factor < 0) or lighten (factor > 0) a #rrggbb color."""
    color = str(hex_color).lstrip("#")
    if len(color) != 6:
        return "#" + color
    try:
        r, g, b = (int(color[i : i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return "#" + color
    if factor < 0:
        scale = 1.0 + factor
        r, g, b = int(r * scale), int(g * scale), int(b * scale)
    else:
        r = int(r + (255 - r) * factor)
        g = int(g + (255 - g) * factor)
        b = int(b + (255 - b) * factor)
    clamp = lambda v: max(0, min(255, v))
    return "#{:02x}{:02x}{:02x}".format(clamp(r), clamp(g), clamp(b))


def dialog_stylesheet(p: dict[str, str]) -> str:
    """Build a skin-driven QSS for popup dialogs.

    Every selector used across the app's dialogs is defined here in terms of
    the active palette, so popups stay in step with the chosen skin.
    """
    bg = p.get("bg", "#f4f7fb")
    panel = p.get("panel", "#ffffff")
    panel_alt = p.get("panel_alt", "#f8fafc")
    line = p.get("line", "#dbe3ec")
    line_soft = p.get("line_soft", "#e5ebf2")
    text = p.get("text", "#1f2328")
    muted = p.get("muted", "#667085")
    accent = p.get("accent", "#1f7a67")
    accent_soft = p.get("accent_soft", "#e7f4f0")
    danger = p.get("danger", "#d15d48")
    button_text = p.get("button_text", "#ffffff")
    accent_hover = _shade(accent, -0.12)
    accent_grad_end = _shade(accent, 0.15)
    check_icon = asset_path("checkmark.svg").as_posix()
    arrow_svg = asset_path("chevron_down.svg").as_posix()

    is_dark = p.get("bg", "").lower() in ("#0a0c10", "#171b22") or p.get("text", "").lower() == "#f3f6fb"
    tip_bg = "#1E293B" if is_dark else "#FFFFFF"
    tip_fg = "#F8FAFC" if is_dark else "#0F172A"
    tip_border = "#475569" if is_dark else "#CBD5E1"

    return f"""
    QWidget {{
        font-family: {font_family_css()};
    }}
    QDialog, QDialog#entryDialog {{
        background: {bg};
        color: {text};
        font-family: {font_family_css()};
        font-size: 13px;
    }}
    /* Qt 기본 팝업(QMessageBox / QInputDialog / QFileDialog 등)은 OS 테마에서
       글자색을 가져온다. Windows 다크 모드 PC 에서는 하얀 배경에 하얀 글자가 되어
       보이지 않으므로, 앱 테마 색을 명시한다. */
    QMessageBox, QInputDialog, QFileDialog, QColorDialog, QFontDialog, QProgressDialog {{
        background: {bg};
        color: {text};
        font-family: {font_family_css()};
        font-size: 13px;
    }}
    QMessageBox QLabel, QInputDialog QLabel, QFileDialog QLabel {{
        background: transparent;
        color: {text};
        font-family: {font_family_css()};
        font-size: 13px;
    }}
    QMessageBox QPushButton, QInputDialog QPushButton, QDialogButtonBox {{
        background: {panel};
        color: {text};
        border: 1px solid {line};
        border-radius: 8px;
        padding: 5px 14px;
        min-width: 72px;
        font-family: {font_family_css()};
        font-size: 13px;
    }}
    QMessageBox QPushButton:hover, QInputDialog QPushButton:hover {{
        background: {panel_alt};
        border-color: {accent};
    }}
    QMessageBox QPushButton:pressed, QInputDialog QPushButton:pressed {{
        background: {accent_soft};
    }}
    QMessageBox QLineEdit, QInputDialog QLineEdit, QInputDialog QSpinBox,
    QInputDialog QComboBox, QInputDialog QListView, QInputDialog QTreeView {{
        background: {panel};
        color: {text};
        border: 1px solid {line};
        border-radius: 8px;
        padding: 4px 8px;
        selection-background-color: {accent_soft};
        selection-color: {text};
        font-family: {font_family_css()};
        font-size: 13px;
    }}
    QLabel {{
        color: {text};
    }}
    QLabel#title, QLabel#itemTitle {{
        color: {text};
        font-size: 18px;
        font-weight: 700;
    }}
    QLabel#sectionTitle {{
        color: {text};
        font-size: 13px;
        font-weight: 700;
    }}
    QLabel#subtitle, QLabel#description, QLabel#itemDesc {{
        color: {muted};
        font-size: 12px;
    }}
    QLabel#muted, QLabel#hint, QLabel#alarmInfo, QLabel#info_label {{
        color: {muted};
        font-size: 12px;
        font-weight: 600;
    }}
    QLabel#value, QLabel#alarmTitle {{
        color: {text};
        font-size: 13px;
    }}
    QLabel#alarmTime {{
        color: {text};
        font-size: 20px;
        font-weight: 700;
    }}
    QLabel#warning_label {{
        color: {danger};
        font-size: 11px;
        font-weight: 600;
    }}
    QFrame#card, QFrame#softCard, QFrame#itemCard, QFrame#alarmItem {{
        border: 1px solid {line};
        border-radius: 12px;
    }}
    QFrame#card, QFrame#itemCard, QFrame#alarmItem {{
        background: {panel};
    }}
    QFrame#softCard {{
        background: {panel_alt};
    }}
    QFrame#shortcutCard {{
        border: 1px solid {line};
        border-radius: 8px;
        background: {panel};
    }}
    QFrame#separator {{
        background: {line_soft};
        max-height: 1px;
        border: none;
    }}
    QFrame#headerBox {{
        background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {accent}, stop:1 {accent_grad_end});
        border-radius: 8px;
        padding: 12px;
    }}
    QLabel#headerTitle {{
        color: {button_text};
        font-size: 15px;
        font-weight: 700;
    }}
    QLabel#headerSubtitle {{
        color: {button_text};
        font-size: 12px;
    }}
    QScrollArea {{
        border: none;
        background: transparent;
    }}
    QTabWidget::pane {{
        border: 1px solid {line};
        border-radius: 6px;
        background: {panel};
        margin-top: -1px;
    }}
    QTabBar::tab {{
        padding: 5px 10px;
        font-size: 11px;
        font-weight: bold;
        color: {muted};
        border: 1px solid {line};
        border-bottom: none;
        background: {panel_alt};
        border-top-left-radius: 4px;
        border-top-right-radius: 4px;
        margin-right: 2px;
    }}
    QTabBar::tab:selected {{
        color: {accent};
        background: {panel};
        border-bottom: 2px solid {accent};
    }}
    QTabBar::scroller {{
        width: 0px;
    }}
    QToolButton.sticker-btn {{
        border: 1px solid {line};
        border-radius: 6px;
        background: {panel_alt};
        font-size: 18px;
        padding: 3px;
        min-width: 38px;
        min-height: 38px;
    }}
    QToolButton.sticker-btn:hover {{
        background: {accent_soft};
        border-color: {accent};
    }}
    QLineEdit, QComboBox, QFontComboBox, QDateEdit, QTimeEdit, QSpinBox, QPlainTextEdit, QTextEdit {{
        background: {panel};
        border: 1px solid {line};
        border-radius: 8px;
        color: {text};
        padding: 4px 8px;
        selection-background-color: {accent_soft};
        selection-color: {text};
    }}
    QComboBox, QFontComboBox {{
        background: {panel};
        border: 1px solid {line};
        border-radius: 8px;
        color: {text};
        padding: 4px 26px 4px 10px;
        min-height: 22px;
        selection-background-color: {accent_soft};
        selection-color: {text};
    }}
    QComboBox:hover, QComboBox:focus, QFontComboBox:hover, QFontComboBox:focus {{
        border-color: {accent};
    }}
    QComboBox::drop-down, QFontComboBox::drop-down {{
        subcontrol-origin: padding;
        subcontrol-position: center right;
        width: 22px;
        border-left: 1px solid {line};
        border-top-right-radius: 7px;
        border-bottom-right-radius: 7px;
        background: transparent;
    }}
    QComboBox::down-arrow, QFontComboBox::down-arrow {{
        image: url("{arrow_svg}");
        width: 10px;
        height: 10px;
    }}
    QComboBox QAbstractItemView, QFontComboBox QAbstractItemView {{
        border: 1px solid {line};
        border-radius: 6px;
        background-color: {panel};
        color: {text};
        selection-background-color: {accent_soft};
        selection-color: {text};
        outline: 0px;
        padding: 4px;
    }}
    QComboBox QLineEdit, QFontComboBox QLineEdit {{
        border: none;
        background: transparent;
        padding: 0px;
    }}
    QPlainTextEdit, QTextEdit {{
        padding: 8px;
        selection-background-color: {accent_soft};
        selection-color: {text};
    }}
    QCheckBox, QRadioButton {{
        color: {text};
        spacing: 6px;
    }}
    QCheckBox::indicator {{
        width: 16px;
        height: 16px;
        border: 1px solid {muted};
        background: {panel};
        border-radius: 0px;
    }}
    QCheckBox::indicator:checked {{
        background: {accent_soft};
        border: 1px solid {accent};
        image: url("{check_icon}");
    }}
    QPushButton, QDialogButtonBox QPushButton {{
        background: {panel};
        border: 1px solid {line};
        border-radius: 6px;
        padding: 6px 14px;
        min-width: 80px;
        color: {text};
    }}
    QPushButton:hover, QDialogButtonBox QPushButton:hover {{
        background: {panel_alt};
    }}
    QPushButton:focus, QDialogButtonBox QPushButton:focus, QToolButton:focus {{
        outline: none;
    }}
    QPushButton#primary, QDialogButtonBox QPushButton#primary {{
        background: {accent};
        color: {button_text};
        border: 1px solid {accent};
        font-weight: 700;
    }}
    QPushButton#primary:hover, QDialogButtonBox QPushButton#primary:hover {{
        background: {accent_hover};
    }}
    QPushButton#primaryBtn {{
        background: {accent};
        color: {button_text};
        font-weight: 600;
        font-size: 12px;
        padding: 6px 18px;
        border-radius: 6px;
        border: none;
    }}
    QPushButton#primaryBtn:hover {{
        background: {accent_hover};
    }}
    QPushButton#secondary, QPushButton#secondaryBtn, QDialogButtonBox QPushButton#secondary {{
        background: {panel};
        color: {text};
        border: 1px solid {line};
        font-weight: 600;
    }}
    QPushButton#secondary:hover, QPushButton#secondaryBtn:hover, QDialogButtonBox QPushButton#secondary:hover {{
        background: {panel_alt};
    }}
    QPushButton#secondary:disabled, QPushButton#secondaryBtn:disabled, QDialogButtonBox QPushButton#secondary:disabled {{
        background: {panel_alt};
        color: {muted};
        border: 1px solid {line};
        font-weight: 400;
    }}
    QPushButton#attachLink {{
        background: {panel};
        border: 1px solid {line};
        border-radius: 8px;
        text-align: left;
        color: {text};
        padding: 4px 10px;
    }}
    QPushButton#attachLink:hover {{
        background: {panel_alt};
    }}
    QPushButton#danger {{
        background: {panel};
        color: {danger};
        border: 1px solid {line};
    }}
    QPushButton#danger:hover {{
        background: {panel_alt};
        border: 1px solid {danger};
    }}
    QToolButton#stepButton {{
        background: {panel};
        border: 1px solid {line};
        border-radius: 6px;
        padding: 0px;
        font-size: 9px;
        color: {text};
    }}
    QToolButton#stepButton:hover {{
        background: {panel_alt};
    }}
    QToolButton#stepButton:pressed {{
        background: {accent_soft};
    }}
    QToolButton#weekdayBtn {{
        border: 1px solid {line};
        border-radius: 14px;
        background: {panel};
        color: {text};
        font-weight: 600;
    }}
    QToolButton#weekdayBtn:checked {{
        background: {accent};
        color: {button_text};
        border: 1px solid {accent};
    }}
    QListWidget#navSidebar {{
        background: {panel};
        border: 1px solid {line};
        border-radius: 10px;
        outline: none;
        padding: 4px;
        font-family: {font_family_css()};
        font-size: 13px;
        font-weight: 600;
    }}
    QListWidget#navSidebar::item {{
        height: 38px;
        min-height: 38px;
        padding-left: 8px;
        font-family: {font_family_css()};
        font-size: 13px;
        font-weight: 600;
        color: {text};
        border-radius: 6px;
    }}
    QListWidget#navSidebar::item:hover {{
        background-color: {panel_alt};
        color: {text};
    }}
    QListWidget#navSidebar::item:selected {{
        background-color: {accent_soft};
        color: {text};
        font-weight: 700;
    }}
    /* ▲▼ 버튼을 숨긴(NoButtons) 날짜·시간 칸: PySide6 6.12 는 테두리·여백 스타일이 있으면 숨긴 버튼이
       칸 너비를 다 차지해 안쪽 입력칸이 1px 로 줄어 시간이 안 보이고 입력도 안 된다. 버튼 너비를 0 으로 둔다. */
    QAbstractSpinBox[buttonSymbols="2"]::up-button, QAbstractSpinBox[buttonSymbols="2"]::down-button {{
        subcontrol-origin: border;
        width: 0px;
        border: none;
    }}
    QComboBox:disabled, QFontComboBox:disabled, QDateEdit:disabled, QTimeEdit:disabled, QSpinBox:disabled {{
        background: {panel_alt};
        color: {muted};
        border: 1px solid {line};
    }}
    QScrollBar:vertical {{
        background: transparent;
        width: 8px;
        margin: 4px 2px 4px 0px;
    }}
    QScrollBar::handle:vertical {{
        background: {line};
        min-height: 24px;
        border-radius: 4px;
    }}
    QScrollBar::handle:vertical:hover {{
        background: {muted};
    }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
        height: 0px;
    }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
        background: transparent;
    }}
    QToolTip {{
        background-color: {tip_bg};
        color: {tip_fg};
        border: 1px solid {tip_border};
        border-radius: 6px;
        padding: 5px 8px;
        font-family: {font_family_css()};
        font-size: 12px;
        font-weight: 500;
    }}
    """
