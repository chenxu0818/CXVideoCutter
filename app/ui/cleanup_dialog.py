"""缓存 / 日志清理弹窗（v1.1.5 引入）。

设置 → 缓存清理 / 日志清理 打开的弹窗：标准表格布局（表头 + 数据行）。
表格用 QTableWidget，四周外框 / 表头横线 / 行线 / 列线全部由 Qt 原生绘制，
连续、对齐、无阴影。

列：名称 | 大小 | [日期(仅缓存)] | 操作。操作列是图标按钮：文本文件显示
「打开文件」，所有条目显示「打开目录」「清理」（清理为 danger 红）。
图片 / 音视频 / 二进制文件不显示「打开文件」。弹窗禁止拉伸。

表格高度固定为「表头 + _FIXED_ROWS 行」的常量，与条目数无关；这样删除条目后
表格不下移、提示行不撑高，关闭后重新打开（条目数已变化）弹窗高度也完全一致。
条目多时表格内部滚动。
"""
from __future__ import annotations

import subprocess
import sys

from PySide6.QtCore import Qt, QUrl, QSize
from PySide6.QtGui import QDesktopServices, QIcon
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLabel,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..core.cleanup import (
    CleanupEntry, cache_entries, can_open_file, cache_root, log_root,
    format_date, format_size, log_entries, parent_dir, remove_entry,
)
from ..core.i18n import tr
from ..core.theme import palette
from ..core.ui_scale import ui_px
from .app_icon import app_icon
from .icons import make_icon
from .msgbox import CenterOnShow, ask_yes_no, show_warning

# 列宽基准像素，运行时按 ui_px 缩放。列头与数据行共用同一组宽度。
_NAME_W = 340
_SIZE_W = 90
_DATE_W = 150
_OPS_W = 104

# 表格固定显示的行数。表格高度 = 表头 + 固定行数 × 行高，恒定不随条目数变化。
_FIXED_ROWS = 8
_HEADER_H = 28
_ROW_H = 32

# 危险色（垃圾桶），与片段删除按钮一致。
_DANGER = "#e5484d"


class CleanupDialog(CenterOnShow, QDialog):
    """通用清理弹窗：kind = 'cache' | 'log'。"""

    def __init__(self, kind: str, parent=None) -> None:
        super().__init__(parent)
        self.kind = kind
        self.setWindowTitle(tr("缓存清理") if kind == "cache" else tr("日志清理"))
        self.setWindowIcon(app_icon())

        # 表格总宽 = 各列宽 + 外框/滚动条余量。显式给出，避免 sizeHint 偏窄裁掉操作列。
        total_w = self._table_total_width()
        self.setMinimumWidth(total_w)

        layout = QVBoxLayout(self)

        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.setFixedHeight(ui_px(40))
        self.hint.setContentsMargins(0, 0, 0, ui_px(6))
        layout.addWidget(self.hint)

        # ---- 原生表格：Qt 绘制完整网格线（外框 + 表头横线 + 行线 + 列线）----
        self.table = QTableWidget(0, self._column_count())
        self.table.setObjectName("cleanupTable")
        self.table.setHorizontalHeaderLabels(self._headers())
        self.table.verticalHeader().setVisible(False)      # 隐藏行号列
        self.table.setShowGrid(True)                        # 原生网格线，连续对齐无阴影
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        header = self.table.horizontalHeader()
        header.setObjectName("cleanupHeader")
        header.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        header.setFixedHeight(ui_px(_HEADER_H))
        for col, width in enumerate(self._col_widths()):
            self.table.setColumnWidth(col, width)
        self.table.setMinimumWidth(total_w)
        # 表格高度一次钉死为常量，不随条目数变化；条目多时内部滚动。
        self.table.setFixedHeight(self._fixed_table_height())
        layout.addWidget(self.table)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.close_btn = QPushButton(tr("关闭"))
        self.close_btn.setFixedWidth(ui_px(72))
        self.close_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.close_btn)
        btn_row.addStretch(1)
        btn_row.setContentsMargins(0, ui_px(8), 0, 0)
        layout.addLayout(btn_row)

        self._rebuild()

        # 锁定尺寸：保住声明的下限宽度，高度按内容，min==max 禁止拉伸。
        # 表格高度与 hint 高度都固定，内容尺寸稳定，删除条目后不会漂移。
        layout.activate()
        hint = self.sizeHint()
        self.setFixedSize(max(total_w, hint.width()), hint.height())

    def _entries(self) -> list[CleanupEntry]:
        return cache_entries() if self.kind == "cache" else log_entries()

    def _root_path(self) -> str:
        return cache_root() if self.kind == "cache" else log_root()

    # ---- 列定义 ----
    def _headers(self) -> list[str]:
        heads = [tr("名称"), tr("大小")]
        if self.kind == "cache":
            heads.append(tr("日期"))
        heads.append(tr("操作"))
        return heads

    def _column_count(self) -> int:
        return 4 if self.kind == "cache" else 3

    def _col_widths(self) -> list[int]:
        widths = [ui_px(_NAME_W), ui_px(_SIZE_W)]
        if self.kind == "cache":
            widths.append(ui_px(_DATE_W))
        widths.append(ui_px(_OPS_W))
        return widths

    def _table_total_width(self) -> int:
        # 列宽之和 + 外框 2px + 垂直滚动条 + 少量余量
        return sum(self._col_widths()) + ui_px(20)

    def _fixed_table_height(self) -> int:
        """表头 + 固定行数 × 行高 + 外框余量，与条目数无关。"""
        return ui_px(_HEADER_H) + _FIXED_ROWS * ui_px(_ROW_H) + ui_px(2)

    def _rebuild(self) -> None:
        entries = self._entries()
        root_label = tr("缓存目录") if self.kind == "cache" else tr("日志目录")
        if entries:
            total = format_size(sum(e.size for e in entries))
            self.hint.setText(f"{root_label}：{self._root_path()}　|　{tr('共')} {len(entries)} {tr('项')}，{total}")
        else:
            self.hint.setText(
                f"{root_label}：{self._root_path()}　|　"
                + (tr("暂无缓存") if self.kind == "cache" else tr("暂无日志"))
            )

        self.table.setRowCount(0)
        for entry in entries:
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.table.setRowHeight(row, ui_px(_ROW_H))

            # 名称：完整文本存 UserRole，显示文本做省略号截断。
            name_text = f"[{tr('目录') if entry.is_dir else tr('文件')}] {entry.name}"
            name_item = QTableWidgetItem()
            fm = self.table.fontMetrics()
            shown = fm.elidedText(name_text, Qt.TextElideMode.ElideRight, self._col_widths()[0] - ui_px(12))
            name_item.setText(shown)
            name_item.setData(Qt.ItemDataRole.UserRole, entry.name)
            name_item.setToolTip(entry.name)
            self.table.setItem(row, 0, name_item)

            # 大小
            self.table.setItem(row, 1, self._text_item(format_size(entry.size)))
            col = 2
            if self.kind == "cache":                       # 日期列仅缓存弹窗
                self.table.setItem(row, col, self._text_item(format_date(entry)))
                col += 1
            # 操作列：图标按钮
            self.table.setCellWidget(row, col, self._ops_widget(entry))

    def _text_item(self, text: str) -> QTableWidgetItem:
        item = QTableWidgetItem(text)
        item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
        return item

    # ---- 图标按钮 ----
    def _icon(self, kind: str) -> QIcon:
        color = _DANGER if kind == "trash" else palette()["text_soft"]
        return make_icon(kind, color)

    def _icon_button(self, icon_kind: str, tooltip: str, object_name: str, slot) -> QPushButton:
        btn = QPushButton()
        btn.setObjectName("cleanupIconBtn")
        btn.setProperty("cleanupBtn", object_name)
        if icon_kind == "trash":
            btn.setProperty("danger", True)
        btn.setToolTip(tooltip)
        btn.setIcon(self._icon(icon_kind))
        btn.setIconSize(QSize(ui_px(18), ui_px(18)))
        btn.clicked.connect(slot)
        return btn

    def _ops_widget(self, entry: CleanupEntry) -> QWidget:
        ops = QWidget()
        ops.setObjectName("cleanupOps")
        box = QHBoxLayout(ops)
        box.setContentsMargins(ui_px(4), 0, ui_px(4), 0)
        box.setSpacing(ui_px(2))
        if can_open_file(entry):
            box.addWidget(self._icon_button(
                "file", tr("打开文件"), "openFile",
                lambda checked=False, e=entry: self._on_open_file(e)))
        box.addWidget(self._icon_button(
            "folder", tr("打开目录"), "openDir",
            lambda checked=False, e=entry: self._on_open_dir(e)))
        box.addWidget(self._icon_button(
            "trash", tr("清理"), "clean",
            lambda checked=False, e=entry: self._on_clean(e)))
        box.addStretch(1)
        return ops

    def _on_open_file(self, entry: CleanupEntry) -> None:
        if not can_open_file(entry):
            show_warning(self, tr("提示"),
                         tr("文件过大不能打开").format(size=format_size(entry.size)))
            return
        try:
            if sys.platform.startswith("win"):
                subprocess.Popen(["notepad", entry.path])
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-a", "TextEdit", entry.path])
            else:
                QDesktopServices.openUrl(QUrl.fromLocalFile(entry.path))
        except OSError as exc:
            show_warning(self, tr("提示"), f"{exc}")

    def _on_open_dir(self, entry: CleanupEntry) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(parent_dir(entry)))

    def _on_clean(self, entry: CleanupEntry) -> None:
        if not ask_yes_no(self, tr("确认清理").format(name=entry.name), tr("提示")):
            return
        try:
            remove_entry(entry)
        except (OSError, RuntimeError) as exc:
            show_warning(self, tr("提示"), f"{exc}")
            return
        self._rebuild()
