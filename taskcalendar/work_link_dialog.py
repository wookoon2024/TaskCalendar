"""문서 → 업무 연결 다이얼로그.

업무 관리의 좌측 패널과 동일하게,
상단에는 계층형 폴더 트리(분류 폴더 > 하위 분류 > 업무 문서),
하단에는 업무 그룹 탭(1, 2, …)을 배치해 여러 탭의 업무를 직관적으로 골라 연결한다.
"""
from __future__ import annotations

import json

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QColor, QFont, QIcon
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QStyledItemDelegate,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from taskcalendar.fonts import font_family_css
from taskcalendar.paths import asset_path
from taskcalendar.storage import EncryptedRepository
from taskcalendar.ui_common import style_button

ROLE_KIND = Qt.ItemDataRole.UserRole          # ("cat", id) / ("work", id)
ROLE_TITLE = Qt.ItemDataRole.UserRole + 1     # 업무/분류 제목
ROLE_META = Qt.ItemDataRole.UserRole + 2      # 오른쪽 흐린 글자 (담당자)
ROLE_SEARCH = Qt.ItemDataRole.UserRole + 3    # 검색용 소문자 문자열


class _WorkTreeDelegate(QStyledItemDelegate):
    """업무 줄 오른쪽에 담당자를 흐리게 그린다."""

    def __init__(self, palette: dict, parent=None) -> None:
        super().__init__(parent)
        self.palette = palette

    def paint(self, painter, option, index) -> None:
        super().paint(painter, option, index)
        kind = index.data(ROLE_KIND) or ()
        if not kind or kind[0] != "work":
            return
        meta = index.data(ROLE_META) or ""
        if not meta:
            return
        painter.save()
        painter.setPen(QColor(self.palette.get("muted", "#64748B")))
        font = QFont(option.font)
        font.setPointSizeF(max(7.5, font.pointSizeF() - 1))
        painter.setFont(font)
        rect = QRect(option.rect)
        rect.setRight(rect.right() - 10)
        painter.drawText(rect, Qt.AlignRight | Qt.AlignVCenter, meta)
        painter.restore()


class WorkLinkSelectDialog(QDialog):
    """현재 문서에 연결할 업무(work)를 탭·트리 구조에서 검색하고 다중 선택하는 대화상자"""

    def __init__(
        self,
        parent: QWidget | None,
        repository: EncryptedRepository,
        initial_work_ids: list[int] | None = None,
        palette: dict[str, str] | None = None,
        title: str = "문서와 연결할 업무 선택",
    ) -> None:
        super().__init__(parent)
        self.repository = repository
        self.palette = palette or {}
        self.selected_work_ids: list[int] = list(initial_work_ids or [])
        self._checked_ids: set[int] = {int(i) for i in self.selected_work_ids}
        self._work_title_map: dict[int, str] = {}
        self._work_tab_map: dict[int, int] = {}
        self._all_categories: list[dict] = []
        self._all_items: list[dict] = []
        self._category_tabs: list[dict] = []
        self._active_tab_id: int = 1
        self._tab_buttons: dict[int, QPushButton] = {}
        self._folder_icon = QIcon(str(asset_path("folder.svg")))

        self.setWindowTitle(title)
        self.resize(480, 580)
        self.setMinimumSize(400, 440)

        bg = self.palette.get("bg", "#F8FAFC")
        text = self.palette.get("text", "#1F2328")
        self.setStyleSheet(
            f"QDialog {{ background-color: {bg}; color: {text}; font-family: {font_family_css()}; }}"
        )

        self._load_all_data()
        self._init_ui()
        self._render_tab_bar()
        self._populate_tree()

    # ------------------------------------------------------------ 데이터 로드
    def _load_all_data(self) -> None:
        # 1. 업무 그룹 탭 로드 (work_category_tabs)
        self._category_tabs = []
        try:
            raw_tabs = self.repository.get_setting("work_category_tabs", "")
            if raw_tabs:
                parsed = json.loads(raw_tabs)
                if isinstance(parsed, list) and parsed:
                    self._category_tabs = [
                        {"id": int(t.get("id", 1)), "name": str(t.get("name", "1"))}
                        for t in parsed if isinstance(t, dict) and "id" in t
                    ]
        except Exception:
            pass
        if not self._category_tabs:
            self._category_tabs = [{"id": 1, "name": "1"}]

        try:
            raw_active = self.repository.get_setting("work_active_category_tab_id", "1")
            self._active_tab_id = int(raw_active)
        except Exception:
            self._active_tab_id = self._category_tabs[0]["id"]

        tab_ids = [t["id"] for t in self._category_tabs]
        if self._active_tab_id not in tab_ids:
            self._active_tab_id = tab_ids[0]

        # 2. 전체 분류 및 업무 로드
        try:
            self._all_categories = self.repository.list_work_categories()
            self._all_items = self.repository.list_work_items()
        except Exception:
            self._all_categories = []
            self._all_items = []

        cat_tab_map = {c["id"]: int(c.get("tab_id") or 1) for c in self._all_categories}
        self._work_title_map.clear()
        self._work_tab_map.clear()
        # 제목이 비어 있는 고아/임시 레코드는 제외 (이미 연결된 항목은 예외)
        filtered_items: list[dict] = []
        for it in self._all_items:
            wid = int(it["id"])
            raw_title = (it.get("title") or "").strip()
            if not raw_title and wid not in self._checked_ids:
                continue
            title = raw_title or "(제목 없음)"
            filtered_items.append(it)
            self._work_title_map[wid] = title
            self._work_tab_map[wid] = cat_tab_map.get(it.get("category_id"), self._category_tabs[0]["id"])
        self._all_items = filtered_items

        # 초기에 선택된 업무가 있는 탭이 있으면, 현재 활성 탭에 선택 항목이 없을 때 해당 탭을 우선 표시
        if self._checked_ids:
            active_has = any(self._work_tab_map.get(wid) == self._active_tab_id for wid in self._checked_ids)
            if not active_has:
                for wid in self.selected_work_ids:
                    tid = self._work_tab_map.get(int(wid))
                    if tid in tab_ids:
                        self._active_tab_id = tid
                        break

    # ------------------------------------------------------------------ UI
    def _init_ui(self) -> None:
        panel = self.palette.get("panel", "#FFFFFF")
        panel_alt = self.palette.get("panel_alt", "#F1F5F9")
        text = self.palette.get("text", "#1F2328")
        muted = self.palette.get("muted", "#64748B")
        line = self.palette.get("line", "#CBD5E1")
        accent = self.palette.get("accent", "#2563EB")
        accent_soft = self.palette.get("accent_soft", "#DBEAFE")
        check_white_icon = str(asset_path("checkmark_white.svg")).replace("\\", "/")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 14)
        layout.setSpacing(8)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("업무명, 분류, 담당자 검색 (전체 탭 검색)")
        self.search_input.setFixedHeight(30)
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setStyleSheet(f"""
            QLineEdit {{
                background-color: {panel};
                color: {text};
                border: 1px solid {line};
                border-radius: 6px;
                padding: 0 10px;
                font-size: 12px;
            }}
            QLineEdit:focus {{ border-color: {accent}; }}
        """)
        self.search_input.textChanged.connect(self._on_search_changed)
        layout.addWidget(self.search_input)

        # 트리 + 하단 탭을 하나의 카드로 자연스럽게 연결
        tree_wrap = QWidget()
        tree_wrap_layout = QVBoxLayout(tree_wrap)
        tree_wrap_layout.setContentsMargins(0, 0, 0, 0)
        tree_wrap_layout.setSpacing(0)

        self.work_tree = QTreeWidget()
        self.work_tree.setHeaderHidden(True)
        self.work_tree.setIndentation(18)
        self.work_tree.setAnimated(False)
        self.work_tree.setIconSize(QSize(16, 16))
        self.work_tree.setItemDelegate(_WorkTreeDelegate(self.palette, self.work_tree))
        self.work_tree.setStyleSheet(f"""
            QTreeWidget {{
                background-color: {panel};
                color: {text};
                border: 1px solid {line};
                border-top-left-radius: 6px;
                border-top-right-radius: 6px;
                border-bottom-left-radius: 0px;
                border-bottom-right-radius: 6px;
                padding: 6px 4px;
                font-size: 12px;
                outline: none;
            }}
            QTreeWidget::item {{
                min-height: 28px;
                padding: 1px 4px;
                border-radius: 4px;
            }}
            QTreeWidget::indicator {{
                width: 15px;
                height: 15px;
                border: 1px solid {line};
                border-radius: 4px;
                background-color: {panel};
            }}
            QTreeWidget::indicator:hover {{ border-color: {accent}; }}
            QTreeWidget::indicator:checked {{
                background-color: {accent};
                border: 1px solid {accent};
                image: url("{check_white_icon}");
            }}
            QTreeWidget::item:hover {{ background-color: {panel_alt}; }}
            QTreeWidget::item:selected {{ background-color: {accent_soft}; color: {text}; }}
        """)
        self.work_tree.itemClicked.connect(self._on_item_clicked)
        self.work_tree.itemChanged.connect(self._on_item_changed)
        tree_wrap_layout.addWidget(self.work_tree, 1)

        # 하단 그룹 탭 바 (실제 업무 탭 좌측 하단의 [1] [2] 탭과 동일한 스타일)
        self.tab_bar_widget = QFrame()
        self.tab_bar_widget.setObjectName("workLinkTabBar")
        self.tab_bar_widget.setStyleSheet("QFrame#workLinkTabBar { background: transparent; border: none; }")
        self.tab_bar_layout = QHBoxLayout(self.tab_bar_widget)
        self.tab_bar_layout.setContentsMargins(0, 0, 0, 0)
        self.tab_bar_layout.setSpacing(3)
        tree_wrap_layout.addWidget(self.tab_bar_widget)

        layout.addWidget(tree_wrap, 1)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(f"color: {muted}; font-size: 12px;")
        layout.addWidget(self.status_label)

        bottom_row = QHBoxLayout()
        bottom_row.setSpacing(6)

        btn_all = style_button(QPushButton("보이는 업무 모두 선택"), self.palette)
        btn_all.clicked.connect(lambda: self._set_all_visible_checks(True))
        bottom_row.addWidget(btn_all)

        btn_none = style_button(QPushButton("선택 해제"), self.palette)
        btn_none.clicked.connect(lambda: self._set_all_visible_checks(False))
        bottom_row.addWidget(btn_none)

        bottom_row.addStretch(1)

        btn_cancel = style_button(QPushButton("취소"), self.palette)
        btn_cancel.clicked.connect(self.reject)
        bottom_row.addWidget(btn_cancel)

        btn_ok = style_button(QPushButton("연결"), self.palette, "primary")
        btn_ok.setDefault(True)
        btn_ok.clicked.connect(self._on_accept)
        bottom_row.addWidget(btn_ok)

        layout.addLayout(bottom_row)

    # ------------------------------------------------------------ 탭 바
    def _render_tab_bar(self) -> None:
        while self.tab_bar_layout.count():
            item = self.tab_bar_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self._tab_buttons.clear()

        panel = self.palette.get("panel", "#FFFFFF")
        panel_alt = self.palette.get("panel_alt", "#EAE6DC")
        text = self.palette.get("text", "#1F2328")
        muted = self.palette.get("muted", "#64748B")
        line = self.palette.get("line", "#CBD5E1")
        accent = self.palette.get("accent", "#1F7A67")

        for tab in self._category_tabs:
            tid = tab["id"]
            tname = tab["name"]
            sel_cnt = sum(1 for wid in self._checked_ids if self._work_tab_map.get(wid) == tid)
            label = f"{tname} ({sel_cnt})" if sel_cnt > 0 else tname
            btn = QPushButton(label)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFixedHeight(28)
            btn.setMinimumWidth(48)
            is_active = (tid == self._active_tab_id) and not self.search_input.text().strip()
            if is_active:
                btn.setStyleSheet(f"""
                    QPushButton {{
                        background-color: {panel};
                        color: {accent};
                        border: 1px solid {line};
                        border-top: 1px solid {panel};
                        border-top-left-radius: 0px;
                        border-top-right-radius: 0px;
                        border-bottom-left-radius: 6px;
                        border-bottom-right-radius: 6px;
                        padding: 0 12px;
                        font-size: 12px;
                        font-weight: 700;
                    }}
                """)
            else:
                btn.setStyleSheet(f"""
                    QPushButton {{
                        background-color: {panel_alt};
                        color: {muted};
                        border: 1px solid {line};
                        border-top-left-radius: 0px;
                        border-top-right-radius: 0px;
                        border-bottom-left-radius: 6px;
                        border-bottom-right-radius: 6px;
                        padding: 0 12px;
                        font-size: 12px;
                        font-weight: 500;
                    }}
                    QPushButton:hover {{
                        background-color: {panel};
                        color: {text};
                    }}
                """)
            btn.clicked.connect(lambda _=False, target_id=tid: self._switch_tab(target_id))
            self.tab_bar_layout.addWidget(btn)
            self._tab_buttons[tid] = btn

        self.tab_bar_layout.addStretch(1)

    def _switch_tab(self, tab_id: int) -> None:
        if self.search_input.text().strip():
            self.search_input.blockSignals(True)
            self.search_input.clear()
            self.search_input.blockSignals(False)
        self._active_tab_id = tab_id
        self._render_tab_bar()
        self._populate_tree()

    def _on_search_changed(self, _text: str) -> None:
        self._render_tab_bar()
        self._populate_tree()

    # ------------------------------------------------------------ 트리 구성
    def _populate_tree(self) -> None:
        """현재 활성 탭(검색 시에는 전체 탭)의 계층 폴더 트리를 구성한다."""
        query = self.search_input.text().strip().lower()
        self.work_tree.blockSignals(True)
        self.work_tree.setUpdatesEnabled(False)
        try:
            self.work_tree.clear()
            if query:
                cats = list(self._all_categories)
            else:
                cats = [c for c in self._all_categories if int(c.get("tab_id") or 1) == self._active_tab_id]

            cat_by_id = {c["id"]: c for c in cats}
            by_cat: dict[int | None, list[dict]] = {}
            for it in self._all_items:
                cid = it.get("category_id")
                if cid in cat_by_id:
                    by_cat.setdefault(cid, []).append(it)

            children: dict[int | None, list[int]] = {}
            for c in cats:
                pid = c.get("parent_id")
                if pid not in cat_by_id:
                    pid = None
                children.setdefault(pid, []).append(c["id"])

            def matches_work(it: dict, path_str: str) -> bool:
                if not query:
                    return True
                title = (it.get("title") or "").strip() or "(제목 없음)"
                assignee = str(it.get("assignee") or "")
                return query in f"{title} {path_str} {assignee}".lower()

            def build_cat_node(cat_id: int, parent_path: str) -> QTreeWidgetItem | None:
                c = cat_by_id[cat_id]
                name = (c.get("name") or "").strip() or "(이름 없는 분류)"
                full_path = f"{parent_path} / {name}" if parent_path else name

                work_nodes: list[QTreeWidgetItem] = []
                sorted_works = sorted(
                    by_cat.get(cat_id, []),
                    key=lambda x: ((x.get("title") or "").strip(), int(x.get("id") or 0)),
                )
                for it in sorted_works:
                    if not matches_work(it, full_path):
                        continue
                    wid = int(it["id"])
                    wtitle = (it.get("title") or "").strip() or "(제목 없음)"
                    witem = QTreeWidgetItem([wtitle])
                    witem.setData(0, ROLE_KIND, ("work", wid))
                    witem.setData(0, ROLE_TITLE, wtitle)
                    witem.setData(0, ROLE_META, str(it.get("assignee") or ""))
                    witem.setData(0, ROLE_SEARCH, f"{wtitle} {full_path} {it.get('assignee') or ''}".lower())
                    witem.setFlags(
                        Qt.ItemFlag.ItemIsEnabled
                        | Qt.ItemFlag.ItemIsSelectable
                        | Qt.ItemFlag.ItemIsUserCheckable
                    )
                    witem.setCheckState(
                        0, Qt.CheckState.Checked if wid in self._checked_ids else Qt.CheckState.Unchecked
                    )
                    work_nodes.append(witem)

                child_cat_nodes: list[QTreeWidgetItem] = []
                sorted_child_ids = sorted(
                    children.get(cat_id, []),
                    key=lambda cid: ((cat_by_id[cid].get("name") or "").strip(), cid),
                )
                for ch_id in sorted_child_ids:
                    node = build_cat_node(ch_id, full_path)
                    if node is not None:
                        child_cat_nodes.append(node)

                if not work_nodes and not child_cat_nodes:
                    return None

                cat_item = QTreeWidgetItem([name])
                cat_item.setIcon(0, self._folder_icon)
                cat_item.setData(0, ROLE_KIND, ("cat", cat_id))
                cat_item.setData(0, ROLE_TITLE, name)
                cat_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                font = cat_item.font(0)
                font.setBold(True)
                cat_item.setFont(0, font)
                # 실제 업무 탭 트리와 동일하게 하위 폴더를 먼저, 그 아래 업무 문서를 배치
                for cn in child_cat_nodes:
                    cat_item.addChild(cn)
                for wn in work_nodes:
                    cat_item.addChild(wn)
                return cat_item

            sorted_roots = sorted(
                children.get(None, []),
                key=lambda cid: ((cat_by_id[cid].get("name") or "").strip(), cid),
            )
            for root_id in sorted_roots:
                node = build_cat_node(root_id, "")
                if node is not None:
                    self.work_tree.addTopLevelItem(node)

            self.work_tree.expandAll()
        finally:
            self.work_tree.setUpdatesEnabled(True)
            self.work_tree.blockSignals(False)
        self._update_status()

    # ------------------------------------------------------------ 이벤트
    def _on_item_clicked(self, item: QTreeWidgetItem, column: int) -> None:
        kind = item.data(0, ROLE_KIND) or ()
        if not kind:
            return
        if kind[0] == "cat":
            item.setExpanded(not item.isExpanded())
            return
        # 업무 줄은 글자를 눌러도 체크가 바뀌게 (체크박스 영역 클릭은 Qt가 이미 처리)
        pos = self.work_tree.viewport().mapFromGlobal(self.cursor().pos())
        rect = self.work_tree.visualItemRect(item)
        if pos.x() - rect.left() <= 26:
            return
        item.setCheckState(
            0,
            Qt.CheckState.Unchecked
            if item.checkState(0) == Qt.CheckState.Checked
            else Qt.CheckState.Checked,
        )

    def _on_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        kind = item.data(0, ROLE_KIND) or ()
        if not kind or kind[0] != "work":
            return
        wid = int(kind[1])
        if item.checkState(0) == Qt.CheckState.Checked:
            self._checked_ids.add(wid)
        else:
            self._checked_ids.discard(wid)
        self._render_tab_bar()
        self._update_status()

    def _iter_visible_work_items(self):
        def walk(item: QTreeWidgetItem):
            kind = item.data(0, ROLE_KIND) or ()
            if kind and kind[0] == "work" and not item.isHidden():
                yield item
            for i in range(item.childCount()):
                yield from walk(item.child(i))

        for i in range(self.work_tree.topLevelItemCount()):
            yield from walk(self.work_tree.topLevelItem(i))

    def _set_all_visible_checks(self, checked: bool) -> None:
        self.work_tree.blockSignals(True)
        try:
            for item in self._iter_visible_work_items():
                kind = item.data(0, ROLE_KIND) or ()
                wid = int(kind[1])
                item.setCheckState(0, Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
                if checked:
                    self._checked_ids.add(wid)
                else:
                    self._checked_ids.discard(wid)
        finally:
            self.work_tree.blockSignals(False)
        self.work_tree.viewport().update()
        self._render_tab_bar()
        self._update_status()

    def _update_status(self) -> None:
        self.selected_work_ids = [
            int(it["id"]) for it in self._all_items if int(it["id"]) in self._checked_ids
        ]
        titles = [self._work_title_map.get(wid, "") for wid in self.selected_work_ids]
        if not titles:
            self.status_label.setText("선택된 업무가 없습니다.")
        elif len(titles) <= 2:
            self.status_label.setText(f"{len(titles)}개 선택: {', '.join(titles)}")
        else:
            self.status_label.setText(f"{len(titles)}개 선택: {titles[0]}, {titles[1]} 외 {len(titles) - 2}개")

    def _on_accept(self) -> None:
        self._update_status()
        self.accept()
