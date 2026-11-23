from __future__ import annotations

import contextlib
import html
import json
import logging
import os
import re
import shutil
import subprocess
import zipfile
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

from PySide6.QtCore import (
    QEvent,
    QEventLoop,
    QMarginsF,
    QMimeData,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSettings,
    QSize,
    QStandardPaths,
    Qt,
    QThread,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QCursor,
    QDesktopServices,
    QDrag,
    QFont,
    QIcon,
    QImage,
    QKeySequence,
    QPageLayout,
    QPageSize,
    QFontMetrics,
    QPainter,
    QPalette,
    QPdfWriter,
    QPen,
    QPolygonF,
    QShortcut,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QTextTableFormat,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGraphicsOpacityEffect,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QProgressBar,
    QProgressDialog,
    QProxyStyle,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSplitter,
    QStackedWidget,
    QStyle,
    QStyleFactory,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QTabBar,
    QTabWidget,
    QToolTip,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from taskcalendar.fonts import font_family_css, make_ui_font_like, scale_px, ui_font_family
from taskcalendar.paths import asset_path
from taskcalendar.qt_styles import _shade, get_input_int, get_input_text, resolve_palette
from taskcalendar.qt_rhwp_editor import RhwpEditorWidget
from taskcalendar.rich_text_edit import RichTextEdit
from taskcalendar.models import CalendarEntry, EntryType, RecurrenceType
from taskcalendar.storage import EncryptedRepository
from taskcalendar import work_files
from taskcalendar.work_law_dialog import LawReferenceBanner, LawComparisonDialog
from taskcalendar.work_law_tracker import (
    LawReference,
    extract_laws_from_text,
    enrich_laws_online,
    check_for_revisions,
)

logger = logging.getLogger(__name__)


class LawEnrichWorker(QThread):
    """백그라운드에서 국가법령정보센터 조문 상세 및 개정 정보를 비동기로 조회하는 워커 스레드"""

    finished = Signal(int, list)  # (generation, enriched_refs)

    def __init__(self, generation: int, refs: list[LawReference], parent=None):
        super().__init__(parent)
        self.generation = generation
        self.refs = refs
        self._is_aborted = False

    def abort(self) -> None:
        self._is_aborted = True

    def run(self) -> None:
        try:
            if self._is_aborted or not self.refs:
                return
            enriched = enrich_laws_online(self.refs, timeout=3)
            if not self._is_aborted:
                self.finished.emit(self.generation, enriched)
        except Exception as e:
            logger.debug(f"LawEnrichWorker error: {e}")


def get_file_extension_icon(filename: str) -> str:
    """확장자에 따른 직관적인 아이콘 이모지 반환"""
    ext = Path(filename).suffix.lower()
    if ext in (".hwp", ".hwpx"):
        return "📄"
    elif ext in (".xlsx", ".xls", ".csv"):
        return "📊"
    elif ext in (".pdf",):
        return "📕"
    elif ext in (".docx", ".doc", ".txt"):
        return "📝"
    elif ext in (".pptx", ".ppt"):
        return "📑"
    elif ext in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg"):
        return "🖼️"
    elif ext in (".zip", ".rar", ".7z", ".tar", ".gz"):
        return "📦"
    elif ext in (".mp4", ".avi", ".mkv", ".mov"):
        return "🎬"
    elif ext in (".mp3", ".wav", ".m4a"):
        return "🎵"
    elif ext in (".py", ".js", ".html", ".css", ".json", ".xml"):
        return "💻"
    return "📎"


class FloatingToastOverlay(QFrame):
    """업무창 정중앙에 스킨 색상에 맞춰 떴다가 자동으로 페이드아웃되며 사라지는 플로팅 알림창"""

    def __init__(self, parent: QWidget, message: str, palette: dict[str, str], duration_ms: int = 1200) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

        panel = palette.get("panel", "#FFFFFF")
        text = palette.get("text", "#1F2328")
        line = palette.get("line", "#CBD5E0")
        accent = palette.get("accent", "#2563EB")

        self.setStyleSheet(f"""
            QFrame {{
                background-color: {panel};
                border: 1.5px solid {accent};
                border-radius: 18px;
            }}
            QLabel {{
                color: {text};
                font-size: 13px;
                font-weight: 600;
                background: transparent;
                border: none;
            }}
            QLabel#iconLbl {{
                color: {accent};
                font-size: 15px;
                font-weight: bold;
                background: transparent;
                border: none;
            }}
        """)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(18, 9, 20, 9)
        layout.setSpacing(8)

        icon_lbl = QLabel("✓", self)
        icon_lbl.setObjectName("iconLbl")
        layout.addWidget(icon_lbl)

        text_lbl = QLabel(message, self)
        layout.addWidget(text_lbl)

        self.adjustSize()
        self._reposition()

        self._opacity_effect = QGraphicsOpacityEffect(self)
        self.setGraphicsEffect(self._opacity_effect)
        self._opacity_effect.setOpacity(1.0)

        self._anim = QPropertyAnimation(self._opacity_effect, b"opacity")
        self._anim.setDuration(350)
        self._anim.setStartValue(1.0)
        self._anim.setEndValue(0.0)
        self._anim.finished.connect(self.close)

        QTimer.singleShot(duration_ms, self._start_fade_out)

    def _reposition(self) -> None:
        try:
            p = self.parent()
            if p and p.isWidgetType():
                parent_rect = p.rect()
                x = (parent_rect.width() - self.width()) // 2
                y = (parent_rect.height() - self.height()) // 2
                self.move(x, y)
        except Exception:
            pass

    def _start_fade_out(self) -> None:
        try:
            self._anim.start()
        except Exception:
            pass


class CompactCategoryItemDelegate(QStyledItemDelegate):
    """트리 항목(폴더 및 문서)의 텍스트 렌더링 델리게이트 (상단 '업무 분류' 헤더와 100% 동일한 QLabel 렌더링 적용)"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._lbl = QLabel()
        self._lbl.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self._lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
        self._lbl.setContentsMargins(0, 0, 0, 0)

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        return QSize(size.width(), max(size.height(), 24))

    def paint(self, painter, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        view = opt.widget
        is_sel = bool(view and view.selectionModel() and view.selectionModel().isSelected(index))
        is_hover = bool(opt.state & QStyle.State_MouseOver)
        is_parent = not index.parent().isValid()
        text = opt.text or ""

        # 테마 팔레트 색상 조회 (다크 테마 대응)
        wm = view.window() if view else None
        pal = getattr(wm, "palette", {}) if wm else {}
        is_dark = bool(pal.get("bg", "").lower() in ("#0a0c10", "#171b22") or pal.get("text", "").lower() == "#f3f6fb")

        if is_sel:
            color = pal.get("accent", "#38BDF8") if is_dark else pal.get("accent", "#0284C7")
        elif is_hover:
            color = "#F8FAFC" if is_dark else "#0F172A"
        else:
            color = pal.get("text", "#F3F6FB") if is_dark else pal.get("text", "#1F2328")

        self._lbl.setText(text)
        if index.column() == 1:
            # 확장자 열: 우측 정렬 + 작고 연한 글씨
            ext_color = pal.get("muted", "#94A3B8")
            self._lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
            self._lbl.setFont(make_ui_font_like(8.5))
            self._lbl.setStyleSheet(f"color: {ext_color}; border: none; background: transparent;")
        else:
            # 문서 목록 표(행 글꼴 10pt)와 같은 크기로 맞춘다
            self._lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
            self._lbl.setFont(make_ui_font_like(10, bold=is_parent))
            self._lbl.setStyleSheet(f"color: {color}; border: none; background: transparent;")

        r = opt.rect.adjusted(2, 0, -2, 0)
        self._lbl.resize(r.width(), r.height())

        painter.save()
        painter.translate(r.topLeft())
        self._lbl.render(painter, QPoint(0, 0))
        painter.restore()


class CompactCategoryTree(QTreeWidget):
    """왼쪽 인덴트/가지 영역과 텍스트가 일관된 테마 색상으로 자연스럽게 선택되며 내부 정렬 및 외부 파일 드롭을 지원하는 트리 위젯"""

    orderChanged = Signal()
    filesDropped = Signal(list, str, object)  # (file_paths, category_name, category_id)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QTreeWidget.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self._drop_target_item = None
        self._drop_pos = None

    def clear(self):
        self._drop_target_item = None
        self._drop_pos = None
        super().clear()

    def _detach_item(self, item: QTreeWidgetItem) -> QTreeWidgetItem:
        """아이템을 현재 부모 또는 최상위 트리에서 안전하게 분리하여 반환"""
        parent = item.parent()
        if parent:
            parent.takeChild(parent.indexOfChild(item))
        else:
            self.takeTopLevelItem(self.indexOfTopLevelItem(item))
        return item

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            item = self.currentItem()
            if item:
                self.itemDoubleClicked.emit(item, 0)
                event.accept()
                return
        super().keyPressEvent(event)

    def drawBranches(self, painter, rect, index):
        """화살표 영역 제거 (폴더 아이콘 📁/📂 자체로 펼침/접힘 상태 표시)"""
        return

    def drawRow(self, painter, option, index):
        is_sel = bool(self.selectionModel() and self.selectionModel().isSelected(index))
        is_hover = bool(option.state & QStyle.State_MouseOver)
        is_parent = not index.parent().isValid()

        # 폴더 항목인 경우 좌측 가지 영역까지 포함하여 행 전체(x=0~끝)를 동일한 색상으로 칠함
        # 문서(자식) 항목인 경우 들여쓰기를 반영한 영역에 칠함
        if is_sel or is_hover:
            painter.save()
            try:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                painter.setPen(Qt.PenStyle.NoPen)
                wm = self.window()
                pal = getattr(wm, "palette", {}) if wm else {}
                is_dark = bool(pal.get("bg", "").lower() in ("#0a0c10", "#171b22") or pal.get("text", "").lower() == "#f3f6fb")
                if is_dark:
                    bg_color = QColor(pal.get("accent_soft", "#16382b")) if is_sel else QColor(pal.get("panel_alt", "#20252e"))
                else:
                    bg_color = QColor('#E0F2FE') if is_sel else QColor('#F1F5F9')
                painter.setBrush(bg_color)
                if is_parent:
                    row_rect = QRect(0, option.rect.y() + 1, option.rect.width(), option.rect.height() - 2)
                else:
                    vr = self.visualRect(index)
                    row_rect = vr.adjusted(0, 1, -2, -1)
                painter.drawRoundedRect(row_rect, 4, 4)
            finally:
                painter.restore()

        if self.model().hasChildren(index):
            item = self.itemFromIndex(index)
            if item:
                vr = self.visualItemRect(item)
                b_rect = QRect(0, option.rect.y(), vr.left(), option.rect.height())
                self.drawBranches(painter, b_rect, index)

        # 항목별 실제 영역(들여쓰기 반영)으로 텍스트 그리기
        item_option = QStyleOptionViewItem(option)
        item_option.rect = self.visualRect(index)
        self.itemDelegate().paint(painter, item_option, index)

        # 첫 열 외 추가 열(확장자)도 같은 행에 함께 그린다
        for col in range(1, self.model().columnCount()):
            sibling = index.sibling(index.row(), col)
            if not sibling.isValid():
                continue
            col_option = QStyleOptionViewItem(option)
            col_option.rect = self.visualRect(sibling)
            self.itemDelegate().paint(painter, col_option, sibling)

    def paintEvent(self, event):
        super().paintEvent(event)
        if getattr(self, "_drop_target_item", None):
            item = self._drop_target_item
            drop_pos = getattr(self, "_drop_pos", None)
            try:
                rect = self.visualItemRect(item)
            except RuntimeError:
                # 트리 재구성으로 드롭 대상 아이템이 삭제된 경우 안전하게 초기화
                self._drop_target_item = None
                self._drop_pos = None
                return
            if not rect.isValid() or rect.width() <= 0:
                return

            painter = QPainter(self.viewport())
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            try:
                accent_color = QColor("#2563EB")
                accent_fill = QColor(37, 99, 235, 35)

                is_folder = not isinstance(item.data(0, Qt.UserRole), WorkSheetData)
                # 폴더 위로 올렸거나 OnItem인 경우: 대상 폴더 영역 전체에 파란색 포커스 테두리와 은은한 배경 강조
                if drop_pos == QAbstractItemView.DropIndicatorPosition.OnItem or (is_folder and drop_pos is None):
                    target_rect = QRect(2, rect.y() + 1, self.viewport().width() - 4, rect.height() - 2)
                    painter.setPen(QPen(accent_color, 2))
                    painter.setBrush(accent_fill)
                    painter.drawRoundedRect(target_rect, 4, 4)
                elif drop_pos == QAbstractItemView.DropIndicatorPosition.AboveItem:
                    # 상단 삽입 위치 가이드선 (좌측 앵커 점 + 가로선)
                    y = rect.top()
                    x_start = max(4, rect.left())
                    x_end = self.viewport().width() - 6
                    painter.setPen(QPen(accent_color, 2))
                    painter.drawLine(x_start + 4, y, x_end, y)
                    painter.setBrush(accent_color)
                    painter.drawEllipse(QPoint(x_start + 4, y), 3, 3)
                elif drop_pos == QAbstractItemView.DropIndicatorPosition.BelowItem:
                    # 하단 삽입 위치 가이드선 (좌측 앵커 점 + 가로선)
                    y = rect.bottom()
                    x_start = max(4, rect.left())
                    x_end = self.viewport().width() - 6
                    painter.setPen(QPen(accent_color, 2))
                    painter.drawLine(x_start + 4, y, x_end, y)
                    painter.setBrush(accent_color)
                    painter.drawEllipse(QPoint(x_start + 4, y), 3, 3)
            finally:
                painter.end()

    def startDrag(self, supportedActions):
        """내부 트리 이동 시 식별용 마임 전달 및 순수 MoveAction 적용"""
        items = self.selectedItems()
        if not items:
            return
        drag = QDrag(self)
        mime_data = QMimeData()
        mime_data.setData("application/x-taskcalendar-cat-internal", b"1")
        drag.setMimeData(mime_data)
        drag.exec(Qt.DropAction.MoveAction)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() or event.mimeData().hasFormat("application/x-taskcalendar-cat-internal"):
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls() or event.mimeData().hasFormat("application/x-taskcalendar-cat-internal"):
            event.acceptProposedAction()
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            self._drop_target_item = self.itemAt(pos)
            self._drop_pos = self.dropIndicatorPosition()
            self.viewport().update()
        else:
            super().dragMoveEvent(event)

    def dragLeaveEvent(self, event):
        self._drop_target_item = None
        self._drop_pos = None
        self.viewport().update()
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        # 1. 탐색기 등 외부 파일 드롭
        if event.mimeData().hasUrls() and not event.mimeData().hasFormat("application/x-taskcalendar-cat-internal"):
            paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
            if paths:
                pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
                item = self.itemAt(pos)
                target_cat_name = "일반 업무"
                target_cat_id = None
                if item:
                    cat_name = item.data(0, Qt.UserRole + 2)
                    cat_id = item.data(0, Qt.UserRole + 1)
                    if cat_name:
                        target_cat_name = cat_name
                        target_cat_id = cat_id
                    else:
                        parent = item.parent()
                        if parent:
                            target_cat_name = parent.data(0, Qt.UserRole + 2) or parent.text(0)
                            target_cat_id = parent.data(0, Qt.UserRole + 1)
                self.filesDropped.emit(paths, target_cat_name, target_cat_id)
                event.acceptProposedAction()
                return

        # 2. 내부 드래그 이동 (복사가 아닌 순수 이동 수동 처리)
        if not event.mimeData().hasFormat("application/x-taskcalendar-cat-internal"):
            super().dropEvent(event)
            return

        pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
        target_item = self.itemAt(pos)
        moving_items = [it for it in self.selectedItems() if it is not target_item]
        if not moving_items:
            event.acceptProposedAction()
            return

        self.blockSignals(True)
        try:
            drop_pos = self.dropIndicatorPosition()

            for it in moving_items:
                is_sheet = isinstance(it.data(0, Qt.UserRole), WorkSheetData)

                if is_sheet:
                    # ── 이동 대상이 [문서]인 경우 ────────────────────────
                    if target_item:
                        target_is_sheet = isinstance(target_item.data(0, Qt.UserRole), WorkSheetData)
                        if not target_is_sheet:
                            # 폴더 위에 드롭 -> 해당 폴더의 자식으로 맨 끝에 추가
                            self._detach_item(it)
                            target_item.addChild(it)
                            target_item.setExpanded(True)
                        else:
                            # 다른 문서 위에/근처에 드롭 -> 해당 문서의 부모 폴더 내에서 순서 삽입
                            t_parent = target_item.parent()
                            if t_parent:
                                idx = t_parent.indexOfChild(target_item)
                                if drop_pos == QTreeWidget.DropIndicatorPosition.BelowItem:
                                    idx += 1
                                self._detach_item(it)
                                t_parent.insertChild(min(idx, t_parent.childCount()), it)
                                t_parent.setExpanded(True)
                            else:
                                # 부모 없는 문서 방어 -> 첫 번째 폴더로 이동
                                self._detach_item(it)
                                if self.topLevelItemCount() > 0:
                                    self.topLevelItem(0).addChild(it)
                    else:
                        # 빈 공간에 드롭 -> 트리의 마지막 폴더에 추가
                        last_folder = None
                        for i in range(self.topLevelItemCount() - 1, -1, -1):
                            top = self.topLevelItem(i)
                            if not isinstance(top.data(0, Qt.UserRole), WorkSheetData):
                                last_folder = top
                                break
                        target = last_folder or (self.topLevelItem(0) if self.topLevelItemCount() > 0 else None)
                        if target:
                            self._detach_item(it)
                            target.addChild(it)
                            target.setExpanded(True)

                else:
                    # ── 이동 대상이 [폴더(분류)]인 경우 ─────────────────
                    def is_ancestor(ancestor, item):
                        p = item.parent()
                        while p:
                            if p == ancestor:
                                return True
                            p = p.parent()
                        return False

                    # 자기 자신이나 자기 자식으로의 이동은 순환 방지를 위해 무시
                    if target_item and (target_item == it or is_ancestor(it, target_item)):
                        continue

                    if target_item:
                        target_is_sheet = isinstance(target_item.data(0, Qt.UserRole), WorkSheetData)
                        effective_target = target_item.parent() if target_is_sheet else target_item

                        if effective_target and effective_target != it:
                            if drop_pos == QTreeWidget.DropIndicatorPosition.OnItem and not target_is_sheet:
                                # 폴더 위에 드롭 -> 해당 폴더의 하위 폴더로 이동
                                self._detach_item(it)
                                effective_target.addChild(it)
                                effective_target.setExpanded(True)
                            else:
                                # 폴더 위/아래 순서 변경
                                p = effective_target.parent()
                                if p:
                                    idx = p.indexOfChild(effective_target)
                                    if drop_pos == QTreeWidget.DropIndicatorPosition.BelowItem:
                                        idx += 1
                                    self._detach_item(it)
                                    p.insertChild(min(idx, p.childCount()), it)
                                else:
                                    idx = self.indexOfTopLevelItem(effective_target)
                                    if drop_pos == QTreeWidget.DropIndicatorPosition.BelowItem:
                                        idx += 1
                                    self._detach_item(it)
                                    self.insertTopLevelItem(min(idx, self.topLevelItemCount()), it)
                    else:
                        # 빈 공간에 드롭 -> 최상위 폴더 맨 뒤로 이동
                        self._detach_item(it)
                        self.addTopLevelItem(it)

            # 방어적 무결성 검증:
            # 1. 문서(WorkSheetData)가 어떤 아이템을 자식으로 품고 있다면 -> 상위로 분리
            def fix_children(parent_item):
                for i in range(parent_item.childCount() - 1, -1, -1):
                    child = parent_item.child(i)
                    sheet = child.data(0, Qt.UserRole)
                    if isinstance(sheet, WorkSheetData):
                        while child.childCount() > 0:
                            sub = child.takeChild(0)
                            parent_item.addChild(sub)
                    else:
                        fix_children(child)

            # 2. 루트 레벨에 문서가 떠돌고 있다면 -> 인접한 첫 번째 폴더로 흡수
            first_folder = None
            for i in range(self.topLevelItemCount()):
                top = self.topLevelItem(i)
                if not isinstance(top.data(0, Qt.UserRole), WorkSheetData):
                    first_folder = top
                    break

            for i in range(self.topLevelItemCount() - 1, -1, -1):
                top = self.topLevelItem(i)
                sheet = top.data(0, Qt.UserRole)
                if isinstance(sheet, WorkSheetData):
                    self.takeTopLevelItem(i)
                    target = first_folder or (self.topLevelItem(0) if self.topLevelItemCount() > 0 else None)
                    if target:
                        target.addChild(top)
                else:
                    fix_children(top)

            event.acceptProposedAction()
        finally:
            self._drop_target_item = None
            self._drop_pos = None
            self.viewport().update()
            self.blockSignals(False)

        self.orderChanged.emit()


class WorkCategoryTreeContainer(QWidget):
    """트리와 하단 탭을 완벽한 엑셀 시트형 일체감으로 결합하는 복합 컨테이너"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("workCategoryTreeContainer")
        self.setStyleSheet("#workCategoryTreeContainer { background: transparent; border: none; }")
        self.category_tree: QTreeWidget | None = None
        self.cat_tab_scroll: QWidget | None = None

    def resizeEvent(self, event):
        super().resizeEvent(event)
        w = self.width()
        h = self.height()
        tab_h = 24
        if self.category_tree and self.cat_tab_scroll:
            self.category_tree.setGeometry(0, 0, w, max(10, h - tab_h + 1))
            self.cat_tab_scroll.setGeometry(0, max(0, h - tab_h), w, tab_h)
            self.cat_tab_scroll.raise_()


class CompactAttachmentItemDelegate(QStyledItemDelegate):
    """우측 첨부파일 트리 항목(폴더 및 파일)의 텍스트 렌더링 델리게이트"""

    def paint(self, painter, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        view = opt.widget
        is_sel = bool(view and view.selectionModel() and view.selectionModel().isSelected(index))
        item = view.itemFromIndex(index) if view else None
        item_data = item.data(0, Qt.UserRole) if item else {}
        is_folder = isinstance(item_data, dict) and item_data.get("type") == "folder"

        wm = view.window() if view else None
        pal = getattr(wm, "palette", {}) if wm else {}
        is_dark = bool(pal.get("bg", "").lower() in ("#0a0c10", "#171b22") or pal.get("text", "").lower() == "#f3f6fb")

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        if is_sel:
            color = pal.get("accent", "#38BDF8") if is_dark else pal.get("accent", "#0284C7")
        elif opt.state & QStyle.State_MouseOver:
            color = "#F8FAFC" if is_dark else "#0F172A"
        else:
            if is_dark:
                color = pal.get("text", "#F3F6FB") if is_folder else pal.get("muted", "#94A3B8")
            else:
                color = "#1E293B" if is_folder else "#334155"

        painter.setPen(QColor(color))

        font = opt.font
        if is_folder or is_sel:
            font.setBold(True)
        painter.setFont(font)

        text_rect = opt.rect.adjusted(2, 0, -2, 0)
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, opt.text)
        painter.restore()


def make_work_progress_dialog(parent: QWidget | None, title: str, label: str, max_val: int) -> QProgressDialog:
    """작업 관리자 공통 프로그레스 다이얼로그 생성기"""
    dlg = QProgressDialog(label, None, 0, max(1, max_val), parent)
    dlg.setWindowTitle(title)
    dlg.setWindowModality(Qt.WindowModality.WindowModal)
    dlg.setMinimumDuration(0)
    dlg.setValue(0)
    dlg.setAutoClose(True)
    dlg.setAutoReset(True)
    dlg.setFixedSize(380, 100)
    dlg.setStyleSheet("""
        QProgressDialog {
            background-color: #FFFFFF;
            border: 1px solid #CBD5E1;
            border-radius: 8px;
        }
        QLabel {
            font-size: 12px;
            color: #1E293B;
        }
        QProgressBar {
            border: 1px solid #E2E8F0;
            border-radius: 4px;
            text-align: center;
            background-color: #F1F5F9;
            height: 18px;
            font-size: 11px;
            color: #1E293B;
        }
        QProgressBar::chunk {
            background-color: #0284C7;
            border-radius: 3px;
        }
    """)
    dlg.show()
    QApplication.processEvents()
    return dlg


class CompactAttachmentTree(QTreeWidget):
    """
    우측 첨부파일 계층형 트리 위젯:
    - 폴더(📁/📂) 및 파일 계층 구조 지원 (트리 열고닫기)
    - 탐색기 파일/폴더 드래그앤드롭 수신 (특정 폴더 위에 드롭 시 해당 폴더로 쏙)
    - 내부 항목 드래그 이동 (폴더 위 드롭 시 자식으로 이동, 순서 변경)
    - Shift/Ctrl 다중 선택 및 Delete 키 단축키 지원
    """

    orderChanged = Signal()
    filesDropped = Signal(list, str)  # (paths, target_subfolder)
    deletePressed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setHeaderHidden(True)
        self.setRootIsDecorated(False)
        self.setIndentation(16)
        self.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        self.setSelectionBehavior(QTreeWidget.SelectionBehavior.SelectRows)
        self.setItemDelegate(CompactAttachmentItemDelegate(self))
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QTreeWidget.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self._drop_target_item = None
        self._drop_pos = None

    # ------------------------------------------------------------------
    # 내부 유틸: 아이템을 현재 위치에서 분리
    # ------------------------------------------------------------------
    def _detach_item(self, item: "QTreeWidgetItem") -> "QTreeWidgetItem":
        parent = item.parent()
        if parent:
            parent.takeChild(parent.indexOfChild(item))
        else:
            self.takeTopLevelItem(self.indexOfTopLevelItem(item))
        return item

    def drawBranches(self, painter, rect, index):
        """화살표 영역 제거 (폴더 아이콘 자체로 상태 표시 및 좌측 여백 극소화)"""
        return

    def drawRow(self, painter, option, index):
        is_sel = bool(self.selectionModel() and self.selectionModel().isSelected(index))
        is_hover = bool(option.state & QStyle.State_MouseOver)

        if is_sel or is_hover:
            painter.save()
            try:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                painter.setPen(Qt.PenStyle.NoPen)
                wm = self.window()
                pal = getattr(wm, "palette", {}) if wm else {}
                is_dark = bool(pal.get("bg", "").lower() in ("#0a0c10", "#171b22") or pal.get("text", "").lower() == "#f3f6fb")
                if is_dark:
                    bg_color = QColor(pal.get("accent_soft", "#16382b")) if is_sel else QColor(pal.get("panel_alt", "#20252e"))
                else:
                    bg_color = QColor("#E0F2FE") if is_sel else QColor("#F1F5F9")
                painter.setBrush(bg_color)
                row_rect = QRect(0, option.rect.y() + 1, self.viewport().width(), option.rect.height() - 2)
                painter.drawRoundedRect(row_rect, 4, 4)
            finally:
                painter.restore()

        item_option = QStyleOptionViewItem(option)
        # 중요: visualRect(index)를 사용하여 계층별 들여쓰기 좌표를 정확히 반영하여 텍스트 렌더링!
        vr = self.visualRect(index)
        item_option.rect = vr
        self.itemDelegate().paint(painter, item_option, index)

    def paintEvent(self, event):
        super().paintEvent(event)
        if getattr(self, "_drop_target_item", None):
            item = self._drop_target_item
            drop_pos = getattr(self, "_drop_pos", None)
            try:
                rect = self.visualItemRect(item)
            except RuntimeError:
                # 트리 재구성으로 드롭 대상 아이템이 삭제된 경우 안전하게 초기화
                self._drop_target_item = None
                self._drop_pos = None
                return
            if not rect.isValid() or rect.width() <= 0:
                return

            painter = QPainter(self.viewport())
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            try:
                accent_color = QColor("#2563EB")
                accent_fill = QColor(37, 99, 235, 35)

                it_data = item.data(0, Qt.UserRole) or {}
                is_folder = (it_data.get("type") == "folder")

                if drop_pos == QAbstractItemView.DropIndicatorPosition.OnItem or (is_folder and drop_pos is None):
                    target_rect = QRect(2, rect.y() + 1, self.viewport().width() - 4, rect.height() - 2)
                    painter.setPen(QPen(accent_color, 2))
                    painter.setBrush(accent_fill)
                    painter.drawRoundedRect(target_rect, 4, 4)
                elif drop_pos == QAbstractItemView.DropIndicatorPosition.AboveItem:
                    y = rect.top()
                    x_start = max(4, rect.left())
                    x_end = self.viewport().width() - 6
                    painter.setPen(QPen(accent_color, 2))
                    painter.drawLine(x_start + 4, y, x_end, y)
                    painter.setBrush(accent_color)
                    painter.drawEllipse(QPoint(x_start + 4, y), 3, 3)
                elif drop_pos == QAbstractItemView.DropIndicatorPosition.BelowItem:
                    y = rect.bottom()
                    x_start = max(4, rect.left())
                    x_end = self.viewport().width() - 6
                    painter.setPen(QPen(accent_color, 2))
                    painter.drawLine(x_start + 4, y, x_end, y)
                    painter.setBrush(accent_color)
                    painter.drawEllipse(QPoint(x_start + 4, y), 3, 3)
            finally:
                painter.end()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Delete:
            self.deletePressed.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def startDrag(self, supportedActions):
        """
        드래그 시작:
        1. 이미지 파일 등 외부 한글(HWP)로 드래그 시 CF_HDROP(setUrls) 및 setImageData 전달하여 즉시 삽입
        2. 내부 트리 이동 시 식별용 마임 전달
        """
        items = self.selectedItems()
        if not items:
            return
        drag = QDrag(self)
        mime_data = QMimeData()
        urls = []
        has_image = False
        img_path = None
        for it in items:
            data = it.data(0, Qt.UserRole) or {}
            fpath = data.get("path")
            if fpath and os.path.exists(fpath):
                urls.append(QUrl.fromLocalFile(os.path.abspath(fpath)))
                ext = Path(fpath).suffix.lower()
                if ext in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"):
                    has_image = True
                    img_path = fpath

        if urls:
            mime_data.setUrls(urls)
            if has_image and img_path:
                img = QImage(img_path)
                if not img.isNull():
                    mime_data.setImageData(img)

        mime_data.setData("application/x-taskcalendar-att-internal", b"1")
        drag.setMimeData(mime_data)
        drag.exec(Qt.DropAction.CopyAction | Qt.DropAction.MoveAction)

    def dragEnterEvent(self, event):
        super().dragEnterEvent(event)
        if event.mimeData().hasUrls() or event.mimeData().hasFormat("application/x-taskcalendar-att-internal"):
            event.acceptProposedAction()

    def dragMoveEvent(self, event):
        super().dragMoveEvent(event)
        pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
        self._drop_target_item = self.itemAt(pos)
        self._drop_pos = self.dropIndicatorPosition()
        self.viewport().update()
        if event.mimeData().hasUrls() or event.mimeData().hasFormat("application/x-taskcalendar-att-internal"):
            event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        self._drop_target_item = None
        self._drop_pos = None
        self.viewport().update()
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
        target_item = self.itemAt(pos)

        # ── 1. 외부 파일 드롭 (탐색기 등) ──────────────────────────────────
        if event.mimeData().hasUrls() and not event.mimeData().hasFormat("application/x-taskcalendar-att-internal"):
            paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
            if paths:
                target_subfolder = ""
                if target_item:
                    d = target_item.data(0, Qt.UserRole) or {}
                    if d.get("type") == "folder":
                        target_subfolder = d.get("folder_path", "")
                    else:
                        parent = target_item.parent()
                        if parent:
                            target_subfolder = (parent.data(0, Qt.UserRole) or {}).get("folder_path", "")
                self.filesDropped.emit(paths, target_subfolder)
                event.acceptProposedAction()
            return

        # ── 2. 내부 드래그 이동 (수동 처리) ────────────────────────────────
        if not event.mimeData().hasFormat("application/x-taskcalendar-att-internal"):
            super().dropEvent(event)
            return

        moving_items = [it for it in self.selectedItems() if it is not target_item]
        if not moving_items:
            event.acceptProposedAction()
            return

        self.blockSignals(True)
        try:
            # 타겟 정보 확인
            target_is_folder = False
            if target_item:
                t_data = target_item.data(0, Qt.UserRole) or {}
                target_is_folder = (t_data.get("type") == "folder")

            # ── 케이스 A: 폴더 아이템에 드롭한 경우 -> 무조건 해당 폴더의 자식으로 삽입!
            if target_item and target_is_folder:
                for it in moving_items:
                    it_data = it.data(0, Qt.UserRole) or {}
                    # 파일만 폴더 안으로 이동 (폴더 간 중첩은 방지)
                    if it_data.get("type") != "folder":
                        self._detach_item(it)
                        target_item.addChild(it)
                target_item.setExpanded(True)

            # ── 케이스 B: 폴더 안의 특정 파일 위에/근처에 드롭한 경우 -> 그 부모 폴더의 자식으로 삽입!
            elif target_item and target_item.parent():
                t_parent = target_item.parent()
                idx = t_parent.indexOfChild(target_item)
                drop_pos = self.dropIndicatorPosition()
                if drop_pos == QTreeWidget.DropIndicatorPosition.BelowItem:
                    idx += 1
                for i, it in enumerate(moving_items):
                    it_data = it.data(0, Qt.UserRole) or {}
                    if it_data.get("type") != "folder":
                        self._detach_item(it)
                        t_parent.insertChild(min(idx + i, t_parent.childCount()), it)
                t_parent.setExpanded(True)

            # ── 케이스 C: 최상위 파일 위에 드롭한 경우 -> 최상위에서 순서 변경
            elif target_item and not target_item.parent():
                idx = self.indexOfTopLevelItem(target_item)
                drop_pos = self.dropIndicatorPosition()
                if drop_pos == QTreeWidget.DropIndicatorPosition.BelowItem:
                    idx += 1
                for i, it in enumerate(moving_items):
                    self._detach_item(it)
                    self.insertTopLevelItem(min(idx + i, self.topLevelItemCount()), it)

            # ── 케이스 D: 빈 공간에 드롭 -> 최상위 루트로 분리
            else:
                for it in moving_items:
                    self._detach_item(it)
                    self.addTopLevelItem(it)

            # 모든 폴더 펼침 유지
            self.expandAll()

        finally:
            self._drop_target_item = None
            self._drop_pos = None
            self.blockSignals(False)

        self.viewport().update()
        self.update()
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, self.orderChanged.emit)
        event.acceptProposedAction()




def extract_document_content(file_path: Path | str) -> tuple[str, bytes | None]:
    """
    다양한 문서 포맷(HWP, HWPX, PDF, DOCX, TXT, MD, CSV, JSON 등)에서 본문 텍스트 또는 바이너리 추출
    반환: (text_content, hwpx_or_hwp_binary_bytes)
    """
    path = Path(file_path)
    if not path.exists():
        return "", None

    ext = path.suffix.lower()

    # 1. HWP / HWPX (rhwp-studio WebAssembly 엔진에서 무손실 직접 로드)
    if ext in (".hwpx", ".hwp"):
        try:
            raw_bytes = path.read_bytes()
            extracted_text = ""
            if ext == ".hwpx":
                try:
                    import zipfile
                    import re
                    import html as _html
                    with zipfile.ZipFile(path, "r") as z:
                        for name in z.namelist():
                            if name.startswith("Contents/section") and name.endswith(".xml"):
                                xml_data = z.read(name).decode("utf-8", errors="ignore")
                                text_nodes = re.findall(r"<(?:[^:>]+:)?t(?:\s[^>]*)?>(.*?)</(?:[^:>]+:)?t>", xml_data)
                                if text_nodes:
                                    cleaned = [_html.unescape(re.sub(r"<[^>]+>", "", t)).strip() for t in text_nodes]
                                    extracted_text += "\n".join(c for c in cleaned if c) + "\n"
                except Exception:
                    pass
            return extracted_text.strip(), raw_bytes
        except Exception as e:
            logger.warning(f"Failed to read HWP/HWPX file {path}: {e}")
            return "", None

    # 2. PDF 문서 (pypdf 활용)
    if ext == ".pdf":
        try:
            import pypdf
            reader = pypdf.PdfReader(str(path))
            pages_text = []
            for p in reader.pages:
                t = p.extract_text()
                if t:
                    pages_text.append(t.strip())
            return "\n\n".join(pages_text), None
        except Exception as e:
            logger.warning(f"Failed to extract PDF text from {path}: {e}")
            return "", None

    # 3. DOCX 워드 문서 (표준 zipfile 및 안전한 텍스트 추출)
    if ext == ".docx":
        try:
            import zipfile
            import re
            with zipfile.ZipFile(path, "r") as z:
                xml_content = z.read("word/document.xml").decode("utf-8", errors="ignore")
                paras = []
                p_matches = re.findall(r"<w:p[ >](.*?)</w:p>", xml_content, flags=re.DOTALL)
                for p_body in p_matches:
                    t_nodes = re.findall(r"<w:t[^>]*>(.*?)</w:t>", p_body)
                    p_text = "".join(t_nodes).strip()
                    if p_text:
                        paras.append(p_text)
                return "\n".join(paras), None
        except Exception as e:
            logger.warning(f"Failed to extract DOCX text from {path}: {e}")
            return "", None

    # 4. 일반 텍스트 및 코드/데이터 파일 (.txt, .md, .csv, .json, .log, .py, .xml, .html 등)
    if ext in (".html", ".htm"):
        # 단일 번들 웹앱(수 MB 이상)인 경우 raw script/css/base64가 텍스트에 포함되지 않도록 정제
        file_size = path.stat().st_size
        if file_size > 500 * 1024: # 500KB 초과 대용량 HTML은 웹 애플리케이션으로 간주
            return (
                f"[웹 애플리케이션 / 대용량 HTML 파일: {path.name} ({file_size // 1024} KB)]\n"
                f"본 파일은 대용량 웹 번들 파일로, 원본은 첨부파일 보관함에 안전하게 유지됩니다.",
                None,
            )
        try:
            from bs4 import BeautifulSoup
            for enc in ("utf-8-sig", "utf-8", "cp949", "euc-kr"):
                try:
                    raw_html = path.read_text(encoding=enc)
                    soup = BeautifulSoup(raw_html, "html.parser")
                    for s in soup(["script", "style", "svg", "noscript"]):
                        s.decompose()
                    clean_text = soup.get_text(separator="\n", strip=True)
                    return clean_text[:50000], None
                except UnicodeDecodeError:
                    continue
        except Exception:
            pass

    encodings = ("utf-8-sig", "utf-8", "cp949", "euc-kr", "utf-16")
    for enc in encodings:
        try:
            text = path.read_text(encoding=enc)
            # 최대 100KB까지만 텍스트로 로드 (초대용량 덤프/로그 방어)
            if len(text) > 100 * 1024:
                text = text[:100 * 1024] + f"\n... [대용량 텍스트 파일: {len(text) // 1024}KB 중 100KB 미리보기 표시]"
            return text, None
        except UnicodeDecodeError:
            continue
        except Exception as e:
            logger.warning(f"Failed to read text file {path} with {enc}: {e}")
            break

    return "", None


def check_document_drm(file_path: Path | str, raw_bytes: bytes | None = None) -> tuple[bool, str]:
    """
    한글(HWP, HWPX) 및 주요 문서 파일이 DRM(Fasoo, SoftCamp, MarkAny 등)으로 암호화되어 있는지 감지.
    반환: (is_drm, drm_vendor_or_reason)
    """
    path = Path(file_path)
    if not path.exists():
        return False, ""

    if raw_bytes is None:
        try:
            with open(path, "rb") as f:
                raw_bytes = f.read(4096)
        except Exception as e:
            return False, f"파일 읽기 오류: {e}"

    if not raw_bytes or len(raw_bytes) < 8:
        return False, ""

    header_sample = raw_bytes[:1024]
    header_lower = header_sample.lower()

    # 명시적 DRM 시그니처 검사 (국내 주요 공공기관 및 대기업 DRM)
    if b"fs_packet" in header_lower or b"fsdn" in header_lower or b"fasoo" in header_lower:
        return True, "Fasoo DRM (파수 엔터프라이즈 문서보안)"
    if b"scdoc" in header_lower or b"scpkg" in header_lower or b"documentsafer" in header_lower or b"softcamp" in header_lower:
        return True, "SoftCamp Document Safer (소프트캠프 문서보안)"
    if b"markany" in header_lower or b"made" in header_lower or b"drm" in header_lower[:64]:
        return True, "MarkAny DRM (마크애니 문서보안)"

    ext = path.suffix.lower()
    if ext == ".hwpx":
        if not raw_bytes.startswith(b"PK\x03\x04"):
            return True, "사내 문서보안 솔루션 (DRM 암호화 파일)"
    elif ext == ".hwp":
        OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
        if not raw_bytes.startswith(OLE_MAGIC) and not raw_bytes.startswith(b"HWP Document File"):
            return True, "사내 문서보안 솔루션 (DRM 암호화 파일)"
    elif ext in (".docx", ".xlsx", ".pptx"):
        if not raw_bytes.startswith(b"PK\x03\x04"):
            return True, "사내 문서보안 솔루션 (DRM 암호화 파일)"
    elif ext == ".pdf":
        if not raw_bytes.startswith(b"%PDF"):
            return True, "사내 문서보안 솔루션 (DRM 암호화 파일)"

    return False, ""


def try_extract_via_hwp_com(file_path: Path | str, timeout_sec: float = 7.0) -> tuple[str, bytes | None]:
    """
    PC에 설치된 한글 프로그램(Hwp.exe)의 OLE Automation(COM)을 통해
    DRM 파일의 텍스트 또는 HWPX 변환 바이트 추출 시도 (최대 timeout_sec 초 대기).
    한글 프로그램은 DRM 화이트리스트에 등록되어 있으므로 정상 복호화 가능.
    보안 차단이나 응답 대기 시 프리징을 방지하기 위해 별도 스레드에서 타임아웃 실행.
    """
    import threading
    result = ["", None]

    def _worker():
        try:
            import win32com.client
            import pythoncom
            pythoncom.CoInitialize()
            try:
                try:
                    hwp = win32com.client.Dispatch("HWPFrame.HwpObject")
                except Exception:
                    return

                try:
                    # 메시지 박스 무인 모드 (대화상자 팝업 억제)
                    if hasattr(hwp, "SetMessageBoxMode"):
                        hwp.SetMessageBoxMode(0x00010000)
                    # 보안 승인 모듈 등록 시도
                    hwp.RegisterModule("FilePathCheckDLL", "FilePathCheckerModule")
                except Exception:
                    pass

                try:
                    if hasattr(hwp, "XHwpWindows") and hwp.XHwpWindows.Count > 0:
                        hwp.XHwpWindows.Item(0).Visible = False

                    opened = hwp.Open(str(Path(file_path).resolve()), "HWP", "forceopen:true")
                    if not opened:
                        hwp.Quit()
                        return

                    text = hwp.GetTextFile("TEXT", "")

                    hwpx_bytes = None
                    try:
                        import tempfile
                        with tempfile.NamedTemporaryFile(suffix=".hwpx", delete=False) as tmp:
                            tmp_hwpx = tmp.name
                        hwp.SaveAs(tmp_hwpx, "HWPX")
                        tmp_p = Path(tmp_hwpx)
                        if tmp_p.exists() and tmp_p.stat().st_size > 0:
                            is_re_drm, _ = check_document_drm(tmp_p)
                            if not is_re_drm:
                                hwpx_bytes = tmp_p.read_bytes()
                        try:
                            tmp_p.unlink(missing_ok=True)
                        except Exception:
                            pass
                    except Exception:
                        pass

                    hwp.Clear(1)
                    hwp.Quit()
                    result[0] = (text or "").strip()
                    result[1] = hwpx_bytes
                except Exception as e:
                    logger.warning(f"Error during Hwp COM extraction: {e}")
                    try:
                        hwp.Quit()
                    except Exception:
                        pass
            finally:
                pythoncom.CoUninitialize()
        except Exception as e:
            logger.warning(f"win32com dispatch failed: {e}")

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    t.join(timeout=timeout_sec)
    return result[0], result[1]


class WorkDrmWarningDialog(QDialog):
    """DRM 암호화 문서 감지 시 사용자에게 사유와 해결 방법을 안내하고 선택지를 제공하는 모달 다이얼로그"""

    def __init__(self, parent=None, file_path: Path | str = "", drm_vendor: str = "", palette: dict | None = None):
        super().__init__(parent)
        self.p = Path(file_path)
        self.drm_vendor = drm_vendor or "사내 문서보안(DRM)"
        self.action = "cancel"
        pal = palette or {}

        self.setWindowTitle("보안(DRM) 암호화 문서 안내")
        self.setFixedWidth(530)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(12)

        # 상단 헤더
        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(12)
        icon_lbl = QLabel("🔒")
        icon_lbl.setStyleSheet("font-size: 28px;")
        hdr_row.addWidget(icon_lbl)

        hdr_v = QVBoxLayout()
        hdr_v.setSpacing(3)
        t_lbl = QLabel("사내 보안(DRM) 암호화 문서 감지")
        t_lbl.setStyleSheet(f"font-size: 15px; font-weight: bold; color: {pal.get('text', '#1F2328')};")
        s_lbl = QLabel("선택하신 문서는 보안 솔루션으로 암호화되어 있어 직접 변환할 수 없습니다.")
        s_lbl.setStyleSheet(f"font-size: 12px; color: {pal.get('muted', '#656D76')};")
        hdr_v.addWidget(t_lbl)
        hdr_v.addWidget(s_lbl)
        hdr_row.addLayout(hdr_v)
        layout.addLayout(hdr_row)

        # 파일 정보 카드
        try:
            sz = self.p.stat().st_size
            sz_str = f"{sz / 1024 / 1024:.2f} MB" if sz >= 1024 * 1024 else f"{sz / 1024:.1f} KB"
        except Exception:
            sz_str = "알 수 없음"

        info_box = QFrame()
        info_box.setStyleSheet(f"""
            QFrame {{
                background-color: {pal.get('panel_alt', '#F8FAFC')};
                border: 1px solid {pal.get('line', '#E2E8F0')};
                border-radius: 6px;
            }}
        """)
        info_layout = QVBoxLayout(info_box)
        info_layout.setContentsMargins(12, 10, 12, 10)
        info_layout.setSpacing(4)
        f_lbl = QLabel(f"• <b>대상 파일:</b> {self.p.name} ({sz_str})")
        d_lbl = QLabel(f"• <b>감지된 보안 솔루션:</b> {self.drm_vendor}")
        for lbl in (f_lbl, d_lbl):
            lbl.setStyleSheet(f"font-size: 11px; color: {pal.get('text', '#1F2328')};")
            lbl.setWordWrap(True)
            info_layout.addWidget(lbl)
        layout.addWidget(info_box)

        # 상세 사유 및 가이드 카드
        guide_box = QFrame()
        guide_box.setStyleSheet("""
            QFrame {{
                background-color: #FFFBEB;
                border: 1px solid #FDE68A;
                border-radius: 6px;
            }}
        """)
        guide_layout = QVBoxLayout(guide_box)
        guide_layout.setContentsMargins(12, 10, 12, 10)
        guide_layout.setSpacing(6)

        g_title = QLabel("💡 한글 프로그램에서는 열리는데 왜 바로업무에서는 안 열리나요?")
        g_title.setStyleSheet("font-size: 12px; font-weight: bold; color: #92400E;")
        guide_layout.addWidget(g_title)

        g_desc = QLabel(
            "사내 DRM(Fasoo, SoftCamp 등)은 보안 정책상 오직 공인된 <b>한글(Hwp.exe) 정품 프로그램</b>에만 실시간 복호화 권한을 부여합니다.<br>"
            "따라서 외부 프로그램이나 웹 에디터가 파일을 직접 읽으면 암호문으로만 확인됩니다."
        )
        g_desc.setTextFormat(Qt.TextFormat.RichText)
        g_desc.setStyleSheet("font-size: 11px; color: #78350F; line-height: 1.4;")
        g_desc.setWordWrap(True)
        guide_layout.addWidget(g_desc)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("color: #FDE68A; margin: 2px 0;")
        guide_layout.addWidget(sep)

        sol_title = QLabel("📌 권장 등록 방법 (가장 빠르고 간편한 방법):")
        sol_title.setStyleSheet("font-size: 11px; font-weight: bold; color: #92400E;")
        guide_layout.addWidget(sol_title)

        sol_desc = QLabel(
            "1. <b>한글 프로그램</b>에서 해당 문서를 엽니다.<br>"
            "2. 본문 전체 선택(<b>Ctrl + A</b>) ➔ 복사(<b>Ctrl + C</b>)합니다.<br>"
            "3. 바로업무 업무 편집기에 붙여넣기(<b>Ctrl + V</b>)하시면 표와 서식이 그대로 즉시 등록됩니다!<br>"
            "<span style='color: #B45309;'>(또는 사내 결재 시스템에서 '보안 해제(반출)' 승인 후 등록해 주세요.)</span>"
        )
        sol_desc.setTextFormat(Qt.TextFormat.RichText)
        sol_desc.setStyleSheet("font-size: 11px; color: #78350F; line-height: 1.4;")
        sol_desc.setWordWrap(True)
        guide_layout.addWidget(sol_desc)

        layout.addWidget(guide_box)

        # 하단 액션 버튼
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self.btn_attach = QPushButton("📁 원본 첨부파일로 보관하고 업무 등록")
        self.btn_attach.setFixedHeight(34)
        self.btn_attach.setToolTip("본문 변환 대신 원본 암호화 파일을 첨부파일 목록에 보관합니다. (더블클릭 시 한글 프로그램으로 열람 가능)")
        self.btn_attach.clicked.connect(self._on_attach_only)
        btn_row.addWidget(self.btn_attach)

        btn_row.addStretch(1)

        self.btn_cancel = QPushButton("취소")
        self.btn_cancel.setFixedHeight(34)
        self.btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(self.btn_cancel)

        layout.addLayout(btn_row)

    def _on_attach_only(self):
        self.action = "attach_only"
        self.accept()


class WorkDocumentImportDialog(QDialog):
    """외부 문서 파일 드래그앤드롭 또는 탐색기 우클릭 등록 시 표시되는 확인 및 분류 선택 모달 (AI 자동분류기 포함)"""

    def __init__(
        self,
        parent=None,
        file_path: str | Path = "",
        categories: list[str] = None,
        default_category: str = "",
        palette: dict | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("업무 등록 (파일 드래그 앤 드롭)")
        self.setFixedWidth(530)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)

        self.path = Path(file_path)
        self.categories = [c for c in (categories or []) if c.strip()]
        if not self.categories:
            self.categories = ["일반 업무"]
        self.default_category = default_category if default_category in self.categories else self.categories[0]
        self._ai_worker = None
        self._palette = palette or resolve_palette(False)

        pal = self._palette
        bg = pal.get("bg", "#F8FAFC")
        panel = pal.get("panel", "#FFFFFF")
        text = pal.get("text", "#1E293B")
        text_muted = pal.get("text_muted", "#64748B")
        line = pal.get("line", "#E2E8F0")
        accent = pal.get("accent", "#0284C7")

        self.setStyleSheet(f"background-color: {bg}; color: {text}; font-family: {ui_font_family()};")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)

        # 상단 안내 카드 (파일명과 전체 경로 표시)
        header_frame = QFrame()
        header_frame.setStyleSheet(f"background-color: {panel}; border: 1px solid {line}; border-radius: 6px;")
        info_layout = QVBoxLayout(header_frame)
        info_layout.setContentsMargins(14, 12, 14, 12)
        info_layout.setSpacing(6)

        name_lbl = QLabel(self.path.name)
        name_lbl.setStyleSheet(f"font-size: 13px; font-weight: bold; color: {text}; border: none;")
        name_lbl.setWordWrap(True)
        name_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        info_layout.addWidget(name_lbl)

        full_path_str = str(self.path.resolve() if self.path.exists() else self.path)
        try:
            sz = self.path.stat().st_size
            sz_str = f"{sz / 1024 / 1024:.2f} MB" if sz >= 1024 * 1024 else f"{sz / 1024:.1f} KB"
            is_large = sz >= 5 * 1024 * 1024
        except Exception:
            sz_str = ""
            is_large = False

        meta_info = f"크기: {sz_str}  |  위치: {full_path_str}" if sz_str else full_path_str
        path_lbl = QLabel(meta_info)
        path_lbl.setStyleSheet(f"font-size: 11px; color: {text_muted}; border: none; line-height: 1.4;")
        path_lbl.setWordWrap(True)
        path_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        info_layout.addWidget(path_lbl)

        if is_large:
            large_hint = QLabel("⚡ 5MB 이상의 대용량 문서입니다. 등록 진행 시 단계별 진행 안내 창이 표시됩니다.")
            large_hint.setStyleSheet("font-size: 11px; color: #D97706; font-weight: 500; border: none;")
            info_layout.addWidget(large_hint)

        layout.addWidget(header_frame)

        form_frame = QFrame()
        form_frame.setStyleSheet(f"background-color: {panel}; border: 1px solid {line}; border-radius: 6px;")
        f_layout = QVBoxLayout(form_frame)
        f_layout.setContentsMargins(14, 14, 14, 14)
        f_layout.setSpacing(10)

        # 업무 분류 헤더 + AI 자동분류 버튼
        cat_top_row = QHBoxLayout()
        cat_top_row.setSpacing(6)
        cat_lbl = QLabel("업무 분류:")
        cat_lbl.setStyleSheet(f"font-size: 12px; font-weight: bold; color: {text}; border: none;")
        cat_top_row.addWidget(cat_lbl)
        cat_top_row.addStretch(1)

        self.btn_ai_classify = QPushButton("AI 자동분류 추천")
        self.btn_ai_classify.setFixedHeight(26)
        self.btn_ai_classify.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_ai_classify.setStyleSheet(f"""
            QPushButton {{
                background-color: {accent};
                color: #FFFFFF;
                border: none;
                border-radius: 4px;
                padding: 2px 12px;
                font-size: 11.5px;
                font-weight: bold;
            }}
            QPushButton:hover {{
                opacity: 0.9;
            }}
            QPushButton:disabled {{
                background-color: #CBD5E1;
                color: #94A3B8;
            }}
        """)
        self.btn_ai_classify.clicked.connect(self._on_ai_auto_classify_clicked)
        cat_top_row.addWidget(self.btn_ai_classify)
        f_layout.addLayout(cat_top_row)

        self.cat_combo = QComboBox()
        self.cat_combo.addItems(self.categories)
        self.cat_combo.setCurrentText(self.default_category)
        self.cat_combo.setFixedHeight(30)
        self.cat_combo.setStyleSheet(f"""
            QComboBox {{
                border: 1px solid {line};
                border-radius: 4px;
                padding: 4px 8px;
                background-color: {panel};
                font-size: 12px;
            }}
        """)
        f_layout.addWidget(self.cat_combo)

        # AI 분류 추천 결과 라벨 (결과 도출 시에만 표시)
        self.lbl_ai_result = QLabel("")
        self.lbl_ai_result.setWordWrap(True)
        self.lbl_ai_result.setVisible(False)
        self.lbl_ai_result.setStyleSheet(f"font-size: 11.5px; font-weight: bold; color: {accent}; border: none; padding: 2px 2px;")
        f_layout.addWidget(self.lbl_ai_result)

        title_lbl = QLabel("업무 제목:")
        title_lbl.setStyleSheet(f"font-size: 12px; font-weight: bold; color: {text}; border: none;")
        f_layout.addWidget(title_lbl)

        self.title_input = QLineEdit()
        self.title_input.setText(self.path.stem)
        self.title_input.setFixedHeight(30)
        self.title_input.setStyleSheet(f"""
            QLineEdit {{
                border: 1px solid {line};
                border-radius: 4px;
                padding: 4px 8px;
                background-color: {panel};
                font-size: 12px;
            }}
            QLineEdit:focus {{
                border: 1.5px solid {accent};
            }}
        """)
        f_layout.addWidget(self.title_input)

        self.check_copy = QCheckBox("원본 파일을 업무 첨부파일로도 함께 보관 (권장)")
        self.check_copy.setChecked(True)
        self.check_copy.setStyleSheet(f"font-size: 12px; color: {text}; border: none; margin-top: 4px;")
        f_layout.addWidget(self.check_copy)

        layout.addWidget(form_frame)

        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(8)
        btn_layout.addStretch(1)

        btn_cancel = QPushButton("취소")
        btn_cancel.setFixedHeight(32)
        btn_cancel.setFixedWidth(80)
        btn_cancel.setStyleSheet(f"""
            QPushButton {{
                border: 1px solid {line};
                border-radius: 4px;
                background-color: {panel};
                color: {text};
                font-size: 12px;
            }}
            QPushButton:hover {{
                background-color: #F1F5F9;
            }}
        """)
        btn_cancel.clicked.connect(self.reject)
        btn_layout.addWidget(btn_cancel)

        btn_ok = QPushButton("업무로 등록")
        btn_ok.setFixedHeight(32)
        btn_ok.setFixedWidth(100)
        btn_ok.setStyleSheet(f"""
            QPushButton {{
                border: none;
                border-radius: 4px;
                background-color: {accent};
                color: #FFFFFF;
                font-size: 12px;
                font-weight: bold;
            }}
            QPushButton:hover {{
                background-color: #0274AD;
            }}
        """)
        btn_ok.clicked.connect(self.accept)
        btn_layout.addWidget(btn_ok)

        layout.addLayout(btn_layout)
        self._refresh_ai_status_ui()

    def _refresh_ai_status_ui(self) -> None:
        from taskcalendar.work_smart_tools import get_ai_connection_status
        st = get_ai_connection_status()
        connected = st.get("connected", False)

        if not connected:
            self.btn_ai_classify.setEnabled(False)
            self.btn_ai_classify.setToolTip("AI가 연결되어 있을 때만 사용 가능합니다. 환경설정에서 AI를 연결해 주세요.")
        else:
            self.btn_ai_classify.setEnabled(True)
            self.btn_ai_classify.setToolTip("업무명과 파일 내용을 분석하여 어떤 분류에 들어가면 좋을지 AI가 추천합니다.")

    def _extract_quick_snippet(self) -> str:
        """파일에서 분류 판단용 앞부분 텍스트 스니펫을 빠르게 추출 (최대 500자)"""
        try:
            if not self.path.exists() or self.path.stat().st_size > 8 * 1024 * 1024:
                return ""
            ext = self.path.suffix.lower()
            if ext in (".txt", ".md", ".csv", ".json"):
                return self.path.read_text(encoding="utf-8", errors="ignore")[:500]
            if ext == ".hwpx":
                import zipfile
                import defusedxml.ElementTree as ET
                with zipfile.ZipFile(self.path, "r") as zf:
                    for name in sorted(zf.namelist()):
                        if name.startswith("Contents/section") and name.endswith(".xml"):
                            xml_bytes = zf.read(name)
                            root = ET.fromstring(xml_bytes)
                            texts = [t.strip() for t in root.itertext() if t and t.strip()]
                            return " ".join(texts)[:500]
        except Exception:
            pass
        return ""

    def _on_ai_auto_classify_clicked(self) -> None:
        from taskcalendar.ai_assistant import AIConfigManager, AIChatWorker
        from taskcalendar.work_smart_tools import (
            get_ai_connection_status,
            build_auto_classify_messages,
            parse_auto_classify_response,
            classify_folder_files_heuristic,
        )

        st = get_ai_connection_status()
        if not st.get("connected"):
            QMessageBox.information(
                self,
                "AI 연결 필요",
                "AI 자동분류기는 AI가 연결되어 있을 때만 사용할 수 있습니다.\n환경설정에서 AI를 먼저 연결해 주세요.",
            )
            return

        if self._ai_worker and self._ai_worker.isRunning():
            return

        def _apply_category(rec_cat: str, reason: str, prefix: str = "• AI 추천 분류") -> None:
            rec_cat = (rec_cat or "").strip()
            reason = (reason or "").strip()
            if rec_cat:
                idx = self.cat_combo.findText(rec_cat)
                if idx < 0:
                    self.cat_combo.addItem(rec_cat)
                    idx = self.cat_combo.findText(rec_cat)
                if idx >= 0:
                    self.cat_combo.setCurrentIndex(idx)
                self.lbl_ai_result.setText(f"{prefix}: [{rec_cat}] — {reason}")
            else:
                self.lbl_ai_result.setText(f"• 추천 결과: {reason}")

        def _fallback_local(err_msg: str = "") -> None:
            try:
                res_map = classify_folder_files_heuristic(
                    self.path.parent, [self.path], self.categories
                )
                info = res_map.get(str(self.path)) or {}
                rec_cat = info.get("category", "일반 업무")
                reason = info.get("reason", "문서 제목 및 키워드 분석")
                _apply_category(rec_cat, reason, prefix="• 자동 추천 분류")
            except Exception:
                self.lbl_ai_result.setText(f"• 자동분류 실패: {err_msg}")

        try:
            cfg = {**AIConfigManager.load(force_reload=True), "stream": False, "timeout_sec": 20}
            title_str = self.title_input.text().strip() or self.path.stem
            snippet = self._extract_quick_snippet()
            messages = build_auto_classify_messages(
                file_name=self.path.name,
                title=title_str,
                content_snippet=snippet,
                categories=self.categories,
            )

            self._ai_worker = AIChatWorker(messages, cfg, self)

            def _on_finished(full_text: str):
                self.btn_ai_classify.setEnabled(True)
                self.btn_ai_classify.setText("AI 자동분류 추천")
                parsed = parse_auto_classify_response(full_text, self.categories)
                if isinstance(parsed, tuple):
                    rec_cat, reason = parsed
                else:
                    rec_cat = (parsed.get("category") or "").strip()
                    reason = (parsed.get("reason") or "").strip()
                _apply_category(rec_cat, reason)

            def _on_error(err_msg: str):
                self.btn_ai_classify.setEnabled(True)
                self.btn_ai_classify.setText("AI 자동분류 추천")
                _fallback_local(err_msg)

            self._ai_worker.finished_ok.connect(_on_finished)
            self._ai_worker.error_occurred.connect(_on_error)

            self.btn_ai_classify.setEnabled(False)
            self.btn_ai_classify.setText("분류 분석 중...")
            self.lbl_ai_result.setVisible(True)
            self.lbl_ai_result.setText("• 업무명 및 내용을 바탕으로 적합한 업무 분류를 분석하고 있습니다...")
            self._ai_worker.start()
        except Exception as e:
            self.btn_ai_classify.setEnabled(True)
            self.btn_ai_classify.setText("AI 자동분류 추천")
            self.lbl_ai_result.setVisible(True)
            _fallback_local(str(e))

    def get_result(self) -> dict:
        return {
            "category": self.cat_combo.currentText().strip() or "일반 업무",
            "title": self.title_input.text().strip() or self.path.stem,
            "copy_attachment": self.check_copy.isChecked(),
        }


class WorkAttachmentChooserDialog(QDialog):
    """외부 파일을 기존 업무에 첨부파일로 연결할 때 업무를 선택하는 모달"""

    def __init__(
        self,
        parent=None,
        file_path: str | Path = "",
        sheets: list[WorkSheetData] = None,
        categories: list[str] = None,
        palette: dict | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("업무 첨부파일 등록")
        self.setFixedWidth(500)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)

        self.path = Path(file_path)
        self.sheets = sheets or []
        self.categories = categories or []
        pal = palette or resolve_palette(False)
        bg = pal.get("bg", "#F8FAFC")
        panel = pal.get("panel", "#FFFFFF")
        text = pal.get("text", "#1E293B")
        text_muted = pal.get("text_muted", "#64748B")
        line = pal.get("line", "#E2E8F0")
        accent = pal.get("accent", "#0284C7")

        self.setStyleSheet(f"background-color: {bg}; color: {text}; font-family: {ui_font_family()};")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)

        # 상단 안내 카드 (이모티콘 없이 전체 폭을 활용하여 파일명과 전체 경로를 시원하게 표시)
        header_frame = QFrame()
        header_frame.setStyleSheet(f"background-color: {panel}; border: 1px solid {line}; border-radius: 6px;")
        info_layout = QVBoxLayout(header_frame)
        info_layout.setContentsMargins(14, 12, 14, 12)
        info_layout.setSpacing(6)

        name_lbl = QLabel(self.path.name)
        name_lbl.setStyleSheet(f"font-size: 13px; font-weight: bold; color: {text}; border: none;")
        name_lbl.setWordWrap(True)
        name_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        info_layout.addWidget(name_lbl)

        full_path_str = str(self.path.resolve() if self.path.exists() else self.path)
        path_lbl = QLabel(full_path_str)
        path_lbl.setStyleSheet(f"font-size: 11px; color: {text_muted}; border: none; line-height: 1.4;")
        path_lbl.setWordWrap(True)
        path_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        info_layout.addWidget(path_lbl)

        layout.addWidget(header_frame)

        prompt_text = "이 폴더를 첨부할 대상 업무를 선택하세요:" if self.path.is_dir() else "이 파일을 첨부할 대상 업무를 선택하세요:"
        desc_lbl = QLabel(prompt_text)
        desc_lbl.setStyleSheet(f"font-size: 12px; font-weight: bold; color: {text}; border: none;")
        layout.addWidget(desc_lbl)

        self.sheet_combo = QComboBox()
        self.sheet_combo.setFixedHeight(32)
        self.sheet_combo.setStyleSheet(f"""
            QComboBox {{
                border: 1px solid {line};
                border-radius: 4px;
                padding: 4px 8px;
                background-color: {panel};
                font-size: 12px;
            }}
        """)

        # 분류(카테고리) 순서 및 가나다 순으로 완벽하게 정렬하여 표시
        cat_order = {c: i for i, c in enumerate(self.categories)}
        sorted_sheets = sorted(
            self.sheets,
            key=lambda s: (
                cat_order.get(s.category, 9999),
                str(s.category or ""),
                str(s.title or ""),
            )
        )
        for s in sorted_sheets:
            self.sheet_combo.addItem(f"[{s.category}] {s.title}", userData=s)
        self.sheet_combo.addItem("+ 새 업무 생성하여 첨부...", userData=None)
        layout.addWidget(self.sheet_combo)

        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(8)
        btn_layout.addStretch(1)

        btn_cancel = QPushButton("취소")
        btn_cancel.setFixedHeight(32)
        btn_cancel.setFixedWidth(80)
        btn_cancel.setStyleSheet(f"""
            QPushButton {{
                border: 1px solid {line};
                border-radius: 4px;
                background-color: {panel};
                color: {text};
                font-size: 12px;
            }}
            QPushButton:hover {{
                background-color: #F1F5F9;
            }}
        """)
        btn_cancel.clicked.connect(self.reject)
        btn_layout.addWidget(btn_cancel)

        btn_ok = QPushButton("첨부파일 등록")
        btn_ok.setFixedHeight(32)
        btn_ok.setFixedWidth(110)
        btn_ok.setStyleSheet(f"""
            QPushButton {{
                border: none;
                border-radius: 4px;
                background-color: {accent};
                color: #FFFFFF;
                font-size: 12px;
                font-weight: bold;
            }}
            QPushButton:hover {{
                background-color: #0274AD;
            }}
        """)
        btn_ok.clicked.connect(self.accept)
        btn_layout.addWidget(btn_ok)

        layout.addLayout(btn_layout)

    def get_selected_sheet(self) -> WorkSheetData | None:
        return self.sheet_combo.currentData()


class WorkContextMenuGuideDialog(QDialog):
    """
    업무 관리 처음 진입 시 윈도우 탐색기 우클릭 메뉴 연동 여부를 안내하고 선택받는 모달
    """

    def __init__(self, parent=None, palette: dict | None = None):
        super().__init__(parent)
        self.palette = palette or {}
        self.setWindowTitle("Windows 파일 탐색기 연동 안내")
        self.setFixedSize(490, 310)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self._init_ui()

    def _init_ui(self) -> None:
        bg = self.palette.get("bg", "#F8FAFC")
        panel = self.palette.get("panel", "#FFFFFF")
        panel_alt = self.palette.get("panel_alt", "#F1F5F9")
        line = self.palette.get("line", "#CBD5E1")
        text = self.palette.get("text", "#0F172A")
        muted = self.palette.get("text_muted", "#64748B")
        accent = self.palette.get("accent", "#0284C7")

        self.setStyleSheet(f"""
            QDialog {{
                background-color: {bg};
                color: {text};
            }}
            QLabel {{
                color: {text};
            }}
            QCheckBox {{
                color: {text};
                font-size: 11px;
            }}
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(14)

        title_lbl = QLabel("💡 Windows 파일 탐색기 우클릭 연동")
        title_lbl.setStyleSheet(f"font-size: 16px; font-weight: bold; color: {accent};")
        layout.addWidget(title_lbl)

        desc_lbl = QLabel(
            "윈도우 파일 탐색기에서 문서 파일(*.hwp, *.hwpx, *.pdf 등)이나 폴더를 마우스 우클릭하여 "
            "TaskCalendar 업무 및 첨부파일로 바로 등록할 수 있는 기능을 추가하시겠습니까?"
        )
        desc_lbl.setWordWrap(True)
        desc_lbl.setStyleSheet(f"font-size: 12px; line-height: 1.5; color: {text};")
        layout.addWidget(desc_lbl)

        card = QFrame()
        card.setStyleSheet(f"background-color: {panel_alt}; border: 1px solid {line}; border-radius: 6px; padding: 8px 12px;")
        card_l = QVBoxLayout(card)
        card_l.setSpacing(6)
        card_l.setContentsMargins(4, 4, 4, 4)

        m1 = QLabel("• <b>바로업무 업무로 등록</b> : 문서 즉시 등록 또는 폴더 일괄 등록")
        m1.setStyleSheet("font-size: 11px;")
        card_l.addWidget(m1)

        m2 = QLabel("• <b>바로업무 첨부파일로 등록</b> : 원하는 업무에 첨부파일로 안전 보관")
        m2.setStyleSheet("font-size: 11px;")
        card_l.addWidget(m2)
        layout.addWidget(card)

        note_lbl = QLabel("※ 상단 [설정] 버튼 또는 [환경설정 > 업무]에서 언제든지 켜거나 끌 수 있습니다.")
        note_lbl.setStyleSheet(f"font-size: 11px; color: {muted};")
        layout.addWidget(note_lbl)

        layout.addStretch(1)

        bottom_h = QHBoxLayout()
        self.cb_dont_ask = QCheckBox("다시 묻지 않기")
        self.cb_dont_ask.setChecked(True)
        bottom_h.addWidget(self.cb_dont_ask)
        bottom_h.addStretch(1)

        btn_later = QPushButton("나중에 하기")
        btn_later.setFixedSize(86, 32)
        btn_later.setStyleSheet(f"""
            QPushButton {{
                background-color: {panel};
                border: 1px solid {line};
                border-radius: 4px;
                color: {text};
                font-size: 12px;
            }}
            QPushButton:hover {{
                background-color: {panel_alt};
            }}
        """)
        btn_later.clicked.connect(self.reject)
        bottom_h.addWidget(btn_later)

        btn_add = QPushButton("지금 추가하기")
        btn_add.setFixedSize(100, 32)
        btn_add.setStyleSheet(f"""
            QPushButton {{
                background-color: {accent};
                border: none;
                border-radius: 4px;
                color: #FFFFFF;
                font-size: 12px;
                font-weight: bold;
            }}
            QPushButton:hover {{
                background-color: #0274AD;
            }}
        """)
        btn_add.clicked.connect(self.accept)
        bottom_h.addWidget(btn_add)

        layout.addLayout(bottom_h)

    def is_dont_ask_checked(self) -> bool:
        return self.cb_dont_ask.isChecked()


# ---------------------------------------------------------------------------
def is_inside_attachment_folder(p: Path | str) -> bool:
    """경로의 상위 폴더 중 하나가 첨부 전용 폴더(attachments)인지 확인"""
    path_obj = Path(p)
    for parent in path_obj.parents:
        if parent.name.lower() == "attachments":
            return True
    return False


def find_associated_attachment_dir(file_p: Path | str, root_dir: Path | str | None = None) -> Path | None:
    """업무 문서에 대응하는 첨부 폴더(attachments/<문서명>)를 찾는다."""
    p = Path(file_p)
    candidates: list[Path] = []
    if root_dir is not None:
        rd = Path(root_dir)
        try:
            rel = p.parent.relative_to(rd)
        except Exception:
            rel = Path()
        if str(rel) not in ("", "."):
            candidates.append(rd / "attachments" / rel / p.stem)
        candidates.append(rd / "attachments" / p.stem)
    candidates.append(p.parent / "attachments" / p.stem)
    for cand in candidates:
        if cand.is_dir():
            return cand
    return None


def is_work_tree_snapshot(folder: Path | str) -> bool:
    """앱의 work 트리(번호 그룹 폴더 1·2·3 + attachments/templates + work.json)인지 판별."""
    root = Path(folder)
    if not root.is_dir():
        return False
    try:
        group_dirs = [p for p in root.iterdir() if p.is_dir() and p.name.isdigit()]
    except Exception:
        return False
    if not group_dirs:
        return False
    return (root / "work.json").is_file() or (root / "attachments").is_dir()


# ---------------------------------------------------------------------------
# 불러오기 마법사 – 2단계: 폴더 또는 파일 불러오기
# ---------------------------------------------------------------------------
# 실제로 내용이 표시되는 확장자 목록 (extract_document_content 지원)
_IMPORT_VIEWABLE_EXTS = {
    ".hwp", ".hwpx",                      # 한글 – 원본 바이너리 그대로 표시
    ".txt", ".md", ".csv", ".json",       # 텍스트 계열 – 플레인 텍스트 표시
    ".xlsx", ".xls",                      # 엑셀 – 텍스트 추출
}
# 텍스트만 추출(미리보기 한계) 형식 – 등록은 되지만 경고 표시
_IMPORT_TEXT_ONLY_EXTS = {".pdf", ".docx", ".doc"}


class WorkImportWizardDialog(QDialog):
    """불러오기 2단계 마법사.
    Step 1: 방식 선택 (폴더 / 파일 선택)
    Step 2: 경로 선택 + 업무분류명 + 첨부파일 옵션
    """

    MODE_FOLDER = "folder"
    MODE_FILES = "files"

    def __init__(self, parent=None, categories: list[str] = None, palette: dict | None = None):
        super().__init__(parent)
        self.setWindowTitle("업무 불러오기 마법사")
        self.setFixedSize(540, 420)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)

        self.categories = categories or []
        pal = palette or resolve_palette(False)
        bg       = pal.get("bg",         "#F8FAFC")
        panel    = pal.get("panel",      "#FFFFFF")
        panel_alt = pal.get("panel_alt", "#F1F5F9")
        text     = pal.get("text",       "#1E293B")
        text_muted = pal.get("text_muted", "#64748B")
        line     = pal.get("line",       "#CBD5E1")
        accent   = pal.get("accent",     "#0284C7")
        self._pal = dict(bg=bg, panel=panel, panel_alt=panel_alt,
                         text=text, text_muted=text_muted, line=line, accent=accent)

        self.setStyleSheet(f"""
            QDialog {{
                background-color: {bg};
                color: {text};
                font-family: {ui_font_family()};
            }}
            QLabel {{
                color: {text};
            }}
            QPushButton {{
                background-color: {panel};
                border: 1px solid {line};
                border-radius: 4px;
                color: {text};
                padding: 4px 10px;
                font-size: 12px;
            }}
            QPushButton:hover {{
                background-color: {panel_alt};
            }}
            QCheckBox {{
                color: {text};
                font-size: 12px;
                spacing: 6px;
            }}
        """)

        self._mode = self.MODE_FOLDER
        self._selected_folder: str = ""
        self._selected_files: list[str] = []

        self._step = 0
        self._init_ui()

    # ------------------------------------------------------------------
    def _init_ui(self) -> None:
        pal = self._pal
        bg, panel, panel_alt = pal["bg"], pal["panel"], pal["panel_alt"]
        text, text_muted, line, accent = pal["text"], pal["text_muted"], pal["line"], pal["accent"]

        _BTN_W, _BTN_H = 90, 32
        _btn_nav_style = f"""
            QPushButton {{
                background-color: #FFFFFF;
                border: 1px solid {line};
                border-radius: 4px;
                color: {text};
                font-size: 12px;
                font-weight: normal;
                padding: 0px 8px;
                min-height: 32px;
                max-height: 32px;
            }}
            QPushButton:hover {{
                background-color: {panel_alt};
            }}
        """
        _accent_ss = f"""
            QPushButton {{
                background-color: {accent};
                border: 1px solid {accent};
                border-radius: 4px;
                color: #FFFFFF;
                font-size: 12px;
                font-weight: bold;
                padding: 0px 8px;
                min-height: 32px;
                max-height: 32px;
            }}
            QPushButton:hover {{
                background-color: #0274AD;
                border-color: #0274AD;
            }}
        """

        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(24, 20, 24, 20)
        main_layout.setSpacing(16)

        # 단계 표시 헤더
        self.lbl_step = QLabel()
        self.lbl_step.setStyleSheet(f"color: {accent}; font-size: 13px; font-weight: bold;")
        main_layout.addWidget(self.lbl_step)

        # 스택
        self.stacked = QStackedWidget()
        main_layout.addWidget(self.stacked, 1)

        # ---------------------------------------------------------------
        # STEP 1 – 방식 선택 (동그라미 없는 모던 카드형 선택)
        # ---------------------------------------------------------------
        step1 = QWidget()
        s1 = QVBoxLayout(step1)
        s1.setContentsMargins(0, 0, 0, 0)
        s1.setSpacing(10)

        lbl_hint = QLabel("가져올 방식을 선택하세요.")
        lbl_hint.setStyleSheet(f"color: {text_muted}; font-size: 12px;")
        s1.addWidget(lbl_hint)

        _rb_sel = f"""
            QRadioButton {{
                padding: 10px 16px;
                border: 2px solid {accent};
                border-radius: 6px;
                background-color: {panel_alt};
                color: {text};
                font-size: 12px;
                font-weight: bold;
            }}
            QRadioButton::indicator {{
                width: 0px;
                height: 0px;
                border: none;
                background: transparent;
            }}
        """
        _rb_unsel = f"""
            QRadioButton {{
                padding: 10px 16px;
                border: 1px solid {line};
                border-radius: 6px;
                background-color: {panel};
                color: {text};
                font-size: 12px;
                font-weight: normal;
            }}
            QRadioButton:hover {{
                border-color: {accent};
                background-color: {panel_alt};
            }}
            QRadioButton::indicator {{
                width: 0px;
                height: 0px;
                border: none;
                background: transparent;
            }}
        """

        self.rb_folder = QRadioButton(
            "📁 폴더 불러오기  –  하위 파일을 업무 분류 및 문서로 일괄 등록"
        )
        self.rb_folder.setChecked(True)
        self.rb_files = QRadioButton(
            "📄 파일 불러오기  –  문서 파일 1개 또는 여러 개를 업무로 등록"
        )
        self._mode_btn_group = QButtonGroup(self)
        self._mode_btn_group.addButton(self.rb_folder)
        self._mode_btn_group.addButton(self.rb_files)

        def _upd_rb():
            self.rb_folder.setStyleSheet(_rb_sel if self.rb_folder.isChecked() else _rb_unsel)
            self.rb_files.setStyleSheet(_rb_sel if self.rb_files.isChecked() else _rb_unsel)
        self.rb_folder.toggled.connect(lambda _: _upd_rb())
        self.rb_files.toggled.connect(lambda _: _upd_rb())
        _upd_rb()

        s1.addWidget(self.rb_folder)
        s1.addWidget(self.rb_files)

        # 지원 형식 안내
        note_box = QFrame()
        note_box.setStyleSheet(f"background-color: {panel}; border-radius: 6px; padding: 10px;")
        note_lay = QVBoxLayout(note_box)
        note_lay.setContentsMargins(10, 8, 10, 8)
        note_lay.setSpacing(4)
        note_lbl = QLabel("<b>등록 가능한 문서 형식</b>")
        note_lbl.setStyleSheet(f"color: {accent}; font-size: 11px; border: none;")
        note_lay.addWidget(note_lbl)
        sup_exts = sorted(_IMPORT_VIEWABLE_EXTS | _IMPORT_TEXT_ONLY_EXTS)
        note_detail = QLabel(
            "내용 완전 표시:  " + "  ".join(sorted(_IMPORT_VIEWABLE_EXTS)) + "\n"
            "텍스트만 추출:  " + "  ".join(sorted(_IMPORT_TEXT_ONLY_EXTS)) + "  (내용은 등록되나 서식 손실)"
        )
        note_detail.setStyleSheet(f"color: {text_muted}; font-size: 11px; border: none;")
        note_lay.addWidget(note_detail)
        s1.addWidget(note_box)
        s1.addStretch(1)
        self.stacked.addWidget(step1)

        # ---------------------------------------------------------------
        # STEP 2 – 경로 선택 + 옵션
        # ---------------------------------------------------------------
        step2 = QWidget()
        s2 = QVBoxLayout(step2)
        s2.setContentsMargins(0, 0, 0, 0)
        s2.setSpacing(10)

        # 경로 행
        path_row = QHBoxLayout()
        self.lbl_path_caption = QLabel("폴더 경로:")
        self.lbl_path_caption.setStyleSheet(f"color: {text_muted}; font-size: 12px;")
        self.edit_path = QLineEdit()
        self.edit_path.setPlaceholderText("선택한 경로가 여기에 표시됩니다")
        self.edit_path.setReadOnly(True)
        self.edit_path.setFixedHeight(_BTN_H)
        self.edit_path.setStyleSheet(
            f"background-color: {panel_alt}; border: 1px solid {line}; "
            f"border-radius: 4px; padding: 4px 8px; color: {text};"
        )
        self.btn_pick_path = QPushButton("선택...")
        self.btn_pick_path.setFixedSize(_BTN_W, _BTN_H)
        self.btn_pick_path.setStyleSheet(
            f"QPushButton {{ border: 1px solid {line}; border-radius: 4px; "
            f"background-color: {panel}; color: {accent}; font-size: 12px; padding: 0 8px; }}"
            f"QPushButton:hover {{ background-color: {panel_alt}; }}"
        )
        self.btn_pick_path.clicked.connect(self._on_pick_path)
        path_row.addWidget(self.lbl_path_caption)
        path_row.addWidget(self.edit_path, 1)
        path_row.addWidget(self.btn_pick_path)
        s2.addLayout(path_row)

        # 파일 목록 (파일 모드 전용)
        self.file_list_frame = QFrame()
        self.file_list_frame.setStyleSheet(
            f"background-color: {panel}; border: 1px solid {line}; border-radius: 6px;"
        )
        fl = QVBoxLayout(self.file_list_frame)
        fl.setContentsMargins(8, 8, 8, 8)
        fl.setSpacing(4)
        fl_hdr = QHBoxLayout()
        self.lbl_file_count = QLabel("선택된 파일 없음")
        self.lbl_file_count.setStyleSheet(f"color: {text_muted}; font-size: 11px; border: none;")
        fl_hdr.addWidget(self.lbl_file_count)
        fl_hdr.addStretch(1)
        btn_clear = QPushButton("목록 지우기")
        btn_clear.setFixedHeight(22)
        btn_clear.setStyleSheet(f"border: none; color: {text_muted}; font-size: 11px; background: transparent;")
        btn_clear.clicked.connect(self._clear_files)
        fl_hdr.addWidget(btn_clear)
        fl.addLayout(fl_hdr)
        self.file_list_widget = QListWidget()
        self.file_list_widget.setFixedHeight(100)
        self.file_list_widget.setStyleSheet(
            f"border: none; background: transparent; color: {text}; font-size: 11px;"
        )
        fl.addWidget(self.file_list_widget)
        s2.addWidget(self.file_list_frame)

        # 업무분류명 (폴더 모드 전용)
        self.cat_frame = QFrame()
        cat_lay = QHBoxLayout(self.cat_frame)
        cat_lay.setContentsMargins(0, 0, 0, 0)
        cat_lay.addWidget(QLabel("등록될 최상위 업무 분류명:"))
        self.cat_input = QLineEdit()
        self.cat_input.setFixedHeight(_BTN_H)
        self.cat_input.setStyleSheet(
            f"background-color: {panel_alt}; border: 1px solid {line}; border-radius: 4px; padding: 4px 8px;"
        )
        cat_lay.addWidget(self.cat_input, 1)
        s2.addWidget(self.cat_frame)

        # 대상 업무분류 콤보 (파일 모드 전용)
        self.target_cat_frame = QFrame()
        tc_lay = QHBoxLayout(self.target_cat_frame)
        tc_lay.setContentsMargins(0, 0, 0, 0)
        tc_lay.addWidget(QLabel("등록 대상 업무분류:"))
        self.target_cat_combo = QComboBox()
        self.target_cat_combo.setFixedHeight(_BTN_H)
        for c in self.categories:
            self.target_cat_combo.addItem(c)
        if not self.categories:
            self.target_cat_combo.addItem("일반 업무")
        self.target_cat_combo.setStyleSheet(
            f"background-color: {panel_alt}; border: 1px solid {line}; border-radius: 4px; padding: 2px 8px;"
        )
        tc_lay.addWidget(self.target_cat_combo, 1)
        s2.addWidget(self.target_cat_frame)

        # 첨부파일 복사 옵션
        self.cb_copy_att = QCheckBox("원본 파일을 각 업무 문서의 첨부파일로도 자동 보관")
        self.cb_copy_att.setChecked(True)
        s2.addWidget(self.cb_copy_att)

        s2.addStretch(1)
        self.stacked.addWidget(step2)

        # ---------------------------------------------------------------
        # 하단 버튼 – 모두 세로 높이 32px 통일
        # ---------------------------------------------------------------
        nav = QHBoxLayout()
        self.btn_cancel = QPushButton("취소")
        self.btn_cancel.setFixedSize(_BTN_W, _BTN_H)
        self.btn_cancel.setStyleSheet(_btn_nav_style)
        self.btn_cancel.clicked.connect(self.reject)
        nav.addWidget(self.btn_cancel)

        nav.addStretch(1)

        self.btn_prev = QPushButton("이전")
        self.btn_prev.setFixedSize(_BTN_W, _BTN_H)
        self.btn_prev.setStyleSheet(_btn_nav_style)
        self.btn_prev.clicked.connect(self._go_prev)
        self.btn_prev.hide()
        nav.addWidget(self.btn_prev)

        self.btn_next = QPushButton("다음")
        self.btn_next.setFixedSize(110, _BTN_H)
        self.btn_next.setStyleSheet(_accent_ss)
        self.btn_next.clicked.connect(self._go_next)
        nav.addWidget(self.btn_next)

        main_layout.addLayout(nav)

        self._go_to_step(0)

    # ------------------------------------------------------------------
    def _go_to_step(self, step: int) -> None:
        self._step = step
        self.stacked.setCurrentIndex(step)
        self.btn_prev.setVisible(step > 0)
        if step == 0:
            self.lbl_step.setText("1단계 / 2단계:  불러오기 방식 선택")
            self.btn_next.setText("다음")
        else:
            mode = self.MODE_FOLDER if self.rb_folder.isChecked() else self.MODE_FILES
            self._mode = mode
            self.lbl_step.setText("2단계 / 2단계:  파일 또는 폴더 선택 및 옵션")
            self.btn_next.setText("불러오기 실행")
            # 모드에 따라 위젯 표시 조정
            is_folder = (mode == self.MODE_FOLDER)
            self.lbl_path_caption.setText("폴더 경로:" if is_folder else "파일 경로:")
            self.file_list_frame.setVisible(not is_folder)
            self.cat_frame.setVisible(is_folder)
            self.target_cat_frame.setVisible(not is_folder)
            self.cb_ai_classify.setVisible(is_folder)
            # 폴더 모드면 기본 분류명 초기화
            if is_folder and not self.cat_input.text():
                self.cat_input.setPlaceholderText("폴더명이 자동 입력됩니다")

    def _go_prev(self) -> None:
        self._go_to_step(self._step - 1)

    def _go_next(self) -> None:
        if self._step == 0:
            self._go_to_step(1)
        else:
            self._try_accept()

    # ------------------------------------------------------------------
    def _on_pick_path(self) -> None:
        if self._mode == self.MODE_FOLDER:
            d = QFileDialog.getExistingDirectory(self, "가져올 업무 폴더 선택", self._selected_folder or "")
            if d:
                self._selected_folder = d
                self.edit_path.setText(d)
                if not self.cat_input.text():
                    self.cat_input.setText(Path(d).name)
        else:
            all_exts = sorted(_IMPORT_VIEWABLE_EXTS | _IMPORT_TEXT_ONLY_EXTS)
            ext_filter = "지원 문서 (" + " ".join(f"*{e}" for e in all_exts) + ");;모든 파일 (*.*)"
            paths, _ = QFileDialog.getOpenFileNames(self, "업무로 등록할 문서 파일 선택", "", ext_filter)
            if paths:
                supported = _IMPORT_VIEWABLE_EXTS | _IMPORT_TEXT_ONLY_EXTS
                ok, bad = [], []
                for p in paths:
                    (ok if Path(p).suffix.lower() in supported else bad).append(p)
                if bad:
                    QMessageBox.warning(
                        self,
                        "지원되지 않는 파일",
                        "아래 파일은 내용을 표시할 수 없어 제외됩니다:\n"
                        + "\n".join(Path(b).name for b in bad),
                    )
                if ok:
                    self._selected_files.extend(ok)
                    self._refresh_file_list()

    def _refresh_file_list(self) -> None:
        self.file_list_widget.clear()
        for p in self._selected_files:
            self.file_list_widget.addItem(Path(p).name)
        n = len(self._selected_files)
        self.lbl_file_count.setText(f"선택된 파일 {n}개" if n else "선택된 파일 없음")
        self.edit_path.setText(", ".join(Path(p).name for p in self._selected_files) if n else "")

    def _clear_files(self) -> None:
        self._selected_files.clear()
        self._refresh_file_list()

    # ------------------------------------------------------------------
    def _try_accept(self) -> None:
        if self._mode == self.MODE_FOLDER:
            if not self._selected_folder:
                QMessageBox.warning(self, "폴더 미선택", "가져올 폴더를 선택해주세요.")
                return
        else:
            if not self._selected_files:
                QMessageBox.warning(self, "파일 미선택", "가져올 파일을 1개 이상 선택해주세요.")
                return
        self.accept()

    # ------------------------------------------------------------------
    # 결과 조회
    # ------------------------------------------------------------------
    def get_mode(self) -> str:
        return self._mode

    def get_folder(self) -> str:
        return self._selected_folder

    def get_files(self) -> list[str]:
        return list(self._selected_files)

    def get_category_name(self) -> str:
        return self.cat_input.text().strip() or (Path(self._selected_folder).name if self._selected_folder else "")

    def get_target_category(self) -> str:
        return self.target_cat_combo.currentText()

    def get_copy_attachment(self) -> bool:
        return self.cb_copy_att.isChecked()

    def get_use_ai_classify(self) -> bool:
        return False



class ClickableOptionLabel(QLabel):
    """클릭 시 정의 안내 팝업을 띄우는 옵션 텍스트 라벨"""
    clicked = Signal()

    def __init__(self, text: str, parent=None):
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("클릭하면 가져오는 대상 파일 항목 및 탐색 경로 정의를 확인합니다.")

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)


class ImportOptionInfoDialog(QDialog):
    """하단 5개 가져오기 항목의 탐색 경로, 대상 파일 항목 및 기능 정의 안내 팝업"""

    OPTION_DATA = {
        "attachments": {
            "title": "첨부파일 가져오기 (문서별 첨부파일 복원)",
            "badge": "문서 연계 첨부자료",
            "path_header": "📁 탐색 경로",
            "search_path": "• {대상 폴더}/attachments/{문서명}/",
            "file_header": "📄 가져오는 항목",
            "target_files": "• PDF·HWP·HWPX·DOCX·XLSX·PPTX·이미지·ZIP 등 모든 첨부파일",
            "desc_header": "💡 기능",
            "description": "문서별 첨부파일을 로컬 저장소로 복사해 우측 '첨부파일' 탭에서 바로 열람·관리합니다.",
        },
        "schedules": {
            "title": "연계 일정 가져오기 (캘린더 연동)",
            "badge": "캘린더 연동 일정",
            "path_header": "📁 탐색 경로",
            "search_path": "• {대상 폴더}/work.json → documents[].schedules",
            "file_header": "📄 가져오는 항목",
            "target_files": "• 일정 제목·시작/종료일·반복 주기·알림·색상·메모",
            "desc_header": "💡 기능",
            "description": "연계 일정을 캘린더에 등록하고 해당 단위업무와 연결합니다.",
        },
        "linked_tasks": {
            "title": "연계 문서 가져오기 (Task 연계)",
            "badge": "전자결재·Task 연계",
            "path_header": "📁 탐색 경로",
            "search_path": "• {대상 폴더}/work.json → documents[].linked_tasks",
            "file_header": "📄 가져오는 항목",
            "target_files": "• 연계 기안문 제목·결재일·부서·담당자",
            "desc_header": "💡 기능",
            "description": "업무 하단 '문서' 목록에 연결해 클릭 한 번으로 추적합니다.",
        },
        "bookmarks": {
            "title": "책갈피(북마크) 가져오기",
            "badge": "문서 본문 하이라이트",
            "path_header": "📁 탐색 경로",
            "search_path": "• {대상 폴더}/work.json → documents[].bookmarks",
            "file_header": "📄 가져오는 항목",
            "target_files": "• 하이라이트 발췌·색상·위치·메모",
            "desc_header": "💡 기능",
            "description": "문서 우측 '책갈피' 패널에 등록해 핵심 위치로 바로 이동합니다.",
        },
        "browser_memos": {
            "title": "브라우저 페이지 메모 가져오기",
            "badge": "인트라넷 웹 메모",
            "path_header": "📁 탐색 경로",
            "search_path": "• {대상 폴더}/browser/page_memos.json\n• {대상 폴더}/work.json → browser_memos",
            "file_header": "📄 가져오는 항목",
            "target_files": "• 웹 페이지 URL·메모 본문·화면 좌표·작성일시",
            "desc_header": "💡 기능",
            "description": "인트라넷 페이지에 붙여둔 포스트잇 메모를 복원합니다.",
        },
    }

    def __init__(self, key: str, target_checkbox: QCheckBox | None = None, palette: dict | None = None, parent=None):
        super().__init__(parent)
        self.key = key
        self.target_checkbox = target_checkbox
        self.palette = palette or {}

        info = self.OPTION_DATA.get(key, {})
        title = info.get("title", "항목 정의 안내")

        self.setWindowTitle(f"가져오기 항목 정의 — {title}")
        self.resize(scale_px(520), scale_px(340))
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)

        bg = self.palette.get("bg", "#F8FAFC")
        panel = self.palette.get("panel", "#FFFFFF")
        panel_alt = self.palette.get("panel_alt", "#F1F5F9")
        line = self.palette.get("line", "#CBD5E1")
        text = self.palette.get("text", "#0F172A")
        muted = self.palette.get("text_muted", self.palette.get("muted", "#64748B"))
        accent = self.palette.get("accent", "#2563EB")
        accent_soft = self.palette.get("accent_soft", "#EFF6FF")

        ff_css = font_family_css()
        fs_12 = scale_px(12)
        fs_11 = scale_px(11)

        self.setStyleSheet(f"""
            QDialog {{
                background-color: {bg};
                color: {text};
                font-family: {ff_css};
                font-size: {fs_12}px;
            }}
            QLabel {{
                color: {text};
                font-family: {ff_css};
                font-size: {fs_12}px;
                background: transparent;
            }}
            QPushButton {{
                background-color: {panel};
                border: 1px solid {line};
                border-radius: 6px;
                color: {text};
                padding: 0px 14px;
                font-family: {ff_css};
                font-size: {fs_11}px;
                font-weight: 600;
            }}
            QPushButton:hover {{
                background-color: {panel_alt};
            }}
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(12)

        # 1. 헤더 (배지 + 타이틀)
        header_box = QHBoxLayout()
        header_box.setSpacing(8)

        badge_lbl = QLabel(f" {info.get('badge', '안내')} ")
        badge_lbl.setStyleSheet(f"""
            QLabel {{
                background-color: {accent_soft};
                color: {accent};
                font-weight: 700;
                font-size: {fs_11}px;
                border: 1px solid {accent};
                border-radius: 4px;
                padding: 2px 6px;
            }}
        """)
        header_box.addWidget(badge_lbl)

        title_lbl = QLabel(title)
        title_lbl.setFont(make_ui_font_like(12.5, bold=True))
        title_lbl.setStyleSheet("font-weight: bold;")
        header_box.addWidget(title_lbl, 1)
        layout.addLayout(header_box)

        # 2. 내용 카드 프레임 (3개 섹션)
        content_frame = QFrame()
        content_frame.setStyleSheet(f"""
            QFrame {{
                background-color: {panel};
                border: 1px solid {line};
                border-radius: 8px;
            }}
        """)
        c_lay = QVBoxLayout(content_frame)
        c_lay.setContentsMargins(14, 12, 14, 12)
        c_lay.setSpacing(10)

        # 섹션 1: 탐색 경로
        sec1_title = QLabel(info.get("path_header", "📁 탐색 대상 폴더 및 경로"))
        sec1_title.setStyleSheet("font-weight: bold; border: none;")
        c_lay.addWidget(sec1_title)

        sec1_body = QLabel(info.get("search_path", ""))
        sec1_body.setStyleSheet(f"color: {text}; line-height: 1.4; border: none; padding-left: 6px;")
        sec1_body.setWordWrap(True)
        c_lay.addWidget(sec1_body)

        div1 = QFrame()
        div1.setFrameShape(QFrame.Shape.HLine)
        div1.setStyleSheet(f"border: none; border-top: 1px solid {panel_alt};")
        c_lay.addWidget(div1)

        # 섹션 2: 파일 항목
        sec2_title = QLabel(info.get("file_header", "📄 가져오는 파일 항목"))
        sec2_title.setStyleSheet("font-weight: bold; border: none;")
        c_lay.addWidget(sec2_title)

        sec2_body = QLabel(info.get("target_files", ""))
        sec2_body.setStyleSheet(f"color: {text}; line-height: 1.4; border: none; padding-left: 6px;")
        sec2_body.setWordWrap(True)
        c_lay.addWidget(sec2_body)

        div2 = QFrame()
        div2.setFrameShape(QFrame.Shape.HLine)
        div2.setStyleSheet(f"border: none; border-top: 1px solid {panel_alt};")
        c_lay.addWidget(div2)

        # 섹션 3: 기능 정의
        sec3_title = QLabel(info.get("desc_header", "💡 기능 정의 및 복원 방식"))
        sec3_title.setStyleSheet("font-weight: bold; border: none;")
        c_lay.addWidget(sec3_title)

        sec3_body = QLabel(info.get("description", ""))
        sec3_body.setStyleSheet(f"color: {muted}; line-height: 1.4; border: none; padding-left: 6px;")
        sec3_body.setWordWrap(True)
        c_lay.addWidget(sec3_body)

        layout.addWidget(content_frame, 1)

        # 3. 하단 액션 바 (가져오기 활성화 토글 + 확인 버튼)
        bot_lay = QHBoxLayout()
        bot_lay.setSpacing(10)

        if self.target_checkbox is not None:
            self.sync_cb = QCheckBox("이 항목 가져오기 사용")
            self.sync_cb.setChecked(self.target_checkbox.isChecked())
            check_white_icon = str(asset_path("checkmark_white.svg")).replace("\\", "/")
            self.sync_cb.setStyleSheet(f"""
                QCheckBox {{
                    color: {text};
                    font-family: {ff_css};
                    font-size: {fs_12}px;
                    spacing: 6px;
                }}
                QCheckBox::indicator {{
                    width: 15px;
                    height: 15px;
                    border: 1px solid {line};
                    border-radius: 4px;
                    background-color: #FFFFFF;
                }}
                QCheckBox::indicator:hover {{
                    border-color: {accent};
                }}
                QCheckBox::indicator:checked {{
                    background-color: {accent};
                    border: 1px solid {accent};
                    border-radius: 4px;
                    image: url("{check_white_icon}");
                }}
            """)
            self.sync_cb.toggled.connect(self._on_sync_toggled)
            bot_lay.addWidget(self.sync_cb)

        bot_lay.addStretch(1)

        btn_close = QPushButton("확인")
        btn_close.setFixedSize(scale_px(80), scale_px(32))
        btn_close.setStyleSheet(f"""
            QPushButton {{
                background-color: {accent};
                color: #FFFFFF;
                border: 1px solid {accent};
                border-radius: 6px;
                font-family: {ff_css};
                font-size: {fs_12}px;
                font-weight: 600;
            }}
            QPushButton:hover {{
                opacity: 0.92;
            }}
        """)
        btn_close.clicked.connect(self.accept)
        bot_lay.addWidget(btn_close)

        layout.addLayout(bot_lay)

    def _on_sync_toggled(self, checked: bool) -> None:
        if self.target_checkbox is not None:
            self.target_checkbox.setChecked(checked)


class FolderWorkImportDialog(QDialog):
    """
    폴더를 업무로 등록하기 전 사전 분석 및 AI 업무분류 자동 정리 모달:
    - 포함된 하위 폴더 수 및 파일 수 개조식 표시
    - 발견된 확장자별 파일 수 및 체크박스 필터 제공
    - 폴더와 파일을 AI(또는 스마트 규칙)로 분석하여 파일별 최적 업무분류 자동 배정 및 미리보기·편집 지원
    """

    # 에디터에서 열거나 변환 가능한 문서/데이터 확장자
    EDITOR_DOC_EXTS: set[str] = {
        ".hwp", ".hwpx", ".txt", ".md", ".json", ".csv",
        ".xml", ".html", ".htm", ".log", ".yaml", ".yml", ".ini", ".hml",
    }

    def __init__(
        self,
        parent=None,
        folder_path: str | Path = "",
        palette: dict | None = None,
        existing_categories: list[str] | None = None,
        initial_category_name: str = "",
        initial_copy_attachments: bool = True,
        auto_run_ai: bool = False,
    ):
        super().__init__(parent)
        self.folder_path = Path(folder_path)
        self.palette = palette or {}
        self.existing_categories = list(existing_categories or [])
        self._initial_category_name = initial_category_name.strip() or self.folder_path.name
        self._initial_copy_attachments = initial_copy_attachments
        self._auto_run_ai = auto_run_ai

        self.selected_extensions: set[str] = set()
        self.ext_checkboxes: dict[str, QCheckBox] = {}
        self._ai_category_map: dict[str, str] = {}
        self._conflict_actions: dict[str, str] = {}
        self._use_ai_map: bool = False
        self._ai_worker = None
        self._table_files: list[Path] = []

        self.setWindowTitle("업무 폴더 분석 및 AI 업무분류 정리")
        self.resize(scale_px(860), scale_px(620))
        self.setMaximumWidth(scale_px(940))
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)

        self._scan_folder()
        self._init_ui()
        self._populate_preview_table_default()

    def _show_import_option_info(self, key: str, cb: QCheckBox | None = None) -> None:
        dlg = ImportOptionInfoDialog(key, target_checkbox=cb, palette=self.palette, parent=self)
        dlg.exec()

    def _make_opt_row(self, cb: QCheckBox, text: str, key: str) -> QWidget:
        container = QWidget()
        container.setStyleSheet("background: transparent; border: none;")
        lay = QHBoxLayout(container)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addWidget(cb)

        lbl = ClickableOptionLabel(f"{text} ⓘ")
        lbl.setStyleSheet("""
            QLabel {
                background: transparent;
            }
            QLabel:hover {
                text-decoration: underline;
            }
        """)
        lbl.clicked.connect(lambda k=key, c=cb: self._show_import_option_info(k, c))
        lay.addWidget(lbl)
        lay.addStretch(1)
        return container

    def _scan_folder(self) -> None:
        self.subfolder_count = 0
        self.all_files: list[Path] = []
        self.att_files_count = 0
        if self.folder_path.exists() and self.folder_path.is_dir():
            for p in sorted(self.folder_path.rglob("*")):
                if p.is_dir():
                    rel_parts = p.relative_to(self.folder_path).parts
                    if any(part.lower() in ("templates", "browser") for part in rel_parts):
                        continue
                    if not is_inside_attachment_folder(p / "dummy"):
                        self.subfolder_count += 1
                elif p.is_file():
                    if p.name.lower() == "work.json":
                        continue
                    rel_parts = p.relative_to(self.folder_path).parts[:-1]
                    if any(part.lower() in ("templates", "browser") for part in rel_parts):
                        continue
                    if is_inside_attachment_folder(p):
                        self.att_files_count += 1
                    else:
                        self.all_files.append(p)
        self.ext_counter = Counter(f.suffix.lower() or "확장자 없음" for f in self.all_files)

    def _init_ui(self) -> None:
        bg = self.palette.get("bg", "#F8FAFC")
        panel = self.palette.get("panel", "#FFFFFF")
        panel_alt = self.palette.get("panel_alt", "#F1F5F9")
        line = self.palette.get("line", "#CBD5E1")
        text = self.palette.get("text", "#0F172A")
        muted = self.palette.get("text_muted", self.palette.get("muted", "#64748B"))
        accent = self.palette.get("accent", "#2563EB")
        accent_soft = self.palette.get("accent_soft", "#EFF6FF")

        ff_css = font_family_css()
        f_base = make_ui_font_like(12)
        f_bold = make_ui_font_like(12, bold=True)
        f_table = make_ui_font_like(9.0)
        self.setFont(f_base)

        fs_12 = scale_px(12)
        fs_11 = scale_px(11)
        row_h = scale_px(24)
        hdr_h = scale_px(28)
        btn_h = scale_px(28)
        check_white_icon = str(asset_path("checkmark_white.svg")).replace("\\", "/")

        self.setStyleSheet(f"""
            QDialog {{
                background-color: {bg};
                color: {text};
                font-family: {ff_css};
                font-size: {fs_12}px;
            }}
            QLabel {{
                color: {text};
                font-family: {ff_css};
                font-size: {fs_12}px;
                background: transparent;
            }}
            QPushButton {{
                background-color: {panel};
                border: 1px solid {line};
                border-radius: 6px;
                color: {text};
                padding: 0px 12px;
                font-family: {ff_css};
                font-size: {fs_11}px;
                font-weight: 600;
            }}
            QPushButton:hover {{
                background-color: {panel_alt};
            }}
            QCheckBox {{
                color: {text};
                font-family: {ff_css};
                font-size: {fs_12}px;
                spacing: 6px;
                background: transparent;
            }}
            QCheckBox::indicator {{
                width: 15px;
                height: 15px;
                border: 1px solid {line};
                border-radius: 4px;
                background-color: #FFFFFF;
            }}
            QCheckBox::indicator:hover {{
                border-color: {accent};
            }}
            QCheckBox::indicator:checked {{
                background-color: {accent};
                border: 1px solid {accent};
                border-radius: 4px;
                image: url("{check_white_icon}");
            }}
            QCheckBox::indicator:checked:hover {{
                background-color: {accent};
                border-color: {accent};
            }}
            QLineEdit {{
                background-color: {panel};
                color: {text};
                border: 1px solid {line};
                border-radius: 6px;
                padding: 4px 8px;
                font-family: {ff_css};
                font-size: {fs_12}px;
            }}
            QTableWidget {{
                background-color: {panel};
                color: {text};
                border: 1px solid {line};
                border-radius: 0px;
                gridline-color: {line};
                outline: none;
                font-family: {ff_css};
                font-size: {fs_11}px;
            }}
            QTableWidget::item {{
                font-family: {ff_css};
                font-size: {fs_11}px;
                padding: 0px 6px;
                border: none;
            }}
            QHeaderView {{
                background-color: {panel_alt};
                border: none;
                border-bottom: 1px solid {line};
                border-radius: 0px;
            }}
            QHeaderView::section {{
                background-color: {panel_alt};
                color: {text};
                font-family: {ff_css};
                font-size: {fs_11}px;
                font-weight: 600;
                padding: 0px 8px;
                border: none;
                border-right: 1px solid {line};
                border-radius: 0px;
            }}
            QHeaderView::section:first {{
                border-radius: 0px;
            }}
            QHeaderView::section:last {{
                border-radius: 0px;
                border-right: none;
            }}
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        # 1. 상단 개조식 요약 바
        stats_frame = QFrame()
        stats_frame.setObjectName("stats_frame")
        stats_frame.setStyleSheet(
            f"QFrame#stats_frame {{ background-color: {panel}; border: 1px solid {line}; border-radius: 8px; }}"
        )
        stats_layout = QHBoxLayout(stats_frame)
        stats_layout.setContentsMargins(12, 8, 12, 8)
        stats_layout.setSpacing(12)

        att_part = f"   |   연계 첨부파일: {self.att_files_count}개" if self.att_files_count > 0 else ""
        summary_txt = (
            f"• 대상 폴더: {self.folder_path.name}   |   "
            f"하위 폴더: {self.subfolder_count}개   |   "
            f"문서 파일: {len(self.all_files)}개   |   "
            f"형식: {len(self.ext_counter)}종류{att_part}"
        )
        self.lbl_summary = QLabel(summary_txt)
        self.lbl_summary.setFont(f_bold)
        self.lbl_summary.setStyleSheet("border: none;")
        stats_layout.addWidget(self.lbl_summary)
        stats_layout.addStretch(1)
        layout.addWidget(stats_frame)

        # 2. 확장자 선택 영역 (컴팩트)
        ext_frame = QFrame()
        ext_frame.setObjectName("ext_frame")
        ext_frame.setStyleSheet(
            f"QFrame#ext_frame {{ background-color: {panel}; border: 1px solid {line}; border-radius: 8px; }}"
        )
        ext_lay = QVBoxLayout(ext_frame)
        ext_lay.setContentsMargins(12, 8, 12, 8)
        ext_lay.setSpacing(6)

        ext_header = QHBoxLayout()
        self.lbl_ext_title = QLabel("• 등록할 파일 형식 선택")
        self.lbl_ext_title.setFont(f_bold)
        self.lbl_ext_title.setStyleSheet("border: none;")
        ext_header.addWidget(self.lbl_ext_title)
        ext_header.addStretch(1)

        btn_select_all = QPushButton("전체 선택")
        btn_select_all.setFixedHeight(scale_px(24))
        btn_select_all.clicked.connect(self._select_all_exts)
        ext_header.addWidget(btn_select_all)

        btn_select_docs = QPushButton("문서만 선택")
        btn_select_docs.setFixedHeight(scale_px(24))
        btn_select_docs.clicked.connect(self._select_doc_exts)
        ext_header.addWidget(btn_select_docs)

        btn_clear_all = QPushButton("전체 해제")
        btn_clear_all.setFixedHeight(scale_px(24))
        btn_clear_all.clicked.connect(self._clear_all_exts)
        ext_header.addWidget(btn_clear_all)
        ext_lay.addLayout(ext_header)

        ext_scroll = QScrollArea()
        ext_scroll.setObjectName("ext_scroll")
        ext_scroll.setWidgetResizable(True)
        ext_scroll.setMaximumHeight(scale_px(96) if len(self.ext_counter) > 5 else scale_px(42))
        ext_scroll.setFrameShape(QFrame.Shape.NoFrame)
        ext_scroll.setStyleSheet("QScrollArea#ext_scroll { background: transparent; border: none; }")

        ext_container = QWidget()
        ext_container.setObjectName("ext_container")
        ext_container.setStyleSheet("QWidget#ext_container { background: transparent; border: none; }")
        ext_grid = QGridLayout(ext_container)
        ext_grid.setContentsMargins(0, 2, 0, 2)
        ext_grid.setHorizontalSpacing(14)
        ext_grid.setVerticalSpacing(4)

        sorted_exts = sorted(self.ext_counter.items(), key=lambda x: -x[1])
        col_count = 5
        for idx, (ext, count) in enumerate(sorted_exts):
            label = f"{ext} {count}개"
            cb = QCheckBox(label)
            cb.setEnabled(True)
            # 폴더에 들어 있는 문서 형식을 기본으로 모두 선택 (한글·엑셀·PPT 혼합 폴더 대응)
            cb.setChecked(True)
            cb.toggled.connect(self._on_ext_filter_changed)
            self.ext_checkboxes[ext] = cb
            r = idx // col_count
            c = idx % col_count
            ext_grid.addWidget(cb, r, c)

        ext_scroll.setWidget(ext_container)
        ext_lay.addWidget(ext_scroll)
        self._update_ext_title()
        layout.addWidget(ext_frame)

        # 3. AI 업무분류 자동 정리 및 미리보기 영역
        ai_frame = QFrame()
        ai_frame.setObjectName("ai_frame")
        ai_frame.setStyleSheet(
            f"QFrame#ai_frame {{ background-color: {panel}; border: 1px solid {line}; border-radius: 8px; }}"
        )
        ai_lay = QVBoxLayout(ai_frame)
        ai_lay.setContentsMargins(12, 10, 12, 10)
        ai_lay.setSpacing(8)

        ai_top = QHBoxLayout()
        ai_top.setSpacing(8)
        self.lbl_ai_status = QLabel("• 업무분류 미리보기: 배정될 업무분류 셀을 더블클릭하여 직접 수정할 수 있습니다")
        self.lbl_ai_status.setFont(f_bold)
        self.lbl_ai_status.setStyleSheet("border: none;")
        ai_top.addWidget(self.lbl_ai_status)
        ai_top.addStretch(1)

        self.bulk_conflict_combo = QComboBox()
        self.bulk_conflict_combo.addItem("중복 일괄 처리", "none")
        self.bulk_conflict_combo.addItem("모두 건너뛰기", "skip")
        self.bulk_conflict_combo.addItem("모두 덮어쓰기", "overwrite")
        self.bulk_conflict_combo.addItem("모두 이름 바꿔 복사", "rename")
        self.bulk_conflict_combo.setFixedWidth(scale_px(140))
        self.bulk_conflict_combo.setFixedHeight(btn_h)
        self.bulk_conflict_combo.setToolTip("중복된 파일들의 처리 방법을 한 번에 지정합니다.")
        self.bulk_conflict_combo.activated.connect(self._on_bulk_conflict_selected)
        ai_top.addWidget(self.bulk_conflict_combo)

        self.btn_reset_folder_cats = QPushButton("폴더 구조 그대로")
        self.btn_reset_folder_cats.setFixedHeight(btn_h)
        self.btn_reset_folder_cats.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_reset_folder_cats.setStyleSheet(f"""
            QPushButton {{
                background-color: {panel};
                border: 1px solid {line};
                border-radius: 6px;
                color: {text};
                padding: 0px 12px;
                font-family: {ff_css};
                font-size: {fs_11}px;
                font-weight: 600;
            }}
            QPushButton:hover {{
                background-color: {panel_alt};
            }}
        """)
        self.btn_reset_folder_cats.clicked.connect(self._populate_preview_table_default)
        ai_top.addWidget(self.btn_reset_folder_cats)

        self.btn_run_ai = QPushButton("AI 업무분류 자동 정리")
        self.btn_run_ai.setFixedHeight(btn_h)
        self.btn_run_ai.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_run_ai.setStyleSheet(f"""
            QPushButton {{
                background-color: {accent};
                color: #FFFFFF;
                border: 1px solid {accent};
                border-radius: 6px;
                padding: 0px 14px;
                font-family: {ff_css};
                font-size: {fs_11}px;
                font-weight: 600;
            }}
            QPushButton:hover {{
                background-color: {accent};
                border: 1px solid {panel_alt};
                opacity: 0.95;
            }}
            QPushButton:disabled {{
                background-color: {line};
                color: {muted};
                border: 1px solid {line};
            }}
        """)
        self.btn_run_ai.clicked.connect(self._on_run_ai_classify)
        ai_top.addWidget(self.btn_run_ai)
        ai_lay.addLayout(ai_top)

        self.preview_table = QTableWidget(0, 6)
        self.preview_table.setFont(f_table)
        self.preview_table.setWordWrap(False)
        self.preview_table.setHorizontalHeaderLabels(["순번", "기존 폴더", "매칭될 업무분류", "비교", "파일명", "중복 시"])
        self.preview_table.verticalHeader().setVisible(False)
        self.preview_table.verticalHeader().setDefaultSectionSize(row_h)
        self.preview_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.preview_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.preview_table.setCornerButtonEnabled(False)

        from taskcalendar.memo_report_generator import _NoBarListSelectionDelegate
        self.preview_table.setItemDelegate(
            _NoBarListSelectionDelegate(self.preview_table, sel_bg=accent_soft, sel_fg=text)
        )
        self.preview_table.itemChanged.connect(self._on_preview_item_changed)

        hh = self.preview_table.horizontalHeader()
        hh.setFixedHeight(hdr_h)
        hh.setDefaultAlignment(Qt.AlignmentFlag.AlignCenter)
        hh.setHighlightSections(False)
        hh.setStretchLastSection(False)
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        hh.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        hh.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        hh.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)
        self.preview_table.setColumnWidth(0, scale_px(42))
        self.preview_table.setColumnWidth(1, scale_px(140))
        self.preview_table.setColumnWidth(2, scale_px(150))
        self.preview_table.setColumnWidth(3, scale_px(48))
        self.preview_table.setColumnWidth(5, scale_px(120))
        ai_lay.addWidget(self.preview_table, 1)

        layout.addWidget(ai_frame, 1)

        # 4. 하단 옵션 행 (최상위 분류명 / 분류 등록 방식 / 첨부 보관)
        opt_frame = QFrame()
        opt_frame.setObjectName("opt_frame")
        opt_frame.setStyleSheet(
            f"QFrame#opt_frame {{ background-color: {panel}; border: 1px solid {line}; border-radius: 8px; }}"
        )
        opt_lay = QVBoxLayout(opt_frame)
        opt_lay.setContentsMargins(12, 8, 12, 8)
        opt_lay.setSpacing(6)

        # 분류 기준 + 신규 폴더명 + 기존 항목 덮어쓰기
        cat_layout = QHBoxLayout()
        cat_layout.setSpacing(8)
        lbl_root_cat = QLabel("분류 기준")
        lbl_root_cat.setFont(f_bold)
        lbl_root_cat.setStyleSheet("border: none;")
        cat_layout.addWidget(lbl_root_cat)

        self.classify_mode_combo = QComboBox()
        self.classify_mode_combo.addItem("기존 폴더 사용", "existing")
        self.classify_mode_combo.addItem("신규 폴더 생성", "new")
        self.classify_mode_combo.setFixedWidth(scale_px(150))
        self.classify_mode_combo.setFixedHeight(btn_h)
        self.classify_mode_combo.setToolTip("미리보기 표의 업무분류 기본값을 한 번에 지정합니다.")
        self.classify_mode_combo.currentIndexChanged.connect(self._on_classify_mode_changed)
        cat_layout.addWidget(self.classify_mode_combo)

        self.new_cat_input = QLineEdit(self._initial_category_name or self.folder_path.name)
        self.new_cat_input.setFixedHeight(btn_h)
        self.new_cat_input.setVisible(False)
        self.new_cat_input.setPlaceholderText("새 업무분류명")
        self.new_cat_input.setToolTip("'신규 폴더 생성' 선택 시 사용할 업무분류명")
        self.new_cat_input.textChanged.connect(self._on_new_cat_name_changed)
        cat_layout.addWidget(self.new_cat_input, 1)

        opt_lay.addLayout(cat_layout)

        self.cb_attachments = QCheckBox()
        self.cb_attachments.setChecked(self._initial_copy_attachments)

        self.cb_schedules = QCheckBox()
        self.cb_schedules.setChecked(True)

        self.cb_linked_tasks = QCheckBox()
        self.cb_linked_tasks.setChecked(True)

        self.cb_bookmarks = QCheckBox()
        self.cb_bookmarks.setChecked(True)

        self.cb_browser_memos = QCheckBox()
        self.cb_browser_memos.setChecked(True)

        meta_grid = QGridLayout()
        meta_grid.setContentsMargins(0, 4, 0, 0)
        meta_grid.setHorizontalSpacing(16)
        meta_grid.setVerticalSpacing(6)
        meta_grid.addWidget(self._make_opt_row(self.cb_attachments, "첨부파일 가져오기 (문서별 첨부파일 복원)", "attachments"), 0, 0)
        meta_grid.addWidget(self._make_opt_row(self.cb_schedules, "연계 일정 가져오기 (캘린더 연동)", "schedules"), 0, 1)
        meta_grid.addWidget(self._make_opt_row(self.cb_linked_tasks, "연계 문서 가져오기 (Task 연계)", "linked_tasks"), 1, 0)
        meta_grid.addWidget(self._make_opt_row(self.cb_bookmarks, "책갈피(북마크) 가져오기", "bookmarks"), 1, 1)
        meta_grid.addWidget(self._make_opt_row(self.cb_browser_memos, "브라우저 페이지 메모 가져오기", "browser_memos"), 2, 0, 1, 2)
        opt_lay.addLayout(meta_grid)

        layout.addWidget(opt_frame)

        # 5. 하단 버튼
        btn_layout = QHBoxLayout()
        btn_layout.addStretch(1)

        btn_cancel = QPushButton("취소")
        btn_cancel.setFixedSize(scale_px(90), scale_px(32))
        btn_cancel.clicked.connect(self.reject)
        btn_layout.addWidget(btn_cancel)

        btn_ok = QPushButton("업무 등록 시작")
        btn_ok.setFixedSize(scale_px(120), scale_px(32))
        btn_ok.setStyleSheet(f"""
            QPushButton {{
                border: none;
                border-radius: 6px;
                background-color: {accent};
                color: #FFFFFF;
                font-family: {ff_css};
                font-size: {fs_12}px;
                font-weight: 600;
            }}
            QPushButton:hover {{
                opacity: 0.92;
            }}
        """)
        btn_ok.clicked.connect(self._on_accept)
        btn_layout.addWidget(btn_ok)
        layout.addLayout(btn_layout)

    def _get_filtered_files(self) -> list[Path]:
        selected = {ext for ext, cb in self.ext_checkboxes.items() if cb.isChecked()}
        return [
            f for f in self.all_files
            if (f.suffix.lower() in selected or (not f.suffix and "확장자 없음" in selected))
        ]

    def _update_ext_title(self) -> None:
        selected_cnt = sum(1 for cb in self.ext_checkboxes.values() if cb.isChecked())
        total_cnt = len(self.ext_checkboxes) if self.ext_checkboxes else len(self.ext_counter)
        if selected_cnt == total_cnt:
            self.lbl_ext_title.setText(f"• 등록할 파일 형식 선택 ({total_cnt}개)")
        else:
            self.lbl_ext_title.setText(f"• 등록할 파일 형식 선택 ({selected_cnt}개 / 전체 {total_cnt}개)")

    def _on_ext_filter_changed(self) -> None:
        self._update_ext_title()
        if self._use_ai_map:
            self._render_table_rows(self._ai_category_details)
        else:
            self._populate_preview_table_default()

    def _populate_preview_table_default(self) -> None:
        self._use_ai_map = False
        self._ai_category_details: dict[str, dict[str, str]] = {}
        files = self._get_filtered_files()
        mode = str(self.classify_mode_combo.currentData() or "existing")
        new_name = (self.new_cat_input.text().strip() or self.folder_path.name)
        for fp in files:
            if mode == "new":
                sub = new_name
            else:
                try:
                    rel_p = fp.parent.relative_to(self.folder_path).as_posix()
                    sub = rel_p if rel_p not in (".", "") else self.folder_path.name
                except Exception:
                    sub = self.folder_path.name
            self._ai_category_details[str(fp)] = {
                "category": sub,
                "reason": "",
            }
        mode_label = "기존 폴더 사용" if mode == "existing" else f"신규 폴더 생성 ({new_name})"
        self.lbl_ai_status.setText(
            f"• 업무분류 미리보기: 대상 {len(files)}개 파일   |   분류 기준: {mode_label}"
        )
        self._render_table_rows(self._ai_category_details)

    def _on_classify_mode_changed(self) -> None:
        is_new = str(self.classify_mode_combo.currentData() or "existing") == "new"
        self.new_cat_input.setVisible(is_new)
        if not self._use_ai_map:
            self._populate_preview_table_default()

    def _on_new_cat_name_changed(self, _text: str = "") -> None:
        if str(self.classify_mode_combo.currentData() or "existing") == "new" and not self._use_ai_map:
            self._populate_preview_table_default()

    def _render_table_rows(self, details_map: dict[str, dict[str, str]]) -> None:
        files = self._get_filtered_files()
        self._table_files = files
        self.preview_table.blockSignals(True)
        try:
            self.preview_table.setRowCount(len(files))
            f_row = make_ui_font_like(9.0)  # Pretendard
            muted = self.palette.get("text_muted", self.palette.get("muted", "#64748B"))
            accent = self.palette.get("accent", "#2563EB")

            for row_idx, fp in enumerate(files):
                try:
                    rel_dir = str(fp.parent.relative_to(self.folder_path)).replace("\\", "/")
                    if rel_dir == ".":
                        rel_dir = self.folder_path.name
                except Exception:
                    rel_dir = self.folder_path.name

                info = details_map.get(str(fp)) or {"category": rel_dir, "reason": ""}
                cat_val = info.get("category", rel_dir)

                it_no = QTableWidgetItem(str(row_idx + 1))
                it_no.setFont(f_row)
                it_no.setForeground(QColor(muted))
                it_no.setFlags(it_no.flags() & ~Qt.ItemFlag.ItemIsEditable)
                it_no.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.preview_table.setItem(row_idx, 0, it_no)

                it_folder = QTableWidgetItem(rel_dir)
                it_folder.setFont(f_row)
                it_folder.setForeground(QColor(muted))
                it_folder.setFlags(it_folder.flags() & ~Qt.ItemFlag.ItemIsEditable)
                it_folder.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                self.preview_table.setItem(row_idx, 1, it_folder)

                it_cat = QTableWidgetItem(cat_val)
                it_cat.setFont(f_row)
                it_cat.setForeground(QColor(accent))
                it_cat.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                self.preview_table.setItem(row_idx, 2, it_cat)

                same = rel_dir.strip().lower() == cat_val.strip().lower()
                it_cmp = QTableWidgetItem("=" if same else "<>")
                it_cmp.setFont(f_row)
                it_cmp.setForeground(QColor("#059669" if same else "#DC2626"))
                it_cmp.setFlags(it_cmp.flags() & ~Qt.ItemFlag.ItemIsEditable)
                it_cmp.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.preview_table.setItem(row_idx, 3, it_cmp)

                it_name = QTableWidgetItem(fp.name)
                it_name.setFont(f_row)
                it_name.setFlags(it_name.flags() & ~Qt.ItemFlag.ItemIsEditable)
                it_name.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                self.preview_table.setItem(row_idx, 4, it_name)

                target_dir = self._target_dir_for_category(cat_val)
                conflict = bool(target_dir and (target_dir / fp.name).exists())
                combo = self._make_conflict_combo(conflict, f_row)
                self.preview_table.setCellWidget(row_idx, 5, combo)
        finally:
            self.preview_table.blockSignals(False)

    def _target_dir_for_category(self, cat_val: str) -> Path | None:
        manager = self.parent()
        tab_id = getattr(manager, "_active_category_tab_id", None)
        if tab_id is None:
            return None
        try:
            return work_files.category_dir(str(tab_id), cat_val)
        except Exception:
            return None

    def _make_conflict_combo(self, conflict: bool, font) -> QComboBox:
        combo = QComboBox()
        combo.addItem("해당 없음", "none")
        combo.addItem("건너뛰기", "skip")
        combo.addItem("덮어쓰기", "overwrite")
        combo.addItem("이름 바꿔 복사", "rename")
        combo.setFont(font)
        combo.setFixedHeight(22)
        combo.setCurrentIndex(1 if conflict else 0)
        combo.setEnabled(conflict)
        panel = self.palette.get("panel", "#FFFFFF")
        line = self.palette.get("line", "#CBD5E1")
        text = self.palette.get("text", "#0F172A")
        combo.setStyleSheet(
            f"QComboBox {{ background-color: {panel}; color: {text}; border: 1px solid {line}; "
            "border-radius: 4px; padding: 0px 4px; }"
        )
        return combo

    def _refresh_row_conflict(self, row: int) -> None:
        cat_item = self.preview_table.item(row, 2)
        name_item = self.preview_table.item(row, 4)
        if not cat_item or not name_item:
            return
        target_dir = self._target_dir_for_category(cat_item.text().strip())
        conflict = bool(target_dir and (target_dir / name_item.text()).exists())
        combo = self.preview_table.cellWidget(row, 5)
        if isinstance(combo, QComboBox):
            combo.setEnabled(conflict)
            if not conflict:
                combo.setCurrentIndex(0)
            elif combo.currentData() in (None, "none"):
                combo.setCurrentIndex(1)

    def _on_bulk_conflict_selected(self, index: int) -> None:
        action = str(self.bulk_conflict_combo.itemData(index) or "none")
        if action in ("skip", "overwrite", "rename"):
            for row in range(self.preview_table.rowCount()):
                combo = self.preview_table.cellWidget(row, 5)
                if isinstance(combo, QComboBox) and combo.isEnabled():
                    idx = combo.findData(action)
                    if idx >= 0:
                        combo.setCurrentIndex(idx)
        self.bulk_conflict_combo.blockSignals(True)
        self.bulk_conflict_combo.setCurrentIndex(0)
        self.bulk_conflict_combo.blockSignals(False)

    def _on_preview_item_changed(self, item) -> None:
        if item is None or item.column() != 2:
            return
        row = item.row()
        folder_item = self.preview_table.item(row, 1)
        folder = folder_item.text().strip() if folder_item else ""
        cat = item.text().strip()
        same = folder.lower() == cat.lower()
        self.preview_table.blockSignals(True)
        try:
            comp = self.preview_table.item(row, 3)
            if comp is None:
                comp = QTableWidgetItem()
                comp.setFont(item.font())
                comp.setFlags(comp.flags() & ~Qt.ItemFlag.ItemIsEditable)
                comp.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.preview_table.setItem(row, 3, comp)
            comp.setText("=" if same else "<>")
            comp.setForeground(QColor("#059669" if same else "#DC2626"))
        finally:
            self.preview_table.blockSignals(False)
        self._refresh_row_conflict(row)

    def _on_run_ai_classify(self) -> None:
        files = self._get_filtered_files()
        if not files:
            self.lbl_ai_status.setText("• 분석할 대상 파일이 없습니다")
            return

        from taskcalendar.ai_assistant import AIChatWorker, AIConfigManager
        from taskcalendar.work_smart_tools import (
            build_folder_ai_classify_messages,
            classify_folder_files_heuristic,
            get_ai_connection_status,
            parse_folder_ai_classify_response,
        )

        st = get_ai_connection_status()
        if not st.get("connected"):
            details = classify_folder_files_heuristic(
                self.folder_path, files, self.existing_categories
            )
            self._apply_classification_result(details, is_ai=False)
            return

        if self._ai_worker and self._ai_worker.isRunning():
            return

        try:
            cfg = {**AIConfigManager.load(force_reload=True), "stream": False, "timeout_sec": 25}
            messages = build_folder_ai_classify_messages(
                self.folder_path, files, self.existing_categories
            )
            self._ai_worker = AIChatWorker(messages, cfg, self)

            panel = self.palette.get("panel", "#FFFFFF")
            panel_alt = self.palette.get("panel_alt", "#F1F5F9")
            line = self.palette.get("line", "#CBD5E1")
            text = self.palette.get("text", "#0F172A")
            accent = self.palette.get("accent", "#2563EB")
            ff_css = font_family_css()
            fs_12 = scale_px(12)
            fs_11 = scale_px(11)

            progress = QProgressDialog(self)
            progress.setWindowTitle("AI 업무분류 분석")
            progress.setLabelText(
                f"AI가 {len(files)}개 파일과 폴더 구조를 분석하고 있습니다...\n잠시만 기다려주세요."
            )
            progress.setCancelButtonText("취소")
            progress.setRange(0, 100)
            progress.setValue(10)
            progress.setWindowModality(Qt.WindowModality.WindowModal)
            progress.setMinimumDuration(0)
            progress.resize(scale_px(420), scale_px(130))
            progress.setStyleSheet(f"""
                QProgressDialog {{
                    background-color: {panel};
                    border: 1px solid {line};
                    border-radius: 8px;
                }}
                QLabel {{
                    color: {text};
                    font-family: {ff_css};
                    font-size: {fs_12}px;
                    background: transparent;
                }}
                QProgressBar {{
                    border: 1px solid {line};
                    border-radius: 4px;
                    text-align: center;
                    background-color: {panel_alt};
                    color: {text};
                    font-family: {ff_css};
                    font-size: {fs_11}px;
                    height: 20px;
                }}
                QProgressBar::chunk {{
                    background-color: {accent};
                    border-radius: 3px;
                }}
                QPushButton {{
                    background-color: {panel};
                    border: 1px solid {line};
                    border-radius: 4px;
                    color: {text};
                    padding: 4px 12px;
                    font-family: {ff_css};
                    font-size: {fs_11}px;
                }}
                QPushButton:hover {{
                    background-color: {panel_alt};
                }}
            """)

            anim_timer = QTimer(self)

            def _tick():
                if progress.wasCanceled():
                    anim_timer.stop()
                    return
                cur = progress.value()
                if cur < 35:
                    progress.setLabelText(f"AI가 {len(files)}개 파일과 폴더 구조를 분석하고 있습니다...")
                    progress.setValue(cur + 4)
                elif cur < 70:
                    progress.setLabelText("문서 내용 및 공공 업무 표준 분류 매핑 중...")
                    progress.setValue(cur + 3)
                elif cur < 92:
                    progress.setLabelText("최적 업무분류 및 사유를 생성하고 있습니다...")
                    progress.setValue(cur + 2)

            anim_timer.timeout.connect(_tick)
            anim_timer.start(250)

            def _clean_up():
                try:
                    anim_timer.stop()
                except Exception:
                    pass
                try:
                    progress.setValue(100)
                    progress.close()
                except Exception:
                    pass
                self.btn_run_ai.setEnabled(True)

            def _on_ok(raw_resp: str) -> None:
                _clean_up()
                details = parse_folder_ai_classify_response(
                    raw_resp, files, self.folder_path, self.existing_categories
                )
                self._apply_classification_result(details, is_ai=True)

            def _on_err(err_msg: str) -> None:
                _clean_up()
                logger.warning("Folder AI classify failed (%s), using smart classifier.", err_msg)
                details = classify_folder_files_heuristic(
                    self.folder_path, files, self.existing_categories
                )
                self._apply_classification_result(details, is_ai=False)

            def _on_cancel():
                try:
                    anim_timer.stop()
                except Exception:
                    pass
                self.btn_run_ai.setEnabled(True)
                if self._ai_worker:
                    try:
                        self._ai_worker.finished_ok.disconnect()
                        self._ai_worker.error_occurred.disconnect()
                    except Exception:
                        pass
                    self._ai_worker = None
                self.lbl_ai_status.setText("• AI 분석이 취소되었습니다")

            progress.canceled.connect(_on_cancel)
            self._ai_worker.finished_ok.connect(_on_ok)
            self._ai_worker.error_occurred.connect(_on_err)

            self.btn_run_ai.setEnabled(False)
            self.lbl_ai_status.setText(f"• AI가 {len(files)}개 파일과 폴더 구조를 분석하여 업무분류를 정리하고 있습니다...")
            progress.show()
            QApplication.processEvents()
            self._ai_worker.start()
        except Exception as e:
            self.btn_run_ai.setEnabled(True)
            details = classify_folder_files_heuristic(
                self.folder_path, files, self.existing_categories
            )
            self._apply_classification_result(details, is_ai=False)

    def _apply_classification_result(self, details: dict[str, dict[str, str]], is_ai: bool) -> None:
        self._use_ai_map = True
        self._ai_category_details = details
        self._render_table_rows(details)
        unique_cats = sorted({v.get("category", "") for v in details.values() if v.get("category")})
        mode_str = "AI 분석 완료" if is_ai else "스마트 키워드 분석 완료"
        self.lbl_ai_status.setText(
            f"• {mode_str}: 총 {len(details)}개 파일 → {len(unique_cats)}개 업무분류로 자동 정리됨"
        )

    def _select_all_exts(self) -> None:
        for cb in self.ext_checkboxes.values():
            cb.blockSignals(True)
            cb.setChecked(True)
            cb.blockSignals(False)
        self._on_ext_filter_changed()

    def _clear_all_exts(self) -> None:
        for cb in self.ext_checkboxes.values():
            cb.blockSignals(True)
            cb.setChecked(False)
            cb.blockSignals(False)
        self._on_ext_filter_changed()

    def _select_doc_exts(self) -> None:
        for ext, cb in self.ext_checkboxes.items():
            cb.blockSignals(True)
            cb.setChecked(ext.lower() in self.EDITOR_DOC_EXTS)
            cb.blockSignals(False)
        self._on_ext_filter_changed()

    def _on_accept(self) -> None:
        selected = {ext for ext, cb in self.ext_checkboxes.items() if cb.isChecked()}
        if not selected:
            QMessageBox.warning(self, "선택 오류", "최소 1개 이상의 파일 형식을 선택해주세요.")
            return
        self.selected_extensions = selected

        # 테이블에서 사용자가 직접 수정한 업무분류까지 반영하여 최종 맵 구성
        final_map: dict[str, str] = {}
        for row_idx, fp in enumerate(self._table_files):
            item = self.preview_table.item(row_idx, 2)
            cat_txt = item.text().strip() if item else ""
            if cat_txt:
                final_map[str(fp)] = cat_txt
        self._ai_category_map = final_map

        # 행별 중복 처리 선택값 수집
        conflict_actions: dict[str, str] = {}
        for row_idx, fp in enumerate(self._table_files):
            combo = self.preview_table.cellWidget(row_idx, 5)
            if isinstance(combo, QComboBox):
                action = str(combo.currentData() or "none")
                if action in ("skip", "overwrite", "rename"):
                    conflict_actions[str(fp)] = action
        self._conflict_actions = conflict_actions
        self.accept()

    def get_selected_extensions(self) -> set[str]:
        return self.selected_extensions

    def get_category_name(self) -> str:
        return self.get_new_category_name()

    def get_classify_mode(self) -> str:
        return str(self.classify_mode_combo.currentData() or "existing")

    def get_new_category_name(self) -> str:
        return self.new_cat_input.text().strip() or self.folder_path.name

    def get_conflict_actions(self) -> dict[str, str]:
        return dict(self._conflict_actions)

    def should_copy_attachments(self) -> bool:
        return self.cb_attachments.isChecked()

    def should_import_schedules(self) -> bool:
        return self.cb_schedules.isChecked()

    def should_import_linked_tasks(self) -> bool:
        return self.cb_linked_tasks.isChecked()

    def should_import_bookmarks(self) -> bool:
        return self.cb_bookmarks.isChecked()

    def should_import_browser_memos(self) -> bool:
        return self.cb_browser_memos.isChecked()

    def is_ai_classified(self) -> bool:
        return self._use_ai_map

    def use_top_level_categories(self) -> bool:
        return True

    def get_file_category_map(self) -> dict[str, str]:
        return dict(self._ai_category_map)



def export_sheet_to_pdf(sheet: WorkSheetData, dest_path: Path | str) -> bool:
    """단위 업무 시트를 A4 정형 보고서 형태의 벡터 PDF로 내보내기"""
    try:
        dest_p = Path(dest_path)
        dest_p.parent.mkdir(parents=True, exist_ok=True)

        writer = QPdfWriter(str(dest_p))
        writer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
        writer.setResolution(300)
        writer.setPageMargins(QMarginsF(15, 15, 15, 15), QPageLayout.Unit.Millimeter)

        title = html.escape(sheet.title or "무제 업무")
        category = html.escape(sheet.category or "일반")
        assignee = html.escape(sheet.assignee or "-")
        cycle = html.escape(sheet.cycle or "-")
        deadline = html.escape(sheet.deadline or "-")

        body_content = ""
        if sheet.content_html and len(sheet.content_html.strip()) > 20:
            body_content = sheet.content_html
        else:
            txt = sheet.content_text or ""
            paragraphs = []
            for line in txt.splitlines():
                if line.strip():
                    paragraphs.append(f"<p style='margin: 4px 0; line-height: 1.6;'>{html.escape(line)}</p>")
                else:
                    paragraphs.append("<p style='margin: 4px 0;'>&nbsp;</p>")
            body_content = "".join(paragraphs) if paragraphs else "<p style='color: #94A3B8;'>(내용 없음)</p>"

        html_doc = f"""
        <html>
        <head>
            <style>
                body {{ font-family: 'Malgun Gothic', sans-serif; font-size: 10.5pt; color: #1E293B; }}
                h1 {{ font-size: 18pt; color: #0F172A; border-bottom: 2px solid #0284C7; padding-bottom: 8px; margin-bottom: 14px; }}
                table.meta {{ width: 100%; border-collapse: collapse; margin-bottom: 18px; font-size: 9.5pt; }}
                table.meta th {{ background-color: #F1F5F9; border: 1px solid #CBD5E1; padding: 5px 8px; text-align: left; width: 15%; color: #475569; }}
                table.meta td {{ border: 1px solid #CBD5E1; padding: 5px 8px; width: 35%; color: #1E293B; }}
                div.content {{ font-size: 10.5pt; line-height: 1.6; margin-top: 10px; }}
            </style>
        </head>
        <body>
            <h1>{title}</h1>
            <table class="meta">
                <tr>
                    <th>업무 분류</th><td>{category}</td>
                    <th>담 당 자</th><td>{assignee}</td>
                </tr>
                <tr>
                    <th>업무 주기</th><td>{cycle}</td>
                    <th>마감 기한</th><td>{deadline}</td>
                </tr>
            </table>
            <div class="content">
                {body_content}
            </div>
        </body>
        </html>
        """
        doc = QTextDocument()
        doc.setHtml(html_doc)
        doc.print_(writer)
        return True
    except Exception as e:
        logger.exception("Failed to export sheet to PDF: %s", e)
        return False


def export_sheet_to_hwpx(sheet: WorkSheetData, dest_path: Path | str) -> bool:
    """단위 업무 시트를 한컴오피스 호환 HWPX 문서로 내보내기"""
    try:
        dest_p = Path(dest_path)
        dest_p.parent.mkdir(parents=True, exist_ok=True)

        # 1. 시트에 이미 HWPX 바이너리 blob이 존재하는 경우 그대로 저장
        if sheet.hwpx_blob:
            dest_p.write_bytes(sheet.hwpx_blob)
            return True

        # 2. HWPX blob이 없으면 표준 빈 HWPX 문서로 생성하여 저장
        blob = work_files.build_empty_hwpx(sheet.title or "새 업무")
        dest_p.write_bytes(blob)
        sheet.hwpx_blob = blob
        return True
    except Exception as e:
        logger.exception("Failed to export sheet to HWPX: %s", e)
        return False


class WorkFileSyncDialog(QDialog):
    """
    work/ 폴더와 DB 업무문서가 어긋난 항목을 순차(2단계)로 처리하는 대화상자.
    1단계: DB에는 있지만 파일이 없음 → 무시 / 삭제 / 파일로 생성 / 폴더로 생성 / 기존 항목과 연결
    2단계: 파일은 있지만 DB에 없음 → 무시 / 새 업무로 등록 / 기존 업무에 연결
    상단 '전체 적용'으로 여러 항목을 한 번에 같은 처리로 지정할 수 있다.
    """

    def __init__(self, parent=None, missing_docs=None, new_files=None, palette=None, tabs=None, categories=None):
        super().__init__(parent)
        from PySide6.QtWidgets import QComboBox, QDialogButtonBox, QScrollArea, QStackedWidget

        self._missing = missing_docs or []
        self._new = new_files or []
        self._doc_combos: dict = {}
        self._file_combos: dict = {}
        self._step = 0
        self._tab_list = list(tabs or [])
        self._tabs = {str(t.get("id")): str(t.get("name") or t.get("id")) for t in self._tab_list}
        cats = list(categories or [])
        self._cat_by_name = {c.get("name"): c for c in cats}
        self._cat_by_id = {c.get("id"): c for c in cats}

        self.setWindowTitle("업무 파일 동기화")
        self.setMinimumWidth(760)
        self.setMinimumHeight(600)
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 14)
        root.setSpacing(10)

        self._stack = QStackedWidget()
        both = bool(self._missing) and bool(self._new)
        self._pages = []
        if self._missing:
            lbl = "1단계 · DB에는 있지만 파일이 없음" if both else "DB에는 있지만 파일이 없음"
            self._pages.append(self._build_missing_page(QComboBox, lbl))
        if self._new:
            lbl = "2단계 · 파일은 있지만 DB에 없음" if both else "파일은 있지만 DB에 없음"
            self._pages.append(self._build_new_page(QComboBox, lbl))
        if not self._pages:  # 이론상 없음(불일치가 있어야 창이 뜸)
            self._pages.append(self._build_missing_page(QComboBox, "DB에는 있지만 파일이 없음"))
        for _w in self._pages:
            self._stack.addWidget(_w)
        root.addWidget(self._stack, 1)
        for _cb in self._doc_combos.values():
            _cb.currentIndexChanged.connect(self._refresh_all_link_options)
        self._refresh_all_link_options()

        nav = QHBoxLayout()
        self._btn_prev = QPushButton("← 이전")
        self._btn_prev.clicked.connect(lambda: self._goto(self._step - 1))
        self._btn_next = QPushButton("다음 →")
        self._btn_next.clicked.connect(lambda: self._goto(self._step + 1))
        nav.addWidget(self._btn_prev)
        nav.addWidget(self._btn_next)
        nav.addStretch(1)
        btns = QDialogButtonBox()
        btns.addButton("적용", QDialogButtonBox.ButtonRole.AcceptRole)
        btns.addButton("나중에", QDialogButtonBox.ButtonRole.RejectRole)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        nav.addWidget(btns)
        root.addLayout(nav)
        self._goto(0)

    def _make_action_combo(self, QComboBox, kind: str, fpath: str = "", is_dir: bool = False):
        cb = QComboBox()
        cb.setMinimumWidth(220)
        cb.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        cb.setMinimumContentsLength(16)
        if kind == "missing":
            # 업무문서(파일) 전용 → '파일로 생성'만. (폴더를 파일로/파일을 폴더로 금지)
            cb.addItem("무시(그대로 두기)", ("ignore", None))
            cb.addItem("삭제 처리", ("delete", None))
            cb.addItem("파일로 생성", ("create_file", None))
            for f in self._new:
                if not f.get("is_dir"):  # 파일 ↔ 파일만 연결
                    cb.addItem(f"→ 연결: 📄 {f['stem']}{f['ext']}", ("link", str(f["path"])))
        else:
            cb.addItem("무시", ("ignore", None))
            cb.addItem("새 업무로 등록", ("register", fpath))
            if not is_dir:  # 파일만 기존 업무(파일)에 연결
                for doc in self._missing:
                    cb.addItem(f"→ 연결: {doc.get('title')}", ("link_doc", doc.get("id")))
        return cb

    def _cat_levels(self, name_or_path: str) -> list:
        """분류명 또는 경로 문자열 → 단계 이름 목록([최상위 … 해당 분류])."""
        s = (name_or_path or "").strip()
        if not s:
            return ["-"]
        if "/" in s:  # 스캔이 준 경로(예: '재무/예산 편성')는 그대로 단계로 분해
            return [p for p in s.split("/") if p] or ["-"]
        row = self._cat_by_name.get(s)
        if not row:
            return [s]
        out, seen = [], set()
        cur = row
        while cur and cur.get("id") not in seen:
            seen.add(cur.get("id"))
            out.append(str(cur.get("name")))
            cur = self._cat_by_id.get(cur.get("parent_id")) if cur.get("parent_id") else None
        out.reverse()
        return out or [s]

    def _build_tree(self, entries: list, kind: str, QComboBox):
        """그룹은 탭으로, 분류는 상위 폴더까지 중첩 트리로 표시(좌측 업무분류와 같은 순서)."""
        from PySide6.QtWidgets import QTabWidget

        tabs = QTabWidget()
        tab_list = self._tab_list or [{"id": None, "name": "전체"}]
        for t in tab_list:
            tid = t.get("id")
            if tid is None:
                ents = list(entries)
            else:
                ents = [e for e in entries if str(e.get("group") or "1") == str(tid)]
            if not ents:
                continue
            tree = QTreeWidget()
            tree.setColumnCount(2)
            tree.setHeaderLabels(["분류 / 업무", "처리"])
            tree.setColumnWidth(0, 360)
            tree.header().setStretchLastSection(True)
            nodes: dict = {}
            for e in ents:
                catname = e.get("category_name") or e.get("category") or "-"
                parent_item = None
                key_path = ""
                for lvl in self._cat_levels(catname):
                    key_path = f"{key_path}/{lvl}".strip("/")
                    if key_path not in nodes:
                        item = QTreeWidgetItem([f"📁 {lvl}", ""])
                        if parent_item is None:
                            tree.addTopLevelItem(item)
                        else:
                            parent_item.addChild(item)
                        nodes[key_path] = item
                    parent_item = nodes[key_path]
                if kind == "missing":
                    it = QTreeWidgetItem([f"📄 {e.get('title')}", ""])
                    combo = self._make_action_combo(QComboBox, "missing")
                    # 같은 파일명이 있으면 기본으로 연결 지정
                    want = work_files.sheet_file_stem(e.get("title") or "")
                    for i in range(combo.count()):
                        d = combo.itemData(i)
                        if d and d[0] == "link" and Path(d[1]).stem == want:
                            combo.setCurrentIndex(i)
                            break
                    self._doc_combos[e.get("id")] = combo
                else:
                    icon = "📁" if e.get("is_dir") else "📄"
                    it = QTreeWidgetItem([f"{icon} {e['stem']}{e['ext']}", ""])
                    combo = self._make_action_combo(QComboBox, "new", str(e["path"]), bool(e.get("is_dir")))
                    self._file_combos[str(e["path"])] = combo
                (parent_item or tree.invisibleRootItem()).addChild(it)
                tree.setItemWidget(it, 1, combo)
            tree.expandAll()
            tabs.addTab(tree, str(t.get("name") or tid))
        return tabs

    def _build_missing_page(self, QComboBox, label: str = "DB에는 있지만 파일이 없음"):
        page = QWidget()
        v = QVBoxLayout(page)
        head = QLabel(f"■ {label} ({len(self._missing)})")
        head.setStyleSheet("font-weight: bold;")
        v.addWidget(head)
        v.addWidget(QLabel("'파일로 생성' / '삭제' 하거나, 이름이 바뀐 경우 '연결'로 지정하세요. (업무문서는 파일)"))
        bulk = QHBoxLayout()
        bulk.addWidget(QLabel("전체 적용:"))
        self._bulk_missing = QComboBox()
        for label, data in (("— 선택 —", None), ("전체 무시", ("ignore", None)), ("전체 삭제", ("delete", None)),
                            ("전체 파일로 생성", ("create_file", None))):
            self._bulk_missing.addItem(label, data)
        b_btn = QPushButton("적용")
        b_btn.clicked.connect(lambda: self._apply_bulk(self._doc_combos, self._bulk_missing))
        bulk.addWidget(self._bulk_missing)
        bulk.addWidget(b_btn)
        bulk.addStretch(1)
        v.addLayout(bulk)
        if self._missing:
            v.addWidget(self._build_tree(self._missing, "missing", QComboBox), 1)
        else:
            v.addWidget(QLabel("(해당 없음)"), 1)
        return page

    def _build_new_page(self, QComboBox, label: str = "파일은 있지만 DB에 없음"):
        page = QWidget()
        v = QVBoxLayout(page)
        head = QLabel(f"■ {label} ({len(self._new)})")
        head.setStyleSheet("font-weight: bold;")
        v.addWidget(head)
        v.addWidget(QLabel("새 업무로 등록하거나, 이름이 바뀐 경우 기존 업무에 연결하세요. (📄 파일 / 📁 폴더)"))
        bulk = QHBoxLayout()
        bulk.addWidget(QLabel("전체 적용:"))
        self._bulk_new = QComboBox()
        for label, data in (("— 선택 —", None), ("전체 무시", ("ignore", None)), ("전체 새 업무로 등록", ("register", None))):
            self._bulk_new.addItem(label, data)
        b_btn = QPushButton("적용")
        b_btn.clicked.connect(lambda: self._apply_bulk(self._file_combos, self._bulk_new))
        bulk.addWidget(self._bulk_new)
        bulk.addWidget(b_btn)
        bulk.addStretch(1)
        v.addLayout(bulk)
        if self._new:
            v.addWidget(self._build_tree(self._new, "new", QComboBox), 1)
        else:
            v.addWidget(QLabel("(해당 없음)"), 1)
        return page

    def _apply_bulk(self, combos, bulk_combo):
        action = bulk_combo.currentData()
        if not action:
            return
        want = action[0]
        for cb in combos.values():
            for i in range(cb.count()):
                data = cb.itemData(i)
                if data and data[0] == want:
                    cb.setCurrentIndex(i)
                    break

    def _refresh_all_link_options(self) -> None:
        """연결 후보 중복 제거 — 한 행에서 고른 파일은 다른 행의 후보에서 빠진다."""
        claimed: set = set()
        for did, cb in self._doc_combos.items():
            cur = cb.currentData()
            cur_path = cur[1] if (cur and cur[0] == "link") else None
            own = cur_path if (cur_path and cur_path not in claimed) else None
            if own:
                claimed.add(own)
            cb.blockSignals(True)
            cb.clear()
            cb.addItem("무시(그대로 두기)", ("ignore", None))
            cb.addItem("삭제 처리", ("delete", None))
            cb.addItem("파일로 생성", ("create_file", None))
            for f in self._new:
                if f.get("is_dir"):
                    continue
                p = str(f["path"])
                if p in claimed and p != own:
                    continue
                cb.addItem(f"→ 연결: 📄 {f['stem']}{f['ext']}", ("link", p))
            target = ("link", own) if own else (cur if (cur and cur[0] != "link") else ("ignore", None))
            for i in range(cb.count()):
                if cb.itemData(i) == target:
                    cb.setCurrentIndex(i)
                    break
            cb.blockSignals(False)

    def _goto(self, step: int) -> None:
        multi = len(self._pages) > 1
        n = max(1, len(self._pages))
        step = max(0, min(n - 1, step))
        self._step = step
        self._stack.setCurrentIndex(step)
        self._btn_prev.setVisible(multi)
        self._btn_next.setVisible(multi)
        self._btn_prev.setEnabled(multi and step > 0)
        self._btn_next.setEnabled(multi and step < n - 1)

    def get_result(self) -> dict:
        links: dict = {}
        deleted: list = []
        create_file: list = []
        create_folder: list = []
        register: list = []
        for doc_id, cb in self._doc_combos.items():
            action, payload = cb.currentData() or ("ignore", None)
            if action == "delete":
                deleted.append(doc_id)
            elif action == "create_file":
                create_file.append(doc_id)
            elif action == "create_folder":
                create_folder.append(doc_id)
            elif action == "link" and payload:
                links[doc_id] = payload
        for fpath, cb in self._file_combos.items():
            action, payload = cb.currentData() or ("ignore", None)
            if action == "register" and payload:
                register.append(payload)
            elif action == "link_doc" and payload is not None and payload not in links:
                links[payload] = fpath
        linked = set(links.values())
        register = [r for r in register if r not in linked]
        return {"links": links, "deleted": deleted, "create_file": create_file,
                "create_folder": create_folder, "register": register}


class WorkExportWizardDialog(QDialog):
    """
    2단계 내보내기 마법사 모달 다이얼로그:
    - 1단계: 업무 분류 및 문서 선택 (체크리스트 트리) + 첨부파일 포함 여부
    - 2단계: 내보내기 형식(HWPX / PDF), 대상 저장 폴더, 분류별 하위 폴더 생성 여부
    - 실행: QProgressDialog 연동 및 저장 폴더 열기 안내
    """

    def __init__(self, parent=None, sheets: list[WorkSheetData] | None = None, categories: list[dict] | None = None, palette: dict | None = None, tabs: list[dict] | None = None, repository=None):
        super().__init__(parent)
        self.sheets = sheets or []
        self.categories = categories or []
        self.palette = palette or {}
        self.tabs = tabs or []
        self.repository = repository or getattr(parent, "repository", None)

        self.setWindowTitle("업무 및 편람 내보내기 마법사")
        self.setMinimumWidth(600)
        self.setMinimumHeight(560)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)

        self._init_ui()

    def _group_name(self, category_name: str) -> str:
        """분류가 속한 그룹(하단 탭)의 표시 이름. 내보내기 폴더명 복원에 사용."""
        try:
            tid = None
            for c in self.categories:
                if c.get("name") == category_name:
                    tid = c.get("tab_id")
                    break
            for t in self.tabs:
                if t.get("id") == tid:
                    return str(t.get("name") or "")
        except Exception:
            pass
        return ""

    def _init_ui(self) -> None:
        bg = self.palette.get("bg", "#F8FAFC")
        panel = self.palette.get("panel", "#FFFFFF")
        panel_alt = self.palette.get("panel_alt", "#F1F5F9")
        line = self.palette.get("line", "#CBD5E1")
        text = self.palette.get("text", "#0F172A")
        muted = self.palette.get("text_muted", "#64748B")
        accent = self.palette.get("accent", "#0284C7")

        self.setStyleSheet(f"""
            QDialog {{
                background-color: {bg};
                color: {text};
            }}
            QLabel {{
                color: {text};
            }}
            QPushButton {{
                background-color: {panel};
                border: 1px solid {line};
                border-radius: 4px;
                color: {text};
                font-size: 12px;
                padding: 0px 8px;
            }}
            QPushButton:hover {{
                background-color: {panel_alt};
            }}
            QTreeWidget {{
                background-color: {panel};
                border: 1px solid {line};
                border-radius: 6px;
                color: {text};
                padding: 4px;
            }}
            QRadioButton, QCheckBox {{
                color: {text};
                font-size: 12px;
                spacing: 6px;
            }}
        """)

        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(18, 16, 18, 16)
        main_layout.setSpacing(12)

        # 상단 스텝 안내 바
        self.step_label = QLabel("<b>1단계 / 2단계:</b> 내보낼 업무 및 첨부파일 선택")
        self.step_label.setStyleSheet(f"font-size: 13px; color: {accent};")
        main_layout.addWidget(self.step_label)

        self.stacked = QStackedWidget()
        main_layout.addWidget(self.stacked, 1)

        # -------------------------------------------------------------
        # STEP 1: 업무 분류 및 문서 선택
        # -------------------------------------------------------------
        step1_widget = QWidget()
        s1_layout = QVBoxLayout(step1_widget)
        s1_layout.setContentsMargins(0, 0, 0, 0)
        s1_layout.setSpacing(10)

        s1_top = QHBoxLayout()
        s1_top.addWidget(QLabel("내보낼 업무 문서를 선택하세요:"))
        s1_top.addStretch(1)

        btn_check_all = QPushButton("전체 선택")
        btn_check_all.setFixedHeight(22)
        btn_check_all.setStyleSheet("font-size: 11px; padding: 2px 8px;")
        btn_check_all.clicked.connect(self._check_all_items)
        s1_top.addWidget(btn_check_all)

        btn_uncheck_all = QPushButton("전체 해제")
        btn_uncheck_all.setFixedHeight(22)
        btn_uncheck_all.setStyleSheet("font-size: 11px; padding: 2px 8px;")
        btn_uncheck_all.clicked.connect(self._uncheck_all_items)
        s1_top.addWidget(btn_uncheck_all)
        s1_layout.addLayout(s1_top)

        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.itemChanged.connect(self._on_tree_item_changed)
        self._populate_tree()
        s1_layout.addWidget(self.tree, 1)

        opt_frame = QFrame()
        opt_frame.setStyleSheet(f"background-color: {panel}; border: 1px solid {line}; border-radius: 6px; padding: 10px;")
        opt_layout = QVBoxLayout(opt_frame)
        opt_layout.setContentsMargins(6, 6, 6, 6)
        opt_layout.setSpacing(6)

        lbl_opt = QLabel("<b>함께 내보낼 연계 데이터 선택:</b>")
        lbl_opt.setStyleSheet(f"color: {accent}; font-size: 12px; border: none;")
        opt_layout.addWidget(lbl_opt)

        opt_grid = QGridLayout()
        opt_grid.setContentsMargins(0, 0, 0, 0)
        opt_grid.setHorizontalSpacing(16)
        opt_grid.setVerticalSpacing(6)

        self.cb_include_attachments = QCheckBox("📎 첨부파일 포함 (문서별 첨부폴더로 구성)")
        self.cb_include_attachments.setChecked(True)
        opt_grid.addWidget(self.cb_include_attachments, 0, 0)

        self.cb_include_schedules = QCheckBox("📅 연계 일정 포함 (캘린더 연계 일정 데이터)")
        self.cb_include_schedules.setChecked(True)
        opt_grid.addWidget(self.cb_include_schedules, 0, 1)

        self.cb_include_documents = QCheckBox("📑 연계 문서 포함 (Task 연계 문서 링크)")
        self.cb_include_documents.setChecked(True)
        opt_grid.addWidget(self.cb_include_documents, 1, 0)

        self.cb_include_bookmarks = QCheckBox("🔖 하이라이트 북마크 포함 (본문 발췌 목록)")
        self.cb_include_bookmarks.setChecked(True)
        opt_grid.addWidget(self.cb_include_bookmarks, 1, 1)

        self.cb_include_browser_memos = QCheckBox("🌐 브라우저 페이지 메모 포함 (work/browser 메모 및 웹 연계 정보)")
        self.cb_include_browser_memos.setChecked(True)
        opt_grid.addWidget(self.cb_include_browser_memos, 2, 0, 1, 2)

        opt_layout.addLayout(opt_grid)
        s1_layout.addWidget(opt_frame)
        self.stacked.addWidget(step1_widget)

        # -------------------------------------------------------------
        # STEP 2: 포맷 및 저장 경로 선택
        # -------------------------------------------------------------
        step2_widget = QWidget()
        s2_layout = QVBoxLayout(step2_widget)
        s2_layout.setContentsMargins(0, 0, 0, 0)
        s2_layout.setSpacing(14)

        # 포맷 그룹 (테두리 없음)
        format_group_box = QFrame()
        format_group_box.setStyleSheet(f"background-color: {panel}; border: none; border-radius: 6px; padding: 12px;")
        f_layout = QVBoxLayout(format_group_box)
        f_layout.setSpacing(6)
        lbl_f = QLabel("<b>내보내기 문서 형식 선택</b>")
        lbl_f.setStyleSheet(f"color: {accent}; font-size: 12px; border: none;")
        f_layout.addWidget(lbl_f)

        # 라디오버튼 – 선택 시 자신의 스타일로 직접 강조 (동그라미 없는 모던 카드형 선택)
        _rb_sel = f"""
            QRadioButton {{
                padding: 10px 16px;
                border: 2px solid {accent};
                border-radius: 6px;
                background-color: {panel_alt};
                color: {text};
                font-size: 12px;
                font-weight: bold;
            }}
            QRadioButton::indicator {{
                width: 0px;
                height: 0px;
                border: none;
                background: transparent;
            }}
        """
        _rb_unsel = f"""
            QRadioButton {{
                padding: 10px 16px;
                border: 1px solid {line};
                border-radius: 6px;
                background-color: {panel};
                color: {text};
                font-size: 12px;
                font-weight: normal;
            }}
            QRadioButton:hover {{
                border-color: {accent};
                background-color: {panel_alt};
            }}
            QRadioButton::indicator {{
                width: 0px;
                height: 0px;
                border: none;
                background: transparent;
            }}
        """

        self.rb_hwpx = QRadioButton("한글 문서 (.hwpx / .hwp)  –  한글에서 바로 편집 가능한 정형 문서")
        self.rb_hwpx.setChecked(True)
        self.rb_pdf = QRadioButton("PDF 문서 (.pdf)  –  깔끔한 인쇄 및 배포용 A4 표준 문서")
        self.format_btn_group = QButtonGroup(self)
        self.format_btn_group.addButton(self.rb_hwpx)
        self.format_btn_group.addButton(self.rb_pdf)

        def _update_rb_style():
            self.rb_hwpx.setStyleSheet(_rb_sel if self.rb_hwpx.isChecked() else _rb_unsel)
            self.rb_pdf.setStyleSheet(_rb_sel if self.rb_pdf.isChecked() else _rb_unsel)

        self.rb_hwpx.toggled.connect(lambda _: _update_rb_style())
        self.rb_pdf.toggled.connect(lambda _: _update_rb_style())
        _update_rb_style()

        f_layout.addWidget(self.rb_hwpx)
        f_layout.addWidget(self.rb_pdf)
        s2_layout.addWidget(format_group_box)

        # 저장 폴더 그룹 (테두리 없음)
        dir_group_box = QFrame()
        dir_group_box.setStyleSheet(f"background-color: {panel}; border: none; border-radius: 6px; padding: 12px;")
        d_layout = QVBoxLayout(dir_group_box)
        d_layout.setSpacing(8)
        lbl_d = QLabel("<b>저장 대상 폴더 지정</b>")
        lbl_d.setStyleSheet(f"color: {accent}; font-size: 12px; border: none;")
        d_layout.addWidget(lbl_d)

        dir_h = QHBoxLayout()
        default_dir = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation) or str(Path.home())
        self.dest_dir_input = QLineEdit(str(Path(default_dir) / "업무편람_내보내기"))
        self.dest_dir_input.setFixedHeight(32)
        self.dest_dir_input.setStyleSheet(f"background-color: {panel_alt}; border: 1px solid {line}; border-radius: 4px; padding: 4px 8px;")
        dir_h.addWidget(self.dest_dir_input, 1)

        btn_browse = QPushButton("찾아보기...")
        btn_browse.setFixedSize(90, 32)
        btn_browse.setStyleSheet(f"""
            QPushButton {{
                border: 1px solid {line};
                border-radius: 4px;
                background-color: {panel};
                color: {accent};
                font-size: 12px;
                padding: 0 8px;
                min-height: 32px;
                max-height: 32px;
            }}
            QPushButton:hover {{
                background-color: {panel_alt};
            }}
        """)
        btn_browse.clicked.connect(self._on_browse_dest_dir)
        dir_h.addWidget(btn_browse)
        d_layout.addLayout(dir_h)

        self.cb_subfolders = QCheckBox("업무 분류(카테고리)별로 하위 폴더를 생성하여 정리")
        self.cb_subfolders.setChecked(True)
        d_layout.addWidget(self.cb_subfolders)
        s2_layout.addWidget(dir_group_box)

        s2_layout.addStretch(1)
        self.stacked.addWidget(step2_widget)

        # -------------------------------------------------------------
        # 하단 탐색 버튼 – 모두 32px 높이 통일 및 일관된 스타일
        # -------------------------------------------------------------
        _BTN_W, _BTN_H = 90, 32
        _btn_nav_style = f"""
            QPushButton {{
                background-color: #FFFFFF;
                border: 1px solid {line};
                border-radius: 4px;
                color: {text};
                font-size: 12px;
                font-weight: normal;
                padding: 0px 8px;
                min-height: 32px;
                max-height: 32px;
            }}
            QPushButton:hover {{
                background-color: {panel_alt};
            }}
        """
        _btn_accent_ss = f"""
            QPushButton {{
                background-color: {accent};
                border: 1px solid {accent};
                border-radius: 4px;
                color: #FFFFFF;
                font-size: 12px;
                font-weight: bold;
                padding: 0px 8px;
                min-height: 32px;
                max-height: 32px;
            }}
            QPushButton:hover {{
                background-color: #0274AD;
                border-color: #0274AD;
            }}
        """

        btn_nav_layout = QHBoxLayout()
        self.btn_cancel = QPushButton("취소")
        self.btn_cancel.setFixedSize(_BTN_W, _BTN_H)
        self.btn_cancel.setStyleSheet(_btn_nav_style)
        self.btn_cancel.clicked.connect(self.reject)
        btn_nav_layout.addWidget(self.btn_cancel)

        btn_nav_layout.addStretch(1)

        self.btn_prev = QPushButton("◀ 이전")
        self.btn_prev.setFixedSize(_BTN_W, _BTN_H)
        self.btn_prev.setStyleSheet(_btn_nav_style)
        self.btn_prev.clicked.connect(self._go_prev_step)
        self.btn_prev.hide()
        btn_nav_layout.addWidget(self.btn_prev)

        self.btn_next = QPushButton("다음 ▶")
        self.btn_next.setFixedSize(110, _BTN_H)
        self.btn_next.setStyleSheet(_btn_accent_ss)
        self.btn_next.clicked.connect(self._go_next_step)
        nav = btn_nav_layout
        nav.addWidget(self.btn_next)

        main_layout.addLayout(btn_nav_layout)


    def _populate_tree(self) -> None:
        self.tree.blockSignals(True)
        self.tree.clear()

        cat_map: dict[str, QTreeWidgetItem] = {}
        for c in self.categories:
            c_name = c["name"]
            c_item = QTreeWidgetItem([f"📁 {c_name}"])
            c_item.setFlags(c_item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            c_item.setCheckState(0, Qt.CheckState.Checked)
            font = c_item.font(0)
            font.setBold(True)
            c_item.setFont(0, font)
            cat_map[c_name] = c_item
            self.tree.addTopLevelItem(c_item)

        for s in self.sheets:
            c_name = s.category or "일반"
            if c_name not in cat_map:
                c_item = QTreeWidgetItem([f"📁 {c_name}"])
                c_item.setFlags(c_item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                c_item.setCheckState(0, Qt.CheckState.Checked)
                font = c_item.font(0)
                font.setBold(True)
                c_item.setFont(0, font)
                cat_map[c_name] = c_item
                self.tree.addTopLevelItem(c_item)

            parent_item = cat_map[c_name]
            doc_item = QTreeWidgetItem([f"📄 {s.title}"])
            doc_item.setFlags(doc_item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            doc_item.setCheckState(0, Qt.CheckState.Checked)
            doc_item.setData(0, Qt.ItemDataRole.UserRole, s)
            parent_item.addChild(doc_item)

        self.tree.expandAll()
        self.tree.blockSignals(False)

    def _on_tree_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        state = item.checkState(0)
        # 카테고리 체크 시 모든 자식 문서 일괄 반영
        if item.childCount() > 0:
            self.tree.blockSignals(True)
            for i in range(item.childCount()):
                item.child(i).setCheckState(0, state)
            self.tree.blockSignals(False)

    def _check_all_items(self) -> None:
        self.tree.blockSignals(True)
        for i in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(i)
            top.setCheckState(0, Qt.CheckState.Checked)
            for j in range(top.childCount()):
                top.child(j).setCheckState(0, Qt.CheckState.Checked)
        self.tree.blockSignals(False)

    def _uncheck_all_items(self) -> None:
        self.tree.blockSignals(True)
        for i in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(i)
            top.setCheckState(0, Qt.CheckState.Unchecked)
            for j in range(top.childCount()):
                top.child(j).setCheckState(0, Qt.CheckState.Unchecked)
        self.tree.blockSignals(False)

    def _get_selected_sheets(self) -> list[WorkSheetData]:
        selected: list[WorkSheetData] = []
        for i in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(i)
            for j in range(top.childCount()):
                ch = top.child(j)
                if ch.checkState(0) == Qt.CheckState.Checked:
                    s = ch.data(0, Qt.ItemDataRole.UserRole)
                    if isinstance(s, WorkSheetData):
                        selected.append(s)
        return selected

    def _go_next_step(self) -> None:
        if self.stacked.currentIndex() == 0:
            sheets = self._get_selected_sheets()
            if not sheets:
                QMessageBox.warning(self, "선택 오류", "내보낼 업무 문서를 1개 이상 선택해주세요.")
                return
            self.stacked.setCurrentIndex(1)
            self.step_label.setText("<b>2단계 / 2단계:</b> 내보내기 형식 및 저장 폴더 지정")
            self.btn_prev.show()
            self.btn_next.setText("내보내기 실행")
        else:
            self._execute_export()

    def _go_prev_step(self) -> None:
        if self.stacked.currentIndex() == 1:
            self.stacked.setCurrentIndex(0)
            self.step_label.setText("<b>1단계 / 2단계:</b> 내보낼 업무 및 첨부파일 선택")
            self.btn_prev.hide()
            self.btn_next.setText("다음 ▶")

    def _on_browse_dest_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "저장 폴더 선택", self.dest_dir_input.text())
        if d:
            self.dest_dir_input.setText(d)

    def _execute_export(self) -> None:
        dest_dir_str = self.dest_dir_input.text().strip()
        if not dest_dir_str:
            QMessageBox.warning(self, "입력 오류", "저장 대상 폴더를 지정해주세요.")
            return

        dest_root = Path(dest_dir_str)
        try:
            dest_root.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            QMessageBox.critical(self, "폴더 오류", f"저장 폴더를 생성할 수 없습니다:\n{e}")
            return

        sheets = self._get_selected_sheets()
        total = len(sheets)
        is_hwpx = self.rb_hwpx.isChecked()
        include_attachments = self.cb_include_attachments.isChecked()
        include_schedules = self.cb_include_schedules.isChecked()
        include_documents = self.cb_include_documents.isChecked()
        include_bookmarks = self.cb_include_bookmarks.isChecked()
        include_browser_memos = self.cb_include_browser_memos.isChecked()
        use_subfolders = self.cb_subfolders.isChecked()

        # 브라우저 메모 수집 및 복사
        all_browser_memos = []
        if include_browser_memos:
            try:
                all_browser_memos = work_files.load_browser_memos()
                if all_browser_memos:
                    export_browser_dir = dest_root / "browser"
                    export_browser_dir.mkdir(parents=True, exist_ok=True)
                    work_files.export_browser_memos_to_file(
                        export_browser_dir / "page_memos.json", all_browser_memos
                    )
            except Exception as e:
                logger.warning("Failed to export browser memos: %s", e)

        # 각 업무 문서별 연계 메타데이터 수집
        docs_meta = []
        for s in sheets:
            doc_entry = {
                "title": s.title,
                "category": s.category,
                "group": self._group_name(s.category),
                "cycle": getattr(s, "cycle", "수시"),
            }
            if include_schedules and self.repository and s.db_id:
                try:
                    sched_items = self.repository.list_entries_for_work(work_id=s.db_id, work_title=s.title)
                    doc_entry["schedules"] = [
                        {
                            "title": ent.title,
                            "start_date": ent.start_date,
                            "end_date": ent.end_date,
                            "content_text": ent.content_text,
                            "is_lunar": ent.is_lunar,
                            "is_event": ent.is_event,
                            "is_task": ent.is_task,
                            "repeat_rule": ent.repeat_rule,
                            "category": ent.category,
                            "color": ent.color,
                            "reminder_minutes": ent.reminder_minutes,
                            "cycle": ent.cycle,
                            "source_type": ent.source_type,
                        }
                        for ent in sched_items
                    ]
                except Exception as ex:
                    logger.warning("Failed to collect schedules for export: %s", ex)

            if include_documents and self.repository and s.db_id:
                try:
                    linked_items = self.repository.list_linked_entries_for_work(work_id=s.db_id, entry_type="task")
                    doc_entry["linked_tasks"] = [
                        {
                            "entry_id": lnk.entry_id,
                            "title": lnk.title,
                            "entry_type": lnk.entry_type,
                            "start_date": getattr(lnk, "start_date", ""),
                            "category": getattr(lnk, "category", ""),
                        }
                        for lnk in linked_items
                    ]
                except Exception as ex:
                    logger.warning("Failed to collect linked tasks for export: %s", ex)

            if include_bookmarks:
                try:
                    p_loader = getattr(self.parent(), "_load_sheet_bookmarks", None)
                    bmarks = p_loader(s) if p_loader else getattr(s, "_bookmarks", [])
                    if bmarks:
                        doc_entry["bookmarks"] = list(bmarks)
                except Exception as ex:
                    logger.warning("Failed to collect bookmarks for export: %s", ex)

            docs_meta.append(doc_entry)

        # 내보내기 전용 구조/매핑 정의 파일(work.json) 저장
        try:
            wj = {
                "version": 2,
                "exported_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "options": {
                    "include_attachments": include_attachments,
                    "include_schedules": include_schedules,
                    "include_documents": include_documents,
                    "include_bookmarks": include_bookmarks,
                    "include_browser_memos": include_browser_memos,
                },
                "groups": [{"id": t.get("id"), "name": t.get("name")} for t in self.tabs],
                "categories": [
                    {"name": c.get("name"), "parent": c.get("parent_name"), "group": c.get("tab_id")}
                    for c in self.categories
                ],
                "documents": docs_meta,
                "browser_memos": all_browser_memos if include_browser_memos else [],
            }
            (dest_root / "work.json").write_text(
                json.dumps(wj, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception as e:
            logger.warning("Failed to write work.json: %s", e)

        progress = QProgressDialog("업무 문서를 내보내는 중입니다...", "취소", 0, total, self)
        progress.setWindowTitle("업무 내보내기 진행")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setValue(0)
        progress.resize(460, 130)
        progress.show()
        QApplication.processEvents()

        success_count = 0
        for i, s in enumerate(sheets):
            if progress.wasCanceled():
                break

            progress.setLabelText(f"[{i + 1}/{total}] '{s.title}' 내보내는 중...")
            progress.setValue(i)
            QApplication.processEvents()

            # 대상 서브폴더 결정
            if use_subfolders:
                clean_cat = "".join(c for c in (s.category or "일반") if c not in r'\/:*?"<>|').strip() or "일반"
                grp = "".join(c for c in self._group_name(s.category) if c not in r'\/:*?"<>|').strip()
                target_dir = (dest_root / grp / clean_cat) if grp else (dest_root / clean_cat)
            else:
                target_dir = dest_root
            target_dir.mkdir(parents=True, exist_ok=True)

            clean_title = "".join(c for c in (s.title or "무제") if c not in r'\/:*?"<>|').strip() or "무제"
            if is_hwpx:
                ext = ".hwp" if (s.title.lower().endswith(".hwp") and not s.title.lower().endswith(".hwpx")) else ".hwpx"
                target_file = target_dir / f"{clean_title}{ext}"
                ok = export_sheet_to_hwpx(s, target_file)
            else:
                target_file = target_dir / f"{clean_title}.pdf"
                ok = export_sheet_to_pdf(s, target_file)

            if ok:
                success_count += 1

            # 첨부파일 내보내기
            if include_attachments and s.attachments:
                att_dir = target_dir / "attachments" / clean_title
                for att in s.attachments:
                    if att.get("type") == "folder" or att.get("file_type") == "folder":
                        continue
                    src_path = att.get("path")
                    if src_path and Path(src_path).exists():
                        subfolder = (att.get("folder_path") or "").strip().replace("\\", "/").strip("/")
                        att_target_dir = att_dir / subfolder if subfolder else att_dir
                        att_target_dir.mkdir(parents=True, exist_ok=True)
                        dest_att_file = att_target_dir / Path(src_path).name
                        try:
                            shutil.copy2(src_path, dest_att_file)
                        except Exception as e:
                            logger.warning(f"Failed to copy attachment during export: {e}")

        progress.setValue(total)
        self.accept()

        res = QMessageBox.information(
            self.parent(),
            "내보내기 완료",
            f"총 {success_count}건의 업무 문서가 성공적으로 내보내졌습니다.\n\n저장 경로:\n{dest_root}",
            QMessageBox.StandardButton.Open | QMessageBox.StandardButton.Ok,
        )
        if res == QMessageBox.StandardButton.Open:
            try:
                os.startfile(str(dest_root))
            except Exception:
                pass


class WorkDocSelectDialog(QDialog):
    """현재 업무에 연결할 문서(Task)를 검색하고 다중 선택하는 대화상자"""

    def __init__(
        self,
        parent: QWidget | None,
        repository: EncryptedRepository,
        initial_entry_ids: list[int] | None = None,
        palette: dict[str, str] | None = None,
        title: str = "연결할 관련 문서 선택",
    ) -> None:
        super().__init__(parent)
        self.repository = repository
        self.palette = palette or {}
        self.selected_entry_ids: list[int] = list(initial_entry_ids or [])
        self.setWindowTitle(title)
        self.resize(520, 560)
        self.setMinimumSize(420, 420)
        bg = self.palette.get("bg", "#F8FAFC")
        text = self.palette.get("text", "#1F2328")
        self.setStyleSheet(f"QDialog {{ background-color: {bg}; color: {text}; font-family: {font_family_css()}; }}")

        self._init_ui()
        self._populate_task_list()

    def _init_ui(self) -> None:
        panel = self.palette.get("panel", "#FFFFFF")
        panel_alt = self.palette.get("panel_alt", "#F1F5F9")
        text = self.palette.get("text", "#1F2328")
        line = self.palette.get("line", "#CBD5E1")
        accent = self.palette.get("accent", "#2563EB")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        # 상단 검색창
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("🔍  문서 제목, 분류, 기안자, 내용 검색...")
        self.search_input.setFixedHeight(30)
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setStyleSheet(f"""
            QLineEdit {{
                background-color: {panel};
                color: {text};
                border: 1px solid {line};
                border-radius: 6px;
                padding: 4px 8px;
                font-size: 12px;
            }}
            QLineEdit:focus {{
                border-color: {accent};
            }}
        """)
        self.search_input.textChanged.connect(self._filter_list)
        layout.addWidget(self.search_input)

        # 문서 목록 리스트 위젯 (체크박스)
        self.doc_list = QListWidget()
        self.doc_list.setStyleSheet(f"""
            QListWidget {{
                background-color: {panel};
                color: {text};
                border: 1px solid {line};
                border-radius: 6px;
                padding: 4px;
                font-size: 12px;
                outline: none;
            }}
            QListWidget::item {{
                height: 30px;
                padding: 2px 6px;
                border-radius: 4px;
            }}
            QListWidget::item:hover {{
                background-color: {panel_alt};
            }}
            QListWidget::item:selected {{
                background-color: {panel_alt};
                color: {text};
            }}
        """)
        layout.addWidget(self.doc_list, 1)

        # 빠른 선택 및 하단 액션 버튼
        bottom_row = QHBoxLayout()
        bottom_row.setSpacing(8)

        btn_all = QPushButton("전체 선택")
        btn_all.setFixedHeight(28)
        btn_all.setStyleSheet(f"background-color: {panel_alt}; color: {text}; border: 1px solid {line}; border-radius: 6px; padding: 0 10px; font-size: 11px;")
        btn_all.clicked.connect(lambda: self._set_all_checks(True))
        bottom_row.addWidget(btn_all)

        btn_none = QPushButton("선택 해제")
        btn_none.setFixedHeight(28)
        btn_none.setStyleSheet(f"background-color: {panel_alt}; color: {text}; border: 1px solid {line}; border-radius: 6px; padding: 0 10px; font-size: 11px;")
        btn_none.clicked.connect(lambda: self._set_all_checks(False))
        bottom_row.addWidget(btn_none)

        bottom_row.addStretch(1)

        btn_cancel = QPushButton("취소")
        btn_cancel.setFixedHeight(28)
        btn_cancel.setStyleSheet(f"background-color: {panel}; color: {text}; border: 1px solid {line}; border-radius: 6px; padding: 0 14px; font-size: 12px;")
        btn_cancel.clicked.connect(self.reject)
        bottom_row.addWidget(btn_cancel)

        btn_ok = QPushButton("연결 확인")
        btn_ok.setFixedHeight(28)
        btn_ok.setStyleSheet(f"background-color: {accent}; color: #FFFFFF; border: 1px solid {accent}; border-radius: 6px; padding: 0 16px; font-size: 12px; font-weight: bold;")
        btn_ok.clicked.connect(self._on_accept)
        bottom_row.addWidget(btn_ok)

        layout.addLayout(bottom_row)

    def _populate_task_list(self) -> None:
        self.doc_list.clear()
        if not self.repository:
            return
        from taskcalendar.models import EntryType
        all_entries = self.repository.list_all_entries()
        tasks = [e for e in all_entries if e.entry_type == EntryType.TASK]
        # 최신 생성순 또는 날짜순 정렬
        tasks.sort(key=lambda t: (t.day or t.start_date or (t.created_at.date() if t.created_at else date.min)), reverse=True)

        for task in tasks:
            cat = task.memo_group or "일반"
            author = f" [{task.assignee}]" if task.assignee else ""
            d_str = ""
            if task.day or task.start_date:
                tgt_d = task.day or task.start_date
                d_str = f" ({tgt_d.strftime('%m.%d')})"

            display_txt = f"[{cat}] {task.title}{author}{d_str}"
            item = QListWidgetItem(display_txt)
            item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsUserCheckable)
            is_checked = task.entry_id in self.selected_entry_ids
            item.setCheckState(Qt.CheckState.Checked if is_checked else Qt.CheckState.Unchecked)
            item.setData(Qt.ItemDataRole.UserRole, task.entry_id)
            item.setData(Qt.ItemDataRole.UserRole + 1, task)
            tip = f"제목: {task.title}\n분류: {cat}\n기안자: {task.assignee or '-'}\n일자: {task.day or task.start_date or '-'}\n내용: {task.description or '(없음)'}"
            item.setToolTip(tip)
            self.doc_list.addItem(item)

    def _filter_list(self, text: str) -> None:
        q = text.strip().lower()
        for i in range(self.doc_list.count()):
            item = self.doc_list.item(i)
            task = item.data(Qt.ItemDataRole.UserRole + 1)
            if not task:
                continue
            matched = (
                not q
                or (q in (task.title or "").lower())
                or (q in (task.description or "").lower())
                or (q in (task.assignee or "").lower())
                or (q in (task.memo_group or "").lower())
            )
            item.setHidden(not matched)

    def _set_all_checks(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for i in range(self.doc_list.count()):
            item = self.doc_list.item(i)
            if not item.isHidden():
                item.setCheckState(state)

    def _on_accept(self) -> None:
        self.selected_entry_ids = []
        for i in range(self.doc_list.count()):
            item = self.doc_list.item(i)
            if item.checkState() == Qt.CheckState.Checked:
                eid = item.data(Qt.ItemDataRole.UserRole)
                if eid is not None:
                    self.selected_entry_ids.append(int(eid))
        self.accept()


class _CleanTreeProxyStyle(QProxyStyle):
    """트리 뷰의 OS 기본 포커스 사각 테두리 및 인디케이터 잔상을 깔끔하게 제거하고 드롭 인디케이터를 세련되게 렌더링하는 프록시 스타일"""

    def drawPrimitive(self, element, option, painter, widget=None):
        if element in (QStyle.PrimitiveElement.PE_FrameFocusRect, QStyle.PrimitiveElement.PE_PanelItemViewRow):
            return
        if element == QStyle.PrimitiveElement.PE_IndicatorBranch:
            if option.state & QStyle.State_Children:
                super().drawPrimitive(element, option, painter, widget)
            return
        if element == QStyle.PrimitiveElement.PE_IndicatorItemViewItemDrop:
            # 드래그 앤 드롭 시 위치 표시 테두리/라인 커스텀
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = option.rect
            if rect.height() <= 4:
                # 항목 사이 삽입 라인: 깔끔한 블루 수평선
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor("#2563EB"))
                painter.drawRoundedRect(rect.adjusted(2, 0, -2, 0), 1, 1)
            else:
                # 폴더 위로 드롭 시: 부드러운 라운드 블루 테두리 및 반투명 배경
                painter.setPen(QPen(QColor("#3B82F6"), 1.5))
                painter.setBrush(QColor(59, 130, 246, 25))
                painter.drawRoundedRect(rect.adjusted(1, 1, -2, -1), 4, 4)
            painter.restore()
            return
        super().drawPrimitive(element, option, painter, widget)


class WorkSheetData:
    """단위 업무 시트 메모리 데이터 구조"""

    def __init__(
        self,
        sheet_id: str,
        title: str,
        category: str = "일반 업무",
        category_id: int | None = None,
        cycle: str = "수시",
        assignee: str = "",
        deadline: str = "",
        content_html: str = "",
        content_text: str = "",
        hwpx_blob: bytes | None = None,
        db_id: int | None = None,
        attachments: list[dict] | None = None,
        file_path: str = "",
    ):
        self.db_id = db_id
        self.category_id = category_id
        self.sheet_id = sheet_id
        self.title = title
        self.category = category
        self.cycle = cycle
        self.assignee = assignee
        self.deadline = deadline
        self.content_html = content_html
        self.content_text = content_text
        self.hwpx_blob = hwpx_blob
        self.attachments = attachments or []  # [{"id": 1, "name": "...", "path": "...", "size": "..."}]
        self.file_path = file_path
        self.is_dirty: bool = False


class WorkSnapshotImportDialog(QDialog):
    """업무 인수인계 자료(work 트리)를 불러오기 전에 구조·연계 현황을 트리로 보여주는 창."""

    def __init__(self, parent, root: Path, palette: dict | None = None) -> None:
        super().__init__(parent)
        self.root = Path(root)
        self.palette = palette or {}
        self.groups: list[dict] = []
        self.total_docs = 0
        self.total_categories = 0
        self.total_schedules = 0
        self.total_files = 0
        self.total_linked = 0
        self.total_bookmarks = 0
        self._doc_rows: list[tuple[str, QComboBox]] = []
        self._scan()
        self._init_ui()

    def _scan(self) -> None:
        import json

        wj: dict = {}
        wj_path = self.root / "work.json"
        if wj_path.is_file():
            try:
                wj = json.loads(wj_path.read_text(encoding="utf-8"))
            except Exception:
                wj = {}

        group_names: dict[int, str] = {}
        for g in wj.get("groups", []) or []:
            try:
                group_names[int(g.get("id"))] = str(g.get("name") or g.get("id"))
            except Exception:
                continue
        meta = {str(d.get("title")): d for d in (wj.get("documents") or []) if d.get("title")}

        supported = {
            ".hwpx", ".hwp", ".txt", ".md", ".xlsx", ".xls", ".pptx", ".ppt",
            ".docx", ".doc", ".pdf", ".csv", ".json", ".xml", ".html",
        }
        system_dirs = {"attachments", "templates", "browser"}
        att_root = self.root / "attachments"

        def walk(group_no: str, d: Path, parts: list[str]) -> dict:
            cat = {
                "name": parts[-1] if parts else "", "docs": [], "children": [],
                "sched": 0, "files": 0, "linked": 0, "bookmarks": 0, "docs_count": 0,
            }
            try:
                entries = list(d.iterdir())
            except Exception:
                entries = []
            files = sorted(
                [x for x in entries if x.is_file() and x.suffix.lower() in supported and not x.name.startswith("~$")],
                key=lambda p: p.name,
            )
            for f in files:
                dm = meta.get(f.stem) or {}
                sched = len(dm.get("schedules") or [])
                linked = len(dm.get("linked_tasks") or [])
                bookmarks = len(dm.get("bookmarks") or [])
                att_dir = att_root / group_no
                for p in parts:
                    att_dir = att_dir / p
                att_dir = att_dir / f.stem
                fcount = 0
                if att_dir.is_dir():
                    fcount = sum(1 for x in att_dir.rglob("*") if x.is_file())
                cat["docs"].append({
                    "name": f.stem, "ext": f.suffix.lower(), "sched": sched, "files": fcount,
                    "linked": linked, "bookmarks": bookmarks,
                    "rel": f.relative_to(self.root).as_posix(),
                })
            subdirs = sorted(
                [x for x in entries if x.is_dir() and x.name.lower() not in system_dirs and not x.name.startswith(".")],
                key=lambda p: p.name,
            )
            for sub in subdirs:
                cat["children"].append(walk(group_no, sub, parts + [sub.name]))
            cat["sched"] = sum(x["sched"] for x in cat["docs"]) + sum(c["sched"] for c in cat["children"])
            cat["files"] = sum(x["files"] for x in cat["docs"]) + sum(c["files"] for c in cat["children"])
            cat["linked"] = sum(x["linked"] for x in cat["docs"]) + sum(c["linked"] for c in cat["children"])
            cat["bookmarks"] = sum(x["bookmarks"] for x in cat["docs"]) + sum(c["bookmarks"] for c in cat["children"])
            cat["docs_count"] = len(cat["docs"]) + sum(c["docs_count"] for c in cat["children"])
            return cat

        group_dirs = sorted(
            [p for p in self.root.iterdir() if p.is_dir() and p.name.isdigit()],
            key=lambda p: int(p.name),
        )
        for gd in group_dirs:
            gid = int(gd.name)
            root_cat = walk(gd.name, gd, [])
            group = {
                "name": group_names.get(gid) or gd.name,
                "docs": root_cat["docs"],
                "categories": root_cat["children"],
                "sched": root_cat["sched"],
                "files": root_cat["files"],
                "linked": root_cat["linked"],
                "bookmarks": root_cat["bookmarks"],
                "docs_count": root_cat["docs_count"],
            }
            self.groups.append(group)
            self.total_docs += group["docs_count"]
            self.total_schedules += group["sched"]
            self.total_files += group["files"]
            self.total_linked += group["linked"]
            self.total_bookmarks += group["bookmarks"]

            def count_cats(cat: dict) -> int:
                return 1 + sum(count_cats(c) for c in cat["children"])

            self.total_categories += sum(count_cats(c) for c in group["categories"])

    def _init_ui(self) -> None:
        palette = self.palette
        bg = palette.get("bg", "#F8FAFC")
        panel = palette.get("panel", "#FFFFFF")
        panel_alt = palette.get("panel_alt", "#F1F5F9")
        line = palette.get("line", "#CBD5E1")
        text = palette.get("text", "#0F172A")
        muted = palette.get("text_muted", palette.get("muted", "#64748B"))
        accent = palette.get("accent", "#2563EB")
        ff_css = font_family_css()

        self.setWindowTitle("업무 인수인계 불러오기")
        self.resize(scale_px(840), scale_px(720))
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setStyleSheet(f"""
            QDialog {{ background-color: {bg}; color: {text}; font-family: {ff_css}; }}
            QLabel {{ color: {text}; font-family: {ff_css}; background: transparent; }}
            QTreeWidget {{
                background-color: {panel};
                alternate-background-color: {panel_alt};
                color: {text};
                border: none;
                font-family: {ff_css};
                font-size: {scale_px(10)}px;
                outline: none;
            }}
            QTreeWidget::item {{ height: {scale_px(24)}px; padding: 0px 4px; }}
            QTreeWidget::item:selected {{ background-color: {accent}; color: #FFFFFF; }}
            QHeaderView::section {{
                background-color: {panel_alt};
                color: {muted};
                border: none;
                border-bottom: 1px solid {line};
                padding: 5px 6px;
                font-family: {ff_css};
                font-size: {scale_px(10)}px;
                font-weight: 600;
            }}
            QPushButton {{
                background-color: {panel};
                border: 1px solid {line};
                border-radius: 6px;
                color: {text};
                padding: 0px 14px;
                font-family: {ff_css};
                font-size: {scale_px(11)}px;
                font-weight: 600;
            }}
            QPushButton:hover {{ background-color: {panel_alt}; }}
            QTabWidget {{ border: none; background-color: transparent; }}
            QTabWidget::pane {{
                border: 1px solid {line};
                border-radius: 6px;
                background-color: {panel};
                top: -1px;
            }}
            QTabBar::tab {{
                background-color: {panel_alt};
                color: {muted};
                border: 1px solid {line};
                border-bottom: none;
                padding: 6px 14px;
                margin-right: 2px;
                border-top-left-radius: 6px;
                border-top-right-radius: 6px;
                font-family: {ff_css};
                font-size: {scale_px(10)}px;
            }}
            QTabBar::tab:selected {{ background-color: {panel}; color: {text}; font-weight: 600; }}
            QTabBar::tab:hover {{ background-color: {panel}; }}
            QComboBox {{
                background-color: {panel};
                color: {text};
                border: 1px solid {line};
                border-radius: 4px;
                padding: 0px 6px;
                font-family: {ff_css};
                font-size: {scale_px(10)}px;
            }}
            QComboBox QAbstractItemView {{
                background-color: {panel};
                color: {text};
                selection-background-color: {accent};
                selection-color: #FFFFFF;
            }}
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(10)

        title = QLabel("업무 인수인계 불러오기")
        title.setFont(make_ui_font_like(16, bold=True))
        layout.addWidget(title)

        path_lbl = QLabel(str(self.root))
        path_lbl.setStyleSheet(f"color: {muted}; font-size: {scale_px(10)}px;")
        path_lbl.setWordWrap(True)
        layout.addWidget(path_lbl)

        summary = QLabel(
            f"업무 그룹 <b>{len(self.groups)}</b> · 분류 <b>{self.total_categories}</b> · "
            f"업무 <b>{self.total_docs}</b> · 첨부 <b>{self.total_files}</b> · "
            f"일정 <b>{self.total_schedules}</b> · 문서 <b>{self.total_linked}</b> · 책갈피 <b>{self.total_bookmarks}</b>"
        )
        summary.setStyleSheet(
            f"background-color: {panel}; border: 1px solid {line}; border-radius: 6px; "
            f"padding: 8px 12px; color: {text};"
        )
        layout.addWidget(summary)

        bulk_row = QHBoxLayout()
        bulk_row.setSpacing(8)
        bulk_row.addStretch(1)
        bulk_lbl = QLabel("중복 시 일괄")
        bulk_lbl.setStyleSheet(f"color: {muted}; font-size: {scale_px(10)}px;")
        bulk_row.addWidget(bulk_lbl)
        self.bulk_combo = QComboBox()
        self.bulk_combo.addItem("중복 일괄 처리", "none")
        self.bulk_combo.addItem("모두 건너뛰기", "skip")
        self.bulk_combo.addItem("모두 덮어쓰기", "overwrite")
        self.bulk_combo.addItem("모두 이름 바꿔서 생성", "rename")
        self.bulk_combo.setFixedWidth(scale_px(180))
        self.bulk_combo.setFixedHeight(scale_px(26))
        self.bulk_combo.setToolTip("모든 문서의 중복 처리 방법을 한 번에 지정합니다.")
        self.bulk_combo.activated.connect(self._on_bulk_choice)
        bulk_row.addWidget(self.bulk_combo)
        layout.addLayout(bulk_row)

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.tabBar().setDrawBase(False)
        for group in self.groups:
            tree = QTreeWidget()
            self._setup_tree(tree)
            for doc in group["docs"]:
                self._add_doc(tree, tree, doc)
            for cat in group["categories"]:
                self._add_cat(tree, tree, cat)
            tree.expandAll()
            self.tabs.addTab(tree, f"{group['name']} ({group['docs_count']})")
        layout.addWidget(self.tabs, 1)

        note = QLabel(
            "새 문서는 중복이 없으면 선택과 관계없이 등록됩니다. "
            "기존 업무와 겹치면 오른쪽 선택(건너뛰기·덮어쓰기·이름 바꿔 생성)이 적용됩니다."
        )
        note.setStyleSheet(f"color: {muted}; font-size: {scale_px(10)}px;")
        note.setWordWrap(True)
        layout.addWidget(note)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        btn_cancel = QPushButton("취소")
        btn_cancel.setFixedSize(scale_px(90), scale_px(32))
        btn_cancel.clicked.connect(self.reject)
        buttons.addWidget(btn_cancel)
        btn_ok = QPushButton("인수인계 시작")
        btn_ok.setFixedSize(scale_px(120), scale_px(32))
        btn_ok.setStyleSheet(
            f"QPushButton {{ background-color: {accent}; color: #FFFFFF; border: none; "
            f"border-radius: 6px; font-family: {ff_css}; font-size: {scale_px(11)}px; font-weight: 700; }}"
            f"QPushButton:hover {{ background-color: {accent}; }}"
        )
        btn_ok.setDefault(True)
        btn_ok.clicked.connect(self.accept)
        buttons.addWidget(btn_ok)
        layout.addLayout(buttons)

    def _setup_tree(self, tree: QTreeWidget) -> None:
        tree.setColumnCount(6)
        tree.setHeaderLabels(["업무 분류 / 업무명", "첨부", "일정", "문서", "책갈피", "중복 시"])
        tree.setAlternatingRowColors(True)
        tree.setRootIsDecorated(True)
        tree.setUniformRowHeights(True)
        tree.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        header = tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2, 3, 4, 5):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.Fixed)
        for col, width in ((1, 52), (2, 52), (3, 52), (4, 60), (5, 134)):
            tree.setColumnWidth(col, scale_px(width))

    def _make_choice_combo(self, tree: QTreeWidget) -> QComboBox:
        combo = QComboBox(tree)
        combo.addItem("건너뛰기", "skip")
        combo.addItem("덮어쓰기", "overwrite")
        combo.addItem("이름 바꿔서 생성", "rename")
        combo.setFont(make_ui_font_like(10))
        combo.setFixedHeight(scale_px(22))
        return combo

    def _on_bulk_choice(self, index: int) -> None:
        action = str(self.bulk_combo.itemData(index) or "none")
        if action in ("skip", "overwrite", "rename"):
            for _rel, combo in self._doc_rows:
                idx = combo.findData(action)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
        self.bulk_combo.blockSignals(True)
        self.bulk_combo.setCurrentIndex(0)
        self.bulk_combo.blockSignals(False)

    def _add_doc(self, tree: QTreeWidget, parent, doc: dict) -> None:
        rel = str(doc.get("rel") or doc["name"])
        item = QTreeWidgetItem(parent, [
            f"📄 {doc['name']}{doc['ext']}",
            str(doc["files"]),
            str(doc["sched"]),
            str(doc["linked"]),
            str(doc["bookmarks"]),
            "",
        ])
        item.setFont(0, make_ui_font_like(10))
        item.setData(0, Qt.UserRole, rel)
        for col in (1, 2, 3, 4):
            item.setTextAlignment(col, Qt.AlignmentFlag.AlignCenter)
        combo = self._make_choice_combo(tree)
        tree.setItemWidget(item, 5, combo)
        self._doc_rows.append((rel, combo))

    def _add_cat(self, tree: QTreeWidget, parent, cat: dict) -> None:
        item = QTreeWidgetItem(parent, [f"📂 {cat['name']}", "", "", "", "", ""])
        item.setFont(0, make_ui_font_like(10))
        for doc in cat["docs"]:
            self._add_doc(tree, item, doc)
        for child in cat["children"]:
            self._add_cat(tree, item, child)

    @property
    def choices(self) -> dict[str, str]:
        return {rel: str(combo.currentData() or "skip") for rel, combo in self._doc_rows}


class WorkSheetTabBar(QTabBar):
    """
    엑셀/한글 스타일 하단 시트 탭 바
    - 탭 제목이 잘리지 않고 끝에 '...'으로 자연스럽게 표시되도록 ElideRight 지원
    - 닫기(X) 버튼과 텍스트가 겹치지 않도록 충분한 우측 여백 확보
    """

    # 탭이 추가/제거될 때마다 호출 (탭 줄 표시/숨김 동기화용).
    # blockSignals() 중에도 동작해야 하므로 시그널 대신 콜백을 쓴다.
    on_tab_count_changed = None

    def tabSizeHint(self, index: int) -> QSize:
        text = self.tabText(index)
        fm = self.fontMetrics()
        text_w = fm.horizontalAdvance(text)
        # 좌측 여백(10px) + 텍스트 + 간격(4px) + 닫기버튼(18px) + 우측 여백(6px)
        needed_w = 10 + text_w + 4 + 18 + 6
        return QSize(max(needed_w, 100), 28)

    def tabInserted(self, index: int) -> None:
        super().tabInserted(index)
        self.alignCloseButtons()
        if self.on_tab_count_changed:
            self.on_tab_count_changed()

    def tabRemoved(self, index: int) -> None:
        super().tabRemoved(index)
        if self.on_tab_count_changed:
            self.on_tab_count_changed()

    def tabLayoutChange(self) -> None:
        super().tabLayoutChange()
        self.alignCloseButtons()

    def alignCloseButtons(self) -> None:
        for i in range(self.count()):
            btn = self.tabButton(i, QTabBar.ButtonPosition.RightSide)
            if btn:
                tr = self.tabRect(i)
                btn_w = 18
                btn_h = 18
                target_x = tr.right() - 8 - btn_w
                target_y = tr.y() + (tr.height() - btn_h) // 2
                btn.setGeometry(target_x, target_y, btn_w, btn_h)
                btn.setStyleSheet("background: transparent; border: none; outline: none;")


REL_LEAD_ROLE = Qt.ItemDataRole.UserRole + 20   # 왼쪽 날짜/번호 (흐린 글자, 고정 폭)
REL_TAIL_ROLE = Qt.ItemDataRole.UserRole + 21   # 오른쪽 흐린 글자 (시간·기안자)
REL_BADGE_ROLE = Qt.ItemDataRole.UserRole + 22  # 오른쪽 색 알약 (글자, 단계) — 문서 회신 D-day

_REL_BADGE_COLORS = {
    "over": ("#B42318", "#FDE8E6"),
    "today": ("#B54708", "#FDEBD2"),
    "soon": ("#B54708", "#FBF1CF"),
    "normal": ("#64748B", "#E4F1EC"),
    "done": ("#A0A6AE", "#EEEFF1"),
}


class RelatedRowDelegate(QStyledItemDelegate):
    """관련 일정·문서·북마크 목록의 한 줄: [날짜] 제목 …… [오른쪽 정보]. 세 목록이 같은 모양."""

    ROW_H = 32
    LEAD_W = 58

    def __init__(self, owner, parent=None) -> None:
        super().__init__(parent)
        self.owner = owner

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        size.setHeight(scale_px(self.ROW_H))  # 설정의 글꼴 크기 배율을 따른다
        return size

    def paint(self, painter, option, index) -> None:
        pal = getattr(self.owner, "palette", {}) or {}
        text_c = QColor(pal.get("text", "#1F2328"))
        muted_c = QColor(pal.get("muted", "#64748B"))
        accent = QColor(pal.get("accent", "#1F6F62"))
        accent_soft = QColor(pal.get("accent_soft", "#E4F1EC"))
        hover_c = QColor(pal.get("panel_alt", "#F5F1E8"))
        is_dark = QColor(pal.get("bg", "#FFFFFF")).lightness() < 100
        select_c = QColor("#3A3424") if is_dark else QColor("#FBEFC4")

        rect = option.rect.adjusted(2, 1, -2, -1)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        enabled = bool(index.flags() & Qt.ItemFlag.ItemIsEnabled)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if enabled and selected:  # 선택: 따뜻한 노란 바탕만 (왼쪽 굵은 선 없음)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(select_c)
            painter.drawRoundedRect(QRectF(rect), 5, 5)
        elif enabled and hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(hover_c)
            painter.drawRoundedRect(QRectF(rect), 5, 5)

        base_font = QFont(option.font)
        base_font.setPixelSize(scale_px(13))
        small_font = QFont(base_font)
        small_font.setPixelSize(scale_px(12))
        text = index.data(Qt.ItemDataRole.DisplayRole) or ""
        for prefix in ("[문서] ", "[업무] "):  # 예전 연계 일정 제목의 머리말은 빼고 보인다
            if text.startswith(prefix):
                text = text[len(prefix):]
                break
        lead_w = scale_px(self.LEAD_W)

        if not enabled:  # (등록된 일정 없음) 같은 안내 줄
            painter.setFont(small_font)
            painter.setPen(muted_c)
            painter.drawText(rect.adjusted(8, 0, -8, 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)
            painter.restore()
            return

        x = rect.left() + 10
        right = rect.right() - 8
        lead = index.data(REL_LEAD_ROLE) or ""
        if lead:
            painter.setFont(small_font)
            painter.setPen(muted_c)
            painter.drawText(QRect(x, rect.top(), lead_w, rect.height()),
                             Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, lead)
            x += lead_w

        badge = index.data(REL_BADGE_ROLE)
        if badge:  # 회신 D-day: 배경 없이 글자색만
            b_text, level = badge
            fg, _bg = _REL_BADGE_COLORS.get(level, ("#475569", "#F1F5F9"))
            fm_b = QFontMetrics(small_font)
            bw = fm_b.horizontalAdvance(b_text)
            painter.setFont(small_font)
            painter.setPen(QColor(fg))
            painter.drawText(QRect(right - bw, rect.top(), bw, rect.height()),
                             Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, b_text)
            right -= bw + 8

        tail = index.data(REL_TAIL_ROLE) or ""
        if tail:
            painter.setFont(small_font)
            fm_t = QFontMetrics(small_font)
            tw = min(fm_t.horizontalAdvance(tail), scale_px(100))
            painter.setPen(muted_c)
            painter.drawText(QRect(right - tw, rect.top(), tw, rect.height()),
                             Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                             fm_t.elidedText(tail, Qt.TextElideMode.ElideRight, tw))
            right -= tw + 8

        painter.setFont(base_font)
        painter.setPen(text_c)
        fm = QFontMetrics(base_font)
        avail = max(10, right - x)
        painter.drawText(QRect(x, rect.top(), avail, rect.height()),
                         Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                         fm.elidedText(text, Qt.TextElideMode.ElideRight, avail))
        painter.restore()


class WorkManagerDialog(QDialog):
    """
    3단 분할 레이아웃 업무 관리 및 인수인계 편람 창
    - 상단: 통합 검색 바 & 좌우 패널 토글 버튼
    - 중간: [좌: 업무 분류 트리] | [중: rhwp 리치 에디터] | [우: 첨부파일 관리 패널]
    - 하단: 엑셀/한글 스타일 멀티 시트(Tab) 바
    """

    def __init__(self, parent: QWidget | None = None, repository: EncryptedRepository = None, main_window=None) -> None:
        super().__init__(None)  # 독립 탑레벨 윈도우로 동작하여 캘린더 부모창 깜빡임/숨김 차단
        self.repository = repository
        self.main_window = main_window

        # 테마 팔레트 추출
        p = getattr(main_window, "palette", None) or getattr(parent, "palette", None)
        if not isinstance(p, dict) or not p.get("bg"):
            from taskcalendar.themes import THEMES
            theme_name = "light"
            if self.repository:
                theme_name = self.repository.get_setting("theme", "warm")
            p = THEMES.get(theme_name, THEMES.get("light", {}))
        self.palette = p

        self.setWindowTitle("바로업무 - 업무")
        self.setWindowFlags(Qt.Window | Qt.WindowMinMaxButtonsHint | Qt.WindowCloseButtonHint)
        self.resize(1260, 780)
        self.setMinimumSize(880, 540)
        self.setAttribute(Qt.WA_StyledBackground, True)

        # 시트 및 카테고리 데이터
        self._categories: list[str] = []
        self._category_rows: list[dict] = []
        self._all_sheets: list[WorkSheetData] = []  # DB에 존재하는 전체 업무 목록 (좌측 트리에 표시)
        self._open_sheets: list[WorkSheetData] = []  # 현재 하단 탭에 열려있는 업무 목록
        self._active_sheet_index: int = -1
        self._is_loading_sheet: bool = False
        self._expanded_category_ids: set[int] = set()
        self._has_saved_expanded_ids: bool = False
        self._expanded_attachment_folders: set[str] = set()
        self._collapsed_attachment_folders: set[str] = set()

        # 업무 분류 하단 탭 관련
        self._category_tabs: list[dict] = []
        self._active_category_tab_id: int = 1
        self.cat_tab_scroll = None
        self.cat_tab_container = None
        self.cat_tab_layout = None

        # 디스크 폴더 실시간 감시 (QFileSystemWatcher)
        from PySide6.QtCore import QFileSystemWatcher
        self._fs_watcher: QFileSystemWatcher | None = QFileSystemWatcher(self)
        self._fs_watcher.directoryChanged.connect(self._on_disk_dir_changed)
        self._fs_debounce_timer = QTimer(self)
        self._fs_debounce_timer.setSingleShot(True)
        self._fs_debounce_timer.setInterval(300)
        self._fs_debounce_timer.timeout.connect(self._on_fs_debounced_reload)
        self._suppress_fs_watcher: bool = False
        self._expanded_folder_paths: set[str] = set()

        # 법령 근거 인식 및 개정 추적 관련
        self._current_law_refs: list[LawReference] = []
        self._law_scan_generation: int = 0
        self._law_enrich_worker: LawEnrichWorker | None = None
        self._law_scan_timer = QTimer(self)
        self._law_scan_timer.setSingleShot(True)
        self._law_scan_timer.setInterval(1800)
        self._law_scan_timer.timeout.connect(self._on_law_scan_timer_timeout)

        self._load_data_from_db()
        # 업무 관련 필수 디렉토리 및 카테고리 폴더 즉시 생성
        try:
            work_files.work_root().mkdir(parents=True, exist_ok=True)
            work_files.work_templates_root().mkdir(parents=True, exist_ok=True)
            work_files.work_attachments_root().mkdir(parents=True, exist_ok=True)
            work_files.browser_root().mkdir(parents=True, exist_ok=True)
            for c in self._category_rows:
                c_grp = c.get("tab_id", 1)
                c_name = c.get("name", "")
                if c_name:
                    c_path = self._cat_path(c_name, c.get("id"))
                    work_files.category_dir(c_grp, c_path).mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.warning(f"Failed to ensure work directories: {e}")
        self._init_ui()
        # 처음에 문서를 아무것도 띄우지 않음 (빈 상태 초기화)
        self._clear_editor_view()
        self._restore_window_state()
        self._first_show_prompt_done = False

    @property
    def _sheets(self) -> list[WorkSheetData]:
        """외부 및 하위 호환용: 현재 열려있는 시트 목록 반환"""
        return self._open_sheets

    def _load_category_tabs(self) -> None:
        """업무 분류 하단 탭 목록 및 활성 탭 로드"""
        self._category_tabs = []
        if self.repository:
            import json
            raw_tabs = self.repository.get_setting("work_category_tabs", "")
            if raw_tabs:
                try:
                    tabs_data = json.loads(raw_tabs)
                    if isinstance(tabs_data, list) and tabs_data:
                        self._category_tabs = [
                            {"id": int(t.get("id", 1)), "name": str(t.get("name", "1"))}
                            for t in tabs_data if isinstance(t, dict) and "id" in t
                        ]
                except Exception as e:
                    logger.warning(f"Failed to parse work_category_tabs: {e}")

            raw_active = self.repository.get_setting("work_active_category_tab_id", "1")
            try:
                self._active_category_tab_id = int(raw_active)
            except Exception:
                self._active_category_tab_id = 1

        if not self._category_tabs:
            self._category_tabs = [{"id": 1, "name": "1"}]
            self._active_category_tab_id = 1

        tab_ids = [t["id"] for t in self._category_tabs]
        if self._active_category_tab_id not in tab_ids:
            self._active_category_tab_id = tab_ids[0]

    def _save_category_tabs(self) -> None:
        """업무 분류 하단 탭 목록 및 활성 탭 저장"""
        if self.repository:
            import json
            try:
                self.repository.set_setting("work_category_tabs", json.dumps(self._category_tabs, ensure_ascii=False))
                self.repository.set_setting("work_active_category_tab_id", str(self._active_category_tab_id))
            except Exception as e:
                logger.warning(f"Failed to save work_category_tabs: {e}")

    def _load_categories_from_db(self) -> None:
        """카테고리 목록(계층 정보 포함) 동기화"""
        if self.repository:
            self._category_rows = self.repository.list_work_categories()
            self._categories = [c["name"] for c in self._category_rows]
        else:
            self._category_rows = []
            self._categories = []

    def _load_data_from_db(self) -> None:
        """SQLite DB에서 업무 분류 및 시트 데이터 로드"""
        self._load_category_tabs()
        if not self.repository:
            self._load_categories_from_db()
            self._all_sheets = []
            return

        try:
            self.repository.cleanup_duplicate_work_categories()
        except Exception:
            pass

        self._load_categories_from_db()

        item_rows = self.repository.list_work_items()
        self._all_sheets = []
        for r in item_rows:
            raw_atts = r.get("attachments", [])
            norm_atts = []
            for a in raw_atts:
                norm_atts.append({
                    "id": a.get("id"),
                    "name": a.get("file_name", ""),
                    "path": a.get("file_path", ""),
                    "size": a.get("file_size", ""),
                    "folder_path": a.get("folder_path", ""),
                    "file_type": a.get("file_type", ""),
                    "type": "folder" if a.get("file_type") == "folder" else "file",
                })
            sheet = WorkSheetData(
                db_id=r["id"],
                sheet_id=f"sheet_{r['id']}",
                title=r["title"],
                category=r.get("category_name") or (self._categories[0] if self._categories else "기본 분류"),
                category_id=r.get("category_id"),
                cycle=r.get("cycle", "수시"),
                assignee=r.get("assignee", ""),
                deadline=r.get("deadline", ""),
                content_html=r.get("content_html", ""),
                content_text=r.get("content_text", ""),
                hwpx_blob=r.get("hwpx_blob"),
                attachments=norm_atts,
            )
            self._all_sheets.append(sheet)

    def _tooltip_css(self) -> str:
        is_dark = self.palette.get("bg", "").lower() in ("#0a0c10", "#171b22") or self.palette.get("text", "").lower() == "#f3f6fb"
        tip_bg = "#1E293B" if is_dark else "#FFFFFF"
        tip_fg = "#F8FAFC" if is_dark else "#0F172A"
        tip_border = "#475569" if is_dark else "#CBD5E1"
        return f"""
            QToolTip {{
                background-color: {tip_bg};
                color: {tip_fg};
                border: 1px solid {tip_border};
                border-radius: 6px;
                padding: 5px 9px;
                font-family: {font_family_css()};
                font-size: 12px;
                font-weight: 500;
            }}
        """

    def _apply_tooltip_palette(self) -> None:
        palette = QToolTip.palette()
        is_dark = self.palette.get("bg", "").lower() in ("#0a0c10", "#171b22") or self.palette.get("text", "").lower() == "#f3f6fb"
        bg_col = QColor("#1E293B" if is_dark else "#FFFFFF")
        text_col = QColor("#F8FAFC" if is_dark else "#0F172A")
        for group in (QPalette.Active, QPalette.Inactive, QPalette.Disabled):
            palette.setColor(group, QPalette.ToolTipBase, bg_col)
            palette.setColor(group, QPalette.ToolTipText, text_col)
            palette.setColor(group, QPalette.Window, bg_col)
            palette.setColor(group, QPalette.WindowText, text_col)
        QToolTip.setPalette(palette)

    def _init_sample_data(self) -> None:
        """기본 샘플 업무 시트 구성 (빈 상태 유지)"""
        self._all_sheets = []

    def _init_ui(self) -> None:
        panel = self.palette.get("panel", "#FFFFFF")
        panel_alt = self.palette.get("panel_alt", "#F8FAFC")
        text = self.palette.get("text", "#1F2328")
        line = self.palette.get("line", "#CBD5E0")
        accent = self.palette.get("accent", "#2563EB")
        accent_soft = self.palette.get("accent_soft", "#EFF6FF")
        btn_text = self.palette.get("button_text", "#FFFFFF")
        muted = self.palette.get("text_muted", "#64748B")

        is_dark = self.palette.get("bg", "").lower() in ("#0a0c10", "#171b22") or self.palette.get("text", "").lower() == "#f3f6fb"
        tip_bg = "#1E293B" if is_dark else "#FFFFFF"
        tip_fg = "#F8FAFC" if is_dark else "#0F172A"
        tip_border = "#475569" if is_dark else "#CBD5E1"

        self.setStyleSheet(f"""
            QDialog {{
                background-color: {self.palette.get("panel", "#FFFFFF")};
                color: {text};
                font-family: {font_family_css()};
            }}
            QSplitter::handle {{
                background-color: {line};
                width: 1px;
            }}
            QSplitter::handle:hover {{
                background-color: {accent};
                width: 3px;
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
            QMessageBox {{
                background-color: {panel};
                color: {text};
            }}
            QMessageBox QLabel {{
                color: {text};
                background-color: transparent;
            }}
            QMessageBox QPushButton {{
                background-color: {panel_alt};
                color: {text};
                border: 1px solid {line};
                border-radius: 4px;
                padding: 4px 12px;
                min-width: 65px;
                height: 24px;
            }}
            QMessageBox QPushButton:hover {{
                background-color: {accent_soft};
                color: {accent};
                border-color: {accent};
            }}
        """)
        self._apply_tooltip_palette()

        # 바깥 레이아웃: 맨 위 띠는 창 끝까지 붙이고, 나머지(self.main_layout)는 기존 여백을 유지한다.
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)
        self.main_layout = QVBoxLayout()
        self.main_layout.setContentsMargins(0, 0, 0, 0)
        self.main_layout.setSpacing(0)
        main_layout = self.main_layout

        # 0. 맨 윗줄: 세 창 공통 전환 줄 [캘린더 | 문서 | 업무] ······ [기능] [설정]
        from taskcalendar.ui_common import WindowSwitcherBar

        mw = self.main_window
        self.window_switcher = WindowSwitcherBar(
            self.palette,
            "work",
            mw.switch_to_window if mw is not None and hasattr(mw, "switch_to_window") else (lambda _n: None),
            getattr(mw, "show_service_menu_at", None),
            getattr(mw, "_open_settings", None),
        )
        root_layout.addWidget(self.window_switcher)
        root_layout.addLayout(self.main_layout, 1)

        # =========================================================================
        # 2. 탭 바: 검색창 바로 아래, 본문(스플리터) 상단에 딱 붙여 배치
        # =========================================================================
        self.bottom_bar = QFrame()
        self.bottom_bar.setObjectName("tabBarContainer")
        self.bottom_bar.setFixedHeight(44)
        self.bottom_bar.setStyleSheet(f"""
            QFrame#tabBarContainer {{
                background-color: transparent;
                border: none;
                border-bottom: 1px solid {line};
                padding: 0px 4px;
            }}
        """)
        bottom_layout = QHBoxLayout(self.bottom_bar)
        bottom_layout.setContentsMargins(8, 4, 8, 0)
        bottom_layout.setSpacing(6)

        self.sheet_tab_bar = WorkSheetTabBar()
        self.sheet_tab_bar.setDrawBase(False)
        self.sheet_tab_bar.setTabsClosable(True)
        self.sheet_tab_bar.setMovable(True)
        self.sheet_tab_bar.setExpanding(False)
        self.sheet_tab_bar.setElideMode(Qt.TextElideMode.ElideRight)
        self.sheet_tab_bar.setStyleSheet(f"""
            QTabBar {{
                background: transparent;
                border: none;
            }}
            QTabBar::tab {{
                background: #E2E8F0;
                color: #64748B;
                border: 1px solid {line};
                border-bottom: 1px solid {line};
                border-top-left-radius: 4px;
                border-top-right-radius: 4px;
                border-bottom-left-radius: 0px;
                border-bottom-right-radius: 0px;
                padding: 0px 4px 0px 10px;
                margin-top: 4px;
                margin-right: 3px;
                font-size: 13px;
                min-width: 90px;
                max-width: 360px;
                height: 27px;
            }}
            QTabBar::tab:selected {{
                background: {panel};
                color: {accent};
                font-weight: bold;
                border: 1px solid {line};
                border-bottom: 1px solid {panel};
                border-top-left-radius: 4px;
                border-top-right-radius: 4px;
                border-bottom-left-radius: 0px;
                border-bottom-right-radius: 0px;
                margin-top: 2px;
                margin-bottom: -1px;
                height: 29px;
                padding: 0px 4px 0px 10px;
            }}
            QTabBar::tab:hover:!selected {{
                background: {panel_alt if is_dark else '#FFFFFF'};
                color: {text};
                border: 1px solid {line};
                border-bottom: 1px solid {line};
            }}
            QTabBar::close-button {{
                image: url('{str(asset_path("tab_close_red.svg")).replace("\\", "/")}');
                subcontrol-position: right;
                subcontrol-origin: padding;
                width: 16px;
                height: 16px;
                padding: 0px;
                margin-right: 6px;
                background: transparent;
                border: none;
                outline: none;
            }}
            QTabBar::close-button:hover {{
                background: transparent;
                border: none;
                outline: none;
            }}
        """)
        self.sheet_tab_bar.currentChanged.connect(self._on_sheet_tab_changed)
        self.sheet_tab_bar.tabCloseRequested.connect(self._on_sheet_tab_close)
        self.sheet_tab_bar.tabBarDoubleClicked.connect(self._on_sheet_tab_double_clicked)
        self.sheet_tab_bar.on_tab_count_changed = self._sync_bottom_bar_visibility
        self.sheet_tab_bar.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.sheet_tab_bar.customContextMenuRequested.connect(self._on_tab_context_menu)
        bottom_layout.addWidget(self.sheet_tab_bar, 0, alignment=Qt.AlignmentFlag.AlignBottom)

        # 탭 영역과 우측 도구 영역 사이에 여백을 두고, [전체화면][템플릿] 묶음을
        # 좌측으로 당긴 뒤 [저장(S)] 을 창 우측 끝에 붙인다.
        bottom_layout.addStretch(1)

        # [전체화면][템플릿] 만 묶어서 왼쪽으로 당겨, 좌측 시작점을 우측 첨부파일
        # 카드 내부 시작점(테두리 1px + 여백 8px = x=9)에 맞춘다.
        # [저장(S)] 은 원래 우측 끝 위치를 유지한다.
        self._right_tools_group = QWidget()
        self._right_tools_group.setObjectName("wmRightToolsGroup")
        self._right_tools_group.setFixedHeight(40)
        self._right_tools_group.setStyleSheet(
            "#wmRightToolsGroup { background: transparent; border: none; }")
        _rtg = QHBoxLayout(self._right_tools_group)
        _rtg.setContentsMargins(0, 0, 0, 5)
        _rtg.setSpacing(5)

        # 탭 우측 끝 도구: [전체화면(F12)] [부가 기능 ▼] [저장(S)] 나란히 배치
        self.btn_fullscreen = QPushButton("전체화면(F12)")
        self.btn_fullscreen.setFixedHeight(30)
        self.btn_fullscreen.setAutoDefault(False)
        self.btn_fullscreen.setDefault(False)
        self.btn_fullscreen.setToolTip("에디터 전체화면 토글 (단축키: F12, Ctrl+Enter)")
        self.btn_fullscreen.setStyleSheet(self._toolbar_sub_btn_style())
        self.btn_fullscreen.clicked.connect(self._toggle_editor_fullscreen)
        _rtg.addWidget(self.btn_fullscreen, 0, alignment=Qt.AlignmentFlag.AlignBottom)

        self.btn_extra_features = QPushButton("부가 기능 ▾")
        self.btn_extra_features.setFixedHeight(30)
        self.btn_extra_features.setAutoDefault(False)
        self.btn_extra_features.setDefault(False)
        self.btn_extra_features.setToolTip("업무 스마트 부가 기능 (메모로 문서 생성, 개인정보 점검, 다국어 변환, 템플릿)")
        self.btn_extra_features.setStyleSheet(self._toolbar_sub_btn_style())
        self.btn_extra_features.clicked.connect(self._show_extra_features_menu)
        _rtg.addWidget(self.btn_extra_features, 0, alignment=Qt.AlignmentFlag.AlignBottom)
        self.btn_template = self.btn_extra_features  # 하위 호환성 유지

        self.btn_save_work = QPushButton("저장(S)")
        self.btn_save_work.setFixedHeight(30)
        self.btn_save_work.setAutoDefault(False)
        self.btn_save_work.setDefault(False)
        self.btn_save_work.setToolTip("현재 업무 문서 및 변경사항 저장 (Ctrl+S)")
        self.btn_save_work.setShortcut(QKeySequence("Ctrl+S"))
        self.btn_save_work.setStyleSheet(self._primary_btn_style())
        self.btn_save_work.clicked.connect(self._on_save_button_clicked)
        self._shortcut_save_alt = QShortcut(QKeySequence("Alt+S"), self)
        self._shortcut_save_alt.activated.connect(self._on_save_button_clicked)
        _rtg.addWidget(self.btn_save_work, 0, alignment=Qt.AlignmentFlag.AlignBottom)

        bottom_layout.addWidget(self._right_tools_group, 0,
                                alignment=Qt.AlignmentFlag.AlignBottom)

        main_layout.addWidget(self.bottom_bar)

        # 검색창 열기 단축키 (Ctrl+F)
        self._shortcut_search = QShortcut(QKeySequence("Ctrl+F"), self)
        self._shortcut_search.activated.connect(self._open_search_bar)

        # 에디터 전체화면 단축키 (Ctrl+Enter, F12)
        self._shortcut_fullscreen_return = QShortcut(QKeySequence("Ctrl+Return"), self)
        self._shortcut_fullscreen_return.setContext(Qt.ShortcutContext.WindowShortcut)
        self._shortcut_fullscreen_return.activated.connect(self._toggle_editor_fullscreen)

        self._shortcut_fullscreen_enter = QShortcut(QKeySequence("Ctrl+Enter"), self)
        self._shortcut_fullscreen_enter.setContext(Qt.ShortcutContext.WindowShortcut)
        self._shortcut_fullscreen_enter.activated.connect(self._toggle_editor_fullscreen)

        self._shortcut_fullscreen_f12 = QShortcut(QKeySequence("F12"), self)
        self._shortcut_fullscreen_f12.setContext(Qt.ShortcutContext.WindowShortcut)
        self._shortcut_fullscreen_f12.activated.connect(self._toggle_editor_fullscreen)

        # =========================================================================
        # 3. 중간: 좌 / 중 / 우 3분할 스플리터 (초슬림 밀착형)
        # =========================================================================
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(2)

        # -------------------------------------------------------------------------
        # [중간 - 좌측 컨테이너]: 업무 분류 트리 (열림) + 슬림 바 (닫힘)
        # -------------------------------------------------------------------------
        self._left_expanded = True
        self._last_left_width = 320

        self.left_container = QWidget()
        self.left_container.setMinimumWidth(130)
        left_container_layout = QHBoxLayout(self.left_container)
        left_container_layout.setContentsMargins(0, 0, 0, 0)
        left_container_layout.setSpacing(0)

        # 1) 좌측 패널 (펼침 상태) - 카드 박스와 슬림 접기 버튼 밀착 배치
        self.left_panel = QWidget()
        self.left_panel.setObjectName("wmLeftPanel")
        self.left_panel.setStyleSheet("#wmLeftPanel { background: transparent; border: none; }")
        left_h_layout = QHBoxLayout(self.left_panel)
        left_h_layout.setContentsMargins(0, 0, 0, 0)
        left_h_layout.setSpacing(1)

        # 좌측 패널 본체 카드 박스
        self.left_card = QFrame()
        self.left_card.setStyleSheet(f"""
            QFrame {{
                background-color: {panel};
                border: none;
                border-radius: 0px;
            }}
        """)
        left_layout = QVBoxLayout(self.left_card)
        left_layout.setContentsMargins(6, 6, 6, 6)
        left_layout.setSpacing(4)

        left_header = QHBoxLayout()
        left_header.setContentsMargins(2, 0, 2, 0)
        left_title = QLabel("업무 분류")
        left_title.setStyleSheet(f"font-weight: bold; font-size: 12px; color: {text}; border: none;")
        left_header.addWidget(left_title)
        left_header.addStretch(1)

        # 분류 버튼 왼쪽으로 새 업무 버튼 배치
        self.btn_new_work = QPushButton("+ 업무")
        self.btn_new_work.setFixedHeight(30)
        self.btn_new_work.setToolTip("새 업무(문서) 생성")
        self.btn_new_work.setStyleSheet(self._sub_btn_style())
        self.btn_new_work.clicked.connect(self._on_add_new_sheet)
        left_header.addWidget(self.btn_new_work)

        self.btn_add_cat = QPushButton("+ 분류")
        self.btn_add_cat.setFixedHeight(30)
        self.btn_add_cat.setToolTip("새 업무 분류(폴더) 추가")
        self.btn_add_cat.setStyleSheet(self._sub_btn_style())
        self.btn_add_cat.clicked.connect(self._on_add_category)
        left_header.addWidget(self.btn_add_cat)

        self.btn_reg_cal = QPushButton("일정등록")
        self.btn_reg_cal.setFixedHeight(30)
        self.btn_reg_cal.setStyleSheet(self._sub_btn_style())
        self.btn_reg_cal.setToolTip("선택한 업무 또는 폴더를 캘린더에 일정으로 등록합니다.")
        self.btn_reg_cal.clicked.connect(self._register_selected_to_calendar)
        left_header.addWidget(self.btn_reg_cal)
        # 같은 기능이 트리 우클릭 [캘린더에 일정 등록]과 오른쪽 패널 [+ 일정]에 있어 머리줄에서는 뺀다
        self.btn_reg_cal.hide()

        left_layout.addLayout(left_header)

        # -------------------------------------------------------------------------
        # 검색 영역: 업무분류 바로 아랫줄 (검색창 + 우측 검색 버튼)
        # -------------------------------------------------------------------------
        search_layout = QHBoxLayout()
        search_layout.setContentsMargins(2, 2, 2, 2)
        search_layout.setSpacing(4)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("업무, 본문, 첨부 검색... (Ctrl+F)")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setFixedHeight(30)
        self.search_input.setStyleSheet(f"""
            QLineEdit {{
                background-color: {panel_alt};
                border: 1px solid {line};
                border-radius: 4px;
                padding: 2px 8px;
                font-size: 12px;
                color: {text};
            }}
            QLineEdit:focus {{
                background-color: {panel};
                border: 1.5px solid {accent};
            }}
        """)
        self.search_input.textChanged.connect(self._on_search_text_changed)
        self.search_input.returnPressed.connect(lambda: self._on_search_text_changed(self.search_input.text()))
        search_layout.addWidget(self.search_input, 1)

        self.btn_search = QPushButton("검색")
        self.btn_search.setFixedHeight(30)
        self.btn_search.setFixedWidth(48)
        self.btn_search.setAutoDefault(False)
        self.btn_search.setDefault(False)
        self.btn_search.setStyleSheet(self._sub_btn_style())
        self.btn_search.clicked.connect(lambda: self._on_search_text_changed(self.search_input.text()))
        search_layout.addWidget(self.btn_search)

        left_layout.addLayout(search_layout)

        # 트리와 하단 탭을 간격 없이 하나의 복합 유닛으로 묶는 컨테이너 (엑셀 시트 탭 일체형 디자인)
        tree_tab_container = WorkCategoryTreeContainer()

        self.category_tree = CompactCategoryTree(tree_tab_container)
        # 델리게이트가 픽셀사이즈/굵기를 직접 지정하므로, 여기서는
        # 전역 렌더링 설정(안티에일리어싱·힌팅)만 물려받은 폰트를 쓴다.
        self.category_tree.setFont(make_ui_font_like(9))
        self.category_tree.setItemDelegate(CompactCategoryItemDelegate(self.category_tree))
        self.category_tree.setColumnCount(2)
        self.category_tree.setHeaderHidden(True)
        _cat_header = self.category_tree.header()
        _cat_header.setStretchLastSection(False)
        _cat_header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        _cat_header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.category_tree.setColumnWidth(1, 44)
        self.category_tree.setIndentation(14)
        self.category_tree.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.category_tree.setRootIsDecorated(False)
        self.category_tree.setAnimated(False)
        self.category_tree.setStyleSheet(f"""
            QTreeWidget {{
                font-family: {font_family_css()};
                font-size: 12px;
                border: 1px solid {line};
                border-radius: 6px;
                background-color: {panel_alt};
                color: {text};
                padding: 2px 2px;
                outline: none;
            }}
            QTreeWidget::item {{
                font-family: {font_family_css()};
                font-size: 12px;
                height: 24px;
                padding: 0px 4px;
                margin: 1px 1px;
                border: none;
                background: transparent;
                color: {text};
            }}
            QTreeWidget::branch {{
                background: transparent;
            }}
            QTreeWidget::drop-indicator {{
                background-color: #2563EB;
                height: 2px;
                border: none;
            }}
            {self._tooltip_css()}
        """)
        self.category_tree.itemClicked.connect(self._on_tree_item_clicked)
        self.category_tree.itemDoubleClicked.connect(self._on_tree_item_double_clicked)
        self.category_tree.itemExpanded.connect(self._on_tree_item_expanded)
        self.category_tree.itemCollapsed.connect(self._on_tree_item_collapsed)
        self.category_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.category_tree.customContextMenuRequested.connect(self._on_tree_context_menu)
        self.category_tree.orderChanged.connect(self._on_tree_order_changed)
        self.category_tree.filesDropped.connect(self._on_tree_files_dropped)

        # 업무 분류 하단 탭 바 (1 | 2 | +) - 트리 하단선에 직결되는 엑셀 시트 탭 바
        self.cat_tab_scroll = QWidget(tree_tab_container)
        self.cat_tab_scroll.setObjectName("wmCatTabScroll")
        self.cat_tab_scroll.setFixedHeight(24)
        self.cat_tab_scroll.setStyleSheet("#wmCatTabScroll { background: transparent; border: none; }")

        self.cat_tab_layout = QHBoxLayout(self.cat_tab_scroll)
        self.cat_tab_layout.setContentsMargins(10, 0, 10, 0)
        self.cat_tab_layout.setSpacing(3)
        self.cat_tab_layout.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)

        tree_tab_container.category_tree = self.category_tree
        tree_tab_container.cat_tab_scroll = self.cat_tab_scroll

        left_layout.addWidget(tree_tab_container, 1)

        self._render_category_tab_bar()

        # 업무 분류 하단: [불러오기] [내보내기] 버튼 2개 배치
        left_btn_row = QHBoxLayout()
        left_btn_row.setContentsMargins(0, 4, 0, 0)
        left_btn_row.setSpacing(6)

        self.btn_import = QPushButton("불러오기")
        self.btn_import.setFixedHeight(30)
        self.btn_import.setAutoDefault(False)
        self.btn_import.setDefault(False)
        self.btn_import.setToolTip("폴더 또는 파일을 업무로 불러오기")
        self.btn_import.setStyleSheet(self._sub_btn_style())
        self.btn_import.clicked.connect(self._on_import_menu)
        left_btn_row.addWidget(self.btn_import, 1)

        self.btn_export = QPushButton("내보내기")
        self.btn_export.setFixedHeight(30)
        self.btn_export.setAutoDefault(False)
        self.btn_export.setDefault(False)
        self.btn_export.setToolTip("업무 문서 및 첨부파일 내보내기 (HWPX / PDF)")
        self.btn_export.setStyleSheet(self._sub_btn_style())
        self.btn_export.clicked.connect(self._on_export_wizard)
        left_btn_row.addWidget(self.btn_export, 1)

        left_layout.addLayout(left_btn_row)
        left_h_layout.addWidget(self.left_card, 1)

        # 좌측 패널 우측 경계면 - 위아래 중간에 위치한 [◀] 버튼 거터
        # 펼친 상태의 접기 손잡이도 접힌 상태 막대와 같은 모양 (테두리 있는 14px 막대, 어디를 눌러도 접힘)
        left_gutter = self._make_panel_handle_strip("클릭하여 업무 분류 패널 접기 (◀)", self._collapse_left_panel)
        left_gutter_layout = QVBoxLayout(left_gutter)
        left_gutter_layout.setContentsMargins(0, 0, 0, 0)
        left_gutter_layout.setSpacing(0)
        left_gutter_layout.addStretch(1)

        self.btn_collapse_left = QPushButton("◀")
        self.btn_collapse_left.setToolTip("업무 분류 패널 접기 (◀)")
        self.btn_collapse_left.setFixedSize(11, 36)
        self.btn_collapse_left.setStyleSheet(self._gutter_arrow_style())
        self.btn_collapse_left.clicked.connect(self._collapse_left_panel)
        left_gutter_layout.addWidget(self.btn_collapse_left, alignment=Qt.AlignmentFlag.AlignCenter)

        left_gutter_layout.addStretch(1)
        left_h_layout.addWidget(left_gutter, 0)

        left_container_layout.addWidget(self.left_panel)

        # 2) 좌측 슬림 바 (접힘 상태) - 위아래 중간에 위치한 [▶] 버튼
        self.left_collapsed_bar = QFrame()
        self.left_collapsed_bar.setFixedWidth(14)
        self.left_collapsed_bar.setCursor(Qt.CursorShape.PointingHandCursor)
        self.left_collapsed_bar.setToolTip("클릭하여 업무 분류 패널 펼치기 (▶)")
        # 캘린더 사이드바를 접었을 때와 같은 띠: 패널색 + 한쪽 얇은 선, 어디를 눌러도 펼침
        self.left_collapsed_bar.setStyleSheet(
            f"QFrame {{ background-color: {panel}; border: none; }}"  # 경계선은 스플리터 손잡이 한 줄
        )
        left_col_layout = QVBoxLayout(self.left_collapsed_bar)
        left_col_layout.setContentsMargins(0, 0, 0, 0)
        left_col_layout.setSpacing(0)
        left_col_layout.addStretch(1)

        btn_expand_left = QPushButton("▶")
        btn_expand_left.setToolTip("업무 분류 패널 펼치기 (▶)")
        btn_expand_left.setFixedSize(12, 36)
        btn_expand_left.setStyleSheet(self._gutter_arrow_style() + "QPushButton { border: none; }")
        btn_expand_left.clicked.connect(self._expand_left_panel)
        left_col_layout.addWidget(btn_expand_left, alignment=Qt.AlignmentFlag.AlignCenter)

        left_col_layout.addStretch(1)

        self.left_collapsed_bar.mousePressEvent = lambda e: self._expand_left_panel()
        self.left_collapsed_bar.hide()
        left_container_layout.addWidget(self.left_collapsed_bar)

        self.splitter.addWidget(self.left_container)

        # -------------------------------------------------------------------------
        # [중간 - 중앙 패널]: rhwp / 리치 에디터
        # -------------------------------------------------------------------------
        self.center_panel = QFrame()
        self.center_panel.setObjectName("wmCenterPanel")
        self.center_panel.setStyleSheet(f"""
            QFrame#wmCenterPanel {{
                background-color: {panel};
                border: none;
                border-radius: 0px;
            }}
        """)
        center_layout = QVBoxLayout(self.center_panel)
        center_layout.setContentsMargins(0, 0, 0, 0)
        center_layout.setSpacing(0)

        # 데이터 바인딩용 헤드리스 위젯 (사용자 요청: 상단 제목 및 메타정보 바 제거, 하단 탭 및 카테고리로 관리)
        self.work_title_input = QLineEdit()
        self.work_title_input.textChanged.connect(self._on_title_text_changed)

        self.meta_cat_combo = QComboBox()
        self.meta_cat_combo.addItems(self._categories)
        self.meta_cat_combo.currentTextChanged.connect(self._on_meta_cat_changed)

        self.meta_cycle_combo = QComboBox()
        self.meta_cycle_combo.addItems(["매일", "매주", "매월", "분기", "반기", "연간", "수시"])
        self.meta_cycle_combo.currentTextChanged.connect(self._on_meta_cycle_changed)

        self.meta_assignee_input = QLineEdit()
        self.meta_assignee_input.textChanged.connect(self._on_meta_assignee_changed)

        self.meta_deadline_input = QLineEdit()
        self.meta_deadline_input.textChanged.connect(self._on_meta_deadline_changed)

        # 중앙 스택 위젯: 탭이 열려있을 때는 에디터, 모든 탭이 닫혔을 때는 빈 페이지 표시
        self.center_stack = QStackedWidget(self.center_panel)

        # 1) 본문 웹 에디터 페이지
        self.page_editor = QWidget()
        page_editor_layout = QVBoxLayout(self.page_editor)
        page_editor_layout.setContentsMargins(0, 0, 0, 0)
        page_editor_layout.setSpacing(0)
        self.law_banner = LawReferenceBanner(self.page_editor)
        self.law_banner.compare_requested.connect(self._on_law_compare_requested)
        page_editor_layout.addWidget(self.law_banner)
        self.editor = RhwpEditorWidget(self, palette=self.palette)
        self.editor.contentChanged.connect(self._on_editor_text_changed)
        self.editor.personalInfoCheckRequested.connect(self._run_personal_info_check)
        self.editor.bookmarkAdded.connect(self._on_editor_bookmark_added)
        page_editor_layout.addWidget(self.editor, 1)
        self.center_stack.addWidget(self.page_editor)

        # 2) 모든 탭이 닫혔을 때 표시할 빈 페이지
        self.page_empty = QWidget()
        page_empty_layout = QVBoxLayout(self.page_empty)
        page_empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        page_empty_layout.setContentsMargins(20, 40, 20, 40)
        page_empty_layout.setSpacing(12)

        lbl_empty_icon = QLabel("📄")
        lbl_empty_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_empty_icon.setStyleSheet("font-size: 40px; border: none; background: transparent;")

        lbl_empty_title = QLabel("열려있는 업무 문서가 없습니다")
        lbl_empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_empty_title.setStyleSheet(f"font-size: 15px; font-weight: bold; color: {text}; border: none; background: transparent;")

        lbl_empty_sub = QLabel("좌측 업무 분류에서 문서를 선택하거나 상단의 [새 업무] 버튼을 클릭하세요.")
        lbl_empty_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_empty_sub.setStyleSheet(f"font-size: 12px; color: {muted}; border: none; background: transparent;")

        page_empty_layout.addStretch(1)
        page_empty_layout.addWidget(lbl_empty_icon)
        page_empty_layout.addWidget(lbl_empty_title)
        page_empty_layout.addWidget(lbl_empty_sub)
        page_empty_layout.addStretch(1)
        self.center_stack.addWidget(self.page_empty)

        center_layout.addWidget(self.center_stack, 1)

        self.splitter.addWidget(self.center_panel)

        # -------------------------------------------------------------------------
        # [중간 - 우측 컨테이너]: 첨부파일 관리 (열림) + 슬림 바 (닫힘)
        # -------------------------------------------------------------------------
        self._right_expanded = True
        self._last_right_width = 320

        self.right_container = QWidget()
        self.right_container.setMinimumWidth(130)
        right_container_layout = QHBoxLayout(self.right_container)
        right_container_layout.setContentsMargins(0, 0, 0, 0)
        right_container_layout.setSpacing(0)

        # 1) 우측 슬림 바 (접힘 상태) - 위아래 중간에 위치한 [◀] 버튼
        self.right_collapsed_bar = QFrame()
        self.right_collapsed_bar.setFixedWidth(14)
        self.right_collapsed_bar.setCursor(Qt.CursorShape.PointingHandCursor)
        self.right_collapsed_bar.setToolTip("클릭하여 첨부파일 패널 펼치기 (◀)")
        # 캘린더 사이드바를 접었을 때와 같은 띠: 패널색 + 한쪽 얇은 선, 어디를 눌러도 펼침
        self.right_collapsed_bar.setStyleSheet(
            f"QFrame {{ background-color: {panel}; border: none; }}"  # 경계선은 스플리터 손잡이 한 줄
        )
        right_col_layout = QVBoxLayout(self.right_collapsed_bar)
        right_col_layout.setContentsMargins(0, 0, 0, 0)
        right_col_layout.setSpacing(0)
        right_col_layout.addStretch(1)

        btn_expand_right = QPushButton("◀")
        btn_expand_right.setToolTip("첨부파일 패널 펼치기 (◀)")
        btn_expand_right.setFixedSize(12, 36)
        btn_expand_right.setStyleSheet(self._gutter_arrow_style() + "QPushButton { border: none; }")
        btn_expand_right.clicked.connect(self._expand_right_panel)
        right_col_layout.addWidget(btn_expand_right, alignment=Qt.AlignmentFlag.AlignCenter)

        right_col_layout.addStretch(1)

        self.right_collapsed_bar.mousePressEvent = lambda e: self._expand_right_panel()
        self.right_collapsed_bar.hide()
        right_container_layout.addWidget(self.right_collapsed_bar)

        # 2) 우측 패널 (펼침 상태) - 카드 박스와 슬림 접기 버튼 밀착 배치
        self.right_panel = QWidget()
        self.right_panel.setObjectName("wmRightPanel")
        self.right_panel.setStyleSheet("#wmRightPanel { background: transparent; border: none; }")
        right_h_layout = QHBoxLayout(self.right_panel)
        right_h_layout.setContentsMargins(0, 0, 0, 0)
        right_h_layout.setSpacing(1)

        # 우측 패널 좌측 경계면 - 위아래 중간에 위치한 [▶] 버튼 거터
        right_gutter = self._make_panel_handle_strip("클릭하여 첨부파일 패널 접기 (▶)", self._collapse_right_panel)
        right_gutter_layout = QVBoxLayout(right_gutter)
        right_gutter_layout.setContentsMargins(0, 0, 0, 0)
        right_gutter_layout.setSpacing(0)
        right_gutter_layout.addStretch(1)

        self.btn_collapse_right = QPushButton("▶")
        self.btn_collapse_right.setToolTip("첨부파일 패널 접기 (▶)")
        self.btn_collapse_right.setFixedSize(11, 36)
        self.btn_collapse_right.setStyleSheet(self._gutter_arrow_style())
        self.btn_collapse_right.clicked.connect(self._collapse_right_panel)
        right_gutter_layout.addWidget(self.btn_collapse_right, alignment=Qt.AlignmentFlag.AlignCenter)

        right_gutter_layout.addStretch(1)
        right_h_layout.addWidget(right_gutter, 0)

        # 우측 패널 본체
        right_main_widget = QWidget()
        right_layout = QVBoxLayout(right_main_widget)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(0)

        self.right_v_splitter = QSplitter(Qt.Orientation.Vertical)
        self.right_v_splitter.setChildrenCollapsible(False)
        self.right_v_splitter.setHandleWidth(8)
        self.right_v_splitter.setStyleSheet("""
            QSplitter::handle:vertical {
                background-color: transparent;
                height: 8px;
            }
        """)

        # -------------------------------------------------------------
        # 1) 상단: 첨부파일 독립 카드 박스
        # -------------------------------------------------------------
        self.attach_card = QFrame()
        self.attach_card.setStyleSheet(f"""
            QFrame {{
                background-color: {panel};
                border: none;
                border-radius: 0px;
            }}
        """)
        attach_layout = QVBoxLayout(self.attach_card)
        attach_layout.setContentsMargins(8, 8, 8, 8)
        attach_layout.setSpacing(6)

        right_header = QHBoxLayout()
        self.right_title = QLabel("📎 첨부파일 (0)")
        self.right_title.setStyleSheet(f"font-weight: bold; font-size: 13px; color: {text}; border: none;")
        right_header.addWidget(self.right_title)
        right_header.addStretch(1)

        self.btn_add_folder = QPushButton("+ 폴더")
        self.btn_add_folder.setFixedHeight(30)
        self.btn_add_folder.setStyleSheet(self._sub_btn_style())
        self.btn_add_folder.clicked.connect(self._on_add_attachment_folder)
        right_header.addWidget(self.btn_add_folder)

        self.btn_add_file = QPushButton("+ 파일")
        self.btn_add_file.setFixedHeight(30)
        self.btn_add_file.setStyleSheet(self._sub_btn_style())
        self.btn_add_file.clicked.connect(self._on_add_attachment)
        right_header.addWidget(self.btn_add_file)
        attach_layout.addLayout(right_header)

        # 계층형 첨부파일 트리 위젯
        self.file_list = CompactAttachmentTree()
        self.file_list.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.file_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.file_list.customContextMenuRequested.connect(self._on_attachment_context_menu)
        self.file_list.deletePressed.connect(self._delete_selected_attachment)
        self.file_list.setStyleSheet(f"""
            QTreeWidget {{
                border: 1px solid {line};
                border-radius: 4px;
                background-color: {panel_alt};
                color: {text};
                font-size: 11px;
                padding: 2px;
                outline: none;
            }}
            QTreeWidget::item {{
                height: 22px;
                padding: 0px 2px;
                margin: 1px 0px;
                border: none;
                border-radius: 3px;
                color: {text};
            }}
            QTreeWidget::item:hover:!selected {{
                background-color: {accent_soft};
                color: {accent};
            }}
            QTreeWidget::item:selected {{
                background-color: {accent};
                color: #FFFFFF;
                font-weight: 600;
                border: none;
                outline: none;
            }}
            {self._tooltip_css()}
        """)
        self.file_list.itemClicked.connect(self._on_attachment_item_clicked)
        self.file_list.itemDoubleClicked.connect(self._on_attachment_double_clicked)
        self.file_list.itemExpanded.connect(self._on_attachment_item_expanded)
        self.file_list.itemCollapsed.connect(self._on_attachment_item_collapsed)
        self.file_list.filesDropped.connect(self._on_attachments_dropped)
        self.file_list.orderChanged.connect(self._on_attachment_order_changed)
        attach_layout.addWidget(self.file_list, 1)

        # 하단 액션 버튼 (열기, 삭제)
        file_btn_row = QHBoxLayout()
        file_btn_row.setSpacing(6)

        self.btn_open_file = QPushButton("열기")
        self.btn_open_file.setFixedHeight(30)
        self.btn_open_file.setStyleSheet(self._sub_btn_style())
        self.btn_open_file.clicked.connect(self._open_selected_attachment)
        file_btn_row.addWidget(self.btn_open_file)

        self.btn_delete_file = QPushButton("삭제")
        self.btn_delete_file.setFixedHeight(30)
        self.btn_delete_file.setStyleSheet(self._danger_btn_style())
        self.btn_delete_file.clicked.connect(self._delete_selected_attachment)
        file_btn_row.addWidget(self.btn_delete_file)

        attach_layout.addLayout(file_btn_row)
        self.right_v_splitter.addWidget(self.attach_card)

        # -------------------------------------------------------------
        # 2) 하단: 관련 항목(일정 / 문서) 탭 카드 박스
        # -------------------------------------------------------------
        self.schedule_card = QFrame()
        self.schedule_card.setStyleSheet(f"""
            QFrame {{
                background-color: {panel};
                border: none;
                border-radius: 0px;
            }}
        """)
        schedule_layout = QVBoxLayout(self.schedule_card)
        schedule_layout.setContentsMargins(8, 8, 8, 8)
        schedule_layout.setSpacing(6)

        # 상단 헤더: [일정 0] [문서 0] [북마크 0] 밑줄 탭 + 우측 [+ 추가] 버튼, 아래로 긴 선
        self.related_tab_bar = QFrame()
        self.related_tab_bar.setObjectName("relatedTabBar")
        self.related_tab_bar.setFixedHeight(scale_px(34))
        sched_header = QHBoxLayout(self.related_tab_bar)
        sched_header.setContentsMargins(0, 0, 0, 0)
        sched_header.setSpacing(2)

        self._active_related_tab = 0  # 0: 일정, 1: 문서, 2: 하이라이트 북마크

        self.btn_tab_related_sched = QPushButton("일정 0")
        self.btn_tab_related_sched.setFixedHeight(32)
        self.btn_tab_related_sched.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_tab_related_sched.clicked.connect(lambda: self._set_related_tab(0))
        sched_header.addWidget(self.btn_tab_related_sched)

        self.btn_tab_related_doc = QPushButton("문서 0")
        self.btn_tab_related_doc.setFixedHeight(32)
        self.btn_tab_related_doc.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_tab_related_doc.clicked.connect(lambda: self._set_related_tab(1))
        sched_header.addWidget(self.btn_tab_related_doc)

        self.btn_tab_related_bookmark = QPushButton("북마크 0")
        self.btn_tab_related_bookmark.setFixedHeight(32)
        self.btn_tab_related_bookmark.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_tab_related_bookmark.setToolTip("작성하는 업무에서 드래그 → 우클릭 → [하이라이트(북마크) 등록]한 문구 목록 (클릭 시 바로 이동)")
        self.btn_tab_related_bookmark.clicked.connect(lambda: self._set_related_tab(2))
        sched_header.addWidget(self.btn_tab_related_bookmark)

        sched_header.addStretch(1)

        # 동적 추가 버튼 (+ 일정 <-> + 문서 <-> 안내)
        self.btn_add_related = QPushButton("+ 일정")
        self.btn_add_related.setFixedSize(60, 26)  # [+ 일정] [+ 문서] [안내] 가 바뀌어도 크기 그대로
        self.btn_add_related.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_add_related.setStyleSheet(self._related_add_btn_style())
        self.btn_add_related.clicked.connect(self._on_add_related_clicked)
        sched_header.addWidget(self.btn_add_related, 0, Qt.AlignmentFlag.AlignVCenter)
        schedule_layout.addWidget(self.related_tab_bar)

        # QStackedWidget을 통해 관련 일정 리스트와 관련 문서 리스트 적재
        self.related_stack = QStackedWidget()

        # [페이지 0] 관련 일정 목록
        self.work_schedule_list = QListWidget()
        self.work_schedule_list.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.work_schedule_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.work_schedule_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.work_schedule_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.work_schedule_list.customContextMenuRequested.connect(self._on_schedule_context_menu)
        self.work_schedule_list.itemDoubleClicked.connect(self._on_schedule_item_double_clicked)
        list_style = self._related_list_qss()
        self._related_delegate = RelatedRowDelegate(self)
        self.work_schedule_list.setStyleSheet(list_style)
        self.work_schedule_list.setItemDelegate(self._related_delegate)
        self.work_schedule_list.setMouseTracking(True)
        self.related_stack.addWidget(self.work_schedule_list)

        # [페이지 1] 관련 문서 목록
        self.work_doc_list = QListWidget()
        self.work_doc_list.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.work_doc_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.work_doc_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.work_doc_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.work_doc_list.customContextMenuRequested.connect(self._on_doc_context_menu)
        self.work_doc_list.itemDoubleClicked.connect(self._on_doc_item_double_clicked)
        self.work_doc_list.setStyleSheet(list_style)
        self.work_doc_list.setItemDelegate(self._related_delegate)
        self.work_doc_list.setMouseTracking(True)
        self.related_stack.addWidget(self.work_doc_list)

        # [페이지 2] 하이라이트 북마크 목록 (아이콘 제거 및 가로 스크롤 방지)
        self.work_bookmark_list = QListWidget()
        self.work_bookmark_list.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.work_bookmark_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.work_bookmark_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.work_bookmark_list.setWordWrap(False)
        self.work_bookmark_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.work_bookmark_list.customContextMenuRequested.connect(self._on_bookmark_context_menu)
        self.work_bookmark_list.itemClicked.connect(self._on_bookmark_item_clicked)
        self.work_bookmark_list.itemDoubleClicked.connect(self._on_bookmark_item_double_clicked)
        self.work_bookmark_list.setStyleSheet(list_style)
        self.work_bookmark_list.setItemDelegate(self._related_delegate)
        self.work_bookmark_list.setMouseTracking(True)
        self.related_stack.addWidget(self.work_bookmark_list)

        schedule_layout.addWidget(self.related_stack, 1)

        # 하단 액션 버튼 (이동, 수정, 삭제 / 연결 해제)
        sched_btn_row = QHBoxLayout()
        sched_btn_row.setSpacing(6)

        self.btn_goto_related = QPushButton("이동")
        self.btn_goto_related.setFixedHeight(30)
        self.btn_goto_related.setStyleSheet(self._sub_btn_style())
        self.btn_goto_related.clicked.connect(self._on_goto_related_clicked)
        sched_btn_row.addWidget(self.btn_goto_related)

        self.btn_edit_related = QPushButton("수정")
        self.btn_edit_related.setFixedHeight(30)
        self.btn_edit_related.setStyleSheet(self._sub_btn_style())
        self.btn_edit_related.clicked.connect(self._on_edit_related_clicked)
        sched_btn_row.addWidget(self.btn_edit_related)

        self.btn_delete_related = QPushButton("삭제")
        self.btn_delete_related.setFixedHeight(30)
        self.btn_delete_related.setStyleSheet(self._danger_btn_style())
        self.btn_delete_related.clicked.connect(self._on_delete_related_clicked)
        sched_btn_row.addWidget(self.btn_delete_related)

        schedule_layout.addLayout(sched_btn_row)
        self._update_related_tab_style()
        self.right_v_splitter.addWidget(self.schedule_card)

        self.right_v_splitter.setStretchFactor(0, 1)
        self.right_v_splitter.setStretchFactor(1, 1)
        self.right_v_splitter.setSizes([320, 260])

        right_layout.addWidget(self.right_v_splitter)
        right_h_layout.addWidget(right_main_widget, 1)

        right_container_layout.addWidget(self.right_panel)

        self.splitter.addWidget(self.right_container)

        # 스플리터 초기 비율 설정 (좌 320px : 중 잔여 : 우 320px 대칭)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setStretchFactor(2, 0)
        self.splitter.setSizes([320, 640, 320])
        self.splitter.splitterMoved.connect(self._on_splitter_moved)
        main_layout.addWidget(self.splitter, 1)



        self._refresh_category_combos()
        self._refresh_category_tree()
        self._refresh_sheet_tabs()

        if hasattr(self.editor, "fullscreenToggleRequested"):
            self.editor.fullscreenToggleRequested.connect(self._toggle_editor_fullscreen)

        # 모든 버튼의 autoDefault 및 default 비활성화 (검색창 등에서 엔터 시 의도치 않은 버튼 작동 원천 차단)
        for btn in self.findChildren(QPushButton):
            btn.setAutoDefault(False)
            btn.setDefault(False)

    def keyPressEvent(self, event):
        """다이얼로그 기본 동작인 Enter 시 accept() 차단 및 에디터 전체화면 단축키(Ctrl+Enter, F12) 지원"""
        # 1. F12 키: 에디터 전체화면 토글
        if event.key() == Qt.Key.Key_F12:
            self._toggle_editor_fullscreen()
            event.accept()
            return

        # 2. Ctrl + Enter / Return: 에디터 전체화면 토글
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                self._toggle_editor_fullscreen()
                event.accept()
                return
            if hasattr(self, "search_input") and self.search_input.hasFocus():
                self._on_search_text_changed(self.search_input.text())
                event.accept()
                return
            event.ignore()
            return

        # 3. Escape: 전체화면 중이면 전체화면 해제, 검색창 포커스 시 검색어 지우기
        if event.key() == Qt.Key.Key_Escape:
            if getattr(self, "_is_editor_fullscreen", False):
                self._set_editor_fullscreen(False)
                event.accept()
                return
            if hasattr(self, "search_input") and self.search_input.hasFocus():
                self.search_input.clear()
                self.search_input.clearFocus()
                event.accept()
                return
        super().keyPressEvent(event)

    # =========================================================================
    # UI 이벤트 핸들러 & 뷰 전환
    # =========================================================================

    def _arrow_btn_style(self) -> str:
        line = self.palette.get("line", "#CBD5E0")
        panel_alt = self.palette.get("panel_alt", "#F8FAFC")
        text = self.palette.get("text", "#1F2328")
        accent = self.palette.get("accent", "#2563EB")
        accent_soft = self.palette.get("accent_soft", "#EFF6FF")
        return f"""
            QPushButton {{
                background-color: {panel_alt};
                color: {text};
                border: 1px solid {line};
                border-radius: 4px;
                font-weight: bold;
                font-size: 11px;
                padding: 0;
            }}
            QPushButton:hover {{
                border-color: {accent};
                color: {accent};
                background-color: {accent_soft};
            }}
        """

    def _panel_handle_strip_style(self) -> str:
        """좌우 패널 접기/펼치기 막대 (펼친 상태·접힌 상태 같은 모양)."""
        panel = self.palette.get("panel", "#FFFFFF")
        line = self.palette.get("line", "#CBD5E0")
        accent = self.palette.get("accent", "#2563EB")
        accent_soft = self.palette.get("accent_soft", "#EFF6FF")
        return f"""
            QFrame#panelHandleStrip {{
                background-color: {panel};
                border: none;
            }}
        """

    def _make_panel_handle_strip(self, tooltip: str, on_click) -> QFrame:
        strip = QFrame()
        strip.setObjectName("panelHandleStrip")
        strip.setFixedWidth(11)  # 캘린더 사이드바 접기 기둥(make_gutter)과 같은 폭·모양
        strip.setStyleSheet(self._panel_handle_strip_style())
        return strip

    def _gutter_arrow_style(self) -> str:
        line = self.palette.get("line", "#CBD5E0")
        panel_alt = self.palette.get("panel_alt", "#F8FAFC")
        text = self.palette.get("text_muted", "#64748B")
        accent = self.palette.get("accent", "#2563EB")
        return f"""
            QPushButton {{
                background-color: transparent;
                color: {text};
                border: 1px solid transparent;
                border-radius: 2px;
                font-weight: bold;
                font-size: 8px;
                padding: 0;
            }}
            QPushButton:hover {{
                border-color: {line};
                color: {accent};
                background-color: {panel_alt};
            }}
            {self._tooltip_css()}
        """

    def _on_splitter_moved(self, pos: int, index: int) -> None:
        """사용자가 스플리터 구분선을 직접 드래그하여 패널 너비를 조절할 때 실시간 크기 기억"""
        sizes = self.splitter.sizes()
        if len(sizes) == 3:
            if self._left_expanded and sizes[0] > 60:
                self._last_left_width = sizes[0]
            if self._right_expanded and sizes[2] > 60:
                self._last_right_width = sizes[2]

    def _collapse_left_panel(self) -> None:
        """좌측 업무 분류 패널 접기 (◀)"""
        if not self._left_expanded:
            return
        sizes = self.splitter.sizes()
        if sizes and sizes[0] > 60:
            self._last_left_width = sizes[0]
        self._left_expanded = False
        self.left_panel.hide()
        self.left_collapsed_bar.show()
        self.left_container.setFixedWidth(14)
        current_sizes = self.splitter.sizes()
        diff = max(0, current_sizes[0] - 14)
        self.splitter.setSizes([14, current_sizes[1] + diff, current_sizes[2]])

    def _expand_left_panel(self) -> None:
        """좌측 업무 분류 패널 펼치기 (▶)"""
        if self._left_expanded:
            return
        self._left_expanded = True
        self.left_container.setMinimumWidth(130)
        self.left_container.setMaximumWidth(16777215)
        self.left_collapsed_bar.hide()
        self.left_panel.show()
        target_w = max(self._last_left_width, 320)
        current_sizes = self.splitter.sizes()
        diff = target_w - current_sizes[0]
        new_center = max(200, current_sizes[1] - diff)
        self.splitter.setSizes([target_w, new_center, current_sizes[2]])

    def _collapse_right_panel(self) -> None:
        """우측 첨부파일 패널 접기 (▶)"""
        if not self._right_expanded:
            return
        sizes = self.splitter.sizes()
        if len(sizes) >= 3 and sizes[2] > 60:
            self._last_right_width = sizes[2]
        self._right_expanded = False
        self.right_panel.hide()
        self.right_collapsed_bar.show()
        self.right_container.setFixedWidth(14)
        current_sizes = self.splitter.sizes()
        diff = max(0, current_sizes[2] - 14)
        self.splitter.setSizes([current_sizes[0], current_sizes[1] + diff, 14])

    def _expand_right_panel(self) -> None:
        """우측 첨부파일 패널 펼치기 (◀)"""
        if self._right_expanded:
            return
        self._right_expanded = True
        self.right_container.setMinimumWidth(130)
        self.right_container.setMaximumWidth(16777215)
        self.right_collapsed_bar.hide()
        self.right_panel.show()
        target_w = max(self._last_right_width, 320)
        current_sizes = self.splitter.sizes()
        diff = target_w - current_sizes[2]
        new_center = max(200, current_sizes[1] - diff)
        self.splitter.setSizes([current_sizes[0], new_center, target_w])

    def _toggle_left_panel(self) -> None:
        if self._left_expanded:
            self._collapse_left_panel()
        else:
            self._expand_left_panel()

    def _toggle_right_panel(self) -> None:
        if self._right_expanded:
            self._collapse_right_panel()
        else:
            self._expand_right_panel()

    def _toggle_editor_fullscreen(self) -> None:
        """웹에디터 창 전체화면 토글 (좌우 패널 숨김/복원)"""
        self._set_editor_fullscreen(not getattr(self, "_is_editor_fullscreen", False))

    def _set_editor_fullscreen(self, fullscreen: bool) -> None:
        """웹에디터 창 전체화면 설정 / 해제 (여백 및 상단바 완전 제거)"""
        if getattr(self, "_is_editor_fullscreen", False) == fullscreen:
            return
        self._is_editor_fullscreen = fullscreen
        panel = self.palette.get("panel", "#FFFFFF")
        line = self.palette.get("line", "#CBD5E0")

        if fullscreen:
            # 이전 상태 저장
            self._pre_full_left_expanded = getattr(self, "_left_expanded", True)
            self._pre_full_right_expanded = getattr(self, "_right_expanded", True)
            sizes = self.splitter.sizes()
            if sizes:
                self._pre_full_splitter_sizes = sizes

            # 1. 상단 탭 및 도구바(전체화면, 템플릿, 저장 버튼) 완전 숨김
            if hasattr(self, "bottom_bar") and self.bottom_bar:
                self.bottom_bar.hide()
            if hasattr(self, "window_switcher"):
                self.window_switcher.hide()

            # 2. 좌우 컨테이너 완전 숨김 (접힘 거터 바 포함)
            self.left_container.hide()
            self.right_container.hide()

            # 3. 창 전체 여백 및 테두리 완전히 제거 (에디터만 창에 100% 꽉 차게)
            if hasattr(self, "main_layout") and self.main_layout:
                self.main_layout.setContentsMargins(0, 0, 0, 0)
            if hasattr(self, "center_panel") and self.center_panel:
                self.center_panel.setStyleSheet("QFrame#wmCenterPanel { background-color: #FFFFFF; border: none; border-radius: 0px; }")
            if hasattr(self, "splitter") and self.splitter:
                self.splitter.setHandleWidth(0)

            # 4. 안내 토스트 표시
            self.show_floating_toast("전체화면 모드 (단축키: F12, Ctrl+Enter 로 해제)")

            # 버튼 상태 업데이트
            if hasattr(self, "btn_fullscreen"):
                self.btn_fullscreen.setText("전체화면 해제(F12)")
                self.btn_fullscreen.setToolTip("에디터 전체화면 해제 (단축키: F12, Ctrl+Enter)")
                self.btn_fullscreen.setStyleSheet(self._primary_btn_style())
        else:
            # 1. 창 여백 및 중앙 패널 테두리 복원
            if hasattr(self, "main_layout") and self.main_layout:
                self.main_layout.setContentsMargins(0, 0, 0, 0)
            if hasattr(self, "center_panel") and self.center_panel:
                self.center_panel.setStyleSheet(f"""
                    QFrame#wmCenterPanel {{
                        background-color: {panel};
                        border: none;
                        border-radius: 0px;
                    }}
                """)
            if hasattr(self, "splitter") and self.splitter:
                self.splitter.setHandleWidth(2)

            # 2. 상단 탭 및 도구바 복원
            if hasattr(self, "bottom_bar") and self.bottom_bar:
                self.bottom_bar.show()
            if hasattr(self, "window_switcher"):
                self.window_switcher.show()

            # 3. 좌우 컨테이너 표시
            self.left_container.show()
            self.right_container.show()

            # 4. 이전 펼침/접힘 상태로 복원
            if getattr(self, "_pre_full_left_expanded", True):
                self._left_expanded = False
                self._expand_left_panel()
            else:
                self._left_expanded = True
                self._collapse_left_panel()

            if getattr(self, "_pre_full_right_expanded", True):
                self._right_expanded = False
                self._expand_right_panel()
            else:
                self._right_expanded = True
                self._collapse_right_panel()

            if hasattr(self, "_pre_full_splitter_sizes") and self._pre_full_splitter_sizes:
                self.splitter.setSizes(self._pre_full_splitter_sizes)

            # 버튼 상태 복원
            if hasattr(self, "btn_fullscreen"):
                self.btn_fullscreen.setText("전체화면(F12)")
                self.btn_fullscreen.setToolTip("에디터 전체화면 토글 (단축키: F12, Ctrl+Enter)")
                self.btn_fullscreen.setStyleSheet(self._toolbar_sub_btn_style())

    def _get_tab_text(self, sheet: WorkSheetData) -> str:
        title = sheet.title or "새 업무"
        if len(title) > 30:
            title = title[:29] + "…"
        if sheet.is_dirty:
            return f"* {title}"
        return title

    def _update_tab_title(self, sheet: WorkSheetData) -> None:
        if sheet in self._open_sheets:
            idx = self._open_sheets.index(sheet)
            self.sheet_tab_bar.setTabText(idx, self._get_tab_text(sheet))
            self.sheet_tab_bar.setTabToolTip(idx, sheet.title)

    def _mark_active_sheet_dirty(self) -> None:
        if self._is_loading_sheet or self._active_sheet_index < 0 or self._active_sheet_index >= len(self._open_sheets):
            return
        sheet = self._open_sheets[self._active_sheet_index]
        if not sheet.is_dirty:
            sheet.is_dirty = True
            self._update_tab_title(sheet)

    def _save_sheet_sync(self, sheet: WorkSheetData) -> None:
        """시트 내용 동기 저장 (탭 닫기 또는 창 닫기 시)"""
        try:
            if sheet in self._open_sheets and self._open_sheets.index(sheet) == self._active_sheet_index:
                self._save_current_sheet_data()
                # 현재 에디터 내용 추출 후 저장
                loop = QEventLoop()
                def _on_exported(text: str, hwpx_bytes: bytes | None):
                    if text:
                        sheet.content_text = text
                    if hwpx_bytes:
                        sheet.hwpx_blob = hwpx_bytes
                    if loop.isRunning():
                        loop.quit()

                self.editor.export_document_data(_on_exported)
                QTimer.singleShot(800, lambda: loop.quit() if loop.isRunning() else None)
                loop.exec()

            if self.repository:
                sheet.db_id = self.repository.upsert_work_item(
                    work_id=sheet.db_id,
                    title=sheet.title,
                    category_name=sheet.category,
                    category_id=sheet.category_id,
                    cycle=sheet.cycle,
                    assignee=sheet.assignee,
                    deadline=sheet.deadline,
                    content_text=sheet.content_text,
                    content_html=sheet.content_html,
                    hwpx_blob=sheet.hwpx_blob,
                    sort_order=self._all_sheets.index(sheet) if sheet in self._all_sheets else 0,
                )
            self._persist_sheet_file(sheet)
        except Exception as e:
            logger.exception("Failed to save sheet sync: %s", e)
        finally:
            sheet.is_dirty = False
            self._update_tab_title(sheet)

    def _reload_sheet_from_db(self, sheet: WorkSheetData) -> None:
        """시트의 미저장 변경 내용을 버리고 DB의 원래 저장된 데이터로 롤백"""
        if not self.repository or not sheet.db_id:
            # DB에 한 번도 저장되지 않은 신규 문서라면 목록에서 완전 제거
            if sheet in self._open_sheets:
                self._open_sheets.remove(sheet)
            if sheet in self._all_sheets:
                self._all_sheets.remove(sheet)
            return

        try:
            db_item = self.repository.get_work_item(sheet.db_id)
            if db_item:
                sheet.title = db_item.get("title", "") or "새 업무"
                sheet.category = db_item.get("category_name", "") or "일반 업무"
                sheet.category_id = db_item.get("category_id")
                sheet.cycle = db_item.get("cycle", "")
                sheet.assignee = db_item.get("assignee", "")
                sheet.deadline = db_item.get("deadline", "")
                sheet.content_text = db_item.get("content_text", "")
                sheet.content_html = db_item.get("content_html", "")
                sheet.hwpx_blob = db_item.get("hwpx_blob")
                sheet.attachments = db_item.get("attachments", [])
        except Exception as e:
            logger.warning("Failed to reload sheet %s from db: %s", sheet.db_id, e)
        sheet.is_dirty = False
        self._update_tab_title(sheet)

    def _refresh_sheet_tabs(self) -> None:
        """하단 엑셀 스타일 시트 탭 바 갱신 (열려있는 문서 탭만 표시)"""
        self.sheet_tab_bar.blockSignals(True)
        while self.sheet_tab_bar.count() > 0:
            self.sheet_tab_bar.removeTab(0)

        for sheet in self._open_sheets:
            idx = self.sheet_tab_bar.addTab(self._get_tab_text(sheet))
            self.sheet_tab_bar.setTabToolTip(idx, sheet.title)

        if 0 <= self._active_sheet_index < self.sheet_tab_bar.count():
            self.sheet_tab_bar.setCurrentIndex(self._active_sheet_index)

        self.sheet_tab_bar.blockSignals(False)
        self._sync_bottom_bar_visibility()

    def _sync_bottom_bar_visibility(self) -> None:
        """한 창 탭 안에서는 [전체화면][저장] 등이 맨 위 띠로 옮겨 갔으므로,
        열린 문서 탭이 없으면 이 줄 자체를 숨겨 패널을 위로 붙인다."""
        if not getattr(self, "_embedded_page", False) or not hasattr(self, "bottom_bar"):
            return
        if getattr(self, "_is_editor_fullscreen", False):
            self.bottom_bar.hide()
            return
        self.bottom_bar.setVisible(self.sheet_tab_bar.count() > 0)

    def _switch_sheet_to_editor(self, target_index: int) -> None:
        """현재 편집 중인 시트의 최신 본문 데이터를 메모리에 동기화한 뒤 목표 시트로 전환"""
        if target_index < 0 or target_index >= len(self._open_sheets):
            return
        if self._active_sheet_index == target_index:
            return

        old_index = self._active_sheet_index
        if 0 <= old_index < len(self._open_sheets):
            old_sheet = self._open_sheets[old_index]
            self._save_current_sheet_data()

            def _after_export(text: str, hwpx_bytes: bytes | None):
                if text:
                    old_sheet.content_text = text
                if hwpx_bytes:
                    old_sheet.hwpx_blob = hwpx_bytes
                self._active_sheet_index = target_index
                self._load_sheet_to_editor(target_index)

            # 비동기로 본문 텍스트 및 HWPX 바이너리 보존 후 전환
            self.editor.export_document_data(_after_export)
        else:
            self._active_sheet_index = target_index
            self._load_sheet_to_editor(target_index)

    def _on_sheet_tab_changed(self, index: int) -> None:
        """하단 시트 탭 클릭 시 해당 업무 로드"""
        if index < 0 or index >= len(self._open_sheets):
            return
        if self._active_sheet_index == index:
            return
        self._switch_sheet_to_editor(index)

    def open_sheet(self, sheet: WorkSheetData) -> None:
        """문서를 하단 탭에 열고 중앙 에디터에 로드 (이미 열려있으면 해당 탭으로 전환)"""
        # 모든 탭이 닫혀있던 상태에서 새 문서가 열릴 때 에디터 페이지 복원 및 우측 패널 표시
        self.center_stack.setCurrentWidget(self.page_editor)
        self.right_container.show()
        if self._right_expanded:
            self.right_collapsed_bar.hide()
            self.right_panel.show()
            self.right_container.setMinimumWidth(130)
            self.right_container.setMaximumWidth(16777215)
            sizes = self.splitter.sizes()
            if len(sizes) == 3 and sizes[2] < 150:
                target_w = max(self._last_right_width, 310)
                diff = target_w - sizes[2]
                new_center = max(200, sizes[1] - diff)
                self.splitter.setSizes([sizes[0], new_center, target_w])
        else:
            self.right_panel.hide()
            self.right_collapsed_bar.show()
            self.right_container.setFixedWidth(14)

        if sheet not in self._open_sheets:
            self._open_sheets.append(sheet)
            self.sheet_tab_bar.blockSignals(True)
            idx = self.sheet_tab_bar.addTab(self._get_tab_text(sheet))
            self.sheet_tab_bar.setTabToolTip(idx, sheet.title)
            self.sheet_tab_bar.blockSignals(False)

        tab_idx = self._open_sheets.index(sheet)
        if self._active_sheet_index == tab_idx:
            # 이미 현재 열려있는 탭이면 다시 로드하지 않음 (깜빡임 및 편집 내용 덮어쓰기 완전 방지)
            return

        self.sheet_tab_bar.blockSignals(True)
        self.sheet_tab_bar.setCurrentIndex(tab_idx)
        self.sheet_tab_bar.blockSignals(False)
        self._switch_sheet_to_editor(tab_idx)

    def _on_sheet_tab_close(self, index: int) -> None:
        """하단 시트 탭의 X 버튼 클릭 시 탭 닫기 (미저장 시 저장 여부 확인)"""
        if index < 0 or index >= len(self._open_sheets):
            return
        sheet = self._open_sheets[index]
        if sheet.is_dirty:
            # 먼저 해당 시트로 전환하여 확인
            if self._active_sheet_index != index:
                self.sheet_tab_bar.setCurrentIndex(index)
                self._active_sheet_index = index
                self._load_sheet_to_editor(index)

            msg_box = QMessageBox(self)
            msg_box.setWindowTitle("저장되지 않은 변경사항")
            msg_box.setText(f"'{sheet.title}' 문서에 저장되지 않은 변경사항이 있습니다.\n\n닫기 전에 저장하시겠습니까?")
            btn_save = msg_box.addButton("저장(&S)", QMessageBox.ButtonRole.AcceptRole)
            btn_discard = msg_box.addButton("저장 안 함(&D)", QMessageBox.ButtonRole.DestructiveRole)
            btn_cancel = msg_box.addButton("취소", QMessageBox.ButtonRole.RejectRole)
            msg_box.setDefaultButton(btn_save)
            msg_box.exec()

            clicked = msg_box.clickedButton()
            if clicked == btn_cancel:
                return  # 닫기 취소
            elif clicked == btn_save:
                self._save_sheet_sync(sheet)
            elif clicked == btn_discard:
                self._reload_sheet_from_db(sheet)

        was_active = (self._active_sheet_index == index)

        self._open_sheets.pop(index)
        self.sheet_tab_bar.blockSignals(True)
        self.sheet_tab_bar.removeTab(index)
        self.sheet_tab_bar.blockSignals(False)

        if not self._open_sheets:
            self._active_sheet_index = -1
            self._clear_editor_view()
            return

        if was_active:
            # 현재 활성 탭을 닫은 경우: 남은 탭 중 인접한 탭으로 이동 및 로드
            new_idx = max(0, min(index, len(self._open_sheets) - 1))
            self.sheet_tab_bar.blockSignals(True)
            self.sheet_tab_bar.setCurrentIndex(new_idx)
            self.sheet_tab_bar.blockSignals(False)
            self._active_sheet_index = new_idx
            self._load_sheet_to_editor(new_idx)
        else:
            # 다른 탭을 닫은 경우: 현재 보고 있던 시트는 그대로 유지하며 인덱스만 보정 (불필요한 리로드 및 * 발생 완전 방지)
            if index < self._active_sheet_index:
                self._active_sheet_index -= 1
            self.sheet_tab_bar.blockSignals(True)
            self.sheet_tab_bar.setCurrentIndex(self._active_sheet_index)
            self.sheet_tab_bar.blockSignals(False)

    def closeEvent(self, event):
        """다이얼로그 닫힐 때 미저장 시트 확인 및 창 상태 저장"""
        for sheet in list(self._open_sheets):
            if sheet.is_dirty:
                self.open_sheet(sheet)
                msg_box = QMessageBox(self)
                msg_box.setWindowTitle("저장되지 않은 변경사항")
                msg_box.setText(f"'{sheet.title}' 문서에 저장되지 않은 변경사항이 있습니다.\n\n창을 닫기 전에 저장하시겠습니까?")
                btn_save = msg_box.addButton("저장(&S)", QMessageBox.ButtonRole.AcceptRole)
                btn_discard = msg_box.addButton("저장 안 함(&D)", QMessageBox.ButtonRole.DestructiveRole)
                btn_cancel = msg_box.addButton("취소", QMessageBox.ButtonRole.RejectRole)
                msg_box.setDefaultButton(btn_save)
                msg_box.exec()

                clicked = msg_box.clickedButton()
                if clicked == btn_cancel:
                    event.ignore()
                    return
                elif clicked == btn_save:
                    self._save_sheet_sync(sheet)
                elif clicked == btn_discard:
                    self._reload_sheet_from_db(sheet)

        # 실행 중인 법령 온라인 조회 백그라운드 워커 종료
        if hasattr(self, "_law_enrich_worker") and self._law_enrich_worker and self._law_enrich_worker.isRunning():
            self._law_enrich_worker.abort()
            self._law_enrich_worker.wait(200)

        self._save_window_state()
        event.accept()

    def showEvent(self, event):
        super().showEvent(event)
        if not event.spontaneous() and self.repository:
            self._load_categories_from_db()
            self._refresh_category_combos()
            self._refresh_category_tree()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._save_window_state()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        toast = getattr(self, "_active_toast", None)
        if toast is not None:
            try:
                import shiboken6
                if shiboken6.isValid(toast) and toast.isVisible():
                    toast._reposition()
                elif not shiboken6.isValid(toast):
                    self._active_toast = None
            except Exception:
                self._active_toast = None

    def show_floating_toast(self, message: str) -> None:
        """업무 관리창 정중앙에 스킨 색상에 맞춰 떴다가 자동으로 사라지는 플로팅 알림 표시"""
        old_toast = getattr(self, "_active_toast", None)
        if old_toast is not None:
            try:
                import shiboken6
                if shiboken6.isValid(old_toast):
                    old_toast.close()
            except Exception:
                pass
            self._active_toast = None
        new_toast = FloatingToastOverlay(self, message, self.palette, duration_ms=1200)
        self._active_toast = new_toast
        try:
            new_toast.destroyed.connect(lambda *_: setattr(self, "_active_toast", None))
        except Exception:
            pass
        new_toast.show()
        new_toast.raise_()

    def _restore_window_state(self) -> None:
        """이전 종료 시점의 창 위치, 크기, 좌우 패널 상태 및 폴더 펼침 상태 복원"""
        left_expanded = None
        right_expanded = None
        last_left_width = None
        last_right_width = None
        splitter_sizes = None
        expanded_cat_ids = None

        try:
            settings = QSettings("TaskCalendar", "WorkManager")
            geo = settings.value("geometry")
            if geo:
                self.restoreGeometry(geo)
            if settings.contains("left_expanded"):
                left_expanded = settings.value("left_expanded", type=bool)
            if settings.contains("right_expanded"):
                right_expanded = settings.value("right_expanded", type=bool)
            if settings.contains("last_left_width"):
                last_left_width = settings.value("last_left_width", type=int)
            if settings.contains("last_right_width"):
                last_right_width = settings.value("last_right_width", type=int)
            s_sizes = settings.value("splitter_sizes")
            if s_sizes and isinstance(s_sizes, (list, tuple)) and len(s_sizes) == 3:
                splitter_sizes = [int(s) for s in s_sizes]
            exp_ids = settings.value("expanded_category_ids")
            if exp_ids is not None and isinstance(exp_ids, (list, tuple)):
                expanded_cat_ids = [int(i) for i in exp_ids if str(i).lstrip("-").isdigit()]
        except Exception:
            pass

        if self.repository:
            try:
                import json
                raw = self.repository.get_setting("work_manager_layout_state", "")
                if not raw:
                    raw = self.repository.get_setting("work_manager_geometry", "")
                if raw:
                    data = json.loads(raw)
                    if not self.geometry().isValid() or self.width() <= 100:
                        w = data.get("w")
                        h = data.get("h")
                        x = data.get("x")
                        y = data.get("y")
                        if w and h:
                            self.resize(w, h)
                        if x is not None and y is not None:
                            self.move(x, y)
                        if data.get("maximized"):
                            self.showMaximized()
                    if left_expanded is None and "left_expanded" in data:
                        left_expanded = bool(data["left_expanded"])
                    if right_expanded is None and "right_expanded" in data:
                        right_expanded = bool(data["right_expanded"])
                    if last_left_width is None and "last_left_width" in data:
                        last_left_width = int(data["last_left_width"])
                    if last_right_width is None and "last_right_width" in data:
                        last_right_width = int(data["last_right_width"])
                    if splitter_sizes is None and "splitter_sizes" in data:
                        splitter_sizes = [int(s) for s in data["splitter_sizes"]]
                    if expanded_cat_ids is None and "expanded_category_ids" in data:
                        expanded_cat_ids = [int(i) for i in data["expanded_category_ids"]]
            except Exception:
                pass

        if last_left_width is not None and last_left_width > 60:
            self._last_left_width = last_left_width
        else:
            self._last_left_width = 320

        if last_right_width is not None and last_right_width > 60:
            self._last_right_width = last_right_width
        else:
            self._last_right_width = 320

        if expanded_cat_ids is not None:
            self._expanded_category_ids = set(expanded_cat_ids)
            self._has_saved_expanded_ids = True
            self._apply_folder_states_to_tree()

        # 좌우 패널 접힘/펼침 상태 복원
        if left_expanded is False:
            self._collapse_left_panel()
        elif left_expanded is True:
            self._expand_left_panel()

        if right_expanded is False:
            self._collapse_right_panel()
        elif right_expanded is True:
            self._expand_right_panel()

        if splitter_sizes and len(splitter_sizes) == 3 and sum(splitter_sizes) > 300:
            # 사용자가 변경했던 사이즈를 그대로 정확히 복원
            s0, s1, s2 = splitter_sizes
            if self._left_expanded and s0 < 60:
                s0 = self._last_left_width
            if self._right_expanded and s2 < 60:
                s2 = self._last_right_width
            self.splitter.setSizes([s0, s1, s2])
        else:
            # 처음 띄울 때 (저장된 설정이 없음):
            # 모든 버튼들이 다 보이는 초기 권장 크기 (좌 320px, 중앙 잔여, 우 320px)
            total_w = self.width() if self.width() > 800 else 1260
            center_w = max(400, total_w - 640)
            self.splitter.setSizes([320, center_w, 320])

    def _save_window_state(self) -> None:
        """창 위치, 크기, 좌우 패널 상태 및 폴더 펼침 상태 저장"""
        try:
            settings = QSettings("TaskCalendar", "WorkManager")
            settings.setValue("geometry", self.saveGeometry())
            settings.setValue("left_expanded", self._left_expanded)
            settings.setValue("right_expanded", self._right_expanded)
            settings.setValue("last_left_width", self._last_left_width)
            settings.setValue("last_right_width", self._last_right_width)
            settings.setValue("splitter_sizes", self.splitter.sizes())
            settings.setValue("expanded_category_ids", list(self._expanded_category_ids))
        except Exception:
            pass

        if self.repository:
            try:
                import json
                geo = self.normalGeometry() if self.isMaximized() else self.geometry()
                data = {
                    "x": int(geo.x()),
                    "y": int(geo.y()),
                    "w": int(geo.width()),
                    "h": int(geo.height()),
                    "maximized": self.isMaximized(),
                    "left_expanded": self._left_expanded,
                    "right_expanded": self._right_expanded,
                    "last_left_width": self._last_left_width,
                    "last_right_width": self._last_right_width,
                    "splitter_sizes": self.splitter.sizes(),
                    "expanded_category_ids": list(self._expanded_category_ids),
                }
                self.repository.set_setting("work_manager_layout_state", json.dumps(data))
                self.repository.save()
            except Exception:
                pass

    def _clear_editor_view(self) -> None:
        """열려있는 탭이 없을 때 에디터 입력 초기화 및 빈 페이지 표시"""
        self.work_title_input.setText("")
        self.meta_assignee_input.setText("")
        self.meta_deadline_input.setText("")
        self._refresh_attachments_list([])
        self._refresh_work_schedules_list(None)
        self.category_tree.blockSignals(True)
        self.category_tree.clearSelection()
        self.category_tree.blockSignals(False)
        self.center_stack.setCurrentWidget(self.page_empty)

    def _on_tree_item_expanded(self, item: QTreeWidgetItem) -> None:
        """폴더 펼침 시 📂 아이콘 전환 및 상태 기록 (문서 제외)"""
        if isinstance(item.data(0, Qt.UserRole), WorkSheetData):
            return
        raw_name = item.data(0, Qt.UserRole + 2)
        if raw_name:
            item.setText(0, f"📂 {raw_name}")
            cat_id = item.data(0, Qt.UserRole + 1)
            rel_path = item.data(0, Qt.UserRole + 3)
            if cat_id is not None:
                self._expanded_category_ids.add(int(cat_id))
            if rel_path:
                self._expanded_folder_paths.add(str(rel_path))
            self._has_saved_expanded_ids = True

    def _on_tree_item_collapsed(self, item: QTreeWidgetItem) -> None:
        """폴더 접힘 시 📁 아이콘 전환 및 상태 기록 (문서 제외)"""
        if isinstance(item.data(0, Qt.UserRole), WorkSheetData):
            return
        raw_name = item.data(0, Qt.UserRole + 2)
        if raw_name:
            item.setText(0, f"📁 {raw_name}")
            cat_id = item.data(0, Qt.UserRole + 1)
            rel_path = item.data(0, Qt.UserRole + 3)
            if cat_id is not None:
                self._expanded_category_ids.discard(int(cat_id))
            if rel_path:
                self._expanded_folder_paths.discard(str(rel_path))
            self._has_saved_expanded_ids = True

    def _apply_folder_states_to_tree(self) -> None:
        """기록된 _expanded_category_ids 및 _expanded_folder_paths에 따라 트리 폴더 펼침/접힘 및 아이콘 일괄 적용"""
        self.category_tree.blockSignals(True)

        def apply_item(item: QTreeWidgetItem):
            sheet = item.data(0, Qt.UserRole)
            if not isinstance(sheet, WorkSheetData):
                cat_id = item.data(0, Qt.UserRole + 1)
                raw_name = item.data(0, Qt.UserRole + 2)
                rel_path = item.data(0, Qt.UserRole + 3)
                expanded = False
                if cat_id is not None and int(cat_id) in self._expanded_category_ids:
                    expanded = True
                elif rel_path and str(rel_path) in self._expanded_folder_paths:
                    expanded = True
                item.setExpanded(expanded)
                if raw_name:
                    icon = "📂" if expanded else "📁"
                    item.setText(0, f"{icon} {raw_name}")
            for k in range(item.childCount()):
                apply_item(item.child(k))

        for i in range(self.category_tree.topLevelItemCount()):
            apply_item(self.category_tree.topLevelItem(i))

        self.category_tree.blockSignals(False)

    def _on_sheet_tab_double_clicked(self, index: int) -> None:
        """하단 시트 탭 더블 클릭 시 시트 이름 변경 (엑셀 스타일)"""
        if index < 0 or index >= len(self._open_sheets):
            return
        sheet = self._open_sheets[index]
        new_title, ok = get_input_text(
            self, "업무 시트 이름 변경", "새 시트 이름:", text=sheet.title
        )
        if ok and new_title.strip():
            cleaned_title = new_title.strip()
            if cleaned_title != sheet.title:
                conflict = any(
                    s for s in self._all_sheets
                    if s is not sheet and s.title.strip() == cleaned_title and (
                        (sheet.category_id is not None and s.category_id == sheet.category_id) or s.category == sheet.category
                    )
                )
                if conflict:
                    self.show_floating_toast(f"[{sheet.category}] 분류에 이미 동일한 이름의 업무가 있습니다.")
                    return
                old_title = sheet.title
                sheet.title = cleaned_title
                try:
                    grp = self._group_no(sheet.category, sheet.category_id)
                    catp = self._cat_path(sheet.category, sheet.category_id)
                    work_files.rename_sheet_file(grp, catp, old_title, sheet.title)
                    moved = work_files.rename_attachment_dir(grp, catp, old_title, sheet.title)
                    if moved and self.repository:
                        self.repository.update_attachment_paths_under(str(moved[0]), str(moved[1]))
                except Exception:
                    pass
                self.work_title_input.setText(sheet.title)
                if self.repository and sheet.db_id:
                    self.repository.upsert_work_item(
                        work_id=sheet.db_id,
                        title=sheet.title,
                        category_name=sheet.category,
                        category_id=sheet.category_id,
                        cycle=sheet.cycle,
                        assignee=sheet.assignee,
                        deadline=sheet.deadline,
                        content_text=sheet.content_text,
                        content_html=sheet.content_html,
                        hwpx_blob=sheet.hwpx_blob,
                    )
                self._update_tab_title(sheet)
                self._refresh_category_tree()

    def _on_tab_context_menu(self, pos: QPoint) -> None:
        """시트 탭 우클릭 컨텍스트 메뉴"""
        tab_idx = self.sheet_tab_bar.tabAt(pos)
        if tab_idx < 0 or tab_idx >= len(self._open_sheets):
            return
        target = self._open_sheets[tab_idx]
        menu = QMenu(self)
        panel = self.palette.get("panel", "#FFFFFF")
        text = self.palette.get("text", "#1F2328")
        line = self.palette.get("line", "#CBD5E0")
        menu.setStyleSheet(f"""
            QMenu {{
                background-color: {panel};
                color: {text};
                border: 1px solid {line};
                border-radius: 6px;
                padding: 4px;
            }}
            QMenu::item {{
                padding: 6px 16px 6px 12px;
                border-radius: 4px;
                font-size: 12px;
            }}
            QMenu::item:selected {{
                background-color: #F1F5F9;
                color: #0284C7;
            }}
            QMenu::separator {{
                height: 1px;
                background: {line};
                margin: 4px 6px;
            }}
        """)
        act_save = menu.addAction("저장")
        menu.addSeparator()
        act_close = menu.addAction("탭 닫기")
        act_close_all = menu.addAction("모든 탭 닫기")
        act_close_other = menu.addAction("다른 탭 모두 닫기")
        act_rename = menu.addAction("이름 바꾸기")
        act_duplicate = menu.addAction("시트 복제")
        act_reg_cal = menu.addAction("캘린더에 일정 등록")
        menu.addSeparator()
        act_delete = menu.addAction("업무 삭제 (DB 영구 삭제)")

        action = menu.exec(self.sheet_tab_bar.mapToGlobal(pos))
        if action == act_save:
            # 해당 탭으로 전환 후 저장 수행
            if self._active_sheet_index != tab_idx:
                self.open_sheet(target)
            self._on_save_button_clicked()
        elif action == act_reg_cal:
            self._register_sheet_to_calendar(target)
        elif action == act_close:
            self._on_sheet_tab_close(tab_idx)
        elif action == act_close_all:
            self._on_close_all_tabs()
        elif action == act_close_other:
            self._on_close_other_tabs(tab_idx)
        elif action == act_rename:
            self._on_sheet_tab_double_clicked(tab_idx)
        elif action == act_duplicate:
            self._duplicate_sheet(target)
        elif action == act_delete:
            self._delete_sheet_permanently(target)

    def _on_open_all_sheets(self, target_folder_item: QTreeWidgetItem | None = None) -> None:
        """지정된 업무분류 폴더(또는 미지정 시 전체 트리)에 속한 업무 문서들을 탭에 한꺼번에 열기"""
        sheets: list[WorkSheetData] = []

        def _walk(node: QTreeWidgetItem):
            node.setExpanded(True)
            sh = node.data(0, Qt.UserRole)
            if isinstance(sh, WorkSheetData) and sh not in sheets:
                sheets.append(sh)
            for k in range(node.childCount()):
                _walk(node.child(k))

        if target_folder_item is not None:
            _walk(target_folder_item)
        else:
            for i in range(self.category_tree.topLevelItemCount()):
                _walk(self.category_tree.topLevelItem(i))

        if not sheets:
            self.show_floating_toast("해당 분류에 열 수 있는 업무 문서가 없습니다.")
            return

        # 에디터 및 우측 패널 복원
        self.center_stack.setCurrentWidget(self.page_editor)
        self.right_container.show()
        if self._right_expanded:
            self.right_collapsed_bar.hide()
            self.right_panel.show()
            self.right_container.setMinimumWidth(130)
            self.right_container.setMaximumWidth(16777215)
            sizes = self.splitter.sizes()
            if len(sizes) == 3 and sizes[2] < 150:
                target_w = max(self._last_right_width, 310)
                diff = target_w - sizes[2]
                new_center = max(200, sizes[1] - diff)
                self.splitter.setSizes([sizes[0], new_center, target_w])
        else:
            self.right_panel.hide()
            self.right_collapsed_bar.show()
            self.right_container.setFixedWidth(14)

        self.sheet_tab_bar.blockSignals(True)
        for sh in sheets:
            if sh not in self._open_sheets:
                self._open_sheets.append(sh)
                idx = self.sheet_tab_bar.addTab(self._get_tab_text(sh))
                self.sheet_tab_bar.setTabToolTip(idx, sh.title)
        self.sheet_tab_bar.blockSignals(False)

        # 열린 업무 중 첫 번째 업무 탭으로 포커스 (아직 활성 탭이 없거나 다른 분류를 보고 있던 경우)
        first_sheet = sheets[0]
        target_idx = self._open_sheets.index(first_sheet) if first_sheet in self._open_sheets else 0
        if self._active_sheet_index < 0:
            self.sheet_tab_bar.blockSignals(True)
            self.sheet_tab_bar.setCurrentIndex(target_idx)
            self.sheet_tab_bar.blockSignals(False)
            self._active_sheet_index = target_idx
            self._load_sheet_to_editor(target_idx)
        elif self._active_sheet_index != target_idx and self._open_sheets[self._active_sheet_index] not in sheets:
            self.sheet_tab_bar.blockSignals(True)
            self.sheet_tab_bar.setCurrentIndex(target_idx)
            self.sheet_tab_bar.blockSignals(False)
            self._switch_sheet_to_editor(target_idx)

    def _on_close_all_tabs(self, target_folder_item: QTreeWidgetItem | None = None) -> None:
        """지정된 업무분류 폴더(또는 미지정 시 전체)의 열려있는 시트 탭을 한꺼번에 닫기"""
        if not self._open_sheets:
            return

        if target_folder_item is not None:
            folder_sheets: list[WorkSheetData] = []

            def _walk_close(node: QTreeWidgetItem):
                sh = node.data(0, Qt.UserRole)
                if isinstance(sh, WorkSheetData) and sh not in folder_sheets:
                    folder_sheets.append(sh)
                for k in range(node.childCount()):
                    _walk_close(node.child(k))

            _walk_close(target_folder_item)
            targets_to_close = [sh for sh in self._open_sheets if sh in folder_sheets]
        else:
            targets_to_close = list(self._open_sheets)

        if not targets_to_close:
            return

        for sheet in targets_to_close:
            if sheet.is_dirty and sheet in self._open_sheets:
                curr_idx = self._open_sheets.index(sheet)
                if self._active_sheet_index != curr_idx:
                    self.sheet_tab_bar.blockSignals(True)
                    self.sheet_tab_bar.setCurrentIndex(curr_idx)
                    self.sheet_tab_bar.blockSignals(False)
                    self._active_sheet_index = curr_idx
                    self._load_sheet_to_editor(curr_idx)

                msg_box = QMessageBox(self)
                msg_box.setWindowTitle("저장되지 않은 변경사항")
                msg_box.setText(f"'{sheet.title}' 문서에 저장되지 않은 변경사항이 있습니다.\n\n닫기 전에 저장하시겠습니까?")
                btn_save = msg_box.addButton("저장(&S)", QMessageBox.ButtonRole.AcceptRole)
                btn_discard = msg_box.addButton("저장 안 함(&D)", QMessageBox.ButtonRole.DestructiveRole)
                btn_cancel = msg_box.addButton("취소", QMessageBox.ButtonRole.RejectRole)
                msg_box.setDefaultButton(btn_save)
                msg_box.exec()

                clicked = msg_box.clickedButton()
                if clicked == btn_cancel:
                    return
                elif clicked == btn_save:
                    self._save_sheet_sync(sheet)
                elif clicked == btn_discard:
                    self._reload_sheet_from_db(sheet)

        active_sheet = (
            self._open_sheets[self._active_sheet_index]
            if 0 <= self._active_sheet_index < len(self._open_sheets)
            else None
        )
        was_active_closed = active_sheet in targets_to_close

        self.sheet_tab_bar.blockSignals(True)
        for sheet in targets_to_close:
            if sheet in self._open_sheets:
                idx = self._open_sheets.index(sheet)
                self._open_sheets.pop(idx)
                self.sheet_tab_bar.removeTab(idx)
        self.sheet_tab_bar.blockSignals(False)

        if not self._open_sheets:
            self._active_sheet_index = -1
            self._clear_editor_view()
            return

        if was_active_closed:
            new_idx = min(max(0, self._active_sheet_index), len(self._open_sheets) - 1)
            self.sheet_tab_bar.blockSignals(True)
            self.sheet_tab_bar.setCurrentIndex(new_idx)
            self.sheet_tab_bar.blockSignals(False)
            self._active_sheet_index = new_idx
            self._load_sheet_to_editor(new_idx)
        elif active_sheet in self._open_sheets:
            new_idx = self._open_sheets.index(active_sheet)
            self._active_sheet_index = new_idx
            self.sheet_tab_bar.blockSignals(True)
            self.sheet_tab_bar.setCurrentIndex(new_idx)
            self.sheet_tab_bar.blockSignals(False)

    def _on_close_other_tabs(self, keep_idx: int) -> None:
        """지정한 탭을 제외하고 나머지 모든 탭을 닫기"""
        if keep_idx < 0 or keep_idx >= len(self._open_sheets):
            return
        target = self._open_sheets[keep_idx]
        # target을 제외한 다른 시트들 닫기
        idx = len(self._open_sheets) - 1
        while idx >= 0:
            if idx < len(self._open_sheets) and self._open_sheets[idx] is not target:
                before_count = len(self._open_sheets)
                self._on_sheet_tab_close(idx)
                if len(self._open_sheets) == before_count:
                    # 취소 시 중단
                    break
            idx -= 1

    def _duplicate_sheet(self, src: WorkSheetData) -> None:
        """시트 복제 및 새 탭 오픈 (동일 폴더 내 중복 방지)"""
        existing_titles = {
            s.title.strip() for s in self._all_sheets
            if (src.category_id is not None and s.category_id == src.category_id) or s.category == src.category
        }
        new_title = f"{src.title} (사본)"
        counter = 2
        while new_title in existing_titles:
            new_title = f"{src.title} (사본 {counter})"
            counter += 1

        db_id = None
        if self.repository:
            db_id = self.repository.upsert_work_item(
                work_id=None,
                title=new_title,
                category_name=src.category,
                category_id=src.category_id,
                cycle=src.cycle,
                assignee=src.assignee,
                deadline=src.deadline,
                content_text=src.content_text,
                content_html=src.content_html,
                hwpx_blob=src.hwpx_blob,
                sort_order=len(self._all_sheets) + 1,
            )
        new_sheet = WorkSheetData(
            db_id=db_id,
            sheet_id=f"sheet_{db_id or len(self._all_sheets)+1}",
            title=new_title,
            category=src.category,
            cycle=src.cycle,
            assignee=src.assignee,
            deadline=src.deadline,
            content_html=src.content_html,
            content_text=src.content_text,
            hwpx_blob=src.hwpx_blob,
            attachments=list(src.attachments),
        )
        self._all_sheets.append(new_sheet)
        self._persist_sheet_file(new_sheet)
        self._refresh_category_tree()
        self.open_sheet(new_sheet)

    def _delete_sheet_permanently(self, target: WorkSheetData) -> None:
        """업무 문서 1건 DB 영구 삭제 및 탭/트리 반영"""
        self._delete_sheets_permanently([target])

    def _delete_sheets_permanently(self, targets: list[WorkSheetData]) -> None:
        """선택한 업무 문서들을 한 번에 DB·디스크에서 영구 삭제하고 탭/트리를 갱신한다."""
        unique: list[WorkSheetData] = []
        seen_ids: set[int] = set()
        for target in targets:
            if id(target) not in seen_ids:
                seen_ids.add(id(target))
                unique.append(target)
        if not unique:
            return

        if len(unique) == 1:
            target = unique[0]
            msg = (
                f"'{target.title}' 업무를 완전히 삭제하시겠습니까?\n\n"
                "※ 등록된 본문 문서 및 해당 업무의 첨부파일·폴더가 디스크(컴퓨터) 및 DB에서 함께 영구 삭제됩니다."
            )
        else:
            names = "\n".join(f"• {s.title}" for s in unique[:10])
            if len(unique) > 10:
                names += f"\n• 외 {len(unique) - 10}개"
            msg = (
                f"선택한 업무 {len(unique)}개를 완전히 삭제하시겠습니까?\n\n"
                f"{names}\n\n"
                "※ 등록된 본문 문서 및 첨부파일·폴더가 디스크(컴퓨터) 및 DB에서 함께 영구 삭제됩니다."
            )
        res = QMessageBox.question(
            self,
            "업무 및 첨부파일 영구 삭제",
            msg,
            QMessageBox.Yes | QMessageBox.No,
        )
        if res != QMessageBox.Yes:
            return

        active_sheet = (
            self._open_sheets[self._active_sheet_index]
            if 0 <= self._active_sheet_index < len(self._open_sheets)
            else None
        )

        for target in unique:
            try:
                grp = self._group_no(target.category, target.category_id)
                catp = self._cat_path(target.category, target.category_id)
                work_files.delete_sheet_file(grp, catp, target.title)
                for g in ("1", "2", "3", "4", "5"):
                    work_files.delete_sheet_file(g, catp, target.title)
            except Exception as e:
                logger.warning(f"Failed to delete sheet file from disk: {e}")
            if self.repository and target.db_id:
                self.repository.delete_work_item(target.db_id)
            if target in self._all_sheets:
                self._all_sheets.remove(target)

        for target in unique:
            if target in self._open_sheets:
                idx = self._open_sheets.index(target)
                self._open_sheets.pop(idx)
                self.sheet_tab_bar.blockSignals(True)
                self.sheet_tab_bar.removeTab(idx)
                self.sheet_tab_bar.blockSignals(False)

        if self._open_sheets:
            if active_sheet in self._open_sheets:
                new_idx = self._open_sheets.index(active_sheet)
            else:
                new_idx = max(0, min(self._active_sheet_index, len(self._open_sheets) - 1))
            self._active_sheet_index = new_idx
            self.sheet_tab_bar.blockSignals(True)
            self.sheet_tab_bar.setCurrentIndex(new_idx)
            self.sheet_tab_bar.blockSignals(False)
            self._load_sheet_to_editor(new_idx)
        else:
            self._active_sheet_index = -1
            self._clear_editor_view()
        self._refresh_category_tree()

    def showEvent(self, event):
        super().showEvent(event)
        # __init__ 시점(창 미표시)에서 setSizes 를 호출하면 Qt 가 최소폭(130px)으로
        # 강제해 좌우 패널이 좁아진다. 창이 실제로 표시된 뒤 한 번 더 적용한다.
        if not getattr(self, "_panel_sizes_applied", False):
            self._panel_sizes_applied = True
            QTimer.singleShot(0, self._apply_restored_panel_sizes)
        if hasattr(self, "search_input") and self.search_input:
            self.search_input.clearFocus()
        if self._active_sheet_index >= 0:
            QTimer.singleShot(250, self._focus_editor)
        if not getattr(self, "_first_show_prompt_done", False):
            self._first_show_prompt_done = True
            QTimer.singleShot(350, self._check_first_time_context_menu_prompt)
        if not getattr(self, "_work_migration_checked", False):
            self._work_migration_checked = True
            QTimer.singleShot(500, self._work_startup_sync)

    def _apply_restored_panel_sizes(self) -> None:
        """창이 표시된 뒤 저장된 좌·우 패널 폭을 확정적으로 적용한다."""
        try:
            sizes = self.splitter.sizes()
            if len(sizes) != 3:
                return
            s0, s1, s2 = sizes
            # 최소폭(130px)으로 붙어 있는 경우에만 저장된 폭으로 되돌린다.
            if self._left_expanded and s0 < 200:
                s0 = max(self._last_left_width, 320)
            if self._right_expanded and s2 < 200:
                s2 = max(self._last_right_width, 320)
            if (s0, s1, s2) != tuple(sizes):
                self.splitter.setSizes([s0, s1, s2])
        except Exception:
            logger.debug("Failed to apply restored panel sizes")

    def _focus_editor(self) -> None:
        """문서 편집기로 포커스를 이동하여 즉시 타이핑할 수 있도록 함"""
        if hasattr(self, "search_input") and self.search_input:
            self.search_input.clearFocus()
        if hasattr(self, "editor") and self.editor:
            self.editor.setFocus()

    def _load_sheet_to_editor(self, index: int) -> None:
        """선택된 시트 데이터를 중앙 에디터와 우측 패널에 주입"""
        if index < 0 or index >= len(self._open_sheets):
            return

        self._is_loading_sheet = True
        sheet = self._open_sheets[index]

        self.work_title_input.setText(sheet.title)

        c_idx = self.meta_cat_combo.findText(sheet.category)
        if c_idx >= 0:
            self.meta_cat_combo.setCurrentIndex(c_idx)

        cy_idx = self.meta_cycle_combo.findText(sheet.cycle)
        if cy_idx >= 0:
            self.meta_cycle_combo.setCurrentIndex(cy_idx)

        self.meta_assignee_input.setText(sheet.assignee)
        self.meta_deadline_input.setText(sheet.deadline)

        # work/ 디스크 파일이 본체: 항상 디스크 파일을 직접 읽어 에디터에 로드
        try:
            wf_path = work_files.find_sheet_file(self._group_no(sheet.category, sheet.category_id), self._cat_path(sheet.category, sheet.category_id), sheet.title or "무제 업무")
            if wf_path and wf_path.exists():
                if work_files.is_native_file(wf_path):
                    sheet.hwpx_blob = wf_path.read_bytes()
                elif work_files.is_text_file(wf_path):
                    sheet.content_text = wf_path.read_text(encoding="utf-8", errors="replace")
            else:
                # 디스크에 파일이 없으면 즉시 표준 빈 .hwpx 파일을 디스크에 생성하여 실체화
                dest = work_files.sheet_hwpx_path(self._group_no(sheet.category, sheet.category_id), self._cat_path(sheet.category, sheet.category_id), sheet.title or "무제 업무")
                dest.parent.mkdir(parents=True, exist_ok=True)
                blob = sheet.hwpx_blob or work_files.build_empty_hwpx(sheet.title or "새 업무")
                dest.write_bytes(blob)
                sheet.hwpx_blob = blob
        except Exception as e:
            logger.warning("Failed to load/ensure sheet disk file: %s", e)

        # rhwp 에디터로 본문 로드 (HWPX 바이너리가 있으면 무손실 원본 로드, 없으면 텍스트로 로드)
        self.editor.load_document(
            title=sheet.title,
            text=sheet.content_text,
            hwpx_bytes=sheet.hwpx_blob,
        )

        # 우측 첨부파일 갱신 (폴더 스캔 기반: 폴더가 진실, DB는 자동 보정)
        self._sync_attachments_from_disk(sheet)

        # 우측 관련 일정 목록 갱신
        self._refresh_work_schedules_list(sheet)

        # 좌측 카테고리 트리 선택 동기화
        self._sync_tree_selection(index)

        # 검색창 포커스 해제 및 문서 편집기로 포커스 자동 전환
        if hasattr(self, "search_input") and self.search_input:
            self.search_input.clearFocus()
        QTimer.singleShot(250, self._focus_editor)

        # 로딩 플래그 해제 (충분한 딜레이를 주어 웹 에디터 파싱/렌더링 중 발생하는 초기 변경 이벤트 무시)
        def _finish_loading():
            self._is_loading_sheet = False
            # 로딩 완료 시점에 원본 시트의 is_dirty 상태를 깨끗하게 유지
            if 0 <= self._active_sheet_index < len(self._open_sheets):
                curr = self._open_sheets[self._active_sheet_index]
                if curr.is_dirty:
                    curr.is_dirty = False
                    self._update_tab_title(curr)

        QTimer.singleShot(600, _finish_loading)
        # 법령 근거 스캔 및 개정 여부 비동기 확인
        QTimer.singleShot(700, self._scan_active_sheet_laws)

    def _sync_tree_selection(self, index: int) -> None:
        """좌측 카테고리 트리의 선택 항목을 현재 열린 시트와 동기화 (다단계 폴더 재귀 탐색)"""
        self.category_tree.blockSignals(True)
        if index < 0 or index >= len(self._open_sheets):
            self.category_tree.clearSelection()
            self.category_tree.blockSignals(False)
            return

        current_sheet = self._open_sheets[index]

        def find(item: QTreeWidgetItem) -> QTreeWidgetItem | None:
            item_sheet = item.data(0, Qt.UserRole)
            if isinstance(item_sheet, WorkSheetData) and (
                item_sheet is current_sheet
                or (current_sheet.db_id and getattr(item_sheet, "db_id", None) == current_sheet.db_id)
            ):
                return item
            for k in range(item.childCount()):
                found = find(item.child(k))
                if found is not None:
                    return found
            return None

        for i in range(self.category_tree.topLevelItemCount()):
            found = find(self.category_tree.topLevelItem(i))
            if found is not None:
                self.category_tree.setCurrentItem(found)
                break
        self.category_tree.blockSignals(False)

    def _save_current_sheet_data(self) -> None:
        """현재 편집 중인 시트 내용 메모리 저장 및 메타 DB 저장"""
        if self._is_loading_sheet:
            return
        if 0 <= self._active_sheet_index < len(self._open_sheets):
            current = self._open_sheets[self._active_sheet_index]
            current.title = self.work_title_input.text().strip() or "새 업무"
            current.category = self.meta_cat_combo.currentText()
            current.cycle = self.meta_cycle_combo.currentText()
            current.assignee = self.meta_assignee_input.text().strip()
            current.deadline = self.meta_deadline_input.text().strip()

    def _on_save_button_clicked(self) -> None:
        """저장 버튼(또는 Ctrl+S) 클릭 시 rhwp 에디터 내용 추출 및 DB 영구 저장"""
        if self._active_sheet_index < 0 or self._active_sheet_index >= len(self._open_sheets):
            self.show_floating_toast("저장할 열린 문서가 없습니다.")
            return

        cand_title = self.work_title_input.text().strip() or "새 업무"
        cand_cat = self.meta_cat_combo.currentText()
        current_sheet = self._open_sheets[self._active_sheet_index]
        cand_cat_id = None
        for c in self._category_rows:
            if c.get("name") == cand_cat and c.get("tab_id", 1) == self._active_category_tab_id:
                cand_cat_id = c.get("id")
                break
        if cand_cat_id is None:
            cand_cat_id = current_sheet.category_id

        conflict = any(
            s for s in self._all_sheets
            if s is not current_sheet and s.title.strip() == cand_title and (
                (cand_cat_id is not None and s.category_id == cand_cat_id) or s.category == cand_cat
            )
        )
        if conflict:
            self.show_floating_toast(f"[{cand_cat}] 폴더에 이미 동일한 업무명이 존재합니다.")
            return

        old_title = current_sheet.title
        old_cat = current_sheet.category
        old_cid = current_sheet.category_id

        def _after_export(text: str, hwpx_bytes: bytes | None):
            if 0 <= self._active_sheet_index < len(self._open_sheets):
                current = self._open_sheets[self._active_sheet_index]
                if old_title != cand_title or old_cat != cand_cat:
                    try:
                        grp_old = self._group_no(old_cat, old_cid)
                        catp_old = self._cat_path(old_cat, old_cid)
                        grp_new = self._group_no(cand_cat, cand_cat_id)
                        catp_new = self._cat_path(cand_cat, cand_cat_id)
                        if grp_old != grp_new or catp_old != catp_new:
                            work_files.move_sheet_files(grp_old, catp_old, grp_new, catp_new, old_title)
                            if old_title != cand_title:
                                work_files.rename_sheet_file(grp_new, catp_new, old_title, cand_title)
                        else:
                            work_files.rename_sheet_file(grp_new, catp_new, old_title, cand_title)
                    except Exception:
                        pass

                current.title = cand_title
                current.category = cand_cat
                current.category_id = cand_cat_id
                current.cycle = self.meta_cycle_combo.currentText()
                current.assignee = self.meta_assignee_input.text().strip()
                current.deadline = self.meta_deadline_input.text().strip()
                if text:
                    current.content_text = text
                if hwpx_bytes:
                    current.hwpx_blob = hwpx_bytes

                # 1. 파일 시스템에 실제 .hwpx 문서로 영구 저장 (파일이 본체)
                self._persist_sheet_file(current)

                # 2. DB에는 본문 내용을 넣지 않고 제목/분류/주기/담당자 메타데이터 및 연결고리만 보관
                if self.repository:
                    current.db_id = self.repository.upsert_work_item(
                        work_id=current.db_id,
                        title=current.title,
                        category_name=current.category,
                        category_id=current.category_id,
                        cycle=current.cycle,
                        assignee=current.assignee,
                        deadline=current.deadline,
                        content_text="",
                        content_html="",
                        hwpx_blob=None,
                        sort_order=self._all_sheets.index(current) if current in self._all_sheets else 0,
                    )
                current.is_dirty = False
                self._update_tab_title(current)
                self._refresh_category_tree()
                self.show_floating_toast(f"'{current.title}' 저장 완료")

        self.editor.export_document_data(_after_export)

    def _show_extra_features_menu(self) -> None:
        """부가 기능 통합 버튼 클릭 시 트리 형태(계층형 팝업 메뉴)로 기능 목록 표시"""
        from PySide6.QtWidgets import QMenu

        menu = QMenu(self)
        menu_qss = """
            QMenu {
                background-color: #FFFFFF;
                border: 1px solid #CBD5E0;
                border-radius: 6px;
                padding: 4px;
                font-size: 12px;
            }
            QMenu::item {
                padding: 6px 20px 6px 12px;
                border-radius: 4px;
                color: #1E293B;
            }
            QMenu::item:selected {
                background-color: #F1F5F9;
                color: #0284C7;
                font-weight: bold;
            }
            QMenu::separator {
                height: 1px;
                background: #E2E8F0;
                margin: 4px 6px;
            }
        """
        menu.setStyleSheet(menu_qss)

        # 1. 📄 메모로 문서 생성
        action_memo = menu.addAction("메모로 문서 생성")
        action_memo.setToolTip("저장된 메모 또는 직접 입력한 내용을 바탕으로 공문서(보고서·보도자료) HWPX 문서를 생성합니다.")
        action_memo.triggered.connect(lambda: self.open_memo_to_report_dialog())

        # 2. 🛡️ 개인정보 점검
        action_pii = menu.addAction("개인정보 점검")
        action_pii.setToolTip("업무 문서 내 개인정보(주민번호, 연락처, 이메일 등)를 검출하여 조치합니다.")
        action_pii.triggered.connect(self._run_personal_info_check)

        # 3. 🌐 다국어 변환
        action_trans = menu.addAction("다국어 변환")
        action_trans.setToolTip("연결된 AI 기능을 사용하여 현재 문서를 다국어로 변환합니다.")
        action_trans.triggered.connect(lambda: self.editor.open_ai_translate())

        menu.addSeparator()

        # 4. 📑 템플릿 (트리/하위 메뉴)
        template_menu = menu.addMenu("템플릿")
        template_menu.setStyleSheet(menu_qss)

        # 4-1. 이미지 템플릿
        action_img = template_menu.addAction("이미지 템플릿")
        action_img.setToolTip("공문서 직인·결재선·고무인 및 AI 서식 이미지 템플릿 불러오기")
        action_img.triggered.connect(self._show_image_template_dialog)

        template_menu.addSeparator()

        # 4-2. 업무 템플릿 (카테고리별 트리 서브메뉴 동적 추가)
        from taskcalendar.paths import package_root, runtime_root, work_templates_root
        import shutil

        tpl_dir = work_templates_root()
        try:
            # 기존 레거시 경로 또는 번들 패키지에서 템플릿 마이그레이션/시딩
            legacy_tpl = runtime_root() / "업무 템플릿"
            if legacy_tpl.exists() and legacy_tpl.is_dir() and not any(tpl_dir.iterdir()):
                for item in legacy_tpl.iterdir():
                    dst = tpl_dir / item.name
                    if item.is_dir():
                        shutil.copytree(item, dst, dirs_exist_ok=True)
                    elif item.is_file():
                        shutil.copy2(item, dst)
            bundled_tpl = package_root().parent / "업무 템플릿"
            if bundled_tpl.exists() and bundled_tpl.is_dir() and not any(tpl_dir.iterdir()):
                for item in bundled_tpl.iterdir():
                    dst = tpl_dir / item.name
                    if item.is_dir():
                        shutil.copytree(item, dst, dirs_exist_ok=True)
                    elif item.is_file():
                        shutil.copy2(item, dst)
        except Exception:
            pass

        categories = sorted([d for d in tpl_dir.iterdir() if d.is_dir() and d.name != "이미지 템플릿"])
        ext_priority = {".hwpx": 0, ".hwp": 1, ".md": 2, ".txt": 3}
        for cat in categories:
            cat_name = cat.name.replace("_", " ")
            sub_menu = template_menu.addMenu(f"{cat_name}")
            sub_menu.setStyleSheet(menu_qss)
            seen_stems = set()
            files = []
            candidates = [
                f for f in cat.iterdir()
                if f.is_file() and f.suffix.lower() in ext_priority
            ]
            candidates.sort(key=lambda f: (f.stem, ext_priority.get(f.suffix.lower(), 9)))
            for f in candidates:
                if f.stem not in seen_stems:
                    seen_stems.add(f.stem)
                    files.append(f)
            for f in files:
                import re as _re
                raw_stem = f.stem
                m_num = _re.match(r"^(\d+)_(.+)$", raw_stem)
                if m_num:
                    title = f"{int(m_num.group(1))}. {m_num.group(2).replace('_', ' ')}"
                else:
                    title = raw_stem.replace("_", " ")
                if f.suffix.lower() in (".hwpx", ".hwp"):
                    title = f"📄 {title}"
                act = sub_menu.addAction(title)
                act.triggered.connect(lambda _, fp=f: self._apply_template_file(fp))

        template_menu.addSeparator()
        act_open_folder = template_menu.addAction("템플릿 폴더 열기...")
        act_open_folder.triggered.connect(lambda: os.startfile(str(tpl_dir)))

        btn = getattr(self, "btn_extra_features", None) or getattr(self, "btn_template", None)
        if btn:
            pos = btn.mapToGlobal(QPoint(0, btn.height() + 2))
            menu.exec(pos)

    def open_browser_memo_manager_dialog(self) -> None:
        """브라우저 페이지 메모 관리 및 단독 공유(내보내기/가져오기) 대화상자 실행"""
        from taskcalendar.qt_browser_memo_dialog import BrowserMemoManagerDialog
        dlg = BrowserMemoManagerDialog(parent=self, palette=self.palette)
        dlg.exec()

    def open_memo_to_report_dialog(self, initial_title: str = "", initial_memo_text: str = "") -> None:
        """메모로 공문서(보고서·보도자료) HWPX 생성 다이얼로그를 열고 완료 시 새 업무 문서로 오픈"""
        from taskcalendar.memo_report_generator import MemoToReportDialog

        self._save_current_sheet_data()

        default_cat_name = ""
        selected = self.category_tree.selectedItems()
        if selected:
            sel_item = selected[0]
            sel_sheet = sel_item.data(0, Qt.UserRole)
            if isinstance(sel_sheet, WorkSheetData):
                default_cat_name = sel_sheet.category
            else:
                default_cat_name = sel_item.data(0, Qt.UserRole + 2) or sel_item.text(0).replace("📁 ", "").replace("📂 ", "").strip()
        elif 0 <= self._active_sheet_index < len(self._open_sheets):
            default_cat_name = self._open_sheets[self._active_sheet_index].category
        if not default_cat_name and self._categories:
            default_cat_name = self._categories[0]
        if not default_cat_name:
            default_cat_name = "1. 일반 업무"

        def _on_created(doc_title: str, cat_name: str, hwpx_bytes: bytes, plain_text: str) -> None:
            target_cat_name = (cat_name or default_cat_name or "1. 일반 업무").strip()
            target_cat_id = None
            for rec in getattr(self, "_category_records", []) or []:
                rname = getattr(rec, "name", None) or (rec.get("name") if isinstance(rec, dict) else "")
                rid = getattr(rec, "category_id", None) or (rec.get("category_id") if isinstance(rec, dict) else None)
                if rname == target_cat_name:
                    target_cat_id = rid
                    break

            db_id = None
            if self.repository:
                db_id = self.repository.upsert_work_item(
                    work_id=None,
                    title=doc_title,
                    category_name=target_cat_name,
                    category_id=target_cat_id,
                    cycle="수시",
                    content_text=plain_text,
                    hwpx_blob=hwpx_bytes,
                    sort_order=len(self._all_sheets) + 1,
                )
            new_sheet = WorkSheetData(
                db_id=db_id,
                sheet_id=f"sheet_{db_id or (len(self._all_sheets) + 1)}",
                title=doc_title,
                category=target_cat_name,
                category_id=target_cat_id,
                cycle="수시",
                content_text=plain_text,
                hwpx_blob=hwpx_bytes,
            )
            self._all_sheets.append(new_sheet)
            if self.repository:
                self._load_categories_from_db()
                self._refresh_category_combos()
            self._refresh_category_tree()
            self.open_sheet(new_sheet)
            self._persist_sheet_file(new_sheet)
            self.show_floating_toast(f"'{doc_title}' 보고서 문서가 생성되었습니다.")

        cat_list = list(getattr(self, "_category_records", []) or self._categories or [])
        dlg = MemoToReportDialog(
            self,
            repository=self.repository,
            palette=self.palette,
            categories=cat_list,
            default_category=default_cat_name,
            initial_title=initial_title,
            initial_memo_text=initial_memo_text,
            on_document_created=_on_created,
        )
        dlg.exec()

    def _show_template_menu(self) -> None:
        """공무원 필수 업무 서식 및 템플릿 메뉴 팝업"""
        from PySide6.QtWidgets import QMenu
        from taskcalendar.paths import runtime_root

        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: #ffffff;
                border: 1px solid #CBD5E1;
                border-radius: 6px;
                padding: 4px;
            }
            QMenu::item {
                padding: 6px 20px 6px 12px;
                font-size: 12px;
                color: #1E293B;
            }
            QMenu::item:selected {
                background-color: #EFF6FF;
                color: #1D4ED8;
                font-weight: 500;
            }
        """)

        from taskcalendar.paths import package_root, runtime_root, work_templates_root
        import shutil

        tpl_dir = work_templates_root()

        # 단일 exe만 배포된 경우 내장된 번들 템플릿을 자동으로 추출(시딩)
        try:
            legacy_tpl = runtime_root() / "업무 템플릿"
            if legacy_tpl.exists() and legacy_tpl.is_dir() and not any(tpl_dir.iterdir()):
                for item in legacy_tpl.iterdir():
                    dst = tpl_dir / item.name
                    if item.is_dir():
                        shutil.copytree(item, dst, dirs_exist_ok=True)
                    elif item.is_file():
                        shutil.copy2(item, dst)
            bundled_tpl = package_root().parent / "업무 템플릿"
            if bundled_tpl.exists() and bundled_tpl.is_dir() and not any(tpl_dir.iterdir()):
                for item in bundled_tpl.iterdir():
                    dst = tpl_dir / item.name
                    if item.is_dir():
                        shutil.copytree(item, dst, dirs_exist_ok=True)
                    elif item.is_file():
                        shutil.copy2(item, dst)
        except Exception:
            pass

        categories = sorted([d for d in tpl_dir.iterdir() if d.is_dir() and d.name != "이미지 템플릿"])
        ext_priority = {".hwpx": 0, ".hwp": 1, ".md": 2, ".txt": 3}
        for cat in categories:
            cat_name = cat.name.replace("_", " ")
            sub_menu = menu.addMenu(f"{cat_name}")
            sub_menu.setStyleSheet(menu.styleSheet())
            seen_stems = set()
            files = []
            candidates = [
                f for f in cat.iterdir()
                if f.is_file() and f.suffix.lower() in ext_priority
            ]
            candidates.sort(key=lambda f: (f.stem, ext_priority.get(f.suffix.lower(), 9)))
            for f in candidates:
                if f.stem not in seen_stems:
                    seen_stems.add(f.stem)
                    files.append(f)
            for f in files:
                import re as _re
                raw_stem = f.stem
                m_num = _re.match(r"^(\d+)_(.+)$", raw_stem)
                if m_num:
                    title = f"{int(m_num.group(1))}. {m_num.group(2).replace('_', ' ')}"
                else:
                    title = raw_stem.replace("_", " ")
                if f.suffix.lower() in (".hwpx", ".hwp"):
                    title = f"📄 {title}"
                act = sub_menu.addAction(title)
                act.triggered.connect(lambda _, fp=f: self._apply_template_file(fp))

        menu.addSeparator()
        act_open_folder = menu.addAction("템플릿 폴더 열기...")
        act_open_folder.triggered.connect(lambda: os.startfile(str(tpl_dir)))

        menu.exec(self.btn_template.mapToGlobal(QPoint(0, self.btn_template.height() + 2)))

    def _show_image_template_dialog(self) -> None:
        """공문서 직인·결재선·고무인 및 AI 서식 이미지 템플릿 대화상자 표시"""
        if self._active_sheet_index < 0 or not self._open_sheets:
            QMessageBox.information(
                self,
                "템플릿 적용 안내",
                "현재 열려있는 업무 페이지가 없습니다.\n먼저 업무 페이지를 열거나 생성한 후 템플릿을 선택해 주세요.",
            )
            return

        from taskcalendar.image_template_dialog import ImageTemplateDialog

        active_editor = self.editor if hasattr(self, "editor") else self
        dlg = ImageTemplateDialog(parent_editor=active_editor, palette=self.palette)
        dlg.exec()

    def _apply_template_file(self, file_path: Path) -> None:
        """선택된 템플릿을 현재 열린 에디터 페이지에 적용"""
        if self._active_sheet_index < 0 or not self._open_sheets:
            QMessageBox.information(
                self,
                "템플릿 적용 안내",
                "현재 열려있는 업무 페이지가 없습니다.\n먼저 업무 페이지를 열거나 생성한 후 템플릿을 선택해 주세요.",
            )
            return

        try:
            import re as _re
            stem = _re.sub(r"^\d+_", "", file_path.stem).replace("_", " ").strip()
            ext = file_path.suffix.lower()
            hwpx_blob = None
            content = ""

            if ext in (".hwpx", ".hwp"):
                content, hwpx_blob = extract_document_content(file_path)
            else:
                # 만약 동일 폴더에 동명의 .hwpx 파일이 있다면 우선 사용
                hwpx_candidate = file_path.with_suffix(".hwpx")
                if hwpx_candidate.exists():
                    content, hwpx_blob = extract_document_content(hwpx_candidate)
                else:
                    content = file_path.read_text(encoding="utf-8")

            # 현재 열려있는 시트에 적용하는 경우
            curr_sheet = self._open_sheets[self._active_sheet_index]
            if hwpx_blob:
                curr_sheet.hwpx_blob = hwpx_blob
                curr_sheet.content_text = content
                curr_sheet.is_dirty = True
                self._update_tab_title(curr_sheet)
                if hasattr(self, "editor") and hasattr(self.editor, "load_document"):
                    self.editor.load_document(
                        title=curr_sheet.title,
                        text=content,
                        hwpx_bytes=hwpx_blob,
                    )
                self.show_floating_toast(f"'{stem}' 한글 정식 서식이 문서에 적용되었습니다.")
                return

            if hasattr(self, "editor") and hasattr(self.editor, "insert_text_at_cursor"):
                self.editor.insert_text_at_cursor(content)
                self.show_floating_toast(f"'{stem}' 서식이 적용되었습니다.")
        except Exception as e:
            logger.exception("Failed to apply template: %s", e)

    def _on_add_new_sheet(self) -> None:
        """선택된 폴더(또는 선택된 문서의 부모 폴더)에서 모달창으로 제목을 입력받아 새 업무 생성 및 탭 오픈"""
        self._save_current_sheet_data()
        target_cat_name = None
        target_cat_id = None

        selected = self.category_tree.selectedItems()
        if selected:
            sel_item = selected[0]
            sheet = sel_item.data(0, Qt.UserRole)
            if isinstance(sheet, WorkSheetData):
                target_cat_name = sheet.category
                target_cat_id = sheet.category_id
            else:
                target_cat_name = sel_item.data(0, Qt.UserRole + 2) or sel_item.text(0).replace("📁 ", "").replace("📂 ", "").strip()
                target_cat_id = sel_item.data(0, Qt.UserRole + 1)
        elif 0 <= self._active_sheet_index < len(self._open_sheets):
            curr = self._open_sheets[self._active_sheet_index]
            target_cat_name = curr.category
            target_cat_id = curr.category_id

        if not target_cat_name:
            if self._categories:
                target_cat_name = self._categories[0]
            else:
                target_cat_name = "1. 일반 업무"

        default_title = f"신규 단위업무 {len(self._all_sheets) + 1}"
        title, ok = get_input_text(
            self,
            "새 업무 생성",
            f"업무 분류: [{target_cat_name}]\n생성할 업무 제목을 입력하세요:",
            QLineEdit.Normal,
            default_title,
        )
        new_title = title.strip()
        # 중복 방지: 동일 폴더(분류) 내에 동일한 업무명이 이미 존재하는지 검사
        existing_sheet = next(
            (s for s in self._all_sheets if s.title.strip() == new_title and (
                (target_cat_id is not None and s.category_id == target_cat_id) or s.category == target_cat_name
            )),
            None
        )
        if existing_sheet:
            self.show_floating_toast(f"[{target_cat_name}] 폴더에 이미 동일한 업무명이 존재합니다.")
            return

        hwpx_blob = work_files.build_empty_hwpx(new_title)
        db_id = None
        if self.repository:
            db_id = self.repository.upsert_work_item(
                work_id=None,
                title=new_title,
                category_name=target_cat_name,
                category_id=target_cat_id,
                cycle="수시",
                content_text="",
                hwpx_blob=None,
                sort_order=len(self._all_sheets) + 1,
            )
        new_sheet = WorkSheetData(
            db_id=db_id,
            sheet_id=f"sheet_{db_id or (len(self._all_sheets) + 1)}",
            title=new_title,
            category=target_cat_name,
            category_id=target_cat_id,
            cycle="수시",
            content_text=new_title,
            hwpx_blob=hwpx_blob,
        )
        self._all_sheets.append(new_sheet)
        self._persist_sheet_file(new_sheet)
        if self.repository:
            self._load_categories_from_db()
            self._refresh_category_combos()
        self._refresh_category_tree()
        self.open_sheet(new_sheet)

    # =========================================================================
    # 좌측 카테고리 트리 & 우측 첨부파일 관리
    # =========================================================================

    def _render_category_tab_bar(self) -> None:
        """업무 분류 하단 탭 바 (1 | 2 | +) 렌더링"""
        if not hasattr(self, "cat_tab_layout") or not self.cat_tab_layout:
            return

        # 기존 탭 위젯 모두 제거
        while self.cat_tab_layout.count():
            item = self.cat_tab_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()

        panel = self.palette.get("panel", "#FFFFFF")
        panel_alt = self.palette.get("panel_alt", "#F8FAFC")
        panel_alt_hover = _shade(panel_alt, -0.06)
        line = self.palette.get("line", "#CBD5E1")
        text = self.palette.get("text", "#1F2328")
        muted = self.palette.get("muted", "#667085")
        accent = self.palette.get("accent", "#1F7A67")

        for tab_info in self._category_tabs:
            tab_id = tab_info["id"]
            tab_name = tab_info["name"]
            is_active = (tab_id == self._active_category_tab_id)

            btn = QPushButton(tab_name)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(f"탭 '{tab_name}' (우클릭: 이름 변경 / 삭제)")
            btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            btn.customContextMenuRequested.connect(
                lambda pos, tid=tab_id, tname=tab_name, b=btn: self._show_category_tab_context_menu(pos, tid, tname, b)
            )

            # 클릭 여부와 관계없이 동일한 크기 유지 (크기 덜컥거림 완전 제거)
            btn.setFixedHeight(22)

            if is_active:
                btn.setStyleSheet(f"""
                    QPushButton {{
                        background-color: {panel_alt};
                        color: {accent};
                        font-weight: bold;
                        font-size: 11px;
                        border: 1px solid {line};
                        border-top: none;
                        border-bottom-left-radius: 5px;
                        border-bottom-right-radius: 5px;
                        border-top-left-radius: 0px;
                        border-top-right-radius: 0px;
                        padding: 0px 10px;
                        min-width: 24px;
                        margin-top: 0px;
                        outline: none;
                    }}
                """)
            else:
                btn.setStyleSheet(f"""
                    QPushButton {{
                        background-color: {panel_alt_hover};
                        color: {muted};
                        font-size: 11px;
                        font-weight: normal;
                        border: 1px solid {line};
                        border-bottom-left-radius: 5px;
                        border-bottom-right-radius: 5px;
                        border-top-left-radius: 0px;
                        border-top-right-radius: 0px;
                        padding: 0px 10px;
                        min-width: 24px;
                        margin-top: 0px;
                        outline: none;
                    }}
                    QPushButton:hover {{
                        background-color: {panel_alt};
                        color: {text};
                        border-color: {line};
                    }}
                """)

            btn.clicked.connect(lambda checked=False, tid=tab_id: self._set_active_category_tab(tid))
            self.cat_tab_layout.addWidget(btn)

        # '+' 추가 버튼 (엑셀 시트 탭 '+' 모양)
        btn_add = QPushButton("+")
        btn_add.setFixedHeight(20)
        btn_add.setFixedWidth(22)
        btn_add.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_add.setToolTip("새 분류 탭 추가")
        btn_add.setStyleSheet(f"""
            QPushButton {{
                background-color: transparent;
                color: {muted};
                font-size: 12px;
                font-weight: bold;
                border: 1px dashed {line};
                border-bottom-left-radius: 5px;
                border-bottom-right-radius: 5px;
                border-top-left-radius: 0px;
                border-top-right-radius: 0px;
                padding: 0;
                margin-top: 0px;
                outline: none;
            }}
            QPushButton:hover {{
                background-color: {panel_alt_hover};
                color: {accent};
                border-color: {accent};
            }}
        """)
        btn_add.clicked.connect(self._on_add_category_tab)
        self.cat_tab_layout.addWidget(btn_add)
        self.cat_tab_layout.addStretch(1)

        if hasattr(self, "cat_tab_scroll") and self.cat_tab_scroll:
            self.cat_tab_scroll.raise_()

    def _set_active_category_tab(self, tab_id: int) -> None:
        """업무 분류 탭 전환"""
        if self._active_category_tab_id == tab_id:
            return
        self._active_category_tab_id = tab_id
        self._save_category_tabs()
        self._render_category_tab_bar()
        self._refresh_category_combos()
        self._refresh_category_tree()

    def _on_add_category_tab(self) -> None:
        """새 분류 탭 추가 (+ 누르면 번호가 계속 생성됨)"""
        existing_ids = [t["id"] for t in self._category_tabs]
        new_id = (max(existing_ids) + 1) if existing_ids else 1

        existing_names = {t["name"] for t in self._category_tabs}
        cand_num = 1
        while str(cand_num) in existing_names:
            cand_num += 1

        new_tab_name = str(cand_num)
        self._category_tabs.append({"id": new_id, "name": new_tab_name})
        self._active_category_tab_id = new_id
        self._save_category_tabs()
        self._render_category_tab_bar()
        self._refresh_category_combos()
        self._refresh_category_tree()

    def _show_category_tab_context_menu(self, pos: QPoint, tab_id: int, tab_name: str, btn: QPushButton) -> None:
        """분류 탭 우클릭 컨텍스트 메뉴"""
        menu = QMenu(self)
        act_rename = menu.addAction("이름 바꾸기")
        act_delete = menu.addAction("탭 삭제")

        action = menu.exec(btn.mapToGlobal(pos))
        if action == act_rename:
            new_name, ok = get_input_text(self, "탭 이름 변경", "새 탭 이름:", text=tab_name)
            if ok and new_name.strip() and new_name.strip() != tab_name:
                for t in self._category_tabs:
                    if t["id"] == tab_id:
                        t["name"] = new_name.strip()
                        break
                self._save_category_tabs()
                self._render_category_tab_bar()
        elif action == act_delete:
            self._on_delete_category_tab(tab_id, tab_name)

    def _on_delete_category_tab(self, tab_id: int, tab_name: str) -> None:
        """분류 탭 삭제 — 탭의 분류·업무·첨부파일을 디스크와 DB에서 함께 삭제한다."""
        if len(self._category_tabs) <= 1:
            QMessageBox.warning(self, "안내", "최소 1개의 탭은 유지되어야 하므로 삭제할 수 없습니다.")
            return

        cat_rows = [c for c in self._category_rows if c.get("tab_id", 1) == tab_id]
        top_cats = [c for c in cat_rows if not c.get("parent_id")]
        item_count = 0
        if self.repository:
            try:
                item_count = self.repository.connection.execute(
                    "SELECT COUNT(*) FROM work_items WHERE category_id IN "
                    "(SELECT id FROM work_categories WHERE tab_id = ?)",
                    (tab_id,),
                ).fetchone()[0]
            except Exception:
                item_count = 0

        reply = QMessageBox.question(
            self,
            "탭 삭제 확인",
            f"'{tab_name}' 탭을 삭제하시겠습니까?\n\n"
            f"• 업무 분류: {len(cat_rows)}개\n"
            f"• 업무 문서: {item_count}개\n\n"
            "※ 탭의 분류·업무·첨부파일이 디스크(컴퓨터)와 DB에서 함께 영구 삭제됩니다.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        # 1. DB 업무/분류 삭제
        if self.repository:
            try:
                item_ids = [
                    int(r["id"])
                    for r in self.repository.connection.execute(
                        "SELECT id FROM work_items WHERE category_id IN "
                        "(SELECT id FROM work_categories WHERE tab_id = ?)",
                        (tab_id,),
                    ).fetchall()
                ]
                for wid in item_ids:
                    try:
                        self.repository.delete_work_item(wid)
                    except Exception:
                        pass
                self.repository.connection.execute(
                    "DELETE FROM work_categories WHERE tab_id = ?", (tab_id,)
                )
                self.repository.connection.execute(
                    "DELETE FROM work_entry_links WHERE work_id NOT IN (SELECT id FROM work_items)"
                )
                self.repository.connection.commit()
                self.repository.save()
            except Exception as e:
                logger.warning("Failed to delete tab DB data: %s", e)

        # 2. 물리 폴더 삭제 (다른 그룹 폴더에 남은 동일 분류 경로도 함께 정리)
        group_names = self._numeric_group_dirs()
        for c in top_cats:
            try:
                catp = self._cat_path(c["name"], c["id"])
                for g in group_names:
                    work_files.delete_category_dir(g, catp)
            except Exception as e:
                logger.warning("Failed to delete category dir for tab %s: %s", tab_name, e)
        try:
            shutil.rmtree(work_files.work_root() / str(tab_id), ignore_errors=True)
            shutil.rmtree(work_files.work_attachments_root() / str(tab_id), ignore_errors=True)
        except Exception:
            pass

        # 3. 탭 목록 갱신
        self._category_tabs = [t for t in self._category_tabs if t["id"] != tab_id]
        if self._category_tabs and self._active_category_tab_id == tab_id:
            self._active_category_tab_id = self._category_tabs[0]["id"]
        self._save_category_tabs()
        self._load_data_from_db()
        self._render_category_tab_bar()
        self._refresh_category_combos()
        self._refresh_category_tree()

    def _numeric_group_dirs(self) -> list[str]:
        """work/ 아래 숫자 그룹 폴더 이름 목록."""
        try:
            return sorted(
                [p.name for p in work_files.work_root().iterdir() if p.is_dir() and p.name.isdigit()]
            )
        except Exception:
            return []

    def _move_category_to_tab(self, cat_id: int, cat_name: str, target_tab_id: int) -> None:
        """카테고리를 다른 분류 탭으로 이동"""
        if self.repository and cat_id:
            self.repository.update_work_category_tab(cat_id, target_tab_id)
        self._load_categories_from_db()
        self._refresh_category_combos()
        self._refresh_category_tree()

    def _move_sheet_to_tab(self, sheet: WorkSheetData, target_tab_id: int) -> None:
        """업무 문서를 다른 분류 탭으로 이동"""
        if not self.repository or not sheet.db_id:
            return

        target_cats = [c for c in self._category_rows if c.get("tab_id", 1) == target_tab_id]
        target_cat = next((c for c in target_cats if c["name"] == sheet.category), None)

        if not target_cat:
            cat_name_to_use = sheet.category if sheet.category else "일반 업무"
            target_cat_id = self.repository.add_work_category(
                name=cat_name_to_use,
                sort_order=len(target_cats) + 1,
                tab_id=target_tab_id,
            )
            target_cat_name = cat_name_to_use
        else:
            target_cat_id = target_cat["id"]
            target_cat_name = target_cat["name"]

        self.repository.update_work_item_category(sheet.db_id, target_cat_id)
        sheet.category_id = target_cat_id
        sheet.category = target_cat_name

        self._load_categories_from_db()
        self._refresh_category_combos()
        self._refresh_category_tree()

        if 0 <= self._active_sheet_index < len(self._open_sheets):
            if self._open_sheets[self._active_sheet_index] == sheet:
                self.meta_cat_combo.setCurrentText(sheet.category)

    def _refresh_category_combos(self) -> None:
        self.meta_cat_combo.blockSignals(True)
        self.meta_cat_combo.clear()

        # 현재 활성 탭에 속한 카테고리
        active_cat_names = [c["name"] for c in self._category_rows if c.get("tab_id", 1) == self._active_category_tab_id]

        current_sheet_cat = ""
        if 0 <= self._active_sheet_index < len(self._open_sheets):
            current_sheet_cat = self._open_sheets[self._active_sheet_index].category or ""

        combo_items = list(active_cat_names)
        if current_sheet_cat and current_sheet_cat not in combo_items:
            combo_items.append(current_sheet_cat)

        self.meta_cat_combo.addItems(combo_items if combo_items else self._categories)
        self.meta_cat_combo.blockSignals(False)

    def _watch_active_tab_folders(self) -> None:
        """현재 활성 탭 디스크 폴더들을 QFileSystemWatcher에 등록"""
        if not hasattr(self, "_fs_watcher") or self._fs_watcher is None:
            return
        try:
            curr_paths = self._fs_watcher.directories()
            if curr_paths:
                self._fs_watcher.removePaths(curr_paths)

            tab_id = getattr(self, "_active_category_tab_id", 1) or 1
            tab_root = work_files.work_root() / str(tab_id)
            if not tab_root.exists():
                return

            dirs_to_watch = [str(tab_root)]
            for p in tab_root.rglob("*"):
                if p.is_dir() and not p.name.startswith(".") and p.name.lower() != "attachments":
                    dirs_to_watch.append(str(p))

            if dirs_to_watch:
                self._fs_watcher.addPaths(dirs_to_watch)
        except Exception as e:
            logger.debug("Failed to update watched directories: %s", e)

    def _on_disk_dir_changed(self, path: str) -> None:
        """디스크 폴더에 변경 감지 시 디바운스 트리 리로드 트리거"""
        if getattr(self, "_suppress_fs_watcher", False):
            return
        if hasattr(self, "_fs_debounce_timer"):
            self._fs_debounce_timer.start()

    def _on_fs_debounced_reload(self) -> None:
        """디바운스 타이머 만료 시 카테고리 트리 재구성"""
        if getattr(self, "_suppress_fs_watcher", False):
            return
        try:
            self._refresh_category_tree()
        except Exception as e:
            logger.debug("Auto-refresh category tree failed: %s", e)

    def changeEvent(self, event):
        """창 활성화 시 외부 탐색기 등에서의 디스크 변경사항 실시간 감지/반영"""
        super().changeEvent(event)
        if event.type() == QEvent.ActivationChange and self.isActiveWindow():
            if hasattr(self, "_fs_debounce_timer") and not getattr(self, "_suppress_fs_watcher", False):
                self._fs_debounce_timer.start()

    def _refresh_category_tree(self) -> None:
        """좌측 업무 분류 트리 재구성 (활성 탭의 디스크 폴더 및 문서를 1:1로 실시간 표시)"""
        import uuid
        if self.repository:
            try:
                self._category_rows = self.repository.list_work_categories()
            except Exception:
                pass
        self.category_tree.blockSignals(True)
        self.category_tree.clear()

        tab_id = getattr(self, "_active_category_tab_id", 1) or 1
        tab_root = work_files.work_root() / str(tab_id)
        if not tab_root.exists():
            try:
                tab_root.mkdir(parents=True, exist_ok=True)
            except Exception:
                pass

        # 1. DB 카테고리 맵 구축 ((parent_id, name) -> cat_id)
        cat_map: dict[tuple[int | None, str], int] = {}
        for c in self._category_rows:
            if c.get("tab_id", 1) == tab_id:
                cat_map[(c.get("parent_id"), c["name"])] = c["id"]

        # 2. 기존 시트 인덱싱 (경로, 제목 기반 매칭용)
        sheets_by_path: dict[str, WorkSheetData] = {}
        sheets_by_title_and_cat: dict[tuple[str, str], WorkSheetData] = {}
        sheets_by_title: dict[str, list[WorkSheetData]] = {}

        for s in self._all_sheets:
            if getattr(s, "file_path", None):
                try:
                    sheets_by_path[Path(s.file_path).resolve().as_posix().lower()] = s
                except Exception:
                    pass
            cat_name = s.category or ""
            sheets_by_title_and_cat[(cat_name, s.title)] = s
            sheets_by_title.setdefault(s.title, []).append(s)

        SUPPORTED_EXTS = {
            ".hwpx", ".hwp", ".txt", ".md", ".xlsx", ".xls",
            ".pptx", ".ppt", ".docx", ".doc", ".pdf", ".csv", ".json", ".xml", ".html"
        }
        IGNORED_NAMES = {".git", "__pycache__", ".ds_store", "thumbs.db", "attachments", "$recycle.bin"}

        seen_sheets_in_tree = set()
        new_items_added = False
        cat_items_map: dict[int, QTreeWidgetItem] = {}
        folder_items_by_path: dict[str, QTreeWidgetItem] = {}
        expanded_items: list[QTreeWidgetItem] = []

        def get_or_create_cat_id(cat_name: str, parent_id: int | None) -> int | None:
            nonlocal new_items_added
            key = (parent_id, cat_name)
            if key in cat_map:
                return cat_map[key]
            if self.repository:
                try:
                    new_cid = self.repository.add_work_category(
                        name=cat_name,
                        sort_order=len(cat_map) + 1,
                        parent_id=parent_id,
                        tab_id=int(tab_id),
                    )
                    cat_map[key] = new_cid
                    new_items_added = True
                    return new_cid
                except Exception as e:
                    logger.warning("Failed to auto-create category in DB: %s", e)
            return None

        def get_file_icon(ext: str) -> str:
            ext = ext.lower()
            if ext in (".hwpx", ".hwp"):
                return "📄"
            elif ext in (".txt", ".md"):
                return "📝"
            elif ext in (".xlsx", ".xls", ".csv"):
                return "📊"
            elif ext == ".pdf":
                return "📕"
            elif ext in (".docx", ".doc"):
                return "📘"
            return "📑"

        # 디스크 폴더 및 파일 재귀 순회 함수
        def build_tree_node(dir_path: Path, parent_tree_item: QTreeWidgetItem | None, parent_cat_id: int | None):
            rel_dir = dir_path.relative_to(tab_root).as_posix() if dir_path != tab_root else ""

            try:
                entries = list(dir_path.iterdir())
            except Exception:
                return

            subdirs = []
            files = []
            for e in entries:
                name_lower = e.name.lower()
                if name_lower in IGNORED_NAMES or name_lower.startswith("~$") or name_lower.startswith("."):
                    continue
                if e.is_dir():
                    subdirs.append(e)
                elif e.is_file():
                    ext = e.suffix.lower()
                    if ext in SUPPORTED_EXTS:
                        files.append(e)

            subdirs.sort(key=lambda p: p.name)
            files.sort(key=lambda p: p.name)

            # 1) 서브디렉토리 순회
            for sd in subdirs:
                cat_name = sd.name
                cid = get_or_create_cat_id(cat_name, parent_cat_id)
                rel_sub = sd.relative_to(tab_root).as_posix()

                is_expanded = True
                if self._has_saved_expanded_ids:
                    if cid and cid in self._expanded_category_ids:
                        is_expanded = True
                    elif rel_sub in self._expanded_folder_paths:
                        is_expanded = True
                    else:
                        is_expanded = False

                icon = "📂" if is_expanded else "📁"
                folder_item = QTreeWidgetItem([f"{icon} {cat_name}", ""])
                folder_item.setFlags(folder_item.flags() | Qt.ItemIsSelectable | Qt.ItemIsEnabled | Qt.ItemIsDropEnabled | Qt.ItemIsDragEnabled)
                folder_item.setData(0, Qt.UserRole, None)
                folder_item.setData(0, Qt.UserRole + 1, cid)
                folder_item.setData(0, Qt.UserRole + 2, cat_name)
                folder_item.setData(0, Qt.UserRole + 3, rel_sub)
                folder_item.setData(0, Qt.UserRole + 4, str(sd))

                if cid:
                    cat_items_map[cid] = folder_item
                folder_items_by_path[rel_sub] = folder_item

                if parent_tree_item:
                    parent_tree_item.addChild(folder_item)
                else:
                    self.category_tree.addTopLevelItem(folder_item)

                if is_expanded:
                    expanded_items.append(folder_item)

                build_tree_node(sd, folder_item, cid)

            # 2) 파일 순회
            for f in files:
                stem = f.stem
                try:
                    f_posix = f.resolve().as_posix().lower()
                except Exception:
                    f_posix = f.as_posix().lower()
                cur_cat_name = dir_path.name if dir_path != tab_root else (self._categories[0] if self._categories else "일반 업무")

                matched_sheet = None
                if f_posix in sheets_by_path:
                    matched_sheet = sheets_by_path[f_posix]
                elif (cur_cat_name, stem) in sheets_by_title_and_cat:
                    cand = sheets_by_title_and_cat[(cur_cat_name, stem)]
                    if cand not in seen_sheets_in_tree:
                        matched_sheet = cand
                elif stem in sheets_by_title:
                    candidates = sheets_by_title[stem]
                    for cand in candidates:
                        if cand not in seen_sheets_in_tree:
                            matched_sheet = cand
                            break

                if matched_sheet:
                    matched_sheet.file_path = str(f)
                    matched_sheet.category = cur_cat_name
                    matched_sheet.category_id = parent_cat_id
                    if matched_sheet.title != stem:
                        matched_sheet.title = stem
                    if not matched_sheet.content_text:
                        try:
                            text, _blob = extract_document_content(f)
                        except Exception:
                            text = ""
                        if text:
                            matched_sheet.content_text = text
                    sheet_obj = matched_sheet
                else:
                    nonlocal new_items_added
                    try:
                        content_text, _blob = extract_document_content(f)
                    except Exception:
                        content_text = ""
                    sheet_obj = WorkSheetData(
                        sheet_id=f"sheet_{uuid.uuid4().hex[:8]}",
                        title=stem,
                        category=cur_cat_name,
                        category_id=parent_cat_id,
                        cycle="수시",
                        content_text=content_text,
                        file_path=str(f),
                    )
                    if self.repository:
                        try:
                            sheet_obj.db_id = self.repository.upsert_work_item(
                                work_id=None,
                                title=stem,
                                category_name=cur_cat_name,
                                category_id=parent_cat_id,
                                cycle="수시",
                                content_text=content_text,
                                hwpx_blob=None,
                                sort_order=len(self._all_sheets) + 1,
                            )
                        except Exception:
                            pass
                    self._all_sheets.append(sheet_obj)
                    sheets_by_path[f_posix] = sheet_obj
                    new_items_added = True

                seen_sheets_in_tree.add(sheet_obj)

                file_icon = get_file_icon(f.suffix)
                ext_label = f.suffix.lower()
                child = QTreeWidgetItem([f"{file_icon} {sheet_obj.title}", ext_label])
                child.setTextAlignment(1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                child.setFlags((child.flags() | Qt.ItemIsSelectable | Qt.ItemIsEnabled | Qt.ItemIsDragEnabled) & ~Qt.ItemIsDropEnabled)
                child.setData(0, Qt.UserRole, sheet_obj)
                child.setData(0, Qt.UserRole + 1, parent_cat_id)
                child.setData(0, Qt.UserRole + 2, sheet_obj.title)
                child.setData(0, Qt.UserRole + 3, rel_dir)
                child.setData(0, Qt.UserRole + 4, str(f))
                child.setToolTip(0, f"{sheet_obj.title} ({f.name})")

                if parent_tree_item:
                    parent_tree_item.addChild(child)
                else:
                    self.category_tree.addTopLevelItem(child)

        build_tree_node(tab_root, None, None)

        if new_items_added:
            try:
                self._load_categories_from_db()
                self._refresh_category_combos()
            except Exception:
                pass

        self.category_tree.blockSignals(False)

        # 펼침 상태 적용
        if not self._has_saved_expanded_ids:
            self.category_tree.expandAll()
            for cat_id in cat_items_map:
                self._expanded_category_ids.add(cat_id)
            for rpath in folder_items_by_path:
                self._expanded_folder_paths.add(rpath)
        else:
            for it in expanded_items:
                it.setExpanded(True)

        self._sync_tree_selection(self._active_sheet_index)
        self._watch_active_tab_folders()

        # 트리 재구성 후 현재 검색어 필터를 다시 적용한다.
        if hasattr(self, "search_input") and self.search_input:
            query = self.search_input.text().strip()
            if query:
                self._on_search_text_changed(query)

    def _on_tree_item_clicked(self, item: QTreeWidgetItem, column: int) -> None:
        """좌측 트리 항목 1회 클릭 (폴더 클릭 시 펼침/접힘 토글, 문서는 단순 선택만 수행)"""
        sheet = item.data(0, Qt.UserRole)
        if not isinstance(sheet, WorkSheetData):
            item.setExpanded(not item.isExpanded())

    def _on_tree_item_double_clicked(self, item: QTreeWidgetItem, column: int) -> None:
        """좌측 트리 항목 더블클릭 (문서 더블클릭 시 에디터로 열기, 폴더 더블클릭 시 펼침/접힘 토글)"""
        sheet = item.data(0, Qt.UserRole)
        if isinstance(sheet, WorkSheetData):
            self._open_sheet_or_external(sheet)
        else:
            item.setExpanded(not item.isExpanded())

    def _group_no(self, category_name: str, category_id: int | None = None) -> str:
        """분류가 속한 그룹(하단 탭)의 폴더 번호. work/<번호>/<분류>/ … (탭 이름 매핑은 DB에 저장)"""
        try:
            if category_id:
                for c in self._category_rows:
                    if c.get("id") == category_id:
                        return str(c.get("tab_id", 1) or 1)
            for c in self._category_rows:
                if c.get("name") == category_name:
                    return str(c.get("tab_id", 1) or 1)
            if self.repository:
                if category_id:
                    row = self.repository.connection.execute(
                        "SELECT tab_id FROM work_categories WHERE id = ?", (int(category_id),)
                    ).fetchone()
                    if row and row["tab_id"]:
                        return str(row["tab_id"])
                if category_name:
                    row = self.repository.connection.execute(
                        "SELECT tab_id FROM work_categories WHERE name = ?", (str(category_name),)
                    ).fetchone()
                    if row and row["tab_id"]:
                        return str(row["tab_id"])
        except Exception:
            pass
        return str(getattr(self, "_active_category_tab_id", 1) or 1)

    def _cat_path(self, category_name: str, category_id: int | None = None) -> str:
        """분류명 → '1.상위/1.분류' 계층 경로(좌측 트리와 동일, 번호 자동 부여). work/<그룹>/<이 경로>/<파일>"""
        try:
            from taskcalendar import work_files

            chain, seen = [], set()
            cur = None
            if category_id:
                cur = next((c for c in self._category_rows if c.get("id") == category_id), None)
            if not cur and category_name:
                cur = next((c for c in self._category_rows if c.get("name") == category_name), None)
            if not cur and self.repository:
                if category_id:
                    row = self.repository.connection.execute(
                        "SELECT id, name, parent_id, sort_order FROM work_categories WHERE id = ?", (int(category_id),)
                    ).fetchone()
                    if row:
                        cur = dict(row)
                if not cur and category_name:
                    row = self.repository.connection.execute(
                        "SELECT id, name, parent_id, sort_order FROM work_categories WHERE name = ?", (str(category_name),)
                    ).fetchone()
                    if row:
                        cur = dict(row)
            while cur and cur.get("id") not in seen:
                seen.add(cur.get("id"))
                c_name = str(cur.get("name"))
                c_order = cur.get("sort_order", 0)
                chain.append(work_files.format_numbered_category(c_name, c_order))
                pid = cur.get("parent_id")
                if pid:
                    cur = next((c for c in self._category_rows if c.get("id") == pid), None)
                    if not cur and self.repository:
                        p_row = self.repository.connection.execute(
                            "SELECT id, name, parent_id, sort_order FROM work_categories WHERE id = ?", (int(pid),)
                        ).fetchone()
                        cur = dict(p_row) if p_row else None
                else:
                    cur = None
            chain.reverse()
            if chain:
                return "/".join(chain)
        except Exception:
            pass
        from taskcalendar import work_files
        return work_files.format_numbered_category(category_name or "미분류", 1)

    def _sheet_work_file_path(self, sheet: "WorkSheetData") -> Path:
        """업무문서의 work/ 파일 경로 (그룹/분류계층/제목 기준, 파일명 정제 적용)"""
        grp = self._group_no(sheet.category, sheet.category_id)
        return work_files.sheet_hwpx_path(grp, self._cat_path(sheet.category, sheet.category_id), sheet.title or "무제 업무")

    def _export_sheet_to_work_file(self, sheet: "WorkSheetData") -> Path | None:
        """업무문서 현재 내용을 work/ 폴더에 .hwpx 파일로 내보낸다(항상 최신으로 덮어씀)."""
        try:
            if sheet in self._open_sheets and self._open_sheets.index(sheet) == self._active_sheet_index:
                try:
                    self._save_current_sheet_data()
                except Exception:
                    pass
            dest = self._sheet_work_file_path(sheet)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not export_sheet_to_hwpx(sheet, dest):
                return None
            if dest.exists():
                return dest
            txt = dest.with_suffix(".txt")
            if txt.exists():
                return txt
            return None
        except Exception as e:
            logger.exception("Failed to export sheet to work file: %s", e)
            return None

    def _open_sheet_in_hangul(self, sheet: "WorkSheetData") -> None:
        """업무문서를 work/ 파일로 내보내 OS 기본 프로그램(한글 등)으로 연다."""
        path = self._export_sheet_to_work_file(sheet)
        if not path:
            QMessageBox.warning(self, "한글로 열기", "문서를 파일로 내보내지 못했습니다.")
            return
        if not work_files.open_path_with_os(path):
            QMessageBox.information(self, "한글로 열기", f"파일 위치:\n{path}")

    def _reveal_sheet_file(self, sheet: "WorkSheetData") -> None:
        """업무문서를 work/ 파일로 내보낸 뒤 탐색기에서 선택 표시한다."""
        path = self._export_sheet_to_work_file(sheet)
        if not path:
            QMessageBox.warning(self, "탐색기에서 열기", "문서를 파일로 내보내지 못했습니다.")
            return
        work_files.reveal_in_explorer(path)

    def _persist_sheet_file(self, sheet: "WorkSheetData") -> None:
        """업무문서 내용을 work/ 아래 실제 파일(.hwpx)로 저장(파일화)."""
        if not sheet:
            return
        try:
            grp = self._group_no(sheet.category, sheet.category_id)
            catp = self._cat_path(sheet.category, sheet.category_id)
            dest = work_files.sheet_hwpx_path(grp, catp, sheet.title or "무제 업무")
            dest.parent.mkdir(parents=True, exist_ok=True)

            # 원본이 엑셀·PPT·TXT 등 HWPX가 아닌 문서라면 .hwpx 사본을 만들지 않는다.
            # (원본 파일을 그대로 두고, 편집 내용은 DB 본문으로만 보관)
            stem = work_files.sheet_file_stem(sheet.title or "무제 업무")
            base_dir = work_files.category_dir(grp, catp)
            siblings = []
            if base_dir.is_dir():
                siblings = [
                    p for p in base_dir.iterdir()
                    if p.is_file() and p.stem == stem
                    and p.suffix.lower() not in work_files.NATIVE_EXTENSIONS
                ]
            if siblings:
                text_src = next((p for p in siblings if work_files.is_text_file(p)), None)
                if text_src is not None and sheet.content_text:
                    try:
                        text_src.write_text(sheet.content_text, encoding="utf-8")
                    except Exception:
                        pass
                return

            # 기존 .hwpx 파일이 이미 있으면 절대 빈 본문으로 덮어쓰지 않는다.
            if dest.exists():
                return

            if sheet.hwpx_blob:
                dest.write_bytes(sheet.hwpx_blob)
            else:
                hwpx_blob = work_files.build_empty_hwpx(sheet.title or "새 업무")
                sheet.hwpx_blob = hwpx_blob
                dest.write_bytes(hwpx_blob)
                if self.repository and sheet.db_id:
                    self.repository.upsert_work_item(
                        work_id=sheet.db_id,
                        title=sheet.title,
                        category_name=sheet.category,
                        category_id=sheet.category_id,
                        cycle=sheet.cycle,
                        assignee=sheet.assignee,
                        deadline=sheet.deadline,
                        content_text=sheet.content_text or sheet.title,
                        hwpx_blob=hwpx_blob,
                    )
            # 기존에 동일 경로에 잘못 생성된 .txt 파일이 있다면 즉시 정리
            txt_dest = dest.with_suffix(".txt")
            if txt_dest.exists():
                try:
                    txt_dest.unlink()
                except Exception:
                    pass
        except Exception as e:
            logger.warning("Failed to persist work file: %s", e)

    def _open_sheet_or_external(self, sheet: "WorkSheetData") -> None:
        """업무파일 열기: 에디터로 열 수 있으면 에디터, 아니면 안내 후 OS 기본 프로그램."""
        f = None
        # 1) sheet.file_path가 있으면 최우선 사용
        if getattr(sheet, "file_path", None) and Path(sheet.file_path).exists():
            f = Path(sheet.file_path)
        else:
            try:
                f = work_files.find_sheet_file(self._group_no(sheet.category, sheet.category_id), self._cat_path(sheet.category, sheet.category_id), sheet.title or "무제 업무")
            except Exception:
                f = None

        # 2) 파일이 한글 문서(.hwpx, .hwp)인 경우 -> 즉시 에디터로 오픈 (변환 메시지 절대 차단)
        if f and work_files.is_native_file(f):
            try:
                sheet.file_path = str(f)
                if not sheet.hwpx_blob:
                    sheet.hwpx_blob = f.read_bytes()
            except Exception:
                pass
            self.open_sheet(sheet)
            return

        # 3) 디스크 파일이 텍스트/데이터 문서인 경우 (.txt, .md, .csv, .json, .xml, .html 등)
        if f and work_files.is_text_file(f):
            try:
                sheet.content_text = f.read_text(encoding="utf-8", errors="replace")
            except Exception:
                pass
            res = QMessageBox.question(
                self, "한글로 변환",
                f"'{f.name}' 은(는) 텍스트/데이터 파일입니다.\n한글 파일(.hwpx)로 변환할까요?\n\n※ 변환 시 원본은 첨부파일로 보관되고, 작업 폴더에는 .hwpx만 남습니다.",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
                QMessageBox.Yes,
            )
            if res == QMessageBox.Yes:
                self.open_sheet(sheet)
                self._convert_text_to_hwpx(sheet, f)
                return
            elif res == QMessageBox.No:
                # 윈도우 기본 프로그램으로 열기
                work_files.open_path_with_os(f)
                return
            else:
                return  # 취소

        # 4) 에디터로 열 수 없는 형식의 파일인 경우 (.xlsx, .pdf, .zip 등)
        if f and not work_files.is_editor_openable(f):
            self._open_file_external_with_notice(f)
            return

        # 5) 파일이 디스크에 없는 경우에만 텍스트 변환 여부 검토
        if not f:
            if not sheet.hwpx_blob and bool(sheet.content_text):
                ext = Path(sheet.title).suffix.lower()
                if ext and ext not in work_files.NATIVE_EXTENSIONS:
                    res = QMessageBox.question(
                        self, "한글로 변환",
                        f"'{sheet.title}' 은(는) 텍스트/데이터 문서입니다.\n한글 파일(.hwpx)로 변환할까요?\n\n※ 원본 내용은 첨부파일로 보관되고, .hwpx로 새로 저장됩니다.",
                        QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
                        QMessageBox.Yes,
                    )
                    if res == QMessageBox.Yes:
                        self.open_sheet(sheet)
                        QTimer.singleShot(1500, self._on_save_button_clicked)
                        return
                    elif res == QMessageBox.No:
                        self.open_sheet(sheet)
                        return
                    else:
                        return

        self.open_sheet(sheet)

    def _convert_text_to_hwpx(self, sheet: "WorkSheetData", src_path: Path) -> None:
        """텍스트 원본을 첨부로 옮겨 보존하고, 에디터 내용을 .hwpx로 저장(변환)."""
        import shutil

        try:
            if self.repository and sheet.db_id:
                base = self._attach_base_for(sheet)
                base.mkdir(parents=True, exist_ok=True)
                dest = work_files.unique_path(base / src_path.name)
                shutil.move(str(src_path), str(dest))
                try:
                    sz = dest.stat().st_size
                except Exception:
                    sz = 0
                self.repository.add_work_attachment(
                    work_id=sheet.db_id, file_name=dest.name, file_path=str(dest),
                    file_size=work_files._fmt_size(sz), file_type=dest.suffix.lower(), folder_path="",
                )
        except Exception as e:
            logger.warning("text->attach move failed: %s", e)
        try:
            self._attach_watch_set(self._attach_base_for(sheet))
        except Exception:
            pass
        QTimer.singleShot(1500, self._on_save_button_clicked)  # 에디터 로드 후 .hwpx로 저장

    def _open_file_external_with_notice(self, path: Path) -> None:
        """에디터로 못 여는 파일: 안내 후 기본 프로그램으로 연다('다시 열지 않음' 지원)."""
        key = "work_open_external_notice_disabled"
        suppressed = False
        if self.repository:
            try:
                suppressed = self.repository.get_setting(key, "") == "1"
            except Exception:
                suppressed = False
        if not suppressed:
            from PySide6.QtWidgets import QCheckBox

            box = QMessageBox(self)
            box.setWindowTitle("다른 프로그램으로 열기")
            box.setIcon(QMessageBox.Icon.Information)
            box.setText(
                f"'{Path(path).name}' 파일은 편집기에서 열 수 없는 형식입니다.\n"
                "윈도우 기본 프로그램으로 엽니다."
            )
            cb = QCheckBox("다시 열지 않음")
            box.setCheckBox(cb)
            box.setStandardButtons(QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
            if box.exec() != QMessageBox.StandardButton.Ok:
                return
            if cb.isChecked() and self.repository:
                try:
                    self.repository.set_setting(key, "1")
                except Exception:
                    pass
        work_files.open_path_with_os(path)

    def _work_startup_sync(self) -> None:
        """업무문서 파일화·첨부 이관 후 work/ 폴더와 DB 동기화를 점검."""
        self._ensure_all_sheets_exist_on_disk()
        self._maybe_migrate_work_to_files()
        self._maybe_migrate_attachments()
        self._check_work_file_sync()

    def _ensure_all_sheets_exist_on_disk(self) -> None:
        """DB에 등록된 모든 업무문서가 work/ 폴더에 실제 .hwpx 파일로 존재하도록 보장"""
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance()
        for idx, sheet in enumerate(self._all_sheets):
            if idx % 10 == 0 and app:
                app.processEvents()
            try:
                grp = self._group_no(sheet.category, sheet.category_id)
                catp = self._cat_path(sheet.category, sheet.category_id)
                dest = work_files.sheet_hwpx_path(grp, catp, sheet.title or "무제 업무")
                # 원본이 엑셀·PPT·TXT 등 HWPX가 아닌 문서라면 빈 .hwpx를 만들지 않고 원본을 유지한다.
                stem = work_files.sheet_file_stem(sheet.title or "무제 업무")
                base_dir = work_files.category_dir(grp, catp)
                siblings = []
                if base_dir.is_dir():
                    siblings = [
                        p for p in base_dir.iterdir()
                        if p.is_file() and p.stem == stem
                        and p.suffix.lower() not in work_files.NATIVE_EXTENSIONS
                    ]
                if not dest.exists():
                    if siblings:
                        continue
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    blob = sheet.hwpx_blob or work_files.build_empty_hwpx(sheet.title or "새 업무")
                    dest.write_bytes(blob)
                    sheet.hwpx_blob = blob
            except Exception as e:
                logger.warning("Failed to ensure disk file for sheet %s: %s", sheet.title, e)

    def _maybe_migrate_attachments(self) -> None:
        """기존 첨부파일을 work/ 트리로 1회 이관(파일 이동 + DB 경로 갱신)."""
        if not self.repository:
            return
        flag = "work_attachment_migration_v2"
        try:
            if self.repository.get_setting(flag, "") == "1":
                return
        except Exception:
            return
        try:
            n = self.repository.migrate_work_attachments_into_work_tree()
        except Exception as e:
            logger.warning("attachment migration failed: %s", e)
            return
        try:
            self.repository.set_setting(flag, "1")
        except Exception:
            pass
        if n:
            try:
                self.show_floating_toast(f"첨부파일 {n}건을 work 폴더로 옮겼습니다.")
            except Exception:
                pass

    def _check_work_file_sync(self) -> None:
        """work/ 폴더와 DB 업무문서의 차이를 점검(내용 해시 기반 rename 인식 포함)."""
        if not self.repository:
            return
        prog = None
        try:
            if self.repository.get_setting("work_file_migration_v2", "") != "1":
                return  # 이관 전에는 점검 생략
            import hashlib
            from PySide6.QtWidgets import QApplication, QProgressDialog
            from PySide6.QtCore import Qt

            app = QApplication.instance()
            try:
                prog = QProgressDialog("업무 파일 동기화 상태를 확인하고 있습니다...", "", 0, 100, self)
                prog.setWindowTitle("업무 동기화 점검")
                prog.setWindowModality(Qt.WindowModality.WindowModal)
                prog.setMinimumDuration(400)
                prog.setCancelButton(None)
                prog.setValue(10)
                if app:
                    app.processEvents()
            except Exception:
                pass

            db_items = []
            raw_items = self.repository.list_work_items()
            for idx, it in enumerate(raw_items):
                if idx % 15 == 0 and app:
                    app.processEvents()
                blob = it.get("hwpx_blob")
                ctext = (it.get("content_text") or "").strip()
                cat_name = it.get("category_name")
                cat_id = it.get("category_id")
                db_items.append({
                    "id": it.get("id"),
                    "title": it.get("title"),
                    "category_name": cat_name,
                    "category_id": cat_id,
                    "group": self._group_no(cat_name, cat_id),
                    "cat_path": self._cat_path(cat_name, cat_id),
                    "sha256": hashlib.sha256(blob).hexdigest() if blob else None,
                    "hwpx_blob": blob,
                    "content_text": ctext,
                })

            if prog:
                prog.setLabelText("디스크 업무 문서를 스캔하고 있습니다...")
                prog.setValue(40)
                if app:
                    app.processEvents()

            known_cats = {c.get("name") for c in self._category_rows if c.get("name")}
            disk_files = work_files.scan_work_files(known_cats)

            if prog:
                prog.setLabelText("DB와 디스크 문서를 대조하고 있습니다...")
                prog.setValue(75)
                if app:
                    app.processEvents()

            plan = work_files.plan_reconcile(db_items, disk_files)

            if prog:
                prog.setValue(100)
                prog.close()
                if app:
                    app.processEvents()
        except Exception as e:
            if prog:
                try:
                    prog.close()
                except Exception:
                    pass
            logger.warning("work file sync check failed: %s", e)
            return

        # 이름만 바뀐 문서(내용 동일)는 파일명 기준으로 DB 제목을 갱신
        renamed_applied = 0
        for db, f in plan["renamed"]:
            try:
                if db.get("id"):
                    self.repository.update_work_item_title(db["id"], f["stem"])
                    renamed_applied += 1
            except Exception:
                pass
        if renamed_applied:
            try:
                self._refresh_category_tree()
            except Exception:
                pass

        # 방금 '+ 업무'로 제목만 만들어 두고 아직 본문 저장을 안 한 빈 업무(blob/text 모두 없음)는 파일 누락 경고에서 제외
        real_missing = [
            d for d in plan["missing"]
            if d.get("hwpx_blob") or d.get("content_text")
        ]

        # 폴더 중심(Folder-First) 전환: 새 파일은 트리에 디스크 기준으로 즉시 자동 표시되므로
        # 사용자를 방해하는 모달 동기화 팝업(WorkFileSyncDialog)은 띄우지 않고 조용히 완료합니다.
        return

    def _apply_work_sync(self, result: dict, db_items: list[dict]) -> None:
        """동기화 팝업 결과 적용: 연결(이름 변경) / 삭제 / 새 업무 등록."""
        if not self.repository:
            return
        from PySide6.QtWidgets import QApplication, QProgressDialog
        from PySide6.QtCore import Qt

        app = QApplication.instance()
        links_map = result.get("links") or {}
        deleted_list = result.get("deleted") or []
        create_file_list = result.get("create_file") or []
        create_folder_list = result.get("create_folder") or []
        register_list = result.get("register") or []
        total_ops = len(links_map) + len(deleted_list) + len(create_file_list) + len(create_folder_list) + len(register_list)

        prog = None
        current_op = 0
        if total_ops > 3:
            try:
                prog = QProgressDialog("동기화 내용을 적용하고 있습니다...", "", 0, total_ops, self)
                prog.setWindowTitle("동기화 적용 진행 중")
                prog.setWindowModality(Qt.WindowModality.WindowModal)
                prog.setMinimumDuration(0)
                prog.setCancelButton(None)
                prog.setAutoClose(True)
                prog.setAutoReset(True)
                prog.show()
                if app:
                    app.processEvents()
            except Exception:
                pass

        cats = {d.get("id"): (d.get("category_name") or "미분류") for d in db_items}
        cpaths = {d.get("id"): (d.get("cat_path") or d.get("category_name") or "미분류") for d in db_items}
        grps = {d.get("id"): (d.get("group") or "1") for d in db_items}
        for doc_id, fpath in links_map.items():
            current_op += 1
            if prog:
                prog.setValue(current_op)
                if app and current_op % 5 == 0:
                    app.processEvents()
            f = Path(fpath)
            try:
                self.repository.update_work_item_title(doc_id, f.stem)
                cat = cats.get(doc_id) or "미분류"
                canonical = work_files.category_dir(grps.get(doc_id, "1"), cpaths.get(doc_id, cat)) / f"{work_files.sheet_file_stem(f.stem)}{f.suffix}"
                if f.resolve() != canonical.resolve():
                    canonical.parent.mkdir(parents=True, exist_ok=True)
                    if canonical.exists():
                        canonical = work_files.unique_path(canonical)
                    f.rename(canonical)
            except Exception as e:
                logger.warning("work sync link failed: %s", e)
        for doc_id in deleted_list:
            current_op += 1
            if prog:
                prog.setValue(current_op)
                if app and current_op % 5 == 0:
                    app.processEvents()
            try:
                target = next((s for s in self._all_sheets if s.db_id == doc_id), None)
                if target is not None:
                    self._remove_sheet(target)  # DB + 메모리 목록/탭까지 함께 제거(즉시 반영)
                else:
                    self.repository.delete_work_item(doc_id)
            except Exception as e:
                logger.warning("work sync delete failed: %s", e)
        for doc_id in create_file_list:
            current_op += 1
            if prog:
                prog.setValue(current_op)
                if app and current_op % 5 == 0:
                    app.processEvents()
            try:
                doc = next((d for d in db_items if d.get("id") == doc_id), None)
                if not doc:
                    continue
                cat = cats.get(doc_id, "미분류")
                dest = work_files.sheet_hwpx_path(grps.get(doc_id, "1"), cpaths.get(doc_id, cat), doc.get("title") or "무제 업무")
                dest.parent.mkdir(parents=True, exist_ok=True)
                blob = doc.get("hwpx_blob") or work_files.build_empty_hwpx(doc.get("title") or "새 업무")
                dest.write_bytes(blob)
                if not doc.get("hwpx_blob"):
                    try:
                        self.repository.upsert_work_item(
                            work_id=doc_id,
                            title=doc.get("title"),
                            category_name=cat,
                            hwpx_blob=blob,
                        )
                    except Exception:
                        pass
                txt_cand = dest.with_suffix(".txt")
                if txt_cand.exists():
                    try:
                        txt_cand.unlink()
                    except Exception:
                        pass
            except Exception as e:
                logger.warning("work sync create_file failed: %s", e)
        for doc_id in create_folder_list:
            current_op += 1
            if prog:
                prog.setValue(current_op)
                if app and current_op % 5 == 0:
                    app.processEvents()
            try:
                doc = next((d for d in db_items if d.get("id") == doc_id), None)
                if not doc:
                    continue
                folder = work_files.category_dir(grps.get(doc_id, "1"), cpaths.get(doc_id, cats.get(doc_id, "미분류"))) / work_files.sheet_file_stem(doc.get("title") or "무제 업무")
                folder.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                logger.warning("work sync create_folder failed: %s", e)
        # Build category lookups from self._category_rows
        cat_by_path: dict[tuple[int, str], int] = {}
        cat_by_leaf: dict[tuple[int, str], int] = {}
        for c in self._category_rows:
            t_id = int(c.get("tab_id") or 1)
            cid = c.get("id")
            c_name = work_files.strip_category_prefix(c.get("name") or "")
            if not c_name:
                continue
            p_id = c.get("parent_id")
            parent_name = ""
            if p_id:
                p_cat = next((p for p in self._category_rows if p.get("id") == p_id), None)
                if p_cat:
                    parent_name = work_files.strip_category_prefix(p_cat.get("name") or "")
            full_path = f"{parent_name}/{c_name}" if parent_name else c_name
            cat_by_path[(t_id, full_path)] = cid
            if (t_id, c_name) not in cat_by_leaf:
                cat_by_leaf[(t_id, c_name)] = cid

        newly_touched_cat_ids: set[int] = set()
        newly_created_work_ids: list[int] = []
        target_tab_to_switch: int | None = None

        for fpath in register_list:
            current_op += 1
            if prog:
                prog.setValue(current_op)
                if app and current_op % 5 == 0:
                    app.processEvents()
            f = Path(fpath)
            try:
                text, blob = extract_document_content(f)
            except Exception:
                text, blob = "", None
            try:
                grp = 1
                cat_parts = []
                try:
                    rel = f.relative_to(work_files.work_root())
                    parts = rel.parts
                    if parts and parts[0].isdigit():
                        grp = int(parts[0])
                        cat_parts = [work_files.strip_category_prefix(p) for p in parts[1:-1]]
                    else:
                        cat_parts = [work_files.strip_category_prefix(p) for p in parts[:-1]]
                except Exception:
                    cat_parts = [work_files.strip_category_prefix(f.parent.name)]

                leaf_name = cat_parts[-1] if cat_parts else "일반 업무"
                full_cat_path = "/".join(p for p in cat_parts if p) or leaf_name

                # Look up category STRICTLY within grp tab (do NOT bleed into other tabs!)
                cid = cat_by_path.get((grp, full_cat_path)) or cat_by_leaf.get((grp, leaf_name))

                if cid is None and self.repository:
                    parent_id = None
                    if len(cat_parts) > 1:
                        p_name = cat_parts[0]
                        parent_id = cat_by_leaf.get((grp, p_name))
                        if parent_id is None:
                            parent_id = self.repository.add_work_category(
                                p_name, sort_order=len(cat_by_leaf) + 1, tab_id=grp
                            )
                            cat_by_leaf[(grp, p_name)] = parent_id
                            cat_by_path[(grp, p_name)] = parent_id
                            newly_touched_cat_ids.add(parent_id)
                    cid = self.repository.add_work_category(
                        leaf_name, sort_order=len(cat_by_leaf) + 1, parent_id=parent_id, tab_id=grp
                    )
                    cat_by_leaf[(grp, leaf_name)] = cid
                    cat_by_path[(grp, full_cat_path)] = cid

                if cid:
                    newly_touched_cat_ids.add(cid)

                # Check if this work item already exists in DB in THIS category
                existing_item = next(
                    (s for s in self._all_sheets if s.title == f.stem and (s.category_id == cid or (s.category == leaf_name and getattr(s, 'category_id', None) == cid))),
                    None
                )
                target_work_id = existing_item.db_id if existing_item else None
                new_id = self.repository.upsert_work_item(
                    work_id=target_work_id,
                    title=f.stem,
                    category_name=leaf_name,
                    category_id=cid,
                    content_text=text or "",
                    hwpx_blob=blob,
                    sort_order=len(self._all_sheets),
                )
                if new_id:
                    newly_created_work_ids.append(new_id)
                target_tab_to_switch = grp
            except Exception as e:
                logger.warning("work sync register failed: %s", e)
        if prog:
            try:
                prog.setValue(total_ops)
                prog.close()
            except Exception:
                pass
        # 새 업무가 트리에 바로 보이도록 목록을 다시 읽는다
        try:
            self._load_data_from_db()
        except Exception:
            pass
        try:
            self._refresh_category_combos()
        except Exception:
            pass

        # 등록된 파일의 그룹(탭)으로 자동 전환하여 새 업무가 바로 보이게 함
        if target_tab_to_switch and target_tab_to_switch != self._active_category_tab_id:
            try:
                self._switch_category_tab(target_tab_to_switch)
            except Exception:
                pass

        # 새로 등록/갱신된 카테고리 및 상위 카테고리를 자동 펼침
        for touched_cid in newly_touched_cat_ids:
            self._expanded_category_ids.add(touched_cid)
            cur_p = touched_cid
            while cur_p:
                c_row = next((c for c in self._category_rows if c.get("id") == cur_p), None)
                if c_row and c_row.get("parent_id"):
                    cur_p = c_row["parent_id"]
                    self._expanded_category_ids.add(cur_p)
                else:
                    break
        self._has_saved_expanded_ids = True

        try:
            self._refresh_category_tree()
        except Exception:
            pass

        # 새로 등록된 문서가 있다면 트리에서 해당 문서를 선택/포커스
        if newly_created_work_ids:
            last_id = newly_created_work_ids[-1]
            for idx, s in enumerate(self._all_sheets):
                if s.db_id == last_id:
                    self._active_sheet_index = idx
                    self._sync_tree_selection(idx)
                    break

    def _on_import_work_folder(self) -> None:
        """내보낸 폴더를 불러와 그룹/분류/문서를 복원한다(work.json 우선, 없으면 폴더명 기준)."""
        if not self.repository:
            return
        from PySide6.QtWidgets import QFileDialog

        d = QFileDialog.getExistingDirectory(self, "불러올 폴더 선택 (내보낸 폴더 또는 work 폴더)")
        if not d:
            return
        root = Path(d)
        data = None
        wj_path = root / "work.json"
        if not wj_path.exists():
            self.import_work_folder(root, auto_run_ai=True)
            return
        try:
            data = json.loads(wj_path.read_text(encoding="utf-8"))
        except Exception:
            data = None

        # 1) 그룹(탭) 복원
        if data and data.get("groups"):
            try:
                tabs = []
                for i, g in enumerate(data["groups"]):
                    tid = int(g.get("id") or (i + 1))
                    tabs.append({"id": tid, "name": str(g.get("name") or tid)})
                if tabs:
                    self._category_tabs = tabs
                    self._active_category_tab_id = tabs[0]["id"]
                    self.repository.set_setting("work_category_tabs", json.dumps(tabs, ensure_ascii=False))
            except Exception as e:
                logger.warning("import groups failed: %s", e)

        # 2) 복원할 문서/분류 목록 수집
        group_of_cat: dict[str, str] = {}
        docs: list[tuple[str, str]] = []
        if data and data.get("categories"):
            for c in data["categories"]:
                nm = (c.get("name") or "").strip()
                if nm:
                    group_of_cat[nm] = str(c.get("group") or "1")
        if data and data.get("documents"):
            for doc in data["documents"]:
                title = (doc.get("title") or "").strip()
                if title:
                    cat = (doc.get("category") or "").strip() or "일반 업무"
                    docs.append((title, cat))
                    if doc.get("group"):
                        group_of_cat.setdefault(cat, str(doc.get("group")))
        if not docs:
            for p in sorted(root.rglob("*")):
                if not p.is_file() or p.name == "work.json":
                    continue
                parts = p.relative_to(root).parts
                if any(part.lower() in ("attachments", "templates", "browser") for part in parts[:-1]):
                    continue
                cat = parts[-2] if len(parts) >= 2 else "일반 업무"
                docs.append((p.stem, cat))

        # 3) 분류 생성(중복 방지)
        existing_cats = {c.get("name") for c in self._category_rows}
        added_cat = 0
        for _, cat in list(docs) + [(None, nm) for nm in group_of_cat]:
            if cat and cat not in existing_cats:
                try:
                    self.repository.add_work_category(cat, sort_order=len(existing_cats) + 1,
                                                      tab_id=int(group_of_cat.get(cat) or 1))
                    existing_cats.add(cat)
                    added_cat += 1
                except Exception:
                    pass

        # 4) 문서 생성 + 원본 파일을 work/ 트리로 복사
        existing_titles = {s.title for s in self._all_sheets}
        added_doc = 0
        for title, cat in docs:
            if title in existing_titles:
                continue
            try:
                self.repository.upsert_work_item(
                    work_id=None, title=title, category_name=cat,
                    content_text="", hwpx_blob=None, sort_order=len(existing_titles) + 1,
                )
                existing_titles.add(title)
                added_doc += 1
            except Exception as e:
                logger.warning("import doc failed: %s", e)
            try:
                src = next((p for p in root.rglob(f"{title}.*") if p.is_file() and p.name != "work.json"), None)
                if src is not None:
                    work_files.copy_into_work_tree(group_of_cat.get(cat, "1"), cat, src.name, src)
            except Exception:
                pass

        self._load_categories_from_db()
        self._refresh_category_tree()
        self._refresh_category_combos()
        QMessageBox.information(
            self, "불러오기 완료",
            f"분류 {added_cat}개, 문서 {added_doc}건을 가져왔습니다."
            + ("\n(work.json 기준으로 복원)" if data else "\n(폴더 구조 기준으로 복원)"),
        )

    def _maybe_migrate_work_to_files(self) -> None:
        """기존 DB blob 업무문서를 work/ 파일로 조용히 이관 (팝업 억제)."""
        if not self.repository:
            return
        flag = "work_file_migration_v2"
        try:
            if self.repository.get_setting(flag, "") == "1":
                return
        except Exception:
            return
        try:
            # 기존 레거시 마이그레이션 플래그를 완료 처리하여 프로그램 시작 시 불필요한 모달 팝업 차단
            self.repository.set_setting(flag, "1")
        except Exception:
            pass

    def _work_link_counts(self, sheet: "WorkSheetData") -> tuple[int, int]:
        """업무문서에 연결된 (일정 수, 관련 문서 수). 첨부로 이동 시 해제 안내에 사용."""
        if not self.repository or not sheet or not sheet.db_id:
            return (0, 0)
        n_sched = n_docs = 0
        try:
            n_sched = len(self.repository.list_entries_for_work(work_id=sheet.db_id, work_title=sheet.title))
        except Exception:
            pass
        try:
            n_docs = len(self.repository.list_linked_entries_for_work(work_id=sheet.db_id, entry_type="task"))
        except Exception:
            pass
        return (n_sched, n_docs)

    def _remove_sheet(self, target: "WorkSheetData") -> None:
        """업무문서를 확인 없이 제거(DB/파일 삭제 + 탭/목록 정리). 활성 시트가 아니면 활성 시트를 유지."""
        try:
            grp = self._group_no(target.category, target.category_id)
            catp = self._cat_path(target.category, target.category_id)
            work_files.delete_sheet_file(grp, catp, target.title)
            for g in ("1", "2", "3", "4", "5"):
                work_files.delete_sheet_file(g, catp, target.title)
        except Exception as e:
            logger.warning(f"Failed to delete sheet file from disk: {e}")
        if self.repository and target.db_id:
            self.repository.delete_work_item(target.db_id)
        if target in self._all_sheets:
            self._all_sheets.remove(target)
        if target in self._open_sheets:
            idx = self._open_sheets.index(target)
            was_active = idx == self._active_sheet_index
            self._open_sheets.pop(idx)
            self.sheet_tab_bar.blockSignals(True)
            self.sheet_tab_bar.removeTab(idx)
            self.sheet_tab_bar.blockSignals(False)
            if was_active:
                if self._open_sheets:
                    new_idx = min(idx, len(self._open_sheets) - 1)
                    self.sheet_tab_bar.setCurrentIndex(new_idx)
                    self._active_sheet_index = new_idx
                    self._load_sheet_to_editor(new_idx)
                else:
                    self._active_sheet_index = -1
                    self._clear_editor_view()
            elif idx < self._active_sheet_index:
                self._active_sheet_index -= 1

    def _demote_sheet_to_attachment(self, sheet: "WorkSheetData") -> None:
        """업무문서를 현재 열려 있는 업무의 첨부파일로 이동(연결은 해제됨)."""
        if not self.repository:
            return
        target = self._get_current_sheet()
        if not target or target is sheet:
            QMessageBox.information(self, "첨부파일로 이동", "이 문서를 첨부할 대상 업무를 먼저 열어주세요.")
            return
        if not target.db_id:
            self._save_sheet_sync(target)
        if not target.db_id:
            QMessageBox.warning(self, "첨부파일로 이동", "대상 업무를 저장할 수 없어 이동할 수 없습니다.")
            return

        n_sched, n_docs = self._work_link_counts(sheet)
        msg = f"'{sheet.title}' 문서를 '{target.title}' 업무의 첨부파일로 이동합니다."
        if n_sched or n_docs:
            msg += f"\n\n⚠ 연결된 일정 {n_sched}건, 관련 문서 {n_docs}건의 연결이 해제됩니다."
        msg += "\n\n계속할까요?"
        if QMessageBox.question(self, "첨부파일로 이동", msg, QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return

        path = self._export_sheet_to_work_file(sheet)
        if not path:
            QMessageBox.warning(self, "첨부파일로 이동", "문서를 파일로 내보내지 못했습니다.")
            return
        try:
            dest_path, size_str, dest_name = self.repository.copy_work_attachment_file(target.db_id, path)
            att_id = self.repository.add_work_attachment(
                work_id=target.db_id,
                file_name=dest_name,
                file_path=dest_path,
                file_size=size_str,
                file_type=path.suffix.lower(),
                folder_path="",
            )
        except Exception as e:
            logger.exception("Failed to demote sheet to attachment: %s", e)
            QMessageBox.warning(self, "첨부파일로 이동", f"첨부파일 등록 중 오류: {e}")
            return

        self._remove_sheet(sheet)
        target.attachments.append({
            "id": att_id, "name": dest_name, "path": dest_path,
            "size": size_str, "folder_path": "", "file_type": path.suffix.lower(), "type": "file",
        })
        self._refresh_attachments_list(target.attachments)
        self._refresh_work_schedules_list(target)
        self._refresh_category_tree()

    def _promote_attachment_to_sheet(self, att: dict) -> None:
        """첨부파일을 현재 업무의 분류에 새 업무파일(업무문서)로 승격."""
        if not self.repository or not att or att.get("type") != "file":
            return
        src = Path(att.get("path") or "")
        if not src.exists():
            QMessageBox.warning(self, "업무파일로 이동", "첨부파일을 찾을 수 없습니다.")
            return
        target = self._get_current_sheet()
        if not target or not target.db_id:
            QMessageBox.information(self, "업무파일로 이동", "첨부가 속한 업무를 먼저 열어주세요.")
            return
        title = src.stem
        if QMessageBox.question(
            self, "업무파일로 이동",
            f"'{att.get('name', src.name)}' 파일을 '{target.category}' 분류의 새 업무로 등록할까요?",
            QMessageBox.Yes | QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        try:
            text, blob = extract_document_content(src)
        except Exception:
            text, blob = "", (src.read_bytes() if src.suffix.lower() in (".hwp", ".hwpx") else None)
        try:
            self.repository.upsert_work_item(
                work_id=None,
                title=title,
                category_name=target.category or "일반 업무",
                category_id=target.category_id,
                content_text=text or "",
                hwpx_blob=blob,
                sort_order=len(self._all_sheets),
            )
        except Exception as e:
            logger.exception("Failed to promote attachment to sheet: %s", e)
            QMessageBox.warning(self, "업무파일로 이동", f"업무 등록 중 오류: {e}")
            return
        # work/ 트리에 파일 사본을 남기고 원본 첨부는 정리
        try:
            work_files.copy_into_work_tree(self._group_no(target.category), self._cat_path(target.category), src.name, src)
        except Exception:
            pass
        try:
            self.repository.delete_work_attachment(att.get("id"), delete_file=True)
        except Exception:
            pass
        target.attachments = [a for a in target.attachments if a.get("id") != att.get("id")]
        self._refresh_attachments_list(target.attachments)
        self._refresh_category_tree()

    def _on_tree_context_menu(self, pos: QPoint) -> None:
        """좌측 트리 항목 우클릭 컨텍스트 메뉴 (폴더추가, 문서추가, 이름변경, 삭제)"""
        item = self.category_tree.itemAt(pos)
        menu = QMenu(self)

        if not item:
            act_add_cat = menu.addAction("새 분류(폴더) 추가")
            act_add_doc = menu.addAction("새 업무 추가")
            menu.addSeparator()
            act_open_all = menu.addAction("모든 업무 열기")
            act_close_all = menu.addAction("모든 업무 닫기")
            menu.addSeparator()
            act_reveal_tab = menu.addAction("탐색기에서 탭 폴더 열기")
            act_import = menu.addAction("불러오기 (내보낸 폴더)")
            action = menu.exec(self.category_tree.mapToGlobal(pos))
            if action == act_add_cat:
                self._on_add_category()
            elif action == act_add_doc:
                self._on_add_new_sheet()
            elif action == act_open_all:
                self._on_open_all_sheets()
            elif action == act_close_all:
                self._on_close_all_tabs()
            elif action == act_reveal_tab:
                tab_id = getattr(self, "_active_category_tab_id", 1) or 1
                tab_dir = work_files.work_root() / str(tab_id)
                tab_dir.mkdir(parents=True, exist_ok=True)
                work_files.open_path_with_os(tab_dir)
            elif action == act_import:
                self._on_import_work_folder()
            return

        sheet = item.data(0, Qt.UserRole)
        if isinstance(sheet, WorkSheetData):
            selected_sheets = [
                it.data(0, Qt.UserRole)
                for it in self.category_tree.selectedItems()
                if isinstance(it.data(0, Qt.UserRole), WorkSheetData)
            ]
            bulk_delete = len(selected_sheets) > 1 and item.isSelected()
            act_open = menu.addAction("열기")
            act_open_hwp = menu.addAction("한글로 열기")
            act_reveal = menu.addAction("탐색기에서 열기")
            menu.addSeparator()
            act_open_all = menu.addAction("모든 업무 열기")
            act_close_all = menu.addAction("모든 업무 닫기")
            menu.addSeparator()
            act_rename = menu.addAction("이름 바꾸기")
            act_dup = menu.addAction("복제")
            act_demote = menu.addAction("첨부파일로 이동")

            # 다른 탭으로 이동 서브메뉴 (현재 활성 탭 외의 탭들이 있을 때)
            other_tabs = [t for t in self._category_tabs if t["id"] != self._active_category_tab_id]
            doc_tab_actions = {}
            if other_tabs and sheet.db_id:
                menu_move_tab = menu.addMenu("다른 탭으로 이동")
                for ot in other_tabs:
                    act_m = menu_move_tab.addAction(f"'{ot['name']}' 탭으로 이동")
                    doc_tab_actions[act_m] = ot["id"]

            menu.addSeparator()
            act_reg_cal = menu.addAction("캘린더에 일정 등록")
            menu.addSeparator()
            act_add_doc = menu.addAction("새 업무 추가")
            menu.addSeparator()
            act_delete = menu.addAction(
                f"선택한 업무 {len(selected_sheets)}개 삭제 (DB 영구 삭제)"
                if bulk_delete else
                "🗑️ 업무 삭제 (DB 영구 삭제)"
            )
            action = menu.exec(self.category_tree.mapToGlobal(pos))
            if action in doc_tab_actions:
                self._move_sheet_to_tab(sheet, doc_tab_actions[action])
            elif action == act_open:
                self._open_sheet_or_external(sheet)
            elif action == act_open_all:
                self._on_open_all_sheets(item.parent())
            elif action == act_close_all:
                self._on_close_all_tabs(item.parent())
            elif action == act_open_hwp:
                self._open_sheet_in_hangul(sheet)
            elif action == act_reveal:
                self._reveal_sheet_file(sheet)
            elif action == act_demote:
                self._demote_sheet_to_attachment(sheet)
            elif action == act_reg_cal:
                self._register_sheet_to_calendar(sheet)
            elif action == act_rename:
                new_title, ok = get_input_text(self, "업무 이름 변경", "새 이름:", text=sheet.title)
                if ok and new_title.strip():
                    cleaned_title = new_title.strip()
                    if cleaned_title != sheet.title:
                        conflict = any(
                            s for s in self._all_sheets
                            if s is not sheet and s.title.strip() == cleaned_title and (
                                (sheet.category_id is not None and s.category_id == sheet.category_id) or s.category == sheet.category
                            )
                        )
                        if conflict:
                            self.show_floating_toast(f"[{sheet.category}] 폴더에 이미 동일한 업무명이 존재합니다.")
                            return
                        old_title = sheet.title
                        sheet.title = cleaned_title
                        try:
                            grp = self._group_no(sheet.category, sheet.category_id)
                            catp = self._cat_path(sheet.category, sheet.category_id)
                            work_files.rename_sheet_file(grp, catp, old_title, sheet.title)
                            moved = work_files.rename_attachment_dir(grp, catp, old_title, sheet.title)
                            if moved and self.repository:
                                self.repository.update_attachment_paths_under(str(moved[0]), str(moved[1]))
                        except Exception:
                            pass
                    if self.repository and sheet.db_id:
                        self.repository.upsert_work_item(
                            work_id=sheet.db_id,
                            title=sheet.title,
                            category_name=sheet.category,
                            cycle=sheet.cycle,
                            assignee=sheet.assignee,
                            deadline=sheet.deadline,
                            content_text=sheet.content_text,
                            content_html=sheet.content_html,
                            hwpx_blob=sheet.hwpx_blob,
                        )
                    if sheet in self._open_sheets:
                        o_idx = self._open_sheets.index(sheet)
                        self._update_tab_title(sheet)
                        if o_idx == self._active_sheet_index:
                            self.work_title_input.setText(sheet.title)
                    self._refresh_category_tree()
            elif action == act_dup:
                self._duplicate_sheet(sheet)
            elif action == act_delete:
                if bulk_delete:
                    self._delete_sheets_permanently(selected_sheets)
                else:
                    self._delete_sheet_permanently(sheet)
            elif action == act_add_doc:
                self._on_add_sheet_in_category(sheet.category, sheet.category_id)
        else:
            cat_name = item.data(0, Qt.UserRole + 2) or item.text(0).replace("📁 ", "").replace("📂 ", "").strip()
            cat_id = item.data(0, Qt.UserRole + 1)
            folder_abs_path = item.data(0, Qt.UserRole + 4)
            act_add_doc = menu.addAction(f"'{cat_name}'에 새 문서 추가")
            act_add_sub = menu.addAction("하위 폴더(분류) 추가")
            act_rename = menu.addAction("폴더 이름 변경")
            act_reveal_folder = menu.addAction("탐색기에서 폴더 열기")

            # 다른 탭으로 이동 서브메뉴 (현재 활성 탭 외의 탭들이 있을 때)
            other_tabs = [t for t in self._category_tabs if t["id"] != self._active_category_tab_id]
            tab_actions = {}
            if other_tabs and cat_id:
                menu_move_tab = menu.addMenu("다른 탭으로 이동")
                for ot in other_tabs:
                    act_m = menu_move_tab.addAction(f"'{ot['name']}' 탭으로 이동")
                    tab_actions[act_m] = ot["id"]

            menu.addSeparator()
            act_open_all = menu.addAction("모든 업무 열기")
            act_close_all = menu.addAction("모든 업무 닫기")
            menu.addSeparator()
            act_delete = menu.addAction("폴더 삭제")
            menu.addSeparator()
            act_add_cat = menu.addAction("새 루트 분류(폴더) 추가")
            action = menu.exec(self.category_tree.mapToGlobal(pos))
            if action == act_add_doc:
                self._on_add_sheet_in_category(cat_name, cat_id)
            elif action == act_add_sub:
                self._on_add_sub_category(cat_id, cat_name)
            elif action == act_rename:
                self._on_rename_category(cat_name)
            elif action == act_reveal_folder:
                if folder_abs_path and Path(folder_abs_path).exists():
                    work_files.open_path_with_os(Path(folder_abs_path))
                else:
                    tab_id = getattr(self, "_active_category_tab_id", 1) or 1
                    cat_dir = work_files.category_dir(str(tab_id), self._cat_path(cat_name, cat_id))
                    work_files.open_path_with_os(cat_dir)
            elif action in tab_actions:
                self._move_category_to_tab(cat_id, cat_name, tab_actions[action])
            elif action == act_open_all:
                self._on_open_all_sheets(item)
            elif action == act_close_all:
                self._on_close_all_tabs(item)
            elif action == act_delete:
                self._on_delete_category(cat_name)
            elif action == act_add_cat:
                self._on_add_category()

    def _register_selected_to_calendar(self) -> None:
        """선택된 업무를 캘린더에 일정으로 등록"""
        item = self.category_tree.currentItem()
        if not item:
            if 0 <= self._active_sheet_index < len(self._open_sheets):
                self._register_sheet_to_calendar(self._open_sheets[self._active_sheet_index])
                return
            QMessageBox.information(self, "안내", "캘린더에 등록할 업무 문서를 먼저 선택하세요.")
            return
        sheet = item.data(0, Qt.UserRole)
        if isinstance(sheet, WorkSheetData):
            self._register_sheet_to_calendar(sheet)
        else:
            QMessageBox.information(self, "안내", "일정 등록은 개별 업무 문서를 선택한 후 진행해 주세요.\n(분류 폴더 자체는 일정이 아닙니다.)")

    def _register_sheet_to_calendar(self, sheet: WorkSheetData) -> None:
        """업무 항목을 캘린더 일정으로 등록"""
        if not self.main_window:
            QMessageBox.warning(self, "오류", "메인 캘린더 창을 찾을 수 없습니다.")
            return
        if not sheet.db_id and self.repository:
            self._save_current_sheet_data()
            if not sheet.db_id:
                sheet.db_id = self.repository.upsert_work_item(
                    work_id=None,
                    title=sheet.title or "새 업무",
                    category_name=sheet.category,
                    category_id=sheet.category_id,
                    cycle=sheet.cycle,
                    assignee=sheet.assignee,
                    deadline=sheet.deadline,
                    content_text=sheet.content_text or "",
                    content_html=sheet.content_html or "",
                    hwpx_blob=sheet.hwpx_blob,
                )
                self.repository.save()
        sheet_title = (sheet.title or "새 업무").strip()
        # 업무 연결은 달력에서 그림으로 표시하므로 제목·내용에 [문서] 를 붙이지 않는다
        from taskcalendar.qt_main_window import strip_link_prefix

        reg_title = strip_link_prefix(sheet_title) or "새 업무"
        saved = self.main_window.register_schedule_from_work(
            title=reg_title,
            description=reg_title,
            work_id=sheet.db_id,
            work_type="work",
        )
        if saved:
            self.show_floating_toast(f"'{sheet.title}' 일정이 캘린더에 등록되었습니다.")
            self._refresh_work_schedules_list(sheet)

    def _register_category_to_calendar(self, cat_name: str, cat_id: int | None) -> None:
        """업무 분류(폴더)를 캘린더 일정으로 등록"""
        if not self.main_window:
            QMessageBox.warning(self, "오류", "메인 캘린더 창을 찾을 수 없습니다.")
            return
        cat_clean = cat_name.strip()
        from taskcalendar.qt_main_window import strip_link_prefix

        reg_title = strip_link_prefix(cat_clean) or cat_clean
        saved = self.main_window.register_schedule_from_work(
            title=reg_title,
            description=reg_title,
            work_id=cat_id,
            work_type="folder",
        )
        if saved:
            self.show_floating_toast(f"'{cat_name}' 분류 일정이 캘린더에 등록되었습니다.")
            curr = self._get_current_sheet()
            if curr:
                self._refresh_work_schedules_list(curr)

    def select_work_item_or_category(self, item_id: int | None, item_type: str = "work", title: str = "") -> None:
        """캘린더에서 링크 클릭 시 해당 업무 또는 폴더를 열고 트리를 선택"""
        if item_type in ("work", "item"):
            target_sheet = None
            if item_id:
                for s in self._all_sheets:
                    if s.db_id == item_id:
                        target_sheet = s
                        break
            if not target_sheet and title:
                clean_title = title.replace("[문서]", "").replace("[업무]", "").strip()
                for s in self._all_sheets:
                    if s.title.strip() == clean_title or clean_title in s.title:
                        target_sheet = s
                        break
            if target_sheet:
                self.open_sheet(target_sheet)
                self._select_sheet_in_tree(target_sheet)
        elif item_type in ("folder", "category"):
            if item_id:
                self._select_category_in_tree(item_id)

    def _select_sheet_in_tree(self, sheet: WorkSheetData) -> None:
        """트리에서 sheet 항목을 찾아 부모 펼치고 선택"""
        def find_item(parent_item: QTreeWidgetItem | None) -> QTreeWidgetItem | None:
            count = parent_item.childCount() if parent_item else self.category_tree.topLevelItemCount()
            for i in range(count):
                child = parent_item.child(i) if parent_item else self.category_tree.topLevelItem(i)
                data = child.data(0, Qt.UserRole)
                if data == sheet or (isinstance(data, WorkSheetData) and data.db_id == sheet.db_id):
                    return child
                res = find_item(child)
                if res:
                    return res
            return None

        found = find_item(None)
        if found:
            p = found.parent()
            while p:
                p.setExpanded(True)
                p = p.parent()
            self.category_tree.setCurrentItem(found)
            self.category_tree.scrollToItem(found)

    def _select_category_in_tree(self, cat_id: int) -> None:
        """트리에서 cat_id 폴더 항목을 찾아 부모 펼치고 선택"""
        def find_item(parent_item: QTreeWidgetItem | None) -> QTreeWidgetItem | None:
            count = parent_item.childCount() if parent_item else self.category_tree.topLevelItemCount()
            for i in range(count):
                child = parent_item.child(i) if parent_item else self.category_tree.topLevelItem(i)
                if child.data(0, Qt.UserRole + 1) == cat_id:
                    return child
                res = find_item(child)
                if res:
                    return res
            return None

        found = find_item(None)
        if found:
            p = found.parent()
            while p:
                p.setExpanded(True)
                p = p.parent()
            found.setExpanded(True)
            self.category_tree.setCurrentItem(found)
            self.category_tree.scrollToItem(found)

    def _on_add_sub_category(self, parent_id: int | None, parent_name: str) -> None:
        """하위 폴더(분류) 생성"""
        sub_name, ok = get_input_text(self, "하위 분류(폴더) 추가", f"[{parent_name}] 하위 분류 명칭을 입력하세요:")
        if ok and sub_name.strip():
            c = sub_name.strip()
            if self.repository:
                self.repository.add_work_category(c, sort_order=100, parent_id=parent_id, tab_id=self._active_category_tab_id)
            try:
                parent_path = self._cat_path(parent_name, parent_id)
                new_path = f"{parent_path}/{c}" if parent_path else c
                work_files.category_dir(str(self._active_category_tab_id), new_path).mkdir(parents=True, exist_ok=True)
            except Exception:
                pass
            self._load_categories_from_db()
            self._refresh_category_combos()
            self._refresh_category_tree()

    def _on_add_sheet_in_category(self, cat_name: str, cat_id: int | None = None) -> None:
        """지정된 분류(폴더) 내에 모달창으로 제목을 입력받아 새 업무 생성 및 탭 오픈"""
        self._save_current_sheet_data()
        default_title = f"신규 단위업무 {len(self._all_sheets) + 1}"
        title, ok = get_input_text(
            self,
            "새 업무 생성",
            f"업무 분류: [{cat_name}]\n생성할 업무 제목을 입력하세요:",
            QLineEdit.Normal,
            default_title,
        )
        new_title = title.strip()
        # 중복 방지: 동일 폴더(분류) 내에 동일한 업무명이 이미 존재하는지 검사
        existing_sheet = next(
            (s for s in self._all_sheets if s.title.strip() == new_title and (
                (cat_id is not None and s.category_id == cat_id) or s.category == cat_name
            )),
            None
        )
        if existing_sheet:
            self.show_floating_toast(f"[{cat_name}] 폴더에 이미 동일한 업무명이 존재합니다.")
            return

        hwpx_blob = work_files.build_empty_hwpx(new_title)
        db_id = None
        if self.repository:
            db_id = self.repository.upsert_work_item(
                work_id=None,
                title=new_title,
                category_name=cat_name,
                category_id=cat_id,
                cycle="수시",
                content_text="",
                hwpx_blob=None,
                sort_order=len(self._all_sheets) + 1,
            )
        new_sheet = WorkSheetData(
            db_id=db_id,
            sheet_id=f"sheet_{db_id or (len(self._all_sheets) + 1)}",
            title=new_title,
            category=cat_name,
            category_id=cat_id,
            cycle="수시",
            content_text=new_title,
            hwpx_blob=hwpx_blob,
        )
        self._all_sheets.append(new_sheet)
        self._persist_sheet_file(new_sheet)
        self._refresh_category_tree()
        self.open_sheet(new_sheet)

    def _on_rename_category(self, old_cat: str) -> None:
        """폴더(분류) 이름 변경"""
        new_cat, ok = get_input_text(self, "폴더(분류) 이름 변경", "새 분류 명칭:", text=old_cat)
        if ok and new_cat.strip() and new_cat.strip() != old_cat:
            c = new_cat.strip()
            # 같은 분류에 속한 업무가 여러 개일 수 있어 저장은 한 번으로 묶는다.
            deferred = self.repository.deferred() if self.repository else contextlib.nullcontext()
            with deferred:
                # DB 상의 카테고리 이름 갱신
                if self.repository:
                    for row in self._category_rows:
                        if row["name"] == old_cat:
                            self.repository.update_work_category(row["id"], c)
                            break

                for s in self._all_sheets:
                    if s.category == old_cat:
                        s.category = c
                        if self.repository and s.db_id:
                            self.repository.upsert_work_item(
                                work_id=s.db_id,
                                title=s.title,
                                category_name=c,
                                category_id=s.category_id,
                                cycle=s.cycle,
                                assignee=s.assignee,
                                deadline=s.deadline,
                                content_text=s.content_text,
                                content_html=s.content_html,
                                hwpx_blob=s.hwpx_blob,
                            )
            # 디스크 폴더도 함께 이동 (본문 폴더 + 첨부 폴더)
            try:
                grp = self._group_no(old_cat)
                old_path = self._cat_path(old_cat)
                new_path = "/".join((old_path.split("/")[:-1] if old_path else []) + [c])
                m1 = work_files.move_dir(work_files.category_dir(grp, old_path), work_files.category_dir(grp, new_path))
                m2 = work_files.move_dir(work_files.attach_base(grp, old_path), work_files.attach_base(grp, new_path))
                if self.repository:
                    for m in (m1, m2):
                        if m:
                            self.repository.update_attachment_paths_under(str(m[0]), str(m[1]))
            except Exception as e:
                logger.warning("category rename move failed: %s", e)
            self._load_categories_from_db()
            self._refresh_category_combos()
            self._refresh_category_tree()

    def _on_delete_category(self, cat_name: str) -> None:
        """폴더(분류) 및 하위 폴더/문서 전체 삭제"""
        cat_id = None
        for row in self._category_rows:
            if row["name"] == cat_name:
                cat_id = row["id"]
                break
        if cat_id is None:
            return

        # 삭제 대상 폴더와 모든 하위 폴더 id 수집
        target_ids = {cat_id}
        changed = True
        while changed:
            changed = False
            for row in self._category_rows:
                if row.get("parent_id") in target_ids and row["id"] not in target_ids:
                    target_ids.add(row["id"])
                    changed = True

        to_del = [
            s
            for s in self._all_sheets
            if s.category_id in target_ids or (s.category_id is None and s.category == cat_name)
        ]
        sub_count = len(target_ids) - 1
        msg = f"'{cat_name}' 업무분류(폴더)를 삭제하시겠습니까?\n\n"
        if sub_count > 0:
            msg += f"• 포함된 하위 폴더: {sub_count}개\n"
        if to_del:
            msg += f"• 포함된 업무 문서: {len(to_del)}개\n"
        msg += "\n※ 해당 분류에 속한 모든 업무 문서의 본문 파일 및 첨부파일·폴더가 디스크(컴퓨터)와 DB에서 완전히 함께 영구 삭제됩니다."
        res = QMessageBox.question(self, "분류 및 첨부파일 영구 삭제", msg, QMessageBox.Yes | QMessageBox.No)
        if res != QMessageBox.Yes:
            return

        total_steps = len(to_del) + 1
        progress = None
        if len(to_del) > 0 or sub_count > 0:
            progress = make_work_progress_dialog(
                self,
                "업무 분류 삭제",
                f"분류 '{cat_name}' 삭제 준비 중...",
                total_steps,
            )

        # 삭제 대상 카테고리 정보(id, name, path, tab) 미리 수집
        cats_to_remove = [row for row in self._category_rows if row["id"] in target_ids]

        try:
            # 1. 하위 문서들의 물리 파일 및 DB 레코드 삭제
            for idx, s in enumerate(to_del):
                if progress:
                    progress.setValue(idx + 1)
                    progress.setLabelText(f"하위 문서 및 첨부파일 삭제 중... ({idx+1}/{len(to_del)})\n{s.title}")
                    QApplication.processEvents()

                try:
                    grp = self._group_no(s.category, s.category_id)
                    catp = self._cat_path(s.category, s.category_id)
                    work_files.delete_sheet_file(grp, catp, s.title)
                    for g in ("1", "2", "3", "4", "5"):
                        work_files.delete_sheet_file(g, catp, s.title)
                except Exception as e:
                    logger.warning(f"Failed to delete sheet file {s.title}: {e}")

                if self.repository and s.db_id:
                    self.repository.delete_work_item(s.db_id)
                if s in self._all_sheets:
                    self._all_sheets.remove(s)
                if s in self._open_sheets:
                    o_idx = self._open_sheets.index(s)
                    self._open_sheets.pop(o_idx)
                    self.sheet_tab_bar.blockSignals(True)
                    self.sheet_tab_bar.removeTab(o_idx)
                    self.sheet_tab_bar.blockSignals(False)

            # 2. 물리적 카테고리 디렉토리(work/ 및 work/attach/) 삭제
            for c_info in cats_to_remove:
                try:
                    c_name = c_info.get("name", "")
                    c_id = c_info.get("id")
                    grp = str(c_info.get("tab_id", 1) or self._group_no(c_name, c_id))
                    catp = self._cat_path(c_name, c_id)
                    work_files.delete_category_dir(grp, catp)
                    for g in ("1", "2", "3", "4", "5"):
                        work_files.delete_category_dir(g, catp)
                except Exception as e:
                    logger.warning(f"Failed to delete category dir {c_info.get('name')}: {e}")

            # 3. DB 카테고리 삭제
            if self.repository:
                self.repository.delete_work_category(cat_id)
        finally:
            if progress:
                progress.setValue(total_steps)
                progress.close()
        if self._open_sheets:
            new_idx = max(0, min(self._active_sheet_index, len(self._open_sheets) - 1))
            self.sheet_tab_bar.blockSignals(True)
            self.sheet_tab_bar.setCurrentIndex(new_idx)
            self.sheet_tab_bar.blockSignals(False)
            self._active_sheet_index = new_idx
            self._load_sheet_to_editor(new_idx)
        else:
            self._active_sheet_index = -1
            self._clear_editor_view()
        self._load_categories_from_db()
        self._refresh_category_combos()
        self._refresh_category_tree()

    def _on_tree_order_changed(self) -> None:
        """트리 항목 드래그 앤 드롭 정렬 변경 시 DB 및 메모리 동기화 (계층형 폴더 및 문서 이동/순서변경)"""
        self._suppress_fs_watcher = True
        try:
            new_all_sheets = []
            seen_sheets = set()
            seen_ids = set()
            duplicates_to_remove = []
            doc_sort_order = 0

            # 변경 전 기존 카테고리 정보 및 물리 디렉토리 경로 맵 구성
            old_cat_paths: dict[int, tuple[str, str]] = {}
            for c in self._category_rows:
                cid = c.get("id")
                cname = c.get("name")
                grp = str(c.get("tab_id") or 1)
                old_cat_paths[cid] = (grp, self._cat_path(cname, cid))

            def traverse_folder(folder_item, parent_id: int | None, cat_sort: int, parent_cat_path: str = ""):
                nonlocal doc_sort_order
                cat_name = folder_item.data(0, Qt.UserRole + 2) or folder_item.text(0).replace("📁 ", "").replace("📂 ", "").strip()
                cat_id = folder_item.data(0, Qt.UserRole + 1)
                new_grp = str(getattr(self, "_active_category_tab_id", 1) or 1)
                cur_cat_path = f"{parent_cat_path}/{cat_name}" if parent_cat_path else cat_name

                if self.repository:
                    if cat_id:
                        self.repository.update_work_category_parent(cat_id, parent_id, cat_sort)
                    else:
                        cat_id = self.repository.add_work_category(cat_name, cat_sort, parent_id, tab_id=int(new_grp))
                        folder_item.setData(0, Qt.UserRole + 1, cat_id)

                # 1. 업무 분류(폴더) 자체가 다른 부모/위치로 이동된 경우 디스크 상의 폴더 실제 이동
                if cat_id in old_cat_paths:
                    old_grp, old_path = old_cat_paths[cat_id]
                    if old_grp != new_grp or old_path != cur_cat_path:
                        old_dir = work_files.category_dir(old_grp, old_path)
                        new_dir = work_files.category_dir(new_grp, cur_cat_path)
                        if old_dir.is_dir() and old_dir.resolve() != new_dir.resolve():
                            m1 = work_files.move_dir(old_dir, new_dir)
                            old_att = work_files.attach_base(old_grp, old_path)
                            new_att = work_files.attach_base(new_grp, cur_cat_path)
                            m2 = work_files.move_dir(old_att, new_att)
                            if self.repository:
                                for m in (m1, m2):
                                    if m:
                                        self.repository.update_attachment_paths_under(str(m[0]), str(m[1]))
                            try:
                                grp_work_root = work_files.work_root() / work_files.sanitize_component(str(old_grp), "1")
                                work_files.prune_empty_parent_dirs(old_dir.parent, grp_work_root)
                            except Exception:
                                pass

                sub_order = 0
                for k in range(folder_item.childCount()):
                    child = folder_item.child(k)
                    sheet = child.data(0, Qt.UserRole)
                    if isinstance(sheet, WorkSheetData):
                        key = id(sheet)
                        db_key = sheet.db_id if sheet.db_id else sheet.sheet_id
                        if key in seen_sheets or (db_key and db_key in seen_ids):
                            duplicates_to_remove.append((folder_item, child))
                            continue
                        seen_sheets.add(key)
                        if db_key:
                            seen_ids.add(db_key)

                        old_category = sheet.category
                        old_cat_id = getattr(sheet, "category_id", None)
                        sheet.category = cat_name
                        sheet.category_id = cat_id

                        # 2. 문서가 다른 분류로 이동된 경우 디스크 파일 및 첨부파일 실제 이동
                        old_sheet_grp = None
                        old_sheet_path = None
                        if old_cat_id and old_cat_id in old_cat_paths:
                            old_sheet_grp, old_sheet_path = old_cat_paths[old_cat_id]
                        elif old_category:
                            old_sheet_grp = self._group_no(old_category, old_cat_id)
                            old_sheet_path = self._cat_path(old_category, old_cat_id)

                        if old_cat_id != cat_id and old_sheet_path and (old_sheet_path != cur_cat_path or old_sheet_grp != new_grp):
                            try:
                                moves = work_files.move_sheet_files(
                                    old_sheet_grp, old_sheet_path,
                                    new_grp, cur_cat_path,
                                    sheet.title,
                                )
                                if self.repository:
                                    for m in moves:
                                        self.repository.update_attachment_paths_under(str(m[0]), str(m[1]))
                            except Exception as e:
                                logger.warning("sheet category move failed: %s", e)

                        new_all_sheets.append(sheet)
                        doc_sort_order += 1
                        if self.repository and sheet.db_id:
                            self.repository.upsert_work_item(
                                work_id=sheet.db_id,
                                title=sheet.title,
                                category_name=cat_name,
                                category_id=cat_id,
                                cycle=sheet.cycle,
                                assignee=sheet.assignee,
                                deadline=sheet.deadline,
                                content_text=sheet.content_text,
                                content_html=sheet.content_html,
                                hwpx_blob=sheet.hwpx_blob,
                                sort_order=doc_sort_order,
                            )
                    else:
                        sub_order += 1
                        traverse_folder(child, cat_id, sub_order, cur_cat_path)

            deferred = self.repository.deferred() if self.repository else contextlib.nullcontext()
            with deferred:
                for i in range(self.category_tree.topLevelItemCount()):
                    top = self.category_tree.topLevelItem(i)
                    sheet = top.data(0, Qt.UserRole)
                    if not isinstance(sheet, WorkSheetData):
                        traverse_folder(top, None, i + 1, "")

            for p_item, c_item in duplicates_to_remove:
                p_item.removeChild(c_item)

            self._all_sheets = new_all_sheets
            self._load_categories_from_db()
            self._refresh_category_combos()

            if 0 <= self._active_sheet_index < len(self._open_sheets):
                active_sheet = self._open_sheets[self._active_sheet_index]
                idx = self.meta_cat_combo.findText(active_sheet.category)
                if idx >= 0:
                    self.meta_cat_combo.blockSignals(True)
                    self.meta_cat_combo.setCurrentIndex(idx)
                    self.meta_cat_combo.blockSignals(False)
        finally:
            self._suppress_fs_watcher = False
            self._refresh_category_tree()

    def _on_add_category(self) -> None:
        cat_name, ok = get_input_text(self, "새 업무 분류 추가", "분류 명칭을 입력하세요 (예: 4. 대민 행정 서비스):")
        if ok and cat_name.strip():
            c = cat_name.strip()
            if self.repository:
                self.repository.add_work_category(c, len(self._categories) + 1, tab_id=self._active_category_tab_id)
            try:
                work_files.category_dir(str(self._active_category_tab_id), c).mkdir(parents=True, exist_ok=True)
            except Exception:
                pass
            self._load_categories_from_db()
            self._refresh_category_combos()
            self._refresh_category_tree()

    def _attach_base_for(self, sheet: "WorkSheetData") -> Path:
        grp = self._group_no(sheet.category, sheet.category_id)
        return work_files.attach_dir(grp, self._cat_path(sheet.category, sheet.category_id), sheet.title or "무제 업무")

    def _sync_attachments_from_disk(self, sheet: "WorkSheetData") -> None:
        """첨부 폴더를 스캔해 목록을 만들고 DB 행을 자동 보정(폴더가 진실)."""
        if not sheet:
            return
        try:
            base = self._attach_base_for(sheet)
        except Exception:
            base = None
        items = work_files.scan_attach_tree(base) if base else []
        if self.repository and sheet.db_id:
            try:
                rows = self.repository.list_work_attachments(sheet.db_id)
            except Exception:
                rows = []
            disk_paths = {it["path"] for it in items if it["type"] == "file"}
            row_by_path = {str(r.get("file_path")): r for r in rows}
            for r in rows:  # 없어진 파일 행 제거(파일은 디스크에서 사라졌으므로 유지 안 함)
                if r.get("file_path") and str(r["file_path"]) not in disk_paths:
                    try:
                        self.repository.delete_work_attachment(int(r["id"]), delete_file=False)
                    except Exception:
                        pass
            for it in items:  # 새 파일 행 추가 + id 부여
                if it["type"] != "file":
                    continue
                r = row_by_path.get(it["path"])
                if r:
                    it["id"] = r.get("id")
                    it["size"] = r.get("file_size") or it["size"]
                else:
                    try:
                        it["id"] = self.repository.add_work_attachment(
                            work_id=sheet.db_id, file_name=it["name"], file_path=it["path"],
                            file_size=it["size"], file_type=it["file_type"], folder_path=it["folder_path"],
                        )
                    except Exception:
                        it["id"] = None
        sheet.attachments = items
        self._refresh_attachments_list(items)
        self._attach_watch_set(base)

    def _attach_watch_set(self, base: Path | None) -> None:
        """첨부 폴더(하위 포함)를 감시해 변경 시 바로 반영."""
        try:
            from PySide6.QtCore import QFileSystemWatcher

            w = getattr(self, "_attach_watcher", None)
            if w is None:
                w = QFileSystemWatcher(self)
                w.directoryChanged.connect(self._on_attach_dir_changed)
                w.fileChanged.connect(self._on_attach_dir_changed)
                self._attach_watcher = w
            want: set = set()
            if base is not None and base.is_dir():
                want.add(str(base))
                for d in base.rglob("*"):
                    if d.is_dir():
                        want.add(str(d))
            for p in w.directories():
                if str(p) not in want:
                    w.removePath(str(p))
            for p in sorted(want):
                if p not in w.directories():
                    w.addPath(p)
        except Exception as e:
            logger.warning("attach watch failed: %s", e)

    def _on_attach_dir_changed(self, _path: str = "") -> None:
        try:
            t = getattr(self, "_attach_debounce", None)
            if t is None:
                t = QTimer(self)
                t.setSingleShot(True)
                t.timeout.connect(self._on_attach_debounce_fire)
                self._attach_debounce = t
            t.start(400)
        except Exception:
            pass

    def _on_attach_debounce_fire(self) -> None:
        try:
            sheet = self._get_current_sheet()
            if sheet:
                self._sync_attachments_from_disk(sheet)
        except Exception:
            pass

    def _refresh_attachments_list(self, files: list[dict] | None = None) -> None:
        """우측 첨부파일 트리 재구성 (폴더 트리 계층 구조 및 파일 목록)"""
        if files is None:
            if 0 <= self._active_sheet_index < len(self._open_sheets):
                files = self._open_sheets[self._active_sheet_index].attachments
            else:
                files = []

        self.file_list.blockSignals(True)
        self.file_list.clear()

        # 폴더 맵 (folder_path -> QTreeWidgetItem)
        folder_items: dict[str, QTreeWidgetItem] = {}

        # 1. 모든 항목의 folder_path 분석하여 계층형 폴더 노드 미리 생성
        all_folder_paths: set[str] = set()
        for f in files:
            fp = (f.get("folder_path") or "").strip().replace("\\", "/").strip("/")
            if fp:
                parts = fp.split("/")
                cur = ""
                for p in parts:
                    cur = f"{cur}/{p}" if cur else p
                    all_folder_paths.add(cur)
            if f.get("file_type") == "folder" or f.get("type") == "folder":
                fname = f.get("name", "").strip()
                if fname:
                    combined = f"{fp}/{fname}".strip("/") if fp else fname
                    all_folder_paths.add(combined)

        sorted_folder_paths = sorted(all_folder_paths, key=lambda x: (x.count("/"), x))
        for fp in sorted_folder_paths:
            parts = fp.split("/")
            name = parts[-1]
            parent_fp = "/".join(parts[:-1]) if len(parts) > 1 else ""
            # 기본적으로 모든 폴더는 열린 상태(📂), 사용자가 명시적으로 접은 폴더만 닫힘(📁)
            is_expanded = fp not in self._collapsed_attachment_folders
            icon = "📂" if is_expanded else "📁"
            f_item = QTreeWidgetItem([f"{icon} {name}"])
            f_item.setData(0, Qt.UserRole, {"type": "folder", "name": name, "folder_path": fp})
            f_item.setToolTip(0, fp)
            font = f_item.font(0)
            font.setBold(True)
            f_item.setFont(0, font)
            folder_items[fp] = f_item

            if parent_fp and parent_fp in folder_items:
                folder_items[parent_fp].addChild(f_item)
            else:
                self.file_list.addTopLevelItem(f_item)

        # 2. 파일 항목 배치
        file_count = 0
        for f in files:
            if f.get("file_type") == "folder" or f.get("type") == "folder":
                continue
            file_count += 1
            name = f.get("name", "첨부파일")
            size = f.get("size", "")
            icon = get_file_extension_icon(name)
            item_text = f"{icon} {name}  ({size})" if size else f"{icon} {name}"
            file_item = QTreeWidgetItem([item_text])
            f_dict = dict(f)
            f_dict["type"] = "file"
            file_item.setData(0, Qt.UserRole, f_dict)
            file_item.setToolTip(0, name)

            fp = (f.get("folder_path") or "").strip().replace("\\", "/").strip("/")
            if fp and fp in folder_items:
                folder_items[fp].addChild(file_item)
            else:
                self.file_list.addTopLevelItem(file_item)

        # 3. 폴더 기본 펼침 상태 적용 (명시적으로 접은 폴더만 닫힘)
        for fp, f_item in folder_items.items():
            if fp in self._collapsed_attachment_folders:
                f_item.setExpanded(False)
            else:
                f_item.setExpanded(True)

        self.file_list.blockSignals(False)
        self.right_title.setText(f"📎 첨부파일 ({file_count})")

    def _get_current_sheet(self) -> WorkSheetData | None:
        """현재 열려있는 활성 시트 반환"""
        if hasattr(self, "_open_sheets") and hasattr(self, "_active_sheet_index"):
            if 0 <= self._active_sheet_index < len(self._open_sheets):
                return self._open_sheets[self._active_sheet_index]
        return None

    def _related_list_qss(self) -> str:
        """관련 일정·문서·북마크 목록: 테두리 없는 흰 바탕, 줄 모양은 RelatedRowDelegate 가 그림."""
        panel = self.palette.get("panel", "#FFFFFF")
        text = self.palette.get("text", "#1F2328")
        return f"""
            QListWidget {{
                border: none;
                background-color: {panel};
                color: {text};
                font-size: 12px;
                padding: 4px 0px;
                outline: none;
            }}
            QListWidget::item {{ border: none; }}
            QListWidget::item:selected {{ background: transparent; border: none; outline: none; }}
            {self._tooltip_css()}
        """

    def _related_add_btn_style(self) -> str:
        """관련 탭 오른쪽 [+ 일정]/[+ 문서]/[안내]: 탭과 같은 둥근 26px, [저장]과 같은 초록."""
        accent = self.palette.get("accent", "#2563EB")
        btn_text = self.palette.get("button_text", "#FFFFFF")
        return f"""
            QPushButton {{
                background-color: {accent};
                color: {btn_text};
                border: 1px solid {accent};
                border-radius: 13px;
                padding: 0px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton:hover {{ background-color: {_shade(accent, -0.1)}; border-color: {_shade(accent, -0.1)}; }}
        """

    def _update_related_tab_style(self) -> None:
        """관련 일정/관련 문서 탭 버튼의 활성/비활성 스타일 및 텍스트 갱신"""
        panel = self.palette.get("panel", "#FFFFFF")
        panel_alt = self.palette.get("panel_alt", "#F1F5F9")
        line = self.palette.get("line", "#CBD5E0")
        accent = self.palette.get("accent", "#2563EB")
        accent_soft = self.palette.get("accent_soft", "#EFF6FF")
        text = self.palette.get("text", "#1F2328")
        muted = self.palette.get("muted", "#64748B")

        # 맨 위 [캘린더|메모|문서|업무] 탭과 같은 밑줄 탭. 아래 긴 선은 relatedTabBar 의 테두리.
        if hasattr(self, "related_tab_bar"):
            self.related_tab_bar.setStyleSheet(
                f"QFrame#relatedTabBar {{ background: transparent; border: none; border-bottom: 1px solid {line}; }}"
            )
        active_style = f"""
            QPushButton {{
                background: transparent;
                color: {accent};
                font-weight: 600;
                font-size: 13px;
                border: none;
                border-bottom: 2px solid {accent};
                border-radius: 0px;
                padding: 0px 8px;
            }}
        """
        inactive_style = f"""
            QPushButton {{
                background: transparent;
                color: {muted};
                font-weight: normal;
                font-size: 13px;
                border: none;
                border-bottom: 2px solid transparent;
                border-radius: 0px;
                padding: 0px 8px;
            }}
            QPushButton:hover {{ color: {text}; }}
        """

        if hasattr(self, "btn_add_related"):
            self.btn_add_related.setStyleSheet(self._related_add_btn_style())
        if hasattr(self, "btn_tab_related_bookmark"):
            self.btn_tab_related_bookmark.setStyleSheet(active_style if self._active_related_tab == 2 else inactive_style)

        if self._active_related_tab == 0:
            self.btn_tab_related_sched.setStyleSheet(active_style)
            self.btn_tab_related_doc.setStyleSheet(inactive_style)
            self.btn_add_related.setVisible(True)
            self.btn_add_related.setText("+ 일정")
            self.btn_add_related.setToolTip("현재 업무와 연결된 캘린더 일정 등록")
            self.btn_goto_related.setText("이동")
            self.btn_goto_related.setToolTip("선택한 일정 날짜의 캘린더로 이동")
            self.btn_edit_related.setVisible(True)
            self.btn_edit_related.setText("수정")
            self.btn_edit_related.setToolTip("선택한 일정 수정")
            self.btn_delete_related.setText("삭제")
            self.btn_delete_related.setToolTip("선택한 일정 삭제")
            self.btn_delete_related.setStyleSheet(self._danger_btn_style())
        elif self._active_related_tab == 1:
            self.btn_tab_related_sched.setStyleSheet(inactive_style)
            self.btn_tab_related_doc.setStyleSheet(active_style)
            self.btn_add_related.setVisible(True)
            self.btn_add_related.setText("+ 문서")
            self.btn_add_related.setToolTip("현재 업무와 연결할 관련 문서(업무) 추가")
            self.btn_goto_related.setText("이동")
            self.btn_goto_related.setToolTip("선택한 문서를 문서 관리 대시보드에서 열기")
            self.btn_edit_related.setVisible(True)
            self.btn_edit_related.setText("수정")
            self.btn_edit_related.setToolTip("선택한 문서 내용/정보 수정")
            self.btn_delete_related.setText("연결 해제")
            self.btn_delete_related.setToolTip("현재 업무와 해당 문서의 연결 해제")
            self.btn_delete_related.setStyleSheet(self._sub_btn_style())
        else:
            self.btn_tab_related_sched.setStyleSheet(inactive_style)
            self.btn_tab_related_doc.setStyleSheet(inactive_style)
            self.btn_add_related.setVisible(True)
            self.btn_add_related.setText("안내")
            self.btn_add_related.setToolTip("본문에서 문구를 드래그한 뒤 우클릭 → [🔖 하이라이트(북마크) 등록]을 선택하세요.")
            self.btn_goto_related.setText("위치로 이동")
            self.btn_goto_related.setToolTip("선택한 하이라이트 북마크 문구 위치로 에디터 커서 이동")
            self.btn_edit_related.setVisible(False)
            self.btn_delete_related.setText("북마크 삭제")
            self.btn_delete_related.setToolTip("선택한 북마크를 목록에서 제거")
            self.btn_delete_related.setStyleSheet(self._danger_btn_style())

    def _set_related_tab(self, tab_index: int) -> None:
        """우측 하단 관련 항목 탭 전환 (0: 일정, 1: 문서, 2: 북마크)"""
        self._active_related_tab = tab_index
        self.related_stack.setCurrentIndex(tab_index)
        self._update_related_tab_style()

    def _refresh_work_schedules_list(self, sheet: WorkSheetData | None = None) -> None:
        """현재 시트와 연결된 캘린더 일정 및 문서 목록을 갱신하여 1줄씩 표시"""
        if not hasattr(self, "work_schedule_list") or not self.work_schedule_list:
            return
        # 목록을 다시 그리기 전에 사용자가 선택한 일정(엔트리 + 발생일)을 기억한다.
        # 캘린더 refresh()가 이 메서드를 다시 호출하므로, 여기서 무조건 오늘 기준으로
        # 재선택하면 사용자가 클릭한 일정이 즉시 풀려버린다.
        prev_item = self.work_schedule_list.currentItem()
        prev_entry_id = prev_item.data(Qt.UserRole) if prev_item else None
        prev_day = prev_item.data(Qt.UserRole + 2) if prev_item else None
        self.work_schedule_list.clear()
        if sheet is None:
            sheet = self._get_current_sheet()

        # 관련 문서 목록 및 북마크 목록도 함께 갱신
        self._refresh_work_documents_list(sheet)
        self._refresh_work_bookmarks_list(sheet)

        if not sheet or not self.repository:
            if hasattr(self, "btn_tab_related_sched"):
                self.btn_tab_related_sched.setText("일정 0")
            return

        entries = self.repository.list_entries_for_work(work_id=sheet.db_id, work_title=sheet.title)
        if hasattr(self, "btn_tab_related_sched"):
            self.btn_tab_related_sched.setText(f"일정 {len(entries)}")

        if not entries:
            empty_item = QListWidgetItem("(등록된 일정 없음)")
            empty_item.setFlags(Qt.ItemFlag.NoItemFlags)
            empty_item.setForeground(QColor(self.palette.get("muted", "#94A3B8")))
            self.work_schedule_list.addItem(empty_item)
            return

        weekdays = ["월", "화", "수", "목", "금", "토", "일"]
        # 기간 일정을 일단위(1일 1줄)로 전개 (반복 일정은 _occurs_on으로 실제 발생일만 전개)
        schedule_rows: list[tuple[date, CalendarEntry]] = []
        for entry in entries:
            s_d = entry.start_date or entry.day or date.today()
            e_d = entry.end_date or entry.day or s_d
            if s_d > e_d:
                s_d, e_d = e_d, s_d

            # 1) 반복 일정: 반복 규칙에 부합하는 실제 발생 일자만 추가
            if entry.recurrence_enabled and entry.recurrence_type != RecurrenceType.NONE:
                max_end = s_d + timedelta(days=366)
                actual_end = min(e_d, max_end) if entry.end_date else max_end
                cur = s_d
                while cur <= actual_end:
                    if hasattr(self.repository, "_occurs_on") and self.repository._occurs_on(entry, cur):
                        schedule_rows.append((cur, entry))
                    cur += timedelta(days=1)
            # 2) 일반 일정(단일일 또는 연속 기간 일정):
            else:
                cur = s_d
                while cur <= e_d:
                    schedule_rows.append((cur, entry))
                    cur += timedelta(days=1)

        # 날짜순, 시작시간순, ID순 정렬
        schedule_rows.sort(key=lambda x: (x[0], x[1].start_time or "00:00", x[1].entry_id or 0))

        if hasattr(self, "btn_tab_related_sched"):
            self.btn_tab_related_sched.setText(f"일정 {len(schedule_rows)}")

        if not schedule_rows:
            empty_item = QListWidgetItem("(등록된 일정 없음)")
            empty_item.setFlags(Qt.ItemFlag.NoItemFlags)
            empty_item.setForeground(QColor(self.palette.get("muted", "#94A3B8")))
            self.work_schedule_list.addItem(empty_item)
            return

        for cur_date, entry in schedule_rows:
            w = weekdays[cur_date.weekday()]
            date_txt = f"{cur_date.strftime('%m.%d')}({w})"
            time_txt = f" {entry.start_time}" if (not entry.all_day and entry.start_time) else ""
            display_title = entry.title or sheet.title or "일정"

            item = QListWidgetItem(display_title)
            item.setData(REL_LEAD_ROLE, f"{cur_date.strftime('%m.%d')} {w}")
            item.setData(REL_TAIL_ROLE, entry.start_time if (not entry.all_day and entry.start_time) else "")
            item.setData(Qt.UserRole, entry.entry_id)
            item.setData(Qt.UserRole + 1, entry)
            item.setData(Qt.UserRole + 2, cur_date)
            item.setToolTip(f"제목: {entry.title}\n일시: {date_txt}{time_txt}\n설명: {entry.description or '(없음)'}\n(더블클릭: 캘린더의 그 날짜로 이동 / 우클릭 메뉴)")
            self.work_schedule_list.addItem(item)

        # 사용자가 선택했던 일정이 있으면 그걸 되살리고, 그때만 스크롤한다.
        # (캘린더 refresh()가 목록을 다시 그려도 선택이 유지된다)
        if prev_entry_id is not None and prev_day is not None:
            for i in range(self.work_schedule_list.count()):
                it = self.work_schedule_list.item(i)
                if it.data(Qt.UserRole) == prev_entry_id and it.data(Qt.UserRole + 2) == prev_day:
                    self.work_schedule_list.scrollToItem(it, QAbstractItemView.ScrollHint.PositionAtTop)
                    self.work_schedule_list.setCurrentItem(it)
                    return
            # 선택했던 일정이 목록에 없음 = 다른 업무로 이동한 경우이므로
            # 아래 '오늘 기준' 기본 선택으로 넘어간다.

        # 오늘 날짜와 가장 가까운 일정으로 자동 스크롤
        today = date.today()
        target_item = None
        # 1) 오늘 이후(오늘 포함) 중 가장 빠른 일정 우선 선택
        for i in range(self.work_schedule_list.count()):
            it = self.work_schedule_list.item(i)
            c_date = it.data(Qt.UserRole + 2)
            if c_date and isinstance(c_date, date) and c_date >= today:
                target_item = it
                break

        # 2) 만약 모든 일정이 오늘보다 과거라면, 가장 최근 과거 일정(마지막 항목) 선택
        if not target_item and self.work_schedule_list.count() > 0:
            target_item = self.work_schedule_list.item(self.work_schedule_list.count() - 1)

        if target_item:
            self.work_schedule_list.scrollToItem(target_item, QAbstractItemView.ScrollHint.PositionAtTop)
            self.work_schedule_list.setCurrentItem(target_item)

    def _refresh_work_documents_list(self, sheet: WorkSheetData | None = None) -> None:
        """현재 시트와 연결된 문서(task) 목록 갱신"""
        if not hasattr(self, "work_doc_list") or not self.work_doc_list:
            return
        self.work_doc_list.clear()
        if sheet is None:
            sheet = self._get_current_sheet()
        if not sheet or not self.repository or not sheet.db_id:
            if hasattr(self, "btn_tab_related_doc"):
                self.btn_tab_related_doc.setText("문서 0")
            return

        tasks = self.repository.list_linked_entries_for_work(work_id=sheet.db_id, entry_type="task")
        if hasattr(self, "btn_tab_related_doc"):
            self.btn_tab_related_doc.setText(f"문서 {len(tasks)}")

        if not tasks:
            empty_item = QListWidgetItem("(연결된 문서 없음)")
            empty_item.setFlags(Qt.ItemFlag.NoItemFlags)
            empty_item.setForeground(QColor(self.palette.get("muted", "#94A3B8")))
            self.work_doc_list.addItem(empty_item)
            return

        weekdays = ["월", "화", "수", "목", "금", "토", "일"]
        today = date.today()
        for t in tasks:
            cat = t.memo_group or "일반"
            reg_d = t.day or t.start_date
            item = QListWidgetItem(t.title or "(제목 없음)")
            item.setData(REL_LEAD_ROLE, f"{reg_d.strftime('%m.%d')} {weekdays[reg_d.weekday()]}" if reg_d else "")
            reply_due = getattr(t, "reply_due", None)
            if reply_due:
                days = (reply_due - today).days
                dday = "0" if days == 0 else (f"-{days}" if days > 0 else f"+{-days}")
                if t.status == "완료":
                    level = "done"
                elif days < 0:
                    level = "over"
                elif days == 0:
                    level = "today"
                elif days <= 3:
                    level = "soon"
                else:
                    level = "normal"
                item.setData(REL_BADGE_ROLE, (f"회신 {dday}", level))
            else:
                item.setData(REL_TAIL_ROLE, t.assignee or "")
            item.setData(Qt.ItemDataRole.UserRole, t.entry_id)
            item.setData(Qt.ItemDataRole.UserRole + 1, t)
            item.setData(Qt.ItemDataRole.UserRole + 2, t.day or t.start_date)
            reply_line = f"\n회신기한: {reply_due}" if reply_due else ""
            tip = f"제목: {t.title}\n분류: {cat} · 상태: {t.status or '등록'}\n기안자: {t.assignee or '-'}\n등록일자: {reg_d or '-'}{reply_line}\n(더블클릭: 문서 탭에서 보기 / 우클릭 메뉴)"
            item.setToolTip(tip)
            self.work_doc_list.addItem(item)

        # 오늘 날짜와 가장 가까운 문서로 자동 스크롤 및 포커스
        today = date.today()
        target_doc_item = None
        min_diff = None

        for i in range(self.work_doc_list.count()):
            it = self.work_doc_list.item(i)
            doc_date = it.data(Qt.ItemDataRole.UserRole + 2)
            if doc_date and isinstance(doc_date, date):
                diff = abs((doc_date - today).days)
                if min_diff is None or diff < min_diff:
                    min_diff = diff
                    target_doc_item = it

        # 날짜 정보가 있는 항목이 없으면 맨 위 첫 번째 항목 선택
        if not target_doc_item and self.work_doc_list.count() > 0:
            target_doc_item = self.work_doc_list.item(0)

        if target_doc_item:
            self.work_doc_list.scrollToItem(target_doc_item, QAbstractItemView.ScrollHint.PositionAtTop)
            self.work_doc_list.setCurrentItem(target_doc_item)

    # ------------------------------------------------------------------
    # [기능 3] 하이라이트(북마크) 관리 및 본문 점프 이동
    # ------------------------------------------------------------------
    def _sheet_bookmark_key(self, sheet: WorkSheetData | None) -> str:
        if not sheet:
            return ""
        if sheet.db_id:
            return f"db_{sheet.db_id}"
        return f"sheet_{sheet.sheet_id}"

    def _load_sheet_bookmarks(self, sheet: WorkSheetData | None) -> list[str]:
        if not sheet:
            return []
        key = self._sheet_bookmark_key(sheet)
        if not key or not self.repository:
            return getattr(sheet, "_bookmarks", [])
        try:
            raw = self.repository.get_setting("work_sheet_bookmarks", "{}")
            data = json.loads(raw) if raw else {}
            if isinstance(data, dict):
                bms = data.get(key)
                if isinstance(bms, list):
                    return [str(x) for x in bms if str(x).strip()]
        except Exception:
            pass
        return getattr(sheet, "_bookmarks", [])

    def _save_sheet_bookmarks(self, sheet: WorkSheetData | None, bookmarks: list[str]) -> None:
        if not sheet:
            return
        clean = [str(x).strip() for x in bookmarks if str(x).strip()]
        setattr(sheet, "_bookmarks", clean)
        key = self._sheet_bookmark_key(sheet)
        if not key or not self.repository:
            return
        try:
            raw = self.repository.get_setting("work_sheet_bookmarks", "{}")
            data = json.loads(raw) if raw else {}
            if not isinstance(data, dict):
                data = {}
            data[key] = clean
            self.repository.set_setting("work_sheet_bookmarks", json.dumps(data, ensure_ascii=False))
        except Exception:
            pass

    def _refresh_work_bookmarks_list(self, sheet: WorkSheetData | None = None) -> None:
        """현재 시트에 등록된 하이라이트 북마크 목록 갱신 (아이콘 없음, 가로 스크롤 방지)"""
        if not hasattr(self, "work_bookmark_list") or not self.work_bookmark_list:
            return
        self.work_bookmark_list.clear()
        if sheet is None:
            sheet = self._get_current_sheet()
        if not sheet:
            if hasattr(self, "btn_tab_related_bookmark"):
                self.btn_tab_related_bookmark.setText("북마크 0")
            return

        bookmarks = self._load_sheet_bookmarks(sheet)
        if hasattr(self, "btn_tab_related_bookmark"):
            self.btn_tab_related_bookmark.setText(f"북마크 {len(bookmarks)}")

        if not bookmarks:
            empty_item = QListWidgetItem("(드래그 → 우클릭 → '하이라이트(북마크) 등록')")
            empty_item.setFlags(Qt.ItemFlag.NoItemFlags)
            empty_item.setForeground(QColor(self.palette.get("muted", "#94A3B8")))
            self.work_bookmark_list.addItem(empty_item)
            return

        for idx, snippet in enumerate(bookmarks, start=1):
            one_line = " ".join(snippet.splitlines()).strip()
            item = QListWidgetItem(one_line)
            item.setData(REL_LEAD_ROLE, f"{idx}")
            item.setData(Qt.ItemDataRole.UserRole, snippet)
            item.setToolTip(f"북마크 문구:\n{snippet}\n\n(클릭 시 에디터 해당 문구 위치로 바로 이동 / 우클릭 메뉴)")
            self.work_bookmark_list.addItem(item)

    def _on_editor_bookmark_added(self, snippet: str) -> None:
        """에디터에서 텍스트 드래그 후 우클릭 -> 하이라이트(북마크) 등록 시 호출"""
        clean = (snippet or "").strip()
        if not clean:
            return
        sheet = self._get_current_sheet()
        if not sheet:
            return
        bookmarks = self._load_sheet_bookmarks(sheet)
        if clean not in bookmarks:
            bookmarks.append(clean)
            self._save_sheet_bookmarks(sheet, bookmarks)
        self._refresh_work_bookmarks_list(sheet)
        self._set_related_tab(2)
        self.show_floating_toast("하이라이트 북마크가 등록되었습니다. (우측 하단 북마크 클릭 시 바로 이동)")

    def _on_bookmark_item_clicked(self, item: QListWidgetItem) -> None:
        if not item:
            return
        snippet = item.data(Qt.ItemDataRole.UserRole)
        if snippet and hasattr(self, "editor") and self.editor:
            self.editor.jump_to_bookmark_text(str(snippet))

    def _on_bookmark_item_double_clicked(self, item: QListWidgetItem) -> None:
        self._on_bookmark_item_clicked(item)

    def _on_delete_selected_bookmark(self) -> None:
        sheet = self._get_current_sheet()
        if not sheet or not hasattr(self, "work_bookmark_list"):
            return
        item = self.work_bookmark_list.currentItem()
        if not item:
            self.show_floating_toast("삭제할 북마크를 선택해 주세요.")
            return
        snippet = item.data(Qt.ItemDataRole.UserRole)
        if not snippet:
            return
        bookmarks = self._load_sheet_bookmarks(sheet)
        bookmarks = [b for b in bookmarks if b != snippet]
        self._save_sheet_bookmarks(sheet, bookmarks)
        self._refresh_work_bookmarks_list(sheet)
        self.show_floating_toast("북마크가 삭제되었습니다.")

    def _on_bookmark_context_menu(self, pos: QPoint) -> None:
        item = self.work_bookmark_list.itemAt(pos)
        if not item or not item.data(Qt.ItemDataRole.UserRole):
            return
        menu = QMenu(self)
        act_jump = menu.addAction("해당 본문 위치로 이동")
        act_del = menu.addAction("북마크 목록에서 삭제")
        chosen = menu.exec(self.work_bookmark_list.viewport().mapToGlobal(pos))
        if chosen == act_jump:
            self._on_bookmark_item_clicked(item)
        elif chosen == act_del:
            self.work_bookmark_list.setCurrentItem(item)
            self._on_delete_selected_bookmark()

    # ------------------------------------------------------------------
    # [기능 1] 개인정보 체크 및 변경/수정/유지/삭제 조치 (분류·업무 선택 지원)
    # ------------------------------------------------------------------
    def _run_personal_info_check(self) -> None:
        """등록된 분류 및 업무를 체크하여 개인정보를 검사하고 변경/수정/유지/삭제 조치"""
        current_sheet = self._get_current_sheet()

        def _open_pii_dialog(live_text: str = "", live_hwpx: bytes | None = None):
            from taskcalendar.work_smart_tools import (
                PersonalInfoCheckDialog,
                apply_replacements_to_hwpx_blob,
            )

            # 현재 열려있는 시트가 있으면 최신 에디터 내용을 먼저 동기화
            if current_sheet is not None:
                if live_text and live_text.strip():
                    current_sheet.content_text = live_text
                if live_hwpx:
                    current_sheet.hwpx_blob = live_hwpx

            all_sheets = list(getattr(self, "_all_sheets", []) or [])
            if current_sheet is not None and current_sheet not in all_sheets:
                all_sheets.insert(0, current_sheet)

            if not all_sheets:
                self.show_floating_toast("등록된 업무 문서가 없습니다.")
                return

            cat_records = list(getattr(self, "_category_records", []) or [])
            doc_text = (live_text or "").strip() or (getattr(current_sheet, "content_text", "") if current_sheet else "")

            def _on_pii_entry_open_requested(target_sheet: Any, target_text: str) -> None:
                if target_sheet is None or not hasattr(target_sheet, "db_id"):
                    return
                was_already_active = (self._get_current_sheet() is target_sheet)
                self.open_sheet(target_sheet)
                if target_text and hasattr(self, "editor") and self.editor:
                    delay_ms = 80 if was_already_active else 450
                    QTimer.singleShot(
                        delay_ms,
                        lambda q=target_text: self.editor.jump_to_bookmark_text(q),
                    )

            dlg = PersonalInfoCheckDialog(
                self,
                doc_text=doc_text,
                palette=self.palette,
                sheets=all_sheets,
                categories=cat_records,
                current_sheet=current_sheet,
                on_open_entry=_on_pii_entry_open_requested,
            )
            if dlg.exec() != QDialog.Accepted:
                return

            sheet_replacements_list = dlg.get_replacements_by_sheet()
            if not sheet_replacements_list:
                self.show_floating_toast("변경·수정하거나 삭제할 개인정보 항목이 없습니다.")
                return

            active_sheet_after_dlg = self._get_current_sheet()
            total_changed_items = 0
            modified_sheets_count = 0
            active_sheet_repls: list[tuple[str, str]] = []

            for target_sheet, repls in sheet_replacements_list:
                if not repls:
                    continue
                modified_sheets_count += 1
                total_changed_items += len(repls)

                # 1. 텍스트 및 HTML 치환
                cur_txt = getattr(target_sheet, "content_text", "") or ""
                cur_html = getattr(target_sheet, "content_html", "") or ""
                for orig, repl in repls:
                    if not orig or orig == repl:
                        continue
                    cur_txt = cur_txt.replace(orig, repl)
                    if cur_html:
                        cur_html = cur_html.replace(orig, repl)
                target_sheet.content_text = cur_txt
                target_sheet.content_html = cur_html

                # 2. HWPX 바이너리(Contents/section*.xml) 치환
                if getattr(target_sheet, "hwpx_blob", None):
                    target_sheet.hwpx_blob = apply_replacements_to_hwpx_blob(target_sheet.hwpx_blob, repls)

                # 3. DB 및 디스크 파일 즉시 저장
                if self.repository:
                    try:
                        sort_idx = self._all_sheets.index(target_sheet) if target_sheet in self._all_sheets else 0
                    except Exception:
                        sort_idx = 0
                    target_sheet.db_id = self.repository.upsert_work_item(
                        work_id=target_sheet.db_id,
                        title=target_sheet.title,
                        category_name=target_sheet.category,
                        category_id=target_sheet.category_id,
                        cycle=target_sheet.cycle,
                        assignee=target_sheet.assignee,
                        deadline=target_sheet.deadline,
                        content_text=target_sheet.content_text,
                        content_html=target_sheet.content_html,
                        hwpx_blob=target_sheet.hwpx_blob,
                        sort_order=sort_idx,
                    )
                    self._persist_sheet_file(target_sheet)
                target_sheet.is_dirty = False
                self._update_tab_title(target_sheet)

                if active_sheet_after_dlg is not None and target_sheet is active_sheet_after_dlg:
                    active_sheet_repls = repls

            # 현재 열려있는 에디터 화면에도 즉시 반영
            if active_sheet_after_dlg is not None and active_sheet_repls:
                def _after_live_replace(_cnt: int):
                    def _sync_after_pii(new_txt: str, new_hwpx: bytes | None):
                        if new_txt:
                            active_sheet_after_dlg.content_text = new_txt
                        if new_hwpx:
                            active_sheet_after_dlg.hwpx_blob = new_hwpx
                        if self.repository and active_sheet_after_dlg.db_id:
                            try:
                                sort_idx = self._all_sheets.index(active_sheet_after_dlg) if active_sheet_after_dlg in self._all_sheets else 0
                            except Exception:
                                sort_idx = 0
                            self.repository.upsert_work_item(
                                work_id=active_sheet_after_dlg.db_id,
                                title=active_sheet_after_dlg.title,
                                category_name=active_sheet_after_dlg.category,
                                category_id=active_sheet_after_dlg.category_id,
                                cycle=active_sheet_after_dlg.cycle,
                                assignee=active_sheet_after_dlg.assignee,
                                deadline=active_sheet_after_dlg.deadline,
                                content_text=active_sheet_after_dlg.content_text,
                                content_html=active_sheet_after_dlg.content_html,
                                hwpx_blob=active_sheet_after_dlg.hwpx_blob,
                                sort_order=sort_idx,
                            )
                            self._persist_sheet_file(active_sheet_after_dlg)
                        active_sheet_after_dlg.is_dirty = False
                        self._update_tab_title(active_sheet_after_dlg)

                    self.editor.export_document_data(_sync_after_pii)

                self.editor.apply_text_replacements(active_sheet_repls, _after_live_replace)

            self.show_floating_toast(
                f"{modified_sheets_count}개 업무 개인정보 {total_changed_items}건 조치 완료"
            )

        if current_sheet is not None and hasattr(self, "editor") and self.editor:
            self.editor.export_document_data(_open_pii_dialog)
        else:
            _open_pii_dialog("", None)

    def _on_add_related_clicked(self) -> None:
        """상단 '+ 추가' 버튼 클릭 시 현재 활성 탭에 맞춰 일정 또는 문서 추가"""
        if self._active_related_tab == 0:
            self._on_add_work_schedule_clicked()
        elif self._active_related_tab == 1:
            self._on_add_work_document_clicked()
        else:
            QMessageBox.information(
                self,
                "하이라이트(북마크) 등록 안내",
                "작성 중인 업무 에디터에서 원하는 문구를 마우스로 드래그한 뒤,\n"
                "우클릭 메뉴에서 [🔖 하이라이트(북마크) 등록]을 클릭하면\n"
                "본문에 노란색 형광펜 하이라이트가 칠해지고 이곳에 북마크로 등록됩니다.",
            )

    def _on_goto_related_clicked(self) -> None:
        """하단 '이동' 버튼 클릭 시 현재 활성 탭에 맞춰 캘린더/문서/북마크 이동"""
        if self._active_related_tab == 0:
            self._on_goto_calendar_clicked()
        elif self._active_related_tab == 1:
            self._on_goto_document_clicked()
        else:
            if hasattr(self, "work_bookmark_list"):
                cur = self.work_bookmark_list.currentItem()
                if cur and cur.data(Qt.ItemDataRole.UserRole):
                    self._on_bookmark_item_clicked(cur)
                else:
                    self.show_floating_toast("이동할 북마크를 먼저 선택해 주세요.")

    def _on_edit_related_clicked(self) -> None:
        """하단 '수정' 버튼 클릭 시 현재 활성 탭에 맞춰 일정 또는 문서 수정"""
        if self._active_related_tab == 0:
            self._on_edit_work_schedule_clicked()
        elif self._active_related_tab == 1:
            self._on_edit_work_document_clicked()

    def _on_delete_related_clicked(self) -> None:
        """하단 삭제/연결해제 버튼 클릭 시 현재 활성 탭에 맞춰 일정 삭제/문서 연결해제/북마크 삭제"""
        if self._active_related_tab == 0:
            self._on_delete_work_schedule_clicked()
        elif self._active_related_tab == 1:
            self._on_unlink_work_document_clicked()
        else:
            self._on_delete_selected_bookmark()

    def _on_add_work_document_clicked(self) -> None:
        """현재 업무에 연결할 문서 선택 창 띄우기"""
        sheet = self._get_current_sheet()
        if not sheet or not sheet.db_id:
            self.show_floating_toast("선택된 업무가 없습니다.")
            return

        linked_tasks = self.repository.list_linked_entries_for_work(work_id=sheet.db_id, entry_type="task")
        initial_eids = [t.entry_id for t in linked_tasks if t.entry_id]

        dlg = WorkDocSelectDialog(
            self,
            self.repository,
            initial_entry_ids=initial_eids,
            palette=self.palette,
            title=f"'{sheet.title}' 관련 문서 연결",
        )
        if dlg.exec() == QDialog.Accepted:
            new_eids = dlg.selected_entry_ids
            # 기존 연결 해제된 항목 및 신규 연결 항목 반영
            to_remove = set(initial_eids) - set(new_eids)
            for eid in to_remove:
                self.repository.unlink_entry_from_work(sheet.db_id, eid)
            if new_eids:
                self.repository.link_entries_to_works([sheet.db_id], new_eids)
            self.repository.save()
            self._refresh_work_documents_list(sheet)
            self.show_floating_toast(f"관련 문서 {len(new_eids)}개가 연결되었습니다.")

    def _on_goto_document_clicked(self) -> None:
        """선택한 문서를 TaskManagerDialog에서 열고 포커스"""
        item = self.work_doc_list.currentItem()
        if not item:
            self.show_floating_toast("이동할 문서를 선택하세요.")
            return
        entry = item.data(Qt.ItemDataRole.UserRole + 1)
        if not isinstance(entry, CalendarEntry):
            return

        # 한 창 탭 구조: 문서 탭으로 넘어가서 그 문서를 골라 보여 준다.
        if self.main_window and hasattr(self.main_window, "switch_to_window"):
            try:
                self.main_window.switch_to_window("doc")
                tm = getattr(self.main_window, "_task_manager_dialog", None)
                if tm is not None:
                    tm.reload_tasks()
                    if entry.entry_id and not tm.select_and_highlight_task(entry.entry_id):
                        self.show_floating_toast("해당 문서를 문서 탭에서 찾지 못했습니다.")
                return
            except Exception as e:
                logger.exception("Failed to switch to the document tab: %s", e)

        try:
            from taskcalendar.qt_task_manager import TaskManagerDialog
            tm = getattr(self.main_window, "_task_manager_dialog", None) if self.main_window else None
            # 캘린더 창이 함께 뜨지 않도록 parent=None 독립 윈도우로 생성/보장
            if tm is None or not tm.isVisible() or tm.parent() is not None:
                if tm is not None and tm.parent() is not None:
                    try:
                        tm.close()
                    except Exception:
                        pass
                tm = TaskManagerDialog(None, self.repository, self.main_window)
                if self.main_window:
                    self.main_window._task_manager_dialog = tm
            tm.apply_palette(self.palette)
            tm.reload_tasks()
            tm.show()
            tm.raise_()
            tm.activateWindow()
            if entry.entry_id and not tm.select_and_highlight_task(entry.entry_id):
                self.show_floating_toast("해당 문서를 문서 관리에서 찾지 못했습니다.")
        except Exception as e:
            logger.exception("Failed to jump to task manager: %s", e)

    def _on_doc_item_double_clicked(self, item: QListWidgetItem) -> None:
        """문서 더블클릭 시 문서 관리 창으로 이동"""
        self._on_goto_document_clicked()

    def _on_edit_work_document_clicked(self) -> None:
        """선택한 문서 수정 다이얼로그 호출"""
        item = self.work_doc_list.currentItem()
        if not item:
            self.show_floating_toast("수정할 문서를 선택하세요.")
            return
        entry = item.data(Qt.ItemDataRole.UserRole + 1)
        if not isinstance(entry, CalendarEntry):
            return

        try:
            from taskcalendar.qt_task_manager import TaskEditDialog
            dlg = TaskEditDialog(self, self.repository, task=entry, palette=self.palette)
            if dlg.exec() == QDialog.Accepted:
                saved_task = dlg.get_task()
                self.repository.upsert_entry(saved_task)
                self.repository.save()
                if self.main_window and hasattr(self.main_window, "refresh"):
                    self.main_window.refresh()
                self._refresh_work_documents_list()
                self.show_floating_toast("문서 정보가 수정되었습니다.")
        except Exception as e:
            logger.exception("Failed to edit task: %s", e)

    def _on_unlink_work_document_clicked(self) -> None:
        """선택한 문서와 현재 업무의 연결 해제"""
        sheet = self._get_current_sheet()
        if not sheet or not sheet.db_id:
            return
        item = self.work_doc_list.currentItem()
        if not item:
            self.show_floating_toast("연결 해제할 문서를 선택하세요.")
            return
        entry = item.data(Qt.ItemDataRole.UserRole + 1)
        if not isinstance(entry, CalendarEntry) or not entry.entry_id:
            return

        reply = QMessageBox.question(
            self,
            "연결 해제",
            f"'{entry.title}' 문서와의 연결을 해제하시겠습니까?\n\n(문서 자체가 삭제되지는 않고 이 업무와의 연결만 해제됩니다.)",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.repository.unlink_entry_from_work(sheet.db_id, entry.entry_id)
            self.repository.save()
            self._refresh_work_documents_list(sheet)
            self.show_floating_toast("문서 연결이 해제되었습니다.")

    def _on_doc_context_menu(self, pos: QPoint) -> None:
        item = self.work_doc_list.itemAt(pos)
        if not item:
            return
        entry = item.data(Qt.ItemDataRole.UserRole + 1)
        if not isinstance(entry, CalendarEntry):
            return

        menu = QMenu(self)
        menu.setStyleSheet(f"""
            QMenu {{
                background-color: {self.palette.get('panel', '#FFFFFF')};
                color: {self.palette.get('text', '#1F2328')};
                border: 1px solid {self.palette.get('line', '#CBD5E0')};
                border-radius: 6px;
                padding: 4px;
            }}
            QMenu::item {{
                padding: 6px 14px;
                border-radius: 4px;
                font-size: 11px;
            }}
            QMenu::item:selected {{
                background-color: #F1F5F9;
                color: #0284C7;
            }}
        """)
        act_jump = menu.addAction("문서 관리에서 보기")
        act_jump.triggered.connect(self._on_goto_document_clicked)
        act_edit = menu.addAction("문서 수정")
        act_edit.triggered.connect(self._on_edit_work_document_clicked)
        menu.addSeparator()
        act_del = menu.addAction("연결 해제")
        act_del.triggered.connect(self._on_unlink_work_document_clicked)

        menu.exec(self.work_doc_list.mapToGlobal(pos))

    def _on_add_work_schedule_clicked(self) -> None:
        """우측 패널 '+ 일정' 버튼 클릭 시 현재 업무의 캘린더 일정 등록 다이얼로그 호출"""
        sheet = self._get_current_sheet()
        if not sheet:
            self.show_floating_toast("선택된 업무가 없습니다.")
            return
        self._register_sheet_to_calendar(sheet)

    def _on_goto_calendar_clicked(self) -> None:
        """선택한 일정을 메인 캘린더에서 보기 위해 캘린더로 이동"""
        item = self.work_schedule_list.currentItem()
        if not item:
            self.show_floating_toast("이동할 일정을 선택하세요.")
            return
        entry = item.data(Qt.UserRole + 1)
        target_day = item.data(Qt.UserRole + 2)
        if not isinstance(entry, CalendarEntry):
            return
        self._jump_to_calendar_entry(entry, target_day=target_day)

    def _jump_to_calendar_entry(self, entry: CalendarEntry, target_day: date | None = None) -> None:
        if not self.main_window:
            return
        if target_day is None:
            target_day = entry.start_date or entry.day or date.today()
        # 주의: MainWindow에는 current_date 속성이 없다. 달력 표시는 current_year/current_month가
        # 좌우하므로 selected_day만 바꾸면 다른 월의 일정일 때 표시는 오늘 달로 남아버린다.
        # 메인 창의 실제 진입점(_select_day_by_date)을 그대로 사용한다.
        self.main_window._select_day_by_date(target_day)
        if hasattr(self.main_window, "switch_to_window"):
            self.main_window.switch_to_window("calendar")  # 한 창 탭 구조: 캘린더 탭으로 이동
            return
        self.main_window.show()
        self.main_window.raise_()
        self.main_window.activateWindow()

    def _on_schedule_item_double_clicked(self, item: QListWidgetItem) -> None:
        entry = item.data(Qt.UserRole + 1)
        target_day = item.data(Qt.UserRole + 2)
        if isinstance(entry, CalendarEntry):
            self._jump_to_calendar_entry(entry, target_day=target_day)

    def _on_edit_work_schedule_clicked(self) -> None:
        item = self.work_schedule_list.currentItem()
        if not item:
            self.show_floating_toast("수정할 일정을 선택하세요.")
            return
        entry = item.data(Qt.UserRole + 1)
        if not isinstance(entry, CalendarEntry):
            return
        if not self.main_window:
            return
        from taskcalendar.qt_dialogs import EntryDialog
        dlg = EntryDialog(self, entry.entry_type, entry.day or date.today(), entry)
        if dlg.exec():
            res = dlg.result
            if res:
                res.entry_id = entry.entry_id
                res.linked_work_id = entry.linked_work_id
                res.linked_work_type = entry.linked_work_type
                self.repository.upsert_entry(res)
                self.repository.save()
                if self.main_window:
                    self.main_window.refresh()
                self._refresh_work_schedules_list()
                self.show_floating_toast("일정이 수정되었습니다.")

    def _on_delete_work_schedule_clicked(self) -> None:
        item = self.work_schedule_list.currentItem()
        if not item:
            self.show_floating_toast("삭제할 일정을 선택하세요.")
            return
        entry = item.data(Qt.UserRole + 1)
        if not isinstance(entry, CalendarEntry):
            return
        reply = QMessageBox.question(
            self,
            "일정 삭제",
            f"'{entry.title}' 일정을 삭제하시겠습니까?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            target_id = getattr(entry, "source_entry_id", None) or entry.entry_id
            if target_id is not None:
                self.repository.delete_entry(target_id)
                self.repository.save()
            if self.main_window:
                self.main_window.refresh()
            self._refresh_work_schedules_list()
            self.show_floating_toast("일정이 삭제되었습니다.")

    def _on_schedule_context_menu(self, pos: QPoint) -> None:
        item = self.work_schedule_list.itemAt(pos)
        if not item:
            return
        entry = item.data(Qt.UserRole + 1)
        if not isinstance(entry, CalendarEntry):
            return

        menu = QMenu(self)
        menu.setStyleSheet(f"""
            QMenu {{
                background-color: {self.palette.get('panel', '#FFFFFF')};
                color: {self.palette.get('text', '#1F2328')};
                border: 1px solid {self.palette.get('line', '#CBD5E0')};
                border-radius: 6px;
                padding: 4px;
            }}
            QMenu::item {{
                padding: 6px 14px;
                border-radius: 4px;
                font-size: 11px;
            }}
            QMenu::item:selected {{
                background-color: #F1F5F9;
                color: #0284C7;
            }}
        """)
        act_jump = menu.addAction("캘린더에서 보기")
        act_jump.triggered.connect(lambda: self._jump_to_calendar_entry(entry))
        act_edit = menu.addAction("일정 수정")
        act_edit.triggered.connect(self._on_edit_work_schedule_clicked)
        menu.addSeparator()
        act_del = menu.addAction("일정 삭제")
        act_del.triggered.connect(self._on_delete_work_schedule_clicked)

        menu.exec(self.work_schedule_list.mapToGlobal(pos))

    def _on_attachment_item_expanded(self, item: QTreeWidgetItem) -> None:
        data = item.data(0, Qt.UserRole) or {}
        if data.get("type") == "folder":
            fp = data.get("folder_path", "")
            self._collapsed_attachment_folders.discard(fp)
            self._expanded_attachment_folders.add(fp)
            item.setText(0, f"📂 {data.get('name')}")

    def _on_attachment_item_collapsed(self, item: QTreeWidgetItem) -> None:
        data = item.data(0, Qt.UserRole) or {}
        if data.get("type") == "folder":
            fp = data.get("folder_path", "")
            self._collapsed_attachment_folders.add(fp)
            self._expanded_attachment_folders.discard(fp)
            item.setText(0, f"📁 {data.get('name')}")

    def _on_attachment_item_clicked(self, item: QTreeWidgetItem, column: int) -> None:
        """첨부파일 항목 클릭 시 폴더면 열기/닫기 토글 및 선택 상태 유지"""
        self.file_list.setCurrentItem(item)
        data = item.data(0, Qt.UserRole) or {}
        if data.get("type") == "folder":
            item.setExpanded(not item.isExpanded())

    def _on_attachment_double_clicked(self, item: QTreeWidgetItem, column: int) -> None:
        data = item.data(0, Qt.UserRole) or {}
        if data.get("type") == "folder":
            item.setExpanded(not item.isExpanded())
        else:
            self._open_selected_attachment()

    def _on_add_attachment_folder(self, parent_folder: str | None = None) -> None:
        """우측 첨부파일 패널 내 새 폴더 생성"""
        if self._active_sheet_index < 0 or self._active_sheet_index >= len(self._open_sheets):
            QMessageBox.information(self, "알림", "폴더를 추가할 업무를 먼저 선택하거나 열어주세요.")
            return

        curr = self._open_sheets[self._active_sheet_index]
        if not curr.db_id and self.repository:
            self._save_sheet_sync(curr)

        if parent_folder is None:
            selected = self.file_list.selectedItems()
            item = selected[0] if selected else self.file_list.currentItem()
            if item:
                data = item.data(0, Qt.UserRole) or {}
                if data.get("type") == "folder":
                    parent_folder = data.get("folder_path") or data.get("name") or ""
                else:
                    parent = item.parent()
                    if parent:
                        p_data = parent.data(0, Qt.UserRole) or {}
                        parent_folder = p_data.get("folder_path") or p_data.get("name") or ""
                    else:
                        parent_folder = ""
            else:
                parent_folder = ""

        prompt = f"[{parent_folder}] 하위 폴더 이름:" if parent_folder else "새 폴더 이름:"
        folder_name, ok = get_input_text(self, "새 첨부파일 폴더 생성", prompt)
        if not ok or not folder_name.strip():
            return

        clean_name = folder_name.strip().replace("/", "_").replace("\\", "_")
        full_path = f"{parent_folder}/{clean_name}".strip("/") if parent_folder else clean_name

        if self.repository and curr.db_id:
            dir_path = self.repository.get_work_attachments_dir(curr.db_id, full_path)
            dir_path.mkdir(parents=True, exist_ok=True)
            att_id = self.repository.add_work_attachment(
                work_id=curr.db_id,
                file_name=clean_name,
                file_path="",
                file_size="",
                file_type="folder",
                folder_path=parent_folder,
            )
            curr.attachments.append({
                "id": att_id,
                "name": clean_name,
                "path": "",
                "size": "",
                "folder_path": parent_folder,
                "file_type": "folder",
                "type": "folder",
            })
            self._expanded_attachment_folders.add(full_path)
            self._mark_active_sheet_dirty()
            self._refresh_attachments_list(curr.attachments)

    def _on_rename_attachment_folder(self, folder_data: dict) -> None:
        """첨부파일 폴더 이름 변경"""
        if self._active_sheet_index < 0 or self._active_sheet_index >= len(self._open_sheets):
            return
        curr = self._open_sheets[self._active_sheet_index]
        old_name = folder_data.get("name", "")
        old_fp = folder_data.get("folder_path", "")
        new_name, ok = get_input_text(self, "폴더 이름 변경", "새 폴더 이름:", text=old_name)
        if not ok or not new_name.strip() or new_name.strip() == old_name:
            return

        clean_name = new_name.strip().replace("/", "_").replace("\\", "_")
        parts = old_fp.split("/")
        parts[-1] = clean_name
        new_fp = "/".join(parts)

        if self.repository and curr.db_id:
            try:
                self.repository.rename_work_attachment_folder(curr.db_id, old_fp, new_fp)
            except Exception as e:
                logger.warning(f"Failed to rename attachment folder {old_fp} -> {new_fp}: {e}")

        for a in curr.attachments:
            afp = a.get("folder_path", "")
            if afp == old_fp:
                a["folder_path"] = new_fp
            elif afp.startswith(old_fp + "/"):
                a["folder_path"] = new_fp + afp[len(old_fp):]
            if a.get("file_type") == "folder" and a.get("name") == old_name:
                a["name"] = clean_name

        if old_fp in self._expanded_attachment_folders:
            self._expanded_attachment_folders.discard(old_fp)
            self._expanded_attachment_folders.add(new_fp)

        self._mark_active_sheet_dirty()
        self._refresh_attachments_list(curr.attachments)

    def _on_attachment_order_changed(self) -> None:
        """첨부파일 트리에서 항목 드래그 이동/순서 변경 시 계층 구조 및 물리 파일 위치 갱신"""
        if self._active_sheet_index < 0 or self._active_sheet_index >= len(self._open_sheets):
            return
        curr = self._open_sheets[self._active_sheet_index]
        if not curr.db_id or not self.repository:
            return

        updated_attachments: list[dict] = []

        def traverse(item: QTreeWidgetItem, parent_fp: str):
            data = item.data(0, Qt.ItemDataRole.UserRole) or {}
            item_type = data.get("type")
            att_id = data.get("id")

            if item_type == "folder":
                folder_name = data.get("name", "")
                cur_fp = f"{parent_fp}/{folder_name}".strip("/") if parent_fp else folder_name
                data["folder_path"] = parent_fp
                item.setData(0, Qt.ItemDataRole.UserRole, data)
                if att_id:
                    self.repository.connection.execute(
                        "UPDATE work_attachments SET folder_path = ? WHERE id = ?",
                        (parent_fp, att_id),
                    )
                updated_attachments.append({
                    "id": att_id,
                    "name": folder_name,
                    "path": "",
                    "size": "",
                    "folder_path": parent_fp,
                    "file_type": "folder",
                    "type": "folder",
                })
                for c_idx in range(item.childCount()):
                    traverse(item.child(c_idx), cur_fp)
            else:
                file_name = data.get("name", "")
                old_path = data.get("path", "")
                target_dir = self.repository.get_work_attachments_dir(curr.db_id, parent_fp)
                target_dir.mkdir(parents=True, exist_ok=True)
                new_path = str(target_dir / Path(old_path).name) if old_path else ""

                if old_path and os.path.exists(old_path) and os.path.abspath(old_path) != os.path.abspath(new_path):
                    try:
                        shutil.move(old_path, new_path)
                        data["path"] = new_path
                    except Exception as e:
                        logger.warning(f"Failed to move attachment file on tree move: {e}")

                data["folder_path"] = parent_fp
                item.setData(0, Qt.ItemDataRole.UserRole, data)
                if att_id:
                    self.repository.connection.execute(
                        "UPDATE work_attachments SET folder_path = ?, file_path = ? WHERE id = ?",
                        (parent_fp, data.get("path", ""), att_id),
                    )
                updated_attachments.append({
                    "id": att_id,
                    "name": file_name,
                    "path": data.get("path", ""),
                    "size": data.get("size", ""),
                    "folder_path": parent_fp,
                    "file_type": data.get("file_type", ""),
                    "type": "file",
                })

        for i in range(self.file_list.topLevelItemCount()):
            traverse(self.file_list.topLevelItem(i), "")

        self.repository.save()
        curr.attachments = updated_attachments
        self._mark_active_sheet_dirty()
        self._refresh_attachments_list(curr.attachments)

    def _add_attachment_path(self, file_path: str | Path, subfolder: str = "", refresh: bool = True) -> bool:
        """외부 파일을 프로그램 내 업무 전용 폴더에 복사하고 첨부파일 목록에 등록"""
        if self._active_sheet_index < 0 or self._active_sheet_index >= len(self._open_sheets):
            QMessageBox.information(self, "알림", "첨부파일을 추가할 업무를 먼저 선택하거나 열어주세요.")
            return False

        p = Path(file_path)
        if not p.exists():
            return False

        curr = self._open_sheets[self._active_sheet_index]
        if not curr.db_id and self.repository:
            self._save_sheet_sync(curr)

        if self.repository and curr.db_id:
            try:
                dest_path, size_str, dest_name = self.repository.copy_work_attachment_file(curr.db_id, p, subfolder=subfolder)
                att_id = self.repository.add_work_attachment(
                    work_id=curr.db_id,
                    file_name=dest_name,
                    file_path=dest_path,
                    file_size=size_str,
                    file_type=p.suffix.lower(),
                    folder_path=subfolder,
                )
                new_att = {
                    "id": att_id,
                    "name": dest_name,
                    "path": dest_path,
                    "size": size_str,
                    "folder_path": subfolder,
                    "file_type": p.suffix.lower(),
                    "type": "file",
                }
                curr.attachments.append(new_att)
                if subfolder:
                    self._expanded_attachment_folders.add(subfolder)
                self._mark_active_sheet_dirty()
                if refresh:
                    self._refresh_attachments_list(curr.attachments)
                return True
            except Exception as e:
                logger.exception("Failed to copy and attach file: %s", e)
                QMessageBox.warning(self, "오류", f"첨부파일 복사 중 오류가 발생했습니다: {e}")
                return False
        return False

    def _on_add_attachment(self, target_folder: str | None = None) -> None:
        if self._active_sheet_index < 0 or self._active_sheet_index >= len(self._open_sheets):
            QMessageBox.information(self, "알림", "첨부파일을 추가할 업무를 먼저 선택하거나 열어주세요.")
            return

        if target_folder is None:
            selected = self.file_list.selectedItems()
            item = selected[0] if selected else self.file_list.currentItem()
            if item:
                data = item.data(0, Qt.UserRole) or {}
                if data.get("type") == "folder":
                    target_folder = data.get("folder_path") or data.get("name") or ""
                else:
                    parent = item.parent()
                    if parent:
                        p_data = parent.data(0, Qt.UserRole) or {}
                        target_folder = p_data.get("folder_path") or p_data.get("name") or ""
                    else:
                        target_folder = data.get("folder_path", "")
            else:
                target_folder = ""

        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "업무 관련 서식 및 첨부파일 선택",
            "",
            "모든 파일 (*.*);;한글 문서 (*.hwp *.hwpx);;엑셀 서식 (*.xlsx *.xls);;PDF (*.pdf);;문서 (*.docx *.txt)",
        )
        if not paths:
            return

        curr = self._open_sheets[self._active_sheet_index]
        count = len(paths)
        sub = target_folder or ""

        # 여러 파일 추가 시 진행바 표시하여 버벅임 방지
        progress = None
        if count > 1:
            progress = make_work_progress_dialog(
                self,
                "첨부파일 추가",
                f"첨부파일 복사 및 등록 중... (0/{count})",
                count,
            )

        try:
            for idx, p in enumerate(paths):
                if progress:
                    progress.setValue(idx)
                    progress.setLabelText(f"첨부파일 복사 및 등록 중... ({idx+1}/{count})\n{Path(p).name}")
                    QApplication.processEvents()
                self._add_attachment_path(p, subfolder=sub, refresh=False)
        finally:
            if progress:
                progress.setValue(count)
                progress.close()

        if sub:
            self._expanded_attachment_folders.add(sub)
        self._refresh_attachments_list(curr.attachments)

    def _on_attachments_dropped(self, paths: list[str], target_subfolder: str = "") -> None:
        """우측 첨부파일 패널로 파일/폴더 드래그 앤 드롭 시 프로그램 내부로 안전 복사 및 등록"""
        if self._active_sheet_index < 0 or self._active_sheet_index >= len(self._open_sheets):
            QMessageBox.information(self, "알림", "첨부파일을 추가할 업무를 먼저 선택하거나 열어주세요.")
            return

        curr = self._open_sheets[self._active_sheet_index]
        valid_paths = [Path(p) for p in paths if Path(p).exists()]
        if not valid_paths:
            return

        count = len(valid_paths)
        progress = None
        if count > 1:
            progress = make_work_progress_dialog(
                self,
                "첨부파일 등록",
                f"첨부파일 복사 및 등록 중... (0/{count})",
                count,
            )

        try:
            for idx, p in enumerate(valid_paths):
                if progress:
                    progress.setValue(idx)
                    progress.setLabelText(f"첨부파일 복사 및 등록 중... ({idx+1}/{count})\n{p.name}")
                    QApplication.processEvents()

                if p.is_dir():
                    self._import_folder_into_attachments(curr, p, parent_subfolder=target_subfolder)
                else:
                    self._add_attachment_path(p, subfolder=target_subfolder, refresh=False)
        finally:
            if progress:
                progress.setValue(count)
                progress.close()

        if target_subfolder:
            self._expanded_attachment_folders.add(target_subfolder)
        self._refresh_attachments_list(curr.attachments)

    def _import_folder_into_attachments(self, sheet: WorkSheetData, folder_dir: Path, parent_subfolder: str = "") -> None:
        """폴더를 재귀적으로 탐색하여 첨부파일 계층 구조로 일괄 복사 및 등록"""
        if not self.repository or not sheet.db_id:
            self._save_sheet_sync(sheet)

        all_files = [f for f in folder_dir.rglob("*") if f.is_file()]
        base_sub = f"{parent_subfolder}/{folder_dir.name}".strip("/") if parent_subfolder else folder_dir.name

        if not all_files:
            dir_path = self.repository.get_work_attachments_dir(sheet.db_id, base_sub)
            dir_path.mkdir(parents=True, exist_ok=True)
            att_id = self.repository.add_work_attachment(
                work_id=sheet.db_id,
                file_name=folder_dir.name,
                file_path="",
                file_size="",
                file_type="folder",
                folder_path=parent_subfolder,
            )
            sheet.attachments.append({
                "id": att_id,
                "name": folder_dir.name,
                "path": "",
                "size": "",
                "folder_path": parent_subfolder,
                "file_type": "folder",
                "type": "folder",
            })
            self._expanded_attachment_folders.add(base_sub)
            self._mark_active_sheet_dirty()
            self._refresh_attachments_list(sheet.attachments)
            return

        progress = QProgressDialog(f"폴더 '{folder_dir.name}' 복사 중...", "취소", 0, len(all_files), self)
        progress.setWindowTitle("첨부파일 폴더 가져오기")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setValue(0)
        progress.resize(440, 120)
        progress.show()
        QApplication.processEvents()

        for i, f in enumerate(all_files):
            if progress.wasCanceled():
                break
            progress.setLabelText(f"[{i + 1}/{len(all_files)}] '{f.name}' 복사 중...")
            progress.setValue(i)
            QApplication.processEvents()

            rel = f.relative_to(folder_dir).parent
            rel_str = str(rel) if str(rel) != "." else ""
            sub = f"{base_sub}/{rel_str}".strip("/").replace("\\", "/")
            try:
                dest_path, size_str, dest_name = self.repository.copy_work_attachment_file(sheet.db_id, f, subfolder=sub)
                att_id = self.repository.add_work_attachment(
                    work_id=sheet.db_id,
                    file_name=dest_name,
                    file_path=dest_path,
                    file_size=size_str,
                    file_type=f.suffix.lower(),
                    folder_path=sub,
                )
                sheet.attachments.append({
                    "id": att_id,
                    "name": dest_name,
                    "path": dest_path,
                    "size": size_str,
                    "folder_path": sub,
                    "file_type": f.suffix.lower(),
                    "type": "file",
                })
            except Exception as e:
                logger.warning(f"Failed to copy file {f}: {e}")

        progress.setValue(len(all_files))
        self._expanded_attachment_folders.add(base_sub)
        self._mark_active_sheet_dirty()
        self._refresh_attachments_list(sheet.attachments)

    def _open_selected_attachment(self) -> None:
        """선택된 첨부파일 열기 (복수 선택 시 모두 열기)"""
        items = self.file_list.selectedItems()
        if not items and self.file_list.currentItem():
            items = [self.file_list.currentItem()]
        if not items:
            return
        for item in items:
            data = item.data(0, Qt.UserRole) or {}
            if data.get("type") == "folder":
                self._open_selected_folder()
                continue
            path = data.get("path")
            if path and os.path.exists(path):
                QDesktopServices.openUrl(QUrl.fromLocalFile(path))
            else:
                QMessageBox.warning(self, "파일 열기 실패", f"해당 첨부파일의 로컬 경로를 찾을 수 없습니다:\n{path}")

    def _open_selected_folder(self) -> None:
        """선택된 첨부파일 또는 폴더의 실제 디렉토리 열기 (탐색기)"""
        items = self.file_list.selectedItems()
        if not items and self.file_list.currentItem():
            items = [self.file_list.currentItem()]

        curr = self._open_sheets[self._active_sheet_index] if 0 <= self._active_sheet_index < len(self._open_sheets) else None

        if items:
            item = items[0]
            data = item.data(0, Qt.UserRole) or {}
            if data.get("type") == "folder":
                fp = data.get("folder_path", "")
                if curr and curr.db_id and self.repository:
                    folder_dir = self.repository.get_work_attachments_dir(curr.db_id, fp)
                    if folder_dir.exists():
                        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder_dir)))
                        return
            else:
                path = data.get("path")
                if path and os.path.exists(path):
                    abs_path = os.path.abspath(path)
                    try:
                        subprocess.Popen(f'explorer /select,"{abs_path}"')
                        return
                    except Exception:
                        QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))
                        return

        if curr and self.repository and curr.db_id:
            folder = self.repository.get_work_attachments_dir(curr.db_id)
            if folder.exists():
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
                return
        QMessageBox.information(self, "알림", "열람할 첨부파일 또는 폴더를 찾을 수 없습니다.")

    def _delete_selected_attachment(self) -> None:
        """선택된 첨부파일 또는 폴더(단일 또는 Shift/Ctrl 다중 선택) 일괄 삭제"""
        items = self.file_list.selectedItems()
        if not items and self.file_list.currentItem():
            items = [self.file_list.currentItem()]
        if not items or self._active_sheet_index < 0 or self._active_sheet_index >= len(self._open_sheets):
            return

        curr = self._open_sheets[self._active_sheet_index]
        count = len(items)

        if count == 1:
            att = items[0].data(0, Qt.UserRole) or {}
            name = att.get("name", "항목")
            if att.get("type") == "folder":
                msg = f"폴더 '{name}' 및 포함된 모든 하위 파일/폴더를 삭제하시겠습니까?\n\n※ 디스크의 실제 파일들도 함께 영구 삭제됩니다."
            else:
                msg = f"'{name}' 첨부파일을 삭제하시겠습니까?\n\n※ 프로그램 내 보관된 실제 파일도 디스크에서 함께 영구 삭제됩니다."
        else:
            msg = f"선택한 {count}개 항목을 모두 삭제하시겠습니까?\n\n※ 디스크에 보관된 실제 파일/폴더들도 함께 영구 삭제됩니다."

        res = QMessageBox.question(self, "삭제 확인", msg, QMessageBox.Yes | QMessageBox.No)
        if res != QMessageBox.Yes:
            return

        progress = None
        if count > 1 or (count == 1 and (items[0].data(0, Qt.UserRole) or {}).get("type") == "folder"):
            progress = make_work_progress_dialog(
                self,
                "첨부파일 삭제",
                f"첨부파일 삭제 중... (0/{count})",
                count,
            )

        try:
            for idx, item in enumerate(items):
                att = item.data(0, Qt.UserRole) or {}
                name = att.get("name", "항목")
                if progress:
                    progress.setValue(idx)
                    progress.setLabelText(f"첨부파일 삭제 중... ({idx+1}/{count})\n{name}")
                    QApplication.processEvents()

                if att.get("type") == "folder":
                    fp = att.get("folder_path", "")
                    if self.repository and curr.db_id and fp:
                        try:
                            self.repository.delete_work_attachment_folder(curr.db_id, fp)
                        except Exception as e:
                            logger.warning(f"Failed to delete attachment folder {fp}: {e}")
                    curr.attachments = [
                        a for a in curr.attachments
                        if not (
                            (a.get("folder_path") == fp)
                            or (a.get("folder_path") or "").startswith(f"{fp}/")
                            or (a.get("file_type") == "folder" and a.get("name") == att.get("name"))
                        )
                    ]
                else:
                    att_id = att.get("id")
                    if self.repository and att_id:
                        try:
                            self.repository.delete_work_attachment(att_id, delete_file=True)
                        except Exception as e:
                            logger.warning(f"Failed to delete attachment {att}: {e}")
                    if att in curr.attachments:
                        curr.attachments.remove(att)
        finally:
            if progress:
                progress.setValue(count)
                progress.close()

        self._mark_active_sheet_dirty()
        self._refresh_attachments_list(curr.attachments)

    def _on_rename_attachment_file(self, data: dict) -> None:
        """첨부 파일 이름 변경(실제 파일 + DB + 메모리 목록)."""
        if not self.repository or not data or data.get("type") != "file":
            return
        cur_name = data.get("name") or Path(data.get("path") or "").name
        new_name, ok = get_input_text(self, "파일 이름 변경", "새 파일 이름:", text=cur_name)
        if not (ok and new_name.strip() and new_name.strip() != cur_name):
            return
        try:
            newp = self.repository.rename_work_attachment(int(data.get("id")), new_name.strip())
        except Exception as e:
            logger.exception("rename attachment failed: %s", e)
            newp = ""
        if not newp:
            QMessageBox.warning(self, "파일 이름 변경", "이름을 바꾸지 못했습니다.")
            return
        try:
            if 0 <= self._active_sheet_index < len(self._open_sheets):
                cur = self._open_sheets[self._active_sheet_index]
                for a in cur.attachments:
                    if a.get("id") == data.get("id"):
                        a["name"] = Path(newp).name
                        a["path"] = newp
                self._refresh_attachments_list(cur.attachments)
        except Exception:
            pass

    def _on_attachment_context_menu(self, pos: QPoint) -> None:
        """우측 첨부파일 트리 우클릭 컨텍스트 메뉴"""
        items = self.file_list.selectedItems()
        menu = QMenu(self)

        if items:
            count = len(items)
            if count == 1:
                item = items[0]
                data = item.data(0, Qt.UserRole) or {}
                if data.get("type") == "folder":
                    fp = data.get("folder_path", "")
                    act_open_folder = menu.addAction("폴더 열기 (탐색기에서 보기)")
                    menu.addSeparator()
                    act_add_file = menu.addAction("이 폴더에 파일 추가...")
                    act_add_sub = menu.addAction("하위 폴더 추가...")
                    act_rename = menu.addAction("폴더 이름 변경...")
                    menu.addSeparator()
                    act_delete = menu.addAction("폴더 삭제")

                    action = menu.exec(self.file_list.mapToGlobal(pos))
                    if action == act_open_folder:
                        self._open_selected_folder()
                    elif action == act_add_file:
                        self._on_add_attachment(target_folder=fp)
                    elif action == act_add_sub:
                        self._on_add_attachment_folder(parent_folder=fp)
                    elif action == act_rename:
                        self._on_rename_attachment_folder(data)
                    elif action == act_delete:
                        self._delete_selected_attachment()
                    return
                else:
                    act_open_file = menu.addAction("파일 열기")
                    act_open_folder = menu.addAction("폴더 열기 (탐색기에서 보기)")
                    act_promote = menu.addAction("업무파일로 이동")
                    act_rename_f = menu.addAction("파일 이름 변경...")
                    menu.addSeparator()
                    act_delete = menu.addAction("파일 삭제")
                    menu.addSeparator()
                    act_add_file = menu.addAction("파일 추가...")

                    action = menu.exec(self.file_list.mapToGlobal(pos))
                    if action == act_open_file:
                        self._open_selected_attachment()
                    elif action == act_open_folder:
                        self._open_selected_folder()
                    elif action == act_promote:
                        self._promote_attachment_to_sheet(data)
                    elif action == act_rename_f:
                        self._on_rename_attachment_file(data)
                    elif action == act_delete:
                        self._delete_selected_attachment()
                    elif action == act_add_file:
                        self._on_add_attachment()
                    return
            else:
                act_open_file = menu.addAction(f"선택한 {count}개 항목 열기")
                act_open_folder = menu.addAction("폴더 열기 (탐색기에서 보기)")
                menu.addSeparator()
                act_delete = menu.addAction(f"선택한 {count}개 항목 삭제")

                action = menu.exec(self.file_list.mapToGlobal(pos))
                if action == act_open_file:
                    self._open_selected_attachment()
                elif action == act_open_folder:
                    self._open_selected_folder()
                elif action == act_delete:
                    self._delete_selected_attachment()
                return
        else:
            act_add_folder = menu.addAction("새 폴더 추가...")
            act_add_file = menu.addAction("파일 추가...")
            act_open_folder = None
            if 0 <= self._active_sheet_index < len(self._open_sheets):
                act_open_folder = menu.addAction("첨부파일 보관 폴더 열기")

            action = menu.exec(self.file_list.mapToGlobal(pos))
            if action == act_add_folder:
                self._on_add_attachment_folder()
            elif action == act_add_file:
                self._on_add_attachment()
            elif action == act_open_folder:
                self._open_selected_folder()

    def _on_tree_files_dropped(self, paths: list[str], target_cat_name: str, target_cat_id: int | None) -> None:
        """좌측 업무 분류 트리로 문서 파일 드래그 앤 드롭 시 업무 등록 마법사 실행"""
        for p in paths:
            path_obj = Path(p)
            if path_obj.is_dir():
                if is_work_tree_snapshot(path_obj):
                    self.import_work_tree_snapshot(path_obj)
                else:
                    self.import_work_folder(path_obj)
            else:
                self.import_document_file(p, target_cat_name=target_cat_name, target_cat_id=target_cat_id)

    def import_document_file(self, file_path: str | Path, target_cat_name: str = "", target_cat_id: int | None = None) -> None:
        """외부 문서 파일을 파싱하여 새 업무 문서로 등록하고 편집기에 즉시 로드"""
        p = Path(file_path)
        if not p.exists():
            QMessageBox.warning(self, "파일 오류", f"선택한 파일을 찾을 수 없습니다:\n{file_path}")
            return

        active_cat_names = [c["name"] for c in self._category_rows if c.get("tab_id", 1) == self._active_category_tab_id]
        cat_name = target_cat_name or (active_cat_names[0] if active_cat_names else "일반 업무")
        dlg = WorkDocumentImportDialog(
            parent=self,
            file_path=p,
            categories=active_cat_names if active_cat_names else ["일반 업무"],
            default_category=cat_name,
            palette=self.palette,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        res = dlg.get_result()
        chosen_cat = res["category"]
        chosen_title = res["title"]
        copy_attachment = res["copy_attachment"]

        # 1. 파일 크기 계산 및 진행 상태 다이얼로그 초기화
        try:
            file_size = p.stat().st_size
            size_mb_str = f"{file_size / 1024 / 1024:.1f}MB" if file_size >= 1024 * 1024 else f"{file_size / 1024:.0f}KB"
        except Exception:
            file_size = 0
            size_mb_str = ""

        progress = QProgressDialog(self)
        progress.setWindowTitle("업무 등록 진행")
        progress.setLabelText(f"문서 파일을 검사하고 있습니다...\n({p.name} {size_mb_str})")
        progress.setRange(0, 100)
        progress.setValue(10)
        progress.setCancelButton(None)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.resize(380, 120)
        progress.show()
        QApplication.processEvents()

        # 2. DRM 상태 확인
        progress.setLabelText(f"보안(DRM) 암호화 여부 검사 중...\n({p.name})")
        progress.setValue(20)
        QApplication.processEvents()

        is_drm, drm_vendor = check_document_drm(p)
        content_text = ""
        hwpx_blob = None

        if is_drm:
            # 한글(HWP) 정품 프로그램 연동 백그라운드 복호화 추출 시도
            progress.setLabelText(f"사내 보안(DRM) 감지됨\n한글 프로그램 접근 권한 팝업이 뜨면 [허용]을 눌러주세요...")
            progress.setValue(35)
            QApplication.processEvents()

            com_text, com_hwpx = try_extract_via_hwp_com(p)
            if com_text or com_hwpx:
                content_text, hwpx_blob = com_text, com_hwpx
            else:
                # COM 복호화 실패 시 안내 팝업 모달 표시
                progress.close()
                drm_dlg = WorkDrmWarningDialog(self, p, drm_vendor, palette=self.palette)
                if drm_dlg.exec() == QDialog.DialogCode.Accepted and drm_dlg.action == "attach_only":
                    content_text = (
                        f"[사내 보안(DRM) 암호화 문서]\n\n"
                        f"• 파일명: {p.name} ({size_mb_str})\n"
                        f"• 감지된 보안 솔루션: {drm_vendor}\n\n"
                        "【내용 등록 방법】\n"
                        "한글(HWP) 정품 프로그램에서 해당 문서를 연 뒤, "
                        "전체 선택(Ctrl+A) ➔ 복사(Ctrl+C)하여 여기에 붙여넣기(Ctrl+V)하세요.\n"
                        "원본 암호화 파일은 우측 첨부파일에 안전하게 보관되었습니다."
                    )
                    hwpx_blob = None
                    copy_attachment = True

                    progress = QProgressDialog(self)
                    progress.setWindowTitle("업무 등록 진행")
                    progress.setLabelText("원본 파일을 첨부파일로 보관하고 업무를 생성 중입니다...")
                    progress.setRange(0, 100)
                    progress.setValue(50)
                    progress.setCancelButton(None)
                    progress.setWindowModality(Qt.WindowModality.WindowModal)
                    progress.setMinimumDuration(0)
                    progress.resize(380, 120)
                    progress.show()
                    QApplication.processEvents()
                else:
                    return

        if not is_drm or (content_text and not hwpx_blob and not is_drm):
            progress.setLabelText(f"문서 본문 및 서식 데이터 추출 중...\n({size_mb_str} 대용량 문서 파싱)")
            progress.setValue(45)
            QApplication.processEvents()
            content_text, hwpx_blob = extract_document_content(p)

        # 3. 카테고리 준비
        chosen_cat_id = None
        for cat in self._category_rows:
            if cat["name"] == chosen_cat and cat.get("tab_id", 1) == self._active_category_tab_id:
                chosen_cat_id = cat["id"]
                break
        if not chosen_cat_id and self.repository:
            chosen_cat_id = self.repository.add_work_category(chosen_cat, sort_order=len(self._categories) + 1, tab_id=self._active_category_tab_id)
            self._load_categories_from_db()
            self._refresh_category_combos()

        # 4. DB 저장
        progress.setLabelText("업무 데이터베이스 저장 중...")
        progress.setValue(65)
        QApplication.processEvents()

        existing_sheet = next(
            (s for s in self._all_sheets if s.title.strip() == chosen_title.strip() and (
                (chosen_cat_id is not None and s.category_id == chosen_cat_id) or s.category == chosen_cat
            )),
            None
        )
        existing_id = existing_sheet.db_id if existing_sheet else None

        db_id = None
        if self.repository:
            db_id = self.repository.upsert_work_item(
                work_id=existing_id,
                title=chosen_title,
                category_name=chosen_cat,
                category_id=chosen_cat_id,
                cycle="수시",
                content_text=content_text,
                hwpx_blob=hwpx_blob,
                sort_order=len(self._all_sheets) + 1,
            )

        # 4-1. 등록 즉시 work/ 에 업무파일 생성 (드래그하자마자 폴더에 파일이 생기도록)
        if self.repository:
            try:
                grp = self._group_no(chosen_cat, chosen_cat_id)
                catp = self._cat_path(chosen_cat, chosen_cat_id)
                if work_files.is_native_file(p) and hwpx_blob:
                    dest = work_files.sheet_hwpx_path(grp, catp, chosen_title)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(hwpx_blob)
                else:
                    # HWP 원본(blob 없음)·텍스트·기타는 원본 파일을 그대로 보관(변환 없이)
                    work_files.copy_into_work_tree(grp, catp, f"{chosen_title}{p.suffix}", p)
            except Exception as e:
                logger.warning("Failed to create work file on import: %s", e)

        # 5. 첨부파일 저장
        attachments = []
        if copy_attachment and self.repository and db_id:
            progress.setLabelText(f"첨부파일 보관소 복사 중... ({size_mb_str})")
            progress.setValue(80)
            QApplication.processEvents()
            try:
                dest_path, size_str, dest_name = self.repository.copy_work_attachment_file(db_id, p)
                att_id = self.repository.add_work_attachment(
                    work_id=db_id,
                    file_name=dest_name,
                    file_path=dest_path,
                    file_size=size_str,
                    file_type=p.suffix.lower(),
                )
                attachments.append({
                    "id": att_id,
                    "name": dest_name,
                    "path": dest_path,
                    "size": size_str,
                    "folder_path": "",
                    "file_type": p.suffix.lower(),
                    "type": "file",
                })
            except Exception as e:
                logger.exception("Failed to copy imported document as attachment: %s", e)

        # 6. 연계 첨부파일 폴더 처리
        att_dir = find_associated_attachment_dir(p)
        if att_dir and self.repository and db_id:
            progress.setLabelText("연계 첨부파일 폴더 동기화 중...")
            progress.setValue(88)
            QApplication.processEvents()
            try:
                for att_item in sorted(att_dir.rglob("*")):
                    if att_item.is_dir():
                        continue
                    rel_sub = str(att_item.relative_to(att_dir).parent).replace("\\", "/")
                    if rel_sub == ".":
                        rel_sub = ""
                    dest_p, s_str, d_name = self.repository.copy_work_attachment_file(db_id, att_item, subfolder=rel_sub)
                    a_id = self.repository.add_work_attachment(
                        work_id=db_id,
                        file_name=d_name,
                        file_path=dest_p,
                        file_size=s_str,
                        file_type=att_item.suffix.lower(),
                        folder_path=rel_sub,
                    )
                    attachments.append({
                        "id": a_id,
                        "name": d_name,
                        "path": dest_p,
                        "size": s_str,
                        "folder_path": rel_sub,
                        "file_type": att_item.suffix.lower(),
                        "type": "file",
                    })
            except Exception as e:
                logger.warning(f"Failed to import associated attachments from {att_dir}: {e}")

        new_sheet = WorkSheetData(
            db_id=db_id,
            sheet_id=f"sheet_{db_id or (len(self._all_sheets) + 1)}",
            title=chosen_title,
            category=chosen_cat,
            category_id=chosen_cat_id,
            cycle="수시",
            content_text=content_text,
            hwpx_blob=hwpx_blob,
            attachments=attachments,
        )
        try:
            dest_dir = work_files.category_dir(self._group_no(chosen_cat, chosen_cat_id), self._cat_path(chosen_cat, chosen_cat_id))
            dest_dir.mkdir(parents=True, exist_ok=True)
            target_file = dest_dir / p.name
            if not target_file.exists():
                import shutil
                shutil.copy2(p, target_file)
        except Exception as e:
            logger.warning(f"Failed to copy original file to work dir: {e}")
            self._persist_sheet_file(new_sheet)
        if existing_sheet:
            existing_sheet.content_text = content_text
            existing_sheet.hwpx_blob = hwpx_blob
            existing_sheet.attachments = attachments
            target_to_open = existing_sheet
        else:
            self._all_sheets.append(new_sheet)
            target_to_open = new_sheet
        self._refresh_category_tree()

        # 7. 에디터 로드
        progress.setLabelText("웹에디터로 문서를 로드하고 있습니다...")
        progress.setValue(95)
        QApplication.processEvents()

        self.open_sheet(target_to_open)

        progress.setValue(100)
        QApplication.processEvents()
        progress.close()

    def import_attachment_file(self, file_path: str | Path) -> None:
        """외부 파일 우클릭 시 특정 업무의 첨부파일로 바로 등록"""
        p = Path(file_path)
        if not p.exists():
            QMessageBox.warning(self, "파일 오류", f"선택한 파일을 찾을 수 없습니다:\n{file_path}")
            return

        if not self._all_sheets:
            res = QMessageBox.question(
                self,
                "업무 첨부파일 등록",
                f"등록된 업무 문서가 없습니다.\n'{p.name}' 첨부파일을 위한 새 업무 문서를 생성하시겠습니까?",
                QMessageBox.Yes | QMessageBox.No,
            )
            if res != QMessageBox.Yes:
                return
            self.import_document_file(p)
            return

        dlg = WorkAttachmentChooserDialog(
            parent=self,
            file_path=p,
            sheets=self._all_sheets,
            categories=self._categories,
            palette=self.palette,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        target_sheet = dlg.get_selected_sheet()
        if target_sheet is None:
            self.import_document_file(p)
            return

        self.open_sheet(target_sheet)
        self._add_attachment_path(p)
        QMessageBox.information(
            self,
            "첨부파일 등록 완료",
            f"'{p.name}' 파일이\n[{target_sheet.category}] '{target_sheet.title}' 업무의 첨부파일로 안전하게 보관되었습니다.",
        )

    def import_work_tree_snapshot(self, root: Path) -> None:
        """업무 인수인계 자료(번호 그룹 폴더 1·2·3, attachments, templates, work.json)를 불러온다."""
        import json

        if not self.repository:
            return
        root = Path(root)
        group_dirs = sorted(
            [p for p in root.iterdir() if p.is_dir() and p.name.isdigit()],
            key=lambda p: int(p.name),
        )
        if not group_dirs:
            QMessageBox.information(self, "불러오기", "번호로 된 업무 그룹 폴더(1, 2, 3 …)가 없습니다.")
            return

        # 업무 인수인계 자료 확인 (트리 + 연계 현황)
        confirm = WorkSnapshotImportDialog(self, root, palette=self.palette)
        if confirm.exec() != QDialog.DialogCode.Accepted:
            return
        total_docs = max(1, int(confirm.total_docs))
        choices = confirm.choices

        wj: dict = {}
        wj_path = root / "work.json"
        if wj_path.is_file():
            try:
                wj = json.loads(wj_path.read_text(encoding="utf-8"))
            except Exception:
                wj = {}

        group_names: dict[int, str] = {}
        for g in wj.get("groups", []) or []:
            try:
                group_names[int(g.get("id"))] = str(g.get("name") or g.get("id"))
            except Exception:
                continue

        # 1) 그룹(하단 탭) 매칭/생성 — work.json groups 이름 사용
        tabs = list(self._category_tabs)
        # 앱 첫 실행의 빈 기본 탭(이름이 숫자)은 첫 그룹 탭으로 재사용한다
        if len(tabs) == 1 and str(tabs[0].get("name", "")).strip().isdigit():
            try:
                has_cats = bool(self.repository.list_work_categories(tab_id=int(tabs[0]["id"])))
            except Exception:
                has_cats = True
            if not has_cats:
                first_gid = int(group_dirs[0].name)
                tabs[0]["name"] = group_names.get(first_gid) or str(first_gid)
        tab_by_name = {str(t.get("name")): t for t in tabs}
        next_id = max([int(t.get("id") or 0) for t in tabs], default=0) + 1
        tab_of_dir: dict[Path, dict] = {}
        for gd in group_dirs:
            gid = int(gd.name)
            gname = group_names.get(gid) or gd.name
            if gname in tab_by_name:
                tab = tab_by_name[gname]
            elif any(int(t.get("id") or 0) == gid for t in tabs):
                tab = {"id": next_id, "name": gname}
                next_id += 1
                tabs.append(tab)
            else:
                tab = {"id": gid, "name": gname}
                tabs.append(tab)
            tab_by_name[gname] = tab
            tab_of_dir[gd] = tab
        self._category_tabs = tabs
        self._save_category_tabs()

        # 2) 기존 분류 재사용 맵
        cat_map: dict[tuple[int, int | None, str], int] = {}
        for t in tabs:
            try:
                for c in self.repository.list_work_categories(tab_id=int(t["id"])):
                    cat_map[(int(t["id"]), c.get("parent_id"), str(c["name"]))] = int(c["id"])
            except Exception:
                continue

        def get_cat(tab_id: int, name: str, parent_id: int | None) -> int:
            key = (int(tab_id), parent_id, name)
            if key in cat_map:
                return cat_map[key]
            order = sum(1 for k in cat_map if k[0] == int(tab_id) and k[1] == parent_id) + 1
            cid = self.repository.add_work_category(name, sort_order=order, parent_id=parent_id, tab_id=int(tab_id))
            cat_map[key] = int(cid)
            return int(cid)

        # 3) work.json 문서 메타
        meta = {str(d.get("title")): d for d in (wj.get("documents") or []) if d.get("title")}
        try:
            bookmarks_all = json.loads(self.repository.get_setting("work_sheet_bookmarks", "{}"))
        except Exception:
            bookmarks_all = {}
        if not isinstance(bookmarks_all, dict):
            bookmarks_all = {}

        supported = {
            ".hwpx", ".hwp", ".txt", ".md", ".xlsx", ".xls", ".pptx", ".ppt",
            ".docx", ".doc", ".pdf", ".csv", ".json", ".xml", ".html",
        }
        system_dirs = {"attachments", "templates", "browser"}
        stats = {
            "groups": 0, "categories": 0, "docs": 0, "attachments": 0,
            "schedules": 0, "tasks": 0, "skipped": 0, "overwritten": 0, "renamed": 0,
        }
        processed_titles: set[str] = set()

        processed = 0
        progress = QProgressDialog("업무 인수인계 자료를 등록하는 중입니다...", "취소", 0, total_docs, self)
        progress.setWindowTitle("업무 인수인계 진행")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.resize(scale_px(480), scale_px(130))
        progress.show()
        QApplication.processEvents()

        def import_attachments(wid: int, att_dir: Path) -> None:
            if not att_dir.is_dir():
                return
            existing = {
                (str(a.get("folder_path") or ""), str(a.get("file_name") or ""))
                for a in self.repository.list_work_attachments(wid)
            }
            for a in sorted(att_dir.rglob("*")):
                if a.is_dir():
                    continue
                rel = a.parent.relative_to(att_dir).as_posix()
                if rel == ".":
                    rel = ""
                if (rel, a.name) in existing:
                    continue
                try:
                    pth, size_str, name = self.repository.copy_work_attachment_file(wid, a, subfolder=rel)
                    text = ""
                    if a.suffix.lower() in (".txt", ".md", ".csv", ".json", ".xml", ".html"):
                        try:
                            text = a.read_text(encoding="utf-8", errors="ignore")
                        except Exception:
                            text = ""
                    self.repository.add_work_attachment(
                        work_id=wid, file_name=name, file_path=pth, file_size=size_str,
                        file_type=a.suffix.lower(), folder_path=rel, extracted_text=text,
                    )
                    stats["attachments"] += 1
                    existing.add((rel, name))
                except Exception as e:
                    logger.warning("snapshot attachment failed (%s): %s", a, e)

        def restore_meta(wid: int, meta_title: str, work_title: str | None = None) -> None:
            dm = meta.get(meta_title)
            if not dm:
                return
            effective_title = work_title or meta_title
            try:
                existing_sched = {
                    (str(e.title or ""), str(e.start_date or ""))
                    for e in self.repository.list_entries_for_work(work_id=wid)
                }
            except Exception:
                existing_sched = set()
            try:
                global_rows = self.repository.connection.execute(
                    "SELECT id, title, start_date FROM entries WHERE entry_type = 'schedule'"
                ).fetchall()
                global_sched = {
                    (str(r["title"] or ""), str(r["start_date"] or "")[:10]): int(r["id"])
                    for r in global_rows
                }
            except Exception:
                global_sched = {}
            for s in dm.get("schedules", []) or []:
                s_title = str(s.get("title") or "")
                s_start = str(s.get("start_date") or "")
                key = (s_title, s_start[:10])
                if key in existing_sched:
                    continue
                existing_id = global_sched.get(key)
                if existing_id:
                    # 같은 제목·날짜 일정이 이미 있으면 새로 만들지 않고 현재 업무에 연결만 한다.
                    try:
                        self.repository.link_entry_to_work(
                            work_id=wid, entry_id=existing_id, entry_type="schedule"
                        )
                    except Exception as e:
                        logger.warning("snapshot schedule link failed (%s): %s", s_title, e)
                    existing_sched.add(key)
                    continue
                try:
                    new_id = self.repository.add_entry(
                        start_date=s_start, end_date=s.get("end_date", ""),
                        title=s_title, content_text=s.get("content_text", ""),
                        color=s.get("color", ""),
                        reminder_minutes=int(s.get("reminder_minutes", 0) or 0),
                        cycle=s.get("cycle", "수시"),
                        work_id=wid, work_title=effective_title,
                    )
                    global_sched[key] = int(new_id)
                    existing_sched.add(key)
                    stats["schedules"] += 1
                except Exception as e:
                    logger.warning("snapshot schedule failed (%s): %s", s_title, e)

            try:
                existing_tasks = {
                    str(e.title or "")
                    for e in self.repository.list_linked_entries_for_work(work_id=wid, entry_type="task")
                }
            except Exception:
                existing_tasks = set()
            for t in dm.get("linked_tasks", []) or []:
                t_title = str(t.get("title") or "")
                if not t_title or t_title in existing_tasks:
                    continue
                try:
                    eid = self.repository.add_entry(
                        start_date=t.get("start_date", ""), end_date="",
                        title=t_title, content_text="", is_task=True,
                        category=t.get("category", ""),
                        work_id=wid, work_title=effective_title,
                        assignee=t.get("assignee", ""), department=t.get("department", ""),
                    )
                    self.repository.link_entry_to_work(work_id=wid, entry_id=eid, entry_type="task")
                    existing_tasks.add(t_title)
                    stats["tasks"] += 1
                except Exception as e:
                    logger.warning("snapshot linked task failed (%s): %s", t_title, e)

            bms = dm.get("bookmarks") or []
            if bms:
                # 샘플 자료의 책갈피를 정답으로 삼아 기존 값(이전 가져오기·ID 재사용으로 남은 값)을 교체한다.
                bookmarks_all[f"db_{wid}"] = [
                    str(x).strip() for x in bms if str(x).strip()
                ]

        def walk(group_dir: Path, tab: dict, d: Path, parent_id: int | None, parts: list[str], group_no: str) -> None:
            nonlocal processed
            try:
                entries = list(d.iterdir())
            except Exception:
                return
            subdirs = sorted(
                [x for x in entries if x.is_dir() and x.name.lower() not in system_dirs and not x.name.startswith(".")],
                key=lambda p: p.name,
            )
            files = sorted(
                [x for x in entries if x.is_file() and x.suffix.lower() in supported and not x.name.startswith("~$")],
                key=lambda p: p.name,
            )
            for sub in subdirs:
                before = len(cat_map)
                cid = get_cat(int(tab["id"]), sub.name, parent_id)
                walk(group_dir, tab, sub, cid, parts + [sub.name], group_no)
                stats["categories"] += len(cat_map) - before
            for f in files:
                if progress.wasCanceled():
                    return
                processed += 1
                progress.setValue(processed)
                progress.setLabelText(f"[{processed}/{total_docs}] '{f.stem}' 인수인계 중...")
                QApplication.processEvents()
                cat_path = "/".join(parts)
                rel_key = f.relative_to(root).as_posix()
                policy = str(choices.get(rel_key) or "skip")

                dest_dir = work_files.category_dir(str(tab["id"]), cat_path or str(tab["name"]))
                dest_dir.mkdir(parents=True, exist_ok=True)
                base_target = dest_dir / f.name

                row = self.repository.connection.execute(
                    "SELECT id, assignee, deadline FROM work_items WHERE category_id = ? AND title = ?",
                    (parent_id, f.stem),
                ).fetchone()
                is_duplicate = row is not None or base_target.exists()

                if is_duplicate and policy == "skip":
                    stats["skipped"] += 1
                    continue

                title_for_work = f.stem
                if is_duplicate and policy == "rename":
                    n = 2
                    while True:
                        candidate = f"{f.stem} ({n})"
                        cand_row = self.repository.connection.execute(
                            "SELECT 1 FROM work_items WHERE category_id = ? AND title = ?",
                            (parent_id, candidate),
                        ).fetchone()
                        cand_target = dest_dir / f"{candidate}{f.suffix}"
                        if cand_row is None and not cand_target.exists():
                            title_for_work = candidate
                            break
                        n += 1
                    stats["renamed"] += 1
                elif is_duplicate and policy == "overwrite":
                    stats["overwritten"] += 1

                assignee = (row["assignee"] if row else "") or ""
                deadline = (row["deadline"] if row else "") or ""
                try:
                    text, _blob = extract_document_content(f)
                except Exception:
                    text = ""
                wid = self.repository.upsert_work_item(
                    work_id=None, title=title_for_work,
                    category_name=(parts[-1] if parts else str(tab["name"])),
                    category_id=parent_id, cycle="수시",
                    assignee=assignee, deadline=deadline,
                    content_text=text or "", hwpx_blob=None,
                    sort_order=len(processed_titles) + 1,
                )
                processed_titles.add(title_for_work)
                stats["docs"] += 1

                target = dest_dir / f"{title_for_work}{f.suffix}"
                try:
                    if (not target.exists()) or (is_duplicate and policy in ("overwrite", "rename")):
                        shutil.copy2(f, target)
                except Exception as e:
                    logger.warning("snapshot copy failed (%s): %s", f, e)

                snap_att = root / "attachments" / group_no
                if parts:
                    snap_att = snap_att.joinpath(*parts)
                snap_att = snap_att / f.stem
                import_attachments(wid, snap_att)
                restore_meta(wid, f.stem, title_for_work)

        for gd, tab in tab_of_dir.items():
            walk(gd, tab, gd, None, [], gd.name)
            stats["groups"] += 1

        was_canceled = progress.wasCanceled()
        progress.setValue(total_docs)
        progress.close()

        # 4) 템플릿 병합
        tpl_src = root / "templates"
        if tpl_src.is_dir():
            try:
                dst = work_files.work_templates_root()
                for item in tpl_src.iterdir():
                    target = dst / item.name
                    if item.is_dir():
                        shutil.copytree(item, target, dirs_exist_ok=True)
                    else:
                        shutil.copy2(item, target)
            except Exception as e:
                logger.warning("snapshot templates failed: %s", e)

        # 5) 브라우저 메모 병합
        try:
            memos = wj.get("browser_memos") or []
            if memos:
                work_files.merge_browser_memos(memos)
        except Exception:
            pass

        if bookmarks_all:
            try:
                self.repository.set_setting("work_sheet_bookmarks", json.dumps(bookmarks_all, ensure_ascii=False))
            except Exception:
                pass
        self.repository.save()

        # 6) UI 갱신
        self._active_category_tab_id = int(tabs[0]["id"]) if tabs else 1
        self._load_data_from_db()
        self._render_category_tab_bar()
        self._refresh_category_combos()
        self._refresh_category_tree()

        extra_lines = ""
        if stats["skipped"]:
            extra_lines += f"• 건너뜀: {stats['skipped']}건\n"
        if stats["overwritten"]:
            extra_lines += f"• 덮어씀: {stats['overwritten']}건\n"
        if stats["renamed"]:
            extra_lines += f"• 이름 바꿔 생성: {stats['renamed']}건\n"

        if was_canceled:
            QMessageBox.information(
                self,
                "업무 인수인계 중단",
                f"인수인계를 중단했습니다.\n\n"
                f"• 지금까지 반영한 업무 문서: {stats['docs']}건\n"
                f"• 분류: {stats['categories']}개\n"
                f"• 첨부파일: {stats['attachments']}건\n"
                f"• 연계 일정: {stats['schedules']}건\n"
                f"• 연계 문서: {stats['tasks']}건\n"
                f"{extra_lines}",
            )
        else:
            QMessageBox.information(
                self,
                "업무 인수인계 완료",
                f"업무 인수인계를 완료했습니다.\n\n"
                f"• 업무 그룹(탭): {stats['groups']}개\n"
                f"• 분류: {stats['categories']}개\n"
                f"• 업무 문서: {stats['docs']}건\n"
                f"• 첨부파일: {stats['attachments']}건\n"
                f"• 연계 일정: {stats['schedules']}건\n"
                f"• 연계 문서: {stats['tasks']}건\n"
                f"{extra_lines}",
            )

    def import_work_folder(
        self,
        folder_path: str | Path,
        *,
        initial_cat_name: str = "",
        initial_copy_att: bool = True,
        auto_run_ai: bool = False,
    ) -> None:
        """
        탐색기에서 폴더 우클릭 '업무로 등록' 또는 [불러오기]->폴더 선택 시 호출:
        - 사전 분석 모달(FolderWorkImportDialog)을 통해 하위 폴더 수, 파일 수, 확장자 필터 및 AI 업무분류 자동 정리 제공
        - AI 자동 분류 적용 시 파일별 배정된 업무분류로 자동 정리하여 등록
        - 진행률(QProgressDialog)을 표시하여 장시간 작업 상태 안내
        """
        root_dir = Path(folder_path)
        if not root_dir.exists() or not root_dir.is_dir():
            QMessageBox.warning(self, "폴더 오류", f"유효한 폴더를 찾을 수 없습니다:\n{folder_path}")
            return

        # work/1·2·3 + attachments + templates 형태의 인수인계 자료면 그룹(탭)까지 복원한다
        if is_work_tree_snapshot(root_dir):
            self.import_work_tree_snapshot(root_dir)
            return

        active_cat_names = [
            c["name"] for c in self._category_rows if c.get("tab_id", 1) == self._active_category_tab_id
        ]
        dlg = FolderWorkImportDialog(
            parent=self,
            folder_path=root_dir,
            palette=self.palette,
            existing_categories=active_cat_names,
            initial_category_name=initial_cat_name,
            initial_copy_attachments=initial_copy_att,
            auto_run_ai=auto_run_ai,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        selected_exts = dlg.get_selected_extensions()
        conflict_actions = dlg.get_conflict_actions()
        copy_as_att = dlg.should_copy_attachments()
        import_schedules = dlg.should_import_schedules()
        import_tasks = dlg.should_import_linked_tasks()
        import_bookmarks = dlg.should_import_bookmarks()
        import_browser_memos = dlg.should_import_browser_memos()
        file_cat_map = dlg.get_file_category_map()

        all_files = [
            f for f in sorted(root_dir.rglob("*"))
            if f.is_file()
            and not is_inside_attachment_folder(f)
            and f.name.lower() != "work.json"
            and not any(
                part.lower() in ("attachments", "templates", "browser")
                for part in f.relative_to(root_dir).parts[:-1]
            )
            and (f.suffix.lower() in selected_exts or (not f.suffix and ("확장자 없음" in selected_exts or "(확장자 없음)" in selected_exts)))
        ]
        if not all_files:
            QMessageBox.information(self, "알림", f"'{root_dir.name}' 폴더 내에 선택한 형식({', '.join(selected_exts)})의 파일이 없습니다.")
            return

        total_files = len(all_files)
        progress = QProgressDialog("업무 폴더를 가져오는 중입니다...", "취소", 0, total_files, self)
        progress.setWindowTitle("업무 폴더 일괄 등록")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setValue(0)
        progress.resize(460, 130)
        progress.show()
        QApplication.processEvents()

        # work.json 및 브라우저 메모(browser/page_memos.json) 감지 및 연동 데이터 준비
        docs_meta_map: dict[str, dict] = {}
        try:
            wj_file = root_dir / "work.json"
            if wj_file.exists():
                wj_data = json.loads(wj_file.read_text(encoding="utf-8"))
                for dm in wj_data.get("documents", []):
                    t = dm.get("title")
                    if t:
                        docs_meta_map[t] = dm
                # 브라우저 메모 복원 (work.json 내 browser_memos)
                if import_browser_memos:
                    wj_memos = wj_data.get("browser_memos", [])
                    if wj_memos:
                        work_files.merge_browser_memos(wj_memos)
            if import_browser_memos:
                browser_file = root_dir / "browser" / "page_memos.json"
                if browser_file.exists():
                    work_files.import_browser_memos_from_file(browser_file)
        except Exception as ex:
            logger.warning("Failed to parse work.json or restore browser memos during import: %s", ex)

        # 활성 탭의 기존 분류 캐시 (parent_id, 이름) -> id
        cat_index: dict[tuple[int | None, str], int | None] = {}
        for c in self._category_rows:
            if c.get("tab_id", 1) == self._active_category_tab_id and c.get("name"):
                cat_index[(c.get("parent_id"), str(c["name"]).strip())] = c.get("id")

        def ensure_cat(name: str, parent_id: int | None = None) -> int | None:
            key = (parent_id, name.strip())
            if cat_index.get(key):
                return cat_index[key]
            if not self.repository:
                return None
            cid = self.repository.add_work_category(
                name.strip(),
                sort_order=len(cat_index) + 1,
                parent_id=parent_id,
                tab_id=self._active_category_tab_id,
            )
            cat_index[key] = cid
            self._category_rows.append({
                "id": cid, "name": name.strip(), "parent_id": parent_id,
                "tab_id": self._active_category_tab_id,
            })
            return cid

        def ensure_cat_path(path_str: str) -> tuple[str, int | None]:
            parts = [p.strip() for p in str(path_str or "").replace("\\", "/").split("/") if p.strip()]
            if not parts:
                parts = [root_dir.name]
            parent: int | None = None
            for part in parts:
                parent = ensure_cat(part, parent)
            return "/".join(parts), parent

        imported_sheets: list[WorkSheetData] = []
        skipped_existing = 0

        for i, file_p in enumerate(all_files):
            if progress.wasCanceled():
                break

            progress.setLabelText(f"[{i + 1}/{total_files}] '{file_p.name}' 등록 중...")
            progress.setValue(i)
            QApplication.processEvents()

            doc_title = file_p.stem
            try:
                rel_cat = file_p.parent.relative_to(root_dir).as_posix()
            except Exception:
                rel_cat = ""
            default_cat = rel_cat if rel_cat not in (".", "") else root_dir.name
            cat_name, cat_id = ensure_cat_path((file_cat_map.get(str(file_p)) or "").strip() or default_cat)
            cat_label = cat_name.split("/")[-1] if cat_name else root_dir.name

            # 행별 중복 처리: 건너뛰기 / 덮어쓰기 / 이름 바꿔 복사
            dest_grp = str(self._active_category_tab_id or self._group_no(cat_label, cat_id))
            dest_catp = self._cat_path(cat_label, cat_id)
            dest_dir = work_files.category_dir(dest_grp, dest_catp)
            target_file = dest_dir / file_p.name
            action = conflict_actions.get(str(file_p), "none")
            if action == "skip" and target_file.exists():
                skipped_existing += 1
                continue
            if action == "rename" and target_file.exists():
                target_file = work_files.unique_path(target_file)
                doc_title = target_file.stem
            overwrite = action == "overwrite"

            is_drm, drm_vendor = check_document_drm(file_p)
            content_text = ""
            hwpx_blob = None
            if is_drm:
                com_text, com_hwpx = try_extract_via_hwp_com(file_p)
                if com_text or com_hwpx:
                    content_text, hwpx_blob = com_text, com_hwpx
                else:
                    content_text = (
                        f"[사내 보안(DRM) 암호화 문서]\n\n"
                        f"• 파일명: {file_p.name}\n"
                        f"• 감지된 보안 솔루션: {drm_vendor}\n\n"
                        "한글(HWP) 정품 프로그램에서 문서를 열고 내용 복사(Ctrl+A, Ctrl+C) 후 여기에 붙여넣기(Ctrl+V)하세요.\n"
                        "원본 암호화 파일은 우측 첨부파일에 안전하게 보관되었습니다."
                    )
                    hwpx_blob = None
                    copy_as_att = True
            else:
                content_text, hwpx_blob = extract_document_content(file_p)

            existing_row = None
            if self.repository and cat_id is not None and action != "rename":
                existing_row = self.repository.connection.execute(
                    "SELECT id FROM work_items WHERE category_id = ? AND title = ?",
                    (cat_id, doc_title),
                ).fetchone()
            existing_id = int(existing_row["id"]) if existing_row else None

            db_id = None
            if self.repository:
                db_id = self.repository.upsert_work_item(
                    work_id=existing_id,
                    title=doc_title,
                    category_name=cat_label,
                    category_id=cat_id,
                    cycle="수시",
                    content_text=content_text,
                    hwpx_blob=hwpx_blob,
                    sort_order=len(self._all_sheets) + len(imported_sheets) + 1,
                )

            attachments = []
            existing_atts: dict[tuple[str, str], int] = {}
            if self.repository and db_id:
                try:
                    existing_atts = {
                        (str(a.get("folder_path") or ""), str(a.get("file_name") or "")): int(a.get("id"))
                        for a in self.repository.list_work_attachments(db_id)
                    }
                except Exception:
                    existing_atts = {}
            if copy_as_att and self.repository and db_id:
                key = ("", file_p.name)
                if key not in existing_atts or overwrite:
                    try:
                        if key in existing_atts:
                            try:
                                self.repository.delete_work_attachment(existing_atts[key], delete_file=True)
                            except Exception:
                                pass
                        dest_path, size_str, dest_name = self.repository.copy_work_attachment_file(db_id, file_p)
                        att_id = self.repository.add_work_attachment(
                            work_id=db_id,
                            file_name=dest_name,
                            file_path=dest_path,
                            file_size=size_str,
                            file_type=file_p.suffix.lower(),
                        )
                        attachments.append({
                            "id": att_id,
                            "name": dest_name,
                            "path": dest_path,
                            "size": size_str,
                            "folder_path": "",
                            "file_type": file_p.suffix.lower(),
                            "type": "file",
                        })
                    except Exception as e:
                        logger.warning(f"Failed to copy attachment for imported doc {file_p}: {e}")

            # attachments/{문서명}/ 폴더가 있으면 하위 파일 자동 복사 및 복원
            att_dir = find_associated_attachment_dir(file_p, root_dir)
            if att_dir and self.repository and db_id:
                try:
                    for att_item in sorted(att_dir.rglob("*")):
                        if att_item.is_dir():
                            continue
                        rel_sub = str(att_item.relative_to(att_dir).parent).replace("\\", "/")
                        if rel_sub == ".":
                            rel_sub = ""
                        key = (rel_sub, att_item.name)
                        if key in existing_atts:
                            if not overwrite:
                                continue
                            try:
                                self.repository.delete_work_attachment(existing_atts[key], delete_file=True)
                            except Exception:
                                pass
                        dest_p, s_str, d_name = self.repository.copy_work_attachment_file(db_id, att_item, subfolder=rel_sub)
                        a_id = self.repository.add_work_attachment(
                            work_id=db_id,
                            file_name=d_name,
                            file_path=dest_p,
                            file_size=s_str,
                            file_type=att_item.suffix.lower(),
                            folder_path=rel_sub,
                        )
                        attachments.append({
                            "id": a_id,
                            "name": d_name,
                            "path": dest_p,
                            "size": s_str,
                            "folder_path": rel_sub,
                            "file_type": att_item.suffix.lower(),
                            "type": "file",
                        })
                except Exception as e:
                    logger.warning(f"Failed to import associated attachments from {att_dir}: {e}")

            sheet = WorkSheetData(
                db_id=db_id,
                sheet_id=f"sheet_{db_id or (len(self._all_sheets) + len(imported_sheets) + 1)}",
                title=doc_title,
                category=cat_label,
                category_id=cat_id,
                cycle="수시",
                content_text=content_text,
                hwpx_blob=hwpx_blob,
                attachments=attachments,
            )
            # work/ 폴더에 실제 파일 및 분류 폴더를 디스크상에 생성/보존
            try:
                dest_dir.mkdir(parents=True, exist_ok=True)
                if action in ("overwrite", "rename") or not target_file.exists():
                    import shutil
                    shutil.copy2(file_p, target_file)
            except Exception as e:
                logger.warning(f"Failed to copy original file to work dir: {e}")
            # work.json 기반 연계 데이터 복원 (일정, 문서, 북마크)
            doc_meta = None if action == "rename" else (docs_meta_map.get(doc_title) or docs_meta_map.get(file_p.stem))
            if doc_meta:
                # 1) 연계 일정 복원
                schedules_to_restore = doc_meta.get("schedules", [])
                if import_schedules and schedules_to_restore and self.repository and db_id:
                    try:
                        existing_sched = {
                            (str(e.title or ""), str(e.start_date or ""))
                            for e in self.repository.list_entries_for_work(work_id=db_id)
                        }
                    except Exception:
                        existing_sched = set()
                    try:
                        global_rows = self.repository.connection.execute(
                            "SELECT id, title, start_date FROM entries WHERE entry_type = 'schedule'"
                        ).fetchall()
                        global_sched = {
                            (str(r["title"] or ""), str(r["start_date"] or "")[:10]): int(r["id"])
                            for r in global_rows
                        }
                    except Exception:
                        global_sched = {}
                    for s_item in schedules_to_restore:
                        s_title = s_item.get("title", "")
                        s_start = str(s_item.get("start_date", ""))
                        key = (str(s_title), s_start[:10])
                        if key in existing_sched:
                            continue
                        existing_id = global_sched.get(key)
                        if existing_id:
                            try:
                                self.repository.link_entry_to_work(
                                    work_id=db_id, entry_id=existing_id, entry_type="schedule"
                                )
                            except Exception as ex:
                                logger.warning(f"Failed to link existing schedule for '{doc_title}': {ex}")
                            existing_sched.add(key)
                            continue
                        try:
                            new_id = self.repository.add_entry(
                                start_date=s_item.get("start_date", ""),
                                end_date=s_item.get("end_date", ""),
                                title=s_item.get("title", ""),
                                content_text=s_item.get("content_text", ""),
                                is_lunar=bool(s_item.get("is_lunar", False)),
                                is_event=bool(s_item.get("is_event", False)),
                                is_task=bool(s_item.get("is_task", False)),
                                repeat_rule=s_item.get("repeat_rule", "none"),
                                category=s_item.get("category", ""),
                                color=s_item.get("color", "#2563EB"),
                                reminder_minutes=int(s_item.get("reminder_minutes", 0)),
                                cycle=s_item.get("cycle", "수시"),
                                source_type=s_item.get("source_type", "schedule"),
                                work_id=db_id,
                                work_title=doc_title,
                            )
                            global_sched[key] = int(new_id)
                            existing_sched.add(key)
                        except Exception as ex:
                            logger.warning(f"Failed to restore schedule for '{doc_title}': {ex}")

                # 2) 연계 문서(Task) 복원
                tasks_to_restore = doc_meta.get("linked_tasks", [])
                if import_tasks and tasks_to_restore and self.repository and db_id:
                    try:
                        existing_tasks = {
                            str(e.title or "")
                            for e in self.repository.list_linked_entries_for_work(work_id=db_id, entry_type="task")
                        }
                    except Exception:
                        existing_tasks = set()
                    for t_item in tasks_to_restore:
                        try:
                            t_title = t_item.get("title", "")
                            t_eid = t_item.get("entry_id")
                            if t_title and str(t_title) in existing_tasks:
                                continue
                            if t_eid and self.repository.get_entry(t_eid):
                                self.repository.link_entry_to_work(work_id=db_id, entry_id=t_eid, entry_type="task")
                            elif t_title:
                                import datetime as _dt
                                new_eid = self.repository.add_entry(
                                    start_date=t_item.get("start_date") or _dt.date.today().isoformat(),
                                    end_date="",
                                    title=t_title,
                                    content_text="",
                                    is_task=True,
                                    category=t_item.get("category", ""),
                                    work_id=db_id,
                                    work_title=doc_title,
                                    assignee=t_item.get("assignee", ""),
                                    department=t_item.get("department", ""),
                                    )
                                self.repository.link_entry_to_work(work_id=db_id, entry_id=new_eid, entry_type="task")
                        except Exception as ex:
                            logger.warning(f"Failed to restore linked task for '{doc_title}': {ex}")

                # 3) 하이라이트 북마크 복원
                bookmarks_to_restore = doc_meta.get("bookmarks", [])
                if import_bookmarks and bookmarks_to_restore:
                    try:
                        self._save_sheet_bookmarks(sheet, bookmarks_to_restore)
                    except Exception as ex:
                        logger.warning(f"Failed to restore bookmarks for '{doc_title}': {ex}")

            existing_sheet = next((s for s in self._all_sheets if s.db_id == db_id), None) if db_id else None
            if existing_sheet is not None:
                existing_sheet.category = cat_label
                existing_sheet.category_id = cat_id
                existing_sheet.content_text = content_text
                existing_sheet.hwpx_blob = hwpx_blob
                existing_sheet.attachments = attachments
            else:
                imported_sheets.append(sheet)

        progress.setValue(total_files)

        self._all_sheets.extend(imported_sheets)
        self._load_categories_from_db()
        self._refresh_category_combos()
        self._refresh_category_tree()

        if imported_sheets:
            self.open_sheet(imported_sheets[0])
        if imported_sheets or skipped_existing:
            cat_count = len({s.category for s in imported_sheets})
            msg = f"신규 문서 {len(imported_sheets)}건이 {cat_count}개 업무분류로 등록되었습니다."
            if skipped_existing:
                msg += f"\n기존 항목 {skipped_existing}건은 건너뛰었습니다."
            QMessageBox.information(self, "업무 등록 완료", msg)

    def _on_import_menu(self) -> None:
        """상단 [불러오기] 버튼 클릭 시 불러오기 마법사 실행"""
        dlg = WorkImportWizardDialog(
            parent=self,
            categories=self._categories,
            palette=self.palette,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        mode = dlg.get_mode()
        copy_att = dlg.get_copy_attachment()

        if mode == WorkImportWizardDialog.MODE_FOLDER:
            folder = dlg.get_folder()
            if folder:
                self.import_work_folder(
                    folder,
                    initial_cat_name=dlg.get_category_name(),
                    initial_copy_att=copy_att,
                    auto_run_ai=dlg.get_use_ai_classify(),
                )
        else:
            target_cat = dlg.get_target_category()
            target_cat_id = None
            for cat in self._category_rows:
                if cat["name"] == target_cat:
                    target_cat_id = cat["id"]
                    break
            for p in dlg.get_files():
                self.import_document_file(
                    p,
                    target_cat_name=target_cat,
                    target_cat_id=target_cat_id,
                )

    def _on_export_wizard(self) -> None:
        """상단 [내보내기] 버튼 클릭 시 내보내기 마법사 다이얼로그 실행"""
        self._save_current_sheet_data()
        dlg = WorkExportWizardDialog(
            parent=self,
            sheets=self._all_sheets,
            categories=self._category_rows,
            palette=self.palette,
            tabs=self._category_tabs,
            repository=self.repository,
        )
        dlg.exec()

    def _check_first_time_context_menu_prompt(self) -> None:
        """업무 관리 첫 진입 시 윈도우 탐색기 연동 여부 안내 모달 표시 (1회 안내)"""
        if not self.repository:
            return
        if self.repository.get_setting("work_context_menu_prompted", "0") != "0":
            return

        dlg = WorkContextMenuGuideDialog(parent=self, palette=self.palette)
        accepted = (dlg.exec() == QDialog.DialogCode.Accepted)
        if accepted:
            from taskcalendar.desktop_services import register_explorer_context_menus
            register_explorer_context_menus()
            self.repository.set_setting("work_enable_context_menu", "1")
            self.repository.set_setting("work_context_menu_prompted", "1")
            self.repository.save()
            QMessageBox.information(
                self,
                "연동 완료",
                "파일 탐색기 우클릭 메뉴가 등록되었습니다.\n문서 또는 폴더를 우클릭하여 업무로 바로 등록할 수 있습니다.\n\n(상단 [설정] 버튼에서 언제든 변경할 수 있습니다)",
            )
        else:
            if dlg.is_dont_ask_checked():
                self.repository.set_setting("work_context_menu_prompted", "1")
            self.repository.set_setting("work_enable_context_menu", "0")
            self.repository.save()

    def _open_work_settings(self) -> None:
        """업무 관리 및 탐색기 연동 환경설정 창 열기"""
        if self.main_window and hasattr(self.main_window, "_open_settings"):
            self.main_window._open_settings(initial_tab="work")
        elif self.repository:
            from taskcalendar.qt_dialogs import SettingsDialog
            from taskcalendar.desktop_services import default_shortcut, default_memo_shortcut
            dlg = SettingsDialog(
                self,
                current_theme="default",
                current_shortcut=self.repository.get_setting("toggle_shortcut", default_shortcut()),
                auto_start_enabled=False,
                sticker_animation_enabled=True,
                hide_completed_on_calendar=True,
                auto_backup_enabled=True,
                auto_backup_interval_days=1,
                auto_backup_keep_count=5,
                db_path=self.repository.db_path,
                current_memo_shortcut=self.repository.get_setting("memo_toggle_shortcut", default_memo_shortcut()),
                initial_tab="work",
                work_enable_context_menu=self.repository.get_setting("work_enable_context_menu", "0") == "1",
                work_copy_attachments_default=self.repository.get_setting("work_copy_attachments_default", "1") != "0",
                work_delete_attachments_default=self.repository.get_setting("work_delete_attachments_default", "1") != "0",
                work_default_cycle=self.repository.get_setting("work_default_cycle", "수시"),
            )
            if dlg.exec() and dlg.result:
                if "work_enable_context_menu" in dlg.result:
                    new_ctx = bool(dlg.result["work_enable_context_menu"])
                    self.repository.set_setting("work_enable_context_menu", "1" if new_ctx else "0")
                    from taskcalendar.desktop_services import register_explorer_context_menus, unregister_explorer_context_menus
                    if new_ctx:
                        register_explorer_context_menus()
                    else:
                        unregister_explorer_context_menus()
                if "work_copy_attachments_default" in dlg.result:
                    self.repository.set_setting("work_copy_attachments_default", "1" if dlg.result["work_copy_attachments_default"] else "0")
                if "work_delete_attachments_default" in dlg.result:
                    self.repository.set_setting("work_delete_attachments_default", "1" if dlg.result["work_delete_attachments_default"] else "0")
                if "work_default_cycle" in dlg.result:
                    self.repository.set_setting("work_default_cycle", str(dlg.result["work_default_cycle"]))
                self.repository.save()

    def import_attachment_folder(self, folder_path: str | Path) -> None:
        """
        탐색기에서 폴더 우클릭 '업무 첨부파일로 등록' 시 호출:
        - 등록할 대상 업무 시트를 선택하고
        - 폴더 전체(하위 폴더 포함)를 해당 업무의 첨부파일 계층 구조로 복사
        - 진행률(QProgressDialog) 표시
        """
        root_dir = Path(folder_path)
        if not root_dir.exists() or not root_dir.is_dir():
            QMessageBox.warning(self, "폴더 오류", f"유효한 폴더를 찾을 수 없습니다:\n{folder_path}")
            return

        if not self._all_sheets:
            res = QMessageBox.question(
                self,
                "업무 첨부파일 등록",
                f"등록된 업무 문서가 없습니다.\n'{root_dir.name}' 폴더를 업무(문서)로 등록하시겠습니까?",
                QMessageBox.Yes | QMessageBox.No,
            )
            if res == QMessageBox.Yes:
                self.import_work_folder(root_dir)
            return

        dlg = WorkAttachmentChooserDialog(
            parent=self,
            file_path=root_dir,
            sheets=self._all_sheets,
            categories=self._categories,
            palette=self.palette,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        target_sheet = dlg.get_selected_sheet()
        if target_sheet is None:
            return

        self.open_sheet(target_sheet)
        self._import_folder_into_attachments(target_sheet, root_dir, parent_subfolder="")
        QMessageBox.information(
            self,
            "첨부파일 등록 완료",
            f"폴더 '{root_dir.name}'의 파일들이\n[{target_sheet.category}] '{target_sheet.title}' 업무의 첨부파일로 성공적으로 등록되었습니다.",
        )

    # =========================================================================
    # 에디터 서식 및 공공 템플릿
    # =========================================================================

    def _on_title_text_changed(self, text: str) -> None:
        if self._is_loading_sheet or self._active_sheet_index < 0 or self._active_sheet_index >= len(self._open_sheets):
            return
        curr = self._open_sheets[self._active_sheet_index]
        curr.title = text.strip() or "새 업무"
        self._mark_active_sheet_dirty()
        self._refresh_category_tree()

    def _on_meta_cat_changed(self, cat: str) -> None:
        if self._is_loading_sheet or self._active_sheet_index < 0 or self._active_sheet_index >= len(self._open_sheets):
            return
        self._open_sheets[self._active_sheet_index].category = cat
        self._mark_active_sheet_dirty()
        self._refresh_category_tree()

    def _on_meta_cycle_changed(self, cycle: str) -> None:
        if self._is_loading_sheet or self._active_sheet_index < 0 or self._active_sheet_index >= len(self._open_sheets):
            return
        self._open_sheets[self._active_sheet_index].cycle = cycle
        self._mark_active_sheet_dirty()

    def _on_meta_assignee_changed(self, val: str) -> None:
        if self._is_loading_sheet or self._active_sheet_index < 0 or self._active_sheet_index >= len(self._open_sheets):
            return
        self._open_sheets[self._active_sheet_index].assignee = val
        self._mark_active_sheet_dirty()

    def _on_meta_deadline_changed(self, val: str) -> None:
        if self._is_loading_sheet or self._active_sheet_index < 0 or self._active_sheet_index >= len(self._open_sheets):
            return
        self._open_sheets[self._active_sheet_index].deadline = val
        self._mark_active_sheet_dirty()

    def _on_editor_text_changed(self) -> None:
        if self._is_loading_sheet or self._active_sheet_index < 0 or self._active_sheet_index >= len(self._open_sheets):
            return
        self._mark_active_sheet_dirty()
        if hasattr(self, "_law_scan_timer"):
            self._law_scan_timer.start()

    def _on_law_scan_timer_timeout(self) -> None:
        """에디터 내용 변경 디바운스 완료 후 법령 근거 스캔"""
        self._scan_active_sheet_laws()

    def _manual_scan_sheet_laws(self) -> None:
        """메뉴 등에서 수동으로 법령 근거 및 개정 여부 점검 실행"""
        self._scan_active_sheet_laws(show_popup_if_empty=True)

    def _scan_active_sheet_laws(self, show_popup_if_empty: bool = False) -> None:
        """현재 열린 시트에서 법령 근거를 스캔 (UI 블로킹 전혀 없이 비동기 처리)"""
        if not hasattr(self, "law_banner") or self._active_sheet_index < 0 or self._active_sheet_index >= len(self._open_sheets):
            if hasattr(self, "law_banner"):
                self.law_banner.hide()
            return

        sheet = self._open_sheets[self._active_sheet_index]
        content = ""
        try:
            content = self.editor.get_cached_html()
        except Exception:
            pass
        if not content or len(content.strip()) < 5:
            content = sheet.content_text or ""

        if not content or not content.strip():
            self.law_banner.hide()
            if show_popup_if_empty:
                QMessageBox.information(self, "법령 근거 점검", "문서 내용이 비어있어 분석할 수 없습니다.")
            return

        try:
            # 1단계: 메인 스레드에서 정규식으로 즉시 추출 (0.1ms 소요, UI 블로킹 0)
            refs = extract_laws_from_text(content, verify_online=False)
            self._current_law_refs = refs

            if not refs:
                self.law_banner.hide()
                if show_popup_if_empty:
                    QMessageBox.information(
                        self,
                        "법령 근거 점검",
                        "본문에서 감지된 법령 근거(예: 「개인정보 보호법」 제15조 등)가 없습니다.\n\n"
                        "법령명 또는 법령 조문 번호가 포함되어 있는지 확인하세요.",
                    )
                return

            # 이미 모든 항목이 캐시에서 공식명/시행일/조문이 채워져 완성된 상태인지 확인
            valid_cached_refs = [r for r in refs if r.official_name or r.mst]
            all_ready = bool(valid_cached_refs) and all(
                bool(r.latest_enforce_date or r.enforce_date) and (not r.article_no or bool(r.article_text))
                for r in valid_cached_refs
            ) and len(valid_cached_refs) == len(refs)

            if all_ready:
                self._current_law_refs = valid_cached_refs
                self.law_banner.update_references(valid_cached_refs)
                if show_popup_if_empty and valid_cached_refs:
                    self._on_law_compare_requested(valid_cached_refs[0])
                return

            # 미완성 항목이 있는 경우 2단계로 바뀌지 않도록 백그라운드 조회 완료 후 처음부터 완성된 결과만 한 번에 표시
            if self._law_enrich_worker and self._law_enrich_worker.isRunning():
                self._law_enrich_worker.abort()

            self._law_scan_generation += 1
            gen = self._law_scan_generation

            self._law_enrich_worker = LawEnrichWorker(gen, refs, self)
            if show_popup_if_empty:
                self._law_enrich_worker.finished.connect(
                    lambda g, er: (self._on_law_enrich_finished(g, er), self._on_law_compare_requested(er[0]) if er else QMessageBox.information(self, "법령 근거 점검", "본문에서 감지된 법령 근거가 없습니다."))
                )
            else:
                self._law_enrich_worker.finished.connect(self._on_law_enrich_finished)
            self._law_enrich_worker.start()
        except Exception as e:
            logger.warning(f"Error scanning law references: {e}")

    def _on_law_enrich_finished(self, gen: int, enriched_refs: list[LawReference]) -> None:
        """백그라운드 스레드에서 온라인 법령 조회가 완료되었을 때 완성된 배너를 한 번에 표시"""
        if gen != self._law_scan_generation:
            return  # 사용자가 다른 시트로 이동했거나 새로운 타이핑이 시작됨
        valid_refs = [r for r in enriched_refs if r.official_name or r.mst]
        self._current_law_refs = valid_refs
        if hasattr(self, "law_banner"):
            if valid_refs:
                self.law_banner.update_references(valid_refs)
            else:
                self.law_banner.hide()

    def _on_law_compare_requested(self, ref: LawReference) -> None:
        """법령 대조 및 업데이트 다이얼로그 호출"""
        try:
            content = ""
            doc_path = ""
            if 0 <= self._active_sheet_index < len(self._open_sheets):
                active_sheet = self._open_sheets[self._active_sheet_index]
                doc_path = getattr(active_sheet, "file_path", "") or ""
            try:
                content = self.editor.get_cached_html()
            except Exception:
                pass
            if not content:
                if 0 <= self._active_sheet_index < len(self._open_sheets):
                    content = self._open_sheets[self._active_sheet_index].content_text or ""

            clean_text = html.unescape(re.sub(r"<[^>]+>", " ", content or "")).strip()
            # 문서 전체 업무 내용을 전달 (최대 4000자까지 안전하게 전달)
            if len(clean_text) > 4000:
                matched_str = ref.raw_matched or ref.law_name
                idx = clean_text.find(matched_str)
                if idx >= 0:
                    start = max(0, idx - 200)
                    end = min(len(clean_text), start + 3800)
                    context_snippet = clean_text[start:end].strip()
                else:
                    context_snippet = clean_text[:4000].strip()
            else:
                context_snippet = clean_text

            dlg = LawComparisonDialog(
                ref=ref,
                doc_context=context_snippet,
                all_refs=self._current_law_refs,
                on_apply_update=self._apply_law_update_to_editor,
                parent=self,
                doc_path=doc_path,
            )
            dlg.exec()
        except Exception as e:
            logger.error(f"Error opening law comparison dialog: {e}", exc_info=True)
            QMessageBox.warning(self, "법령 대조 안내", f"법령 대조 창을 여는 중 오류가 발생했습니다:\n{e}")

    def _apply_law_update_to_editor(self, original_matched: Any, replacement_text: str = "") -> None:
        """최신 법령 조문을 현재 에디터에 스마트 치환 또는 삽입 (단일 문구 및 복수 문맥 리스트 모두 지원)"""
        try:
            pairs: list[tuple[str, str]] = []
            if isinstance(original_matched, list):
                pairs = [(str(o).strip(), str(r).strip()) for o, r in original_matched if o and r]
            elif original_matched and replacement_text:
                pairs = [(str(original_matched).strip(), str(replacement_text).strip())]

            applied = False
            if pairs and hasattr(self.editor, "apply_text_replacements"):
                try:
                    self.editor.apply_text_replacements(pairs)
                    applied = True
                except Exception as ex:
                    logger.debug(f"apply_text_replacements failed: {ex}")

            if not applied:
                if pairs:
                    fallback_txt = "\n\n".join(r for _, r in pairs)
                    self.editor.insert_text_at_cursor(fallback_txt)
                elif replacement_text:
                    self.editor.insert_text_at_cursor(replacement_text)

            self._mark_active_sheet_dirty()
        except Exception as e:
            logger.error(f"Failed to apply law update: {e}")

    def _open_search_bar(self) -> None:
        """단축키(Ctrl+F)로 검색창 포커스"""
        if hasattr(self, "_left_expanded") and not self._left_expanded:
            self._expand_left_panel()
        if hasattr(self, "search_input") and self.search_input:
            self.search_input.setFocus()
            self.search_input.selectAll()

    def _toggle_search_bar(self) -> None:
        self._open_search_bar()

    def _on_search_text_changed(self, query: str) -> None:
        """좌측 업무 분류 트리 실시간 검색 필터링 (열린 탭과 에디터는 변경하지 않음)"""
        query = query.strip().lower()
        if not query:
            def show_all(item: QTreeWidgetItem) -> None:
                item.setHidden(False)
                for k in range(item.childCount()):
                    show_all(item.child(k))

            for i in range(self.category_tree.topLevelItemCount()):
                show_all(self.category_tree.topLevelItem(i))
            return

        rag_matched_ids = set()
        if self.repository and hasattr(self.repository, "search_work_rag"):
            try:
                results = self.repository.search_work_rag(query)
                for r in results:
                    rag_matched_ids.add(r["id"])
            except Exception:
                pass

        # 좌측 카테고리 트리 필터링만 수행
        def matches(sheet: WorkSheetData) -> bool:
            # 대용량 본문 검색 시 메모리 할당/프리징 방지를 위해 상한선 설정
            content_sample = sheet.content_text[:50000].lower() if sheet.content_text else ""
            return bool(
                (sheet.db_id and sheet.db_id in rag_matched_ids)
                or query in sheet.title.lower()
                or query in sheet.category.lower()
                or query in sheet.assignee.lower()
                or query in content_sample
                or query in sheet.content_html[:50000].lower()
                or any(query in att.get("name", "").lower() for att in sheet.attachments)
            )

        def apply_filter(item: QTreeWidgetItem) -> bool:
            sheet = item.data(0, Qt.UserRole)
            if isinstance(sheet, WorkSheetData):
                matched = matches(sheet)
                item.setHidden(not matched)
                return matched
            visible = query in item.text(0).lower()
            for k in range(item.childCount()):
                if apply_filter(item.child(k)):
                    visible = True
            item.setHidden(not visible)
            if visible:
                item.setExpanded(True)
            return visible

        for i in range(self.category_tree.topLevelItemCount()):
            apply_filter(self.category_tree.topLevelItem(i))

    def _format_bold(self) -> None:
        fmt = QTextCharFormat()
        weight = QFont.Bold if self.btn_bold.isChecked() else QFont.Normal
        fmt.setFontWeight(weight)
        self.editor.textCursor().mergeCharFormat(fmt)

    def _format_italic(self) -> None:
        fmt = QTextCharFormat()
        fmt.setFontItalic(self.btn_italic.isChecked())
        self.editor.textCursor().mergeCharFormat(fmt)

    def _format_underline(self) -> None:
        fmt = QTextCharFormat()
        fmt.setFontUnderline(self.btn_underline.isChecked())
        self.editor.textCursor().mergeCharFormat(fmt)

    def _format_text_color(self) -> None:
        c = QColorDialog.getColor(Qt.black, self, "글자 색상 선택")
        if c.isValid():
            fmt = QTextCharFormat()
            fmt.setForeground(c)
            self.editor.textCursor().mergeCharFormat(fmt)

    def _format_bg_color(self) -> None:
        c = QColorDialog.getColor(QColor("#FEF08A"), self, "형광펜 배경색 선택")
        if c.isValid():
            fmt = QTextCharFormat()
            fmt.setBackground(c)
            self.editor.textCursor().mergeCharFormat(fmt)

    def _insert_table_dialog(self) -> None:
        rows, ok1 = get_input_int(self, "표 삽입", "행(Row) 개수:", 3, 1, 20, 1)
        if not ok1:
            return
        cols, ok2 = get_input_int(self, "표 삽입", "열(Column) 개수:", 3, 1, 10, 1)
        if not ok2:
            return

        cursor = self.editor.textCursor()
        fmt = QTextTableFormat()
        fmt.setBorder(1)
        fmt.setCellPadding(6)
        fmt.setCellSpacing(0)
        fmt.setBorderBrush(QColor("#CBD5E1"))
        fmt.setWidth(QTextTableFormat().width())
        cursor.insertTable(rows, cols, fmt)

    def _insert_image_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "이미지 삽입",
            "",
            "이미지 파일 (*.png *.jpg *.jpeg *.bmp *.gif);;모든 파일 (*.*)",
        )
        if path:
            cursor = self.editor.textCursor()
            cursor.insertHtml(f'<img src="{path}" style="max-width: 100%; border: 1px solid #E2E8F0; border-radius: 4px;" />')

    def _insert_badge(self, label: str, bg_hex: str, border_hex: str) -> None:
        html = f"""
        <div style="background-color: {bg_hex}; border-left: 4px solid {border_hex}; padding: 8px 12px; margin: 8px 0; border-radius: 4px;">
            <b style="color: {border_hex};">[{label}]</b> 세부 내용을 여기에 기재하세요...
        </div><br>
        """
        current = self.editor.get_cached_html()
        self.editor.set_html(current + html)

    def _load_template(self, tpl_type: str) -> None:
        if tpl_type == "manual":
            html = """
            <h2 style="color: #1D4ED8;">1. 업무 개요 및 법적 근거</h2>
            <p>• 업무 명칭: <br>• 관련 법령 및 규정: </p>
            <h2 style="color: #1D4ED8;">2. 단계별 추진 절차</h2>
            <p>1단계: <br>2단계: <br>3단계: </p>
            <h2 style="color: #1D4ED8;">3. 주요 서식 및 협조 부서</h2>
            <p>• 제출 서식: <br>• 협조 부서: </p>
            """
        elif tpl_type == "handover":
            html = """
            <h2 style="color: #1D4ED8;">1. 소관 업무 현황 및 목표</h2>
            <p>담당 업무 요약 및 연간 주요 추진 과제 기술</p>
            <h2 style="color: #1D4ED8;">2. 현재 진행 중인 현안 과제</h2>
            <p>• 과제명: <br>• 추진 상황: <br>• 향후 조치 계획: </p>
            <h2 style="color: #1D4ED8;">3. 미결 과제 및 유의사항</h2>
            <p>후임자가 즉시 처리해야 할 긴급 과제 및 유관부서 주의사항</p>
            """
        elif tpl_type == "audit":
            html = """
            <h2 style="color: #1D4ED8;">1. 감사 대비 필수 점검표</h2>
            <p>☑ 결재공문 번호 일치 여부 확인<br>☑ 증빙 영수증 및 카드전표 첨부 확인<br>☑ 계약 상대방 청렴서약서 징구 확인</p>
            <h2 style="color: #1D4ED8;">2. 과거 감사 지적사례 및 예방요령</h2>
            <p>지적 사례 요약 및 사전 점검 포인트</p>
            """
        else:
            return

        self.editor.set_html(html)

    # =========================================================================
    # UI 스타일 헬퍼
    # =========================================================================

    def _button_style(self, active: bool = False) -> str:
        panel_alt = self.palette.get("panel_alt", "#F8FAFC")
        text = self.palette.get("text", "#1F2328")
        line = self.palette.get("line", "#CBD5E0")
        accent = self.palette.get("accent", "#2563EB")
        accent_soft = self.palette.get("accent_soft", "#EFF6FF")

        if active:
            return f"""
                QPushButton {{
                    background-color: {accent_soft};
                    color: {accent};
                    border: 1px solid {accent};
                    border-radius: 6px;
                    padding: 0px 8px;
                    font-size: 12px;
                    font-weight: bold;
                }}
            """
        return f"""
            QPushButton {{
                background-color: {panel_alt};
                color: {text};
                border: 1px solid {line};
                border-radius: 6px;
                padding: 0px 8px;
                font-size: 12px;
            }}
            QPushButton:hover {{
                border-color: {accent};
            }}
        """

    def _top_btn_style(self) -> str:
        panel = self.palette.get("panel", "#FFFFFF")
        panel_alt = self.palette.get("panel_alt", "#F8FAFC")
        text = self.palette.get("text", "#1F2328")
        line = self.palette.get("line", "#CBD5E0")
        accent = self.palette.get("accent", "#2563EB")
        accent_soft = self.palette.get("accent_soft", "#EFF6FF")

        return f"""
            QPushButton {{
                background-color: {panel};
                color: {text};
                border: 1px solid {line};
                border-radius: 6px;
                padding: 0px 12px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton:hover {{
                background-color: {panel_alt};
                border-color: {accent};
                color: {accent};
            }}
            QPushButton:pressed {{
                background-color: {accent_soft};
            }}
            {self._tooltip_css()}
        """

    def _primary_btn_style(self) -> str:
        accent = self.palette.get("accent", "#2563EB")
        btn_text = self.palette.get("button_text", "#FFFFFF")
        hover_bg = _shade(accent, -0.1)
        pressed_bg = _shade(accent, -0.2)

        return f"""
            QPushButton {{
                background-color: {accent};
                color: {btn_text};
                border: 1px solid {accent};
                border-radius: 6px;
                padding: 0px 8px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton:hover {{
                background-color: {hover_bg};
                border-color: {hover_bg};
                color: {btn_text};
            }}
            QPushButton:pressed {{
                background-color: {pressed_bg};
            }}
            {self._tooltip_css()}
        """

    def _sub_btn_style(self) -> str:
        panel = self.palette.get("panel", "#FFFFFF")
        panel_alt = self.palette.get("panel_alt", "#F8FAFC")
        text = self.palette.get("text", "#1F2328")
        line = self.palette.get("line", "#CBD5E0")
        accent = self.palette.get("accent", "#2563EB")
        accent_soft = self.palette.get("accent_soft", "#EFF6FF")

        return f"""
            QPushButton {{
                background-color: {panel_alt};
                color: {text};
                border: 1px solid {line};
                border-radius: 6px;
                padding: 0px 8px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton:hover {{
                background-color: {accent_soft};
                border-color: {accent};
                color: {accent};
            }}
            QPushButton:pressed {{
                background-color: {panel};
            }}
            {self._tooltip_css()}
        """

    def _toolbar_sub_btn_style(self) -> str:
        panel = self.palette.get("panel", "#FFFFFF")
        panel_alt = self.palette.get("panel_alt", "#F8FAFC")
        text = self.palette.get("text", "#1F2328")
        line = self.palette.get("line", "#CBD5E0")
        accent = self.palette.get("accent", "#2563EB")
        accent_soft = self.palette.get("accent_soft", "#EFF6FF")

        return f"""
            QPushButton {{
                background-color: {panel_alt};
                color: {text};
                border: 1px solid {line};
                border-radius: 6px;
                padding: 0px 8px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton:hover {{
                background-color: {accent_soft};
                border-color: {accent};
                color: {accent};
            }}
            QPushButton:pressed {{
                background-color: {panel};
            }}
            {self._tooltip_css()}
        """

    def _danger_btn_style(self) -> str:
        panel_alt = self.palette.get("panel_alt", "#F8FAFC")
        text = self.palette.get("text", "#1F2328")
        line = self.palette.get("line", "#CBD5E0")
        danger = self.palette.get("danger", "#EF4444")

        return f"""
            QPushButton {{
                background-color: {panel_alt};
                color: {text};
                border: 1px solid {line};
                border-radius: 6px;
                padding: 0px 8px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton:hover {{
                background-color: #FEF2F2;
                border-color: {danger};
                color: {danger};
            }}
            QPushButton:pressed {{
                background-color: #FEE2E2;
            }}
            {self._tooltip_css()}
        """

    def _create_format_btn(self, label: str, tooltip: str, checkable: bool, callback) -> QToolButton:
        btn = QToolButton()
        btn.setText(label)
        btn.setToolTip(tooltip)
        btn.setCheckable(checkable)
        btn.setFixedSize(24, 24)
        btn.setStyleSheet(f"""
            QToolButton {{
                background-color: transparent;
                border: 1px solid transparent;
                border-radius: 4px;
                font-weight: bold;
            }}
            QToolButton:hover {{
                background-color: #E2E8F0;
            }}
            QToolButton:checked {{
                background-color: #DBEAFE;
                color: #1D4ED8;
                border-color: #93C5FD;
            }}
            {self._tooltip_css()}
        """)
        btn.clicked.connect(callback)
        return btn

    def _combo_style(self) -> str:
        panel = self.palette.get("panel", "#FFFFFF")
        text = self.palette.get("text", "#1F2328")
        line = self.palette.get("line", "#CBD5E0")
        accent = self.palette.get("accent", "#2563EB")

        return f"""
            QComboBox {{
                border: 1px solid {line};
                border-radius: 6px;
                padding: 0px 8px;
                font-size: 12px;
                background-color: {panel};
                color: {text};
            }}
            QComboBox:hover, QComboBox:focus {{
                border-color: {accent};
            }}
        """

    def _small_input_style(self) -> str:
        panel = self.palette.get("panel", "#FFFFFF")
        text = self.palette.get("text", "#1F2328")
        line = self.palette.get("line", "#CBD5E0")
        accent = self.palette.get("accent", "#2563EB")

        return f"""
            QLineEdit {{
                border: 1px solid {line};
                border-radius: 6px;
                padding: 0px 8px;
                font-size: 12px;
                background-color: {panel};
                color: {text};
            }}
            QLineEdit:focus {{
                border-color: {accent};
            }}
        """

    def _v_sep(self) -> QFrame:
        line = self.palette.get("line", "#CBD5E0")
        f = QFrame()
        f.setFrameShape(QFrame.VLine)
        f.setFrameShadow(QFrame.Sunken)
        f.setStyleSheet(f"color: {line};")
        return f

    def _apply_theme_styles(self) -> None:
        panel = self.palette.get("panel", "#FFFFFF")
        panel_alt = self.palette.get("panel_alt", "#F8FAFC")
        text = self.palette.get("text", "#1F2328")
        line = self.palette.get("line", "#CBD5E0")
        accent = self.palette.get("accent", "#2563EB")
        accent_soft = self.palette.get("accent_soft", "#EFF6FF")

        is_dark = self.palette.get("bg", "").lower() in ("#0a0c10", "#171b22") or self.palette.get("text", "").lower() == "#f3f6fb"
        tip_bg = "#1E293B" if is_dark else "#FFFFFF"
        tip_fg = "#F8FAFC" if is_dark else "#0F172A"
        tip_border = "#475569" if is_dark else "#CBD5E1"

        self.setStyleSheet(f"""
            QDialog {{
                background-color: {self.palette.get("panel", "#FFFFFF")};
                color: {text};
            }}
            QSplitter::handle {{
                background-color: {line};
                width: 1px;
            }}
            QSplitter::handle:hover {{
                background-color: {accent};
                width: 3px;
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
            QMessageBox {{
                background-color: {panel};
                color: {text};
            }}
            QMessageBox QLabel {{
                color: {text};
                background-color: transparent;
            }}
            QMessageBox QPushButton {{
                background-color: {panel_alt};
                color: {text};
                border: 1px solid {line};
                border-radius: 4px;
                padding: 4px 12px;
                min-width: 65px;
                height: 24px;
            }}
            QMessageBox QPushButton:hover {{
                background-color: {accent_soft};
                color: {accent};
                border-color: {accent};
            }}
        """)

        for btn in (
            getattr(self, "btn_import", None),
            getattr(self, "btn_export", None),
            getattr(self, "btn_new_work", None),
        ):
            if btn:
                btn.setStyleSheet(self._sub_btn_style())

        for btn in (
            getattr(self, "btn_extra_features", None),
            getattr(self, "btn_template", None),
            getattr(self, "btn_img_template", None),
            getattr(self, "btn_fullscreen", None),
        ):
            if btn:
                btn.setStyleSheet(self._toolbar_sub_btn_style())

        if hasattr(self, "btn_save_work") and self.btn_save_work:
            self.btn_save_work.setStyleSheet(self._primary_btn_style())

        for btn in (
            getattr(self, "btn_search", None),
            getattr(self, "btn_add_cat", None),
            getattr(self, "btn_reg_cal", None),
            getattr(self, "btn_add_folder", None),
            getattr(self, "btn_add_file", None),
            getattr(self, "btn_open_file", None),
            getattr(self, "btn_add_sched", None),
            getattr(self, "btn_goto_sched", None),
            getattr(self, "btn_edit_sched", None),
        ):
            if btn:
                btn.setStyleSheet(self._sub_btn_style())

        for btn in (
            getattr(self, "btn_delete_file", None),
            getattr(self, "btn_delete_sched", None),
        ):
            if btn:
                btn.setStyleSheet(self._danger_btn_style())

        for btn in (
            getattr(self, "btn_collapse_left", None),
            getattr(self, "btn_collapse_right", None),
            getattr(self, "btn_expand_left", None),
            getattr(self, "btn_expand_right", None),
        ):
            if btn:
                btn.setStyleSheet(self._gutter_arrow_style())

        if hasattr(self, "search_input") and self.search_input:
            self.search_input.setStyleSheet(f"""
                QLineEdit {{
                    background-color: {panel_alt};
                    border: 1px solid {line};
                    border-radius: 4px;
                    padding: 2px 8px;
                    font-size: 12px;
                    color: {text};
                }}
                QLineEdit:focus {{
                    background-color: {panel};
                    border: 1.5px solid {accent};
                }}
            """)

        if hasattr(self, "left_panel") and self.left_panel:
            self.left_panel.setObjectName("wmLeftPanel")
            self.left_panel.setStyleSheet("#wmLeftPanel { background: transparent; border: none; }")

        if hasattr(self, "left_card") and self.left_card:
            self.left_card.setStyleSheet(f"""
                QFrame {{
                    background-color: {panel};
                    border: none;
                    border-radius: 0px;
                }}
            """)

        if hasattr(self, "category_tree") and self.category_tree:
            self.category_tree.setFont(make_ui_font_like(9))
            self.category_tree.setStyleSheet(f"""
                QTreeWidget {{
                    font-family: {font_family_css()};
                    font-size: 12px;
                    border: 1px solid {line};
                    border-radius: 6px 6px 0px 0px;
                    background-color: {panel_alt};
                    color: {text};
                    padding: 2px 2px;
                    outline: none;
                }}
                QTreeWidget::item {{
                    font-family: {font_family_css()};
                    height: 24px;
                    padding: 0px 4px;
                    margin: 1px 1px;
                    border: none;
                    color: {text};
                }}
                QTreeWidget::item:hover {{
                    background-color: {accent_soft};
                    color: {accent};
                    border-radius: 3px;
                }}
                QTreeWidget::item:selected {{
                    background-color: {accent};
                    color: #FFFFFF;
                    font-weight: bold;
                    border-radius: 3px;
                }}
                {self._tooltip_css()}
            """)

        if hasattr(self, "center_panel") and self.center_panel:
            self.center_panel.setStyleSheet(f"""
                QFrame#wmCenterPanel {{
                    background-color: {panel};
                    border: none;
                    border-radius: 0px;
                }}
            """)

        if hasattr(self, "right_panel") and self.right_panel:
            self.right_panel.setObjectName("wmRightPanel")
            self.right_panel.setStyleSheet("#wmRightPanel { background: transparent; border: none; }")

        if hasattr(self, "attach_card") and self.attach_card:
            self.attach_card.setStyleSheet(f"""
                QFrame {{
                    background-color: {panel};
                    border: none;
                    border-radius: 0px;
                }}
            """)

        if hasattr(self, "schedule_card") and self.schedule_card:
            self.schedule_card.setStyleSheet(f"""
                QFrame {{
                    background-color: {panel};
                    border: none;
                    border-radius: 0px;
                }}
            """)

        if hasattr(self, "file_list") and self.file_list:
            self.file_list.setStyleSheet(f"""
                QTreeWidget {{
                    border: 1px solid {line};
                    border-radius: 4px;
                    background-color: {panel_alt};
                    color: {text};
                    font-size: 11px;
                    padding: 2px;
                    outline: none;
                }}
                QTreeWidget::item {{
                    height: 22px;
                    padding: 0px 2px;
                    margin: 1px 0px;
                    border: none;
                    border-radius: 3px;
                    color: {text};
                }}
                QTreeWidget::item:hover:!selected {{
                    background-color: {accent_soft};
                    color: {accent};
                }}
                QTreeWidget::item:selected {{
                    background-color: {accent};
                    color: #FFFFFF;
                    font-weight: 600;
                }}
                {self._tooltip_css()}
            """)

        for _lst_name in ("work_schedule_list", "work_doc_list", "work_bookmark_list"):
            _lst = getattr(self, _lst_name, None)
            if _lst is not None:
                _lst.setStyleSheet(self._related_list_qss())

        self._apply_tooltip_palette()

        if hasattr(self, "bottom_bar") and self.bottom_bar:
            self.bottom_bar.setStyleSheet(f"""
                QFrame#tabBarContainer {{
                    background-color: transparent;
                    border: none;
                    border-bottom: 1px solid {line};
                    padding: 0px 4px;
                }}
            """)

        if hasattr(self, "sheet_tab_bar") and self.sheet_tab_bar:
            self.sheet_tab_bar.setStyleSheet(f"""
                QTabBar {{
                    background: transparent;
                    border: none;
                }}
                QTabBar::tab {{
                    background: #E2E8F0;
                    color: #64748B;
                    border: 1px solid {line};
                    border-bottom: 1px solid {line};
                    border-top-left-radius: 4px;
                    border-top-right-radius: 4px;
                    border-bottom-left-radius: 0px;
                    border-bottom-right-radius: 0px;
                    padding: 0px 4px 0px 10px;
                    margin-top: 4px;
                    margin-right: 3px;
                    font-size: 13px;
                    min-width: 90px;
                    max-width: 360px;
                    height: 27px;
                }}
                QTabBar::tab:selected {{
                    background: {panel};
                    color: {accent};
                    font-weight: bold;
                    border: 1px solid {line};
                    border-bottom: 1px solid {panel};
                    border-top-left-radius: 4px;
                    border-top-right-radius: 4px;
                    border-bottom-left-radius: 0px;
                    border-bottom-right-radius: 0px;
                    margin-top: 2px;
                    margin-bottom: -1px;
                    height: 29px;
                    padding: 0px 4px 0px 10px;
                }}
                QTabBar::tab:hover:!selected {{
                    background: {panel_alt if is_dark else '#FFFFFF'};
                    color: {text};
                    border: 1px solid {line};
                    border-bottom: 1px solid {line};
                }}
                QTabBar::close-button {{
                    image: url('{str(asset_path("tab_close_red.svg")).replace("\\", "/")}');
                    subcontrol-position: right;
                    subcontrol-origin: padding;
                    width: 16px;
                    height: 16px;
                    padding: 0px;
                    margin-right: 6px;
                    background: transparent;
                    border: none;
                    outline: none;
                }}
                QTabBar::close-button:hover {{
                    background: transparent;
                    border: none;
                    outline: none;
                }}
            """)

        if hasattr(self, "editor") and hasattr(self.editor, "apply_palette"):
            self.editor.apply_palette(self.palette)

    def apply_palette(self, palette: dict[str, str]) -> None:
        self.palette = palette
        if hasattr(self, "window_switcher"):
            self.window_switcher.apply_palette(palette)
        self._apply_theme_styles()
        self._refresh_category_tree()
        self._render_category_tab_bar()
        self._refresh_sheet_tabs()
        self.update()
