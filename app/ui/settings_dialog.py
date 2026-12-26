"""设置对话框：保存目录、界面语言、主题与界面缩放。"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QHBoxLayout, QLabel, QLineEdit, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from ..core.i18n import LANGUAGES, tr
from ..core.paths import native_path
from ..core.settings import LOG_RETENTION_DEFAULT, LOG_RETENTION_MAX, LOG_RETENTION_MIN
from ..core.theme import THEME_CHOICES
from ..core.ui_scale import AUTO, MANUAL, ui_px
from .app_icon import app_icon
from .msgbox import CenterOnShow


class SettingsDialog(CenterOnShow, QDialog):
    def __init__(
        self, output_dir: str, language: str, theme: str = "default",
        allow_overlap: bool = True, scale_mode: str = AUTO, scale_percent: int = 100,
        log_retention_days: int = LOG_RETENTION_DEFAULT, parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle(tr("设置"))
        self.setWindowIcon(app_icon())
        # 固定大小：不随内容或用户拖动拉伸
        self.setFixedSize(ui_px(520), ui_px(267))

        root = QVBoxLayout(self)
        form = QFormLayout()

        self.label_lang = QLabel(tr("界面语言"))
        self.combo_lang = QComboBox()
        for code, name in LANGUAGES:
            self.combo_lang.addItem(name, code)
        index = self.combo_lang.findData(language)
        if index >= 0:
            self.combo_lang.setCurrentIndex(index)
        form.addRow(self.label_lang, self.combo_lang)

        self.label_theme = QLabel(tr("主题"))
        self.combo_theme = QComboBox()
        for code, name in THEME_CHOICES:
            self.combo_theme.addItem(tr(name), code)
        index = self.combo_theme.findData(theme)
        if index >= 0:
            self.combo_theme.setCurrentIndex(index)
        form.addRow(self.label_theme, self.combo_theme)

        # ---- 界面缩放：自动 / 手动百分比（参考 CXPurePlayer） ----
        self.label_scale = QLabel(tr("界面缩放"))
        scale_row = QWidget()
        scale_layout = QHBoxLayout(scale_row)
        scale_layout.setContentsMargins(0, 0, 0, 0)
        scale_layout.setSpacing(ui_px(6))

        self.combo_scale_mode = QComboBox()
        self.combo_scale_mode.addItem(tr("自动"), AUTO)
        self.combo_scale_mode.addItem(tr("手动"), MANUAL)
        self.combo_scale_mode.setCurrentIndex(
            1 if scale_mode == MANUAL else 0
        )
        self.combo_scale_mode.setToolTip(tr("界面缩放提示"))
        scale_layout.addWidget(self.combo_scale_mode)

        self.spin_scale = QSpinBox()
        self.spin_scale.setRange(80, 200)
        self.spin_scale.setSingleStep(10)
        self.spin_scale.setSuffix("%")
        self.spin_scale.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.spin_scale.setValue(int(scale_percent))
        self.spin_scale.setFixedWidth(ui_px(88))
        self.spin_scale.setEnabled(scale_mode == MANUAL)
        self.combo_scale_mode.currentIndexChanged.connect(
            lambda: self.spin_scale.setEnabled(
                self.combo_scale_mode.currentData() == MANUAL
            )
        )
        scale_layout.addWidget(self.spin_scale)
        scale_layout.addStretch(1)
        form.addRow(self.label_scale, scale_row)

        self.chk_allow_overlap = QCheckBox(tr("允许片段重叠"))
        self.chk_allow_overlap.setChecked(bool(allow_overlap))
        self.chk_allow_overlap.setToolTip(tr("关闭后，新片段不能与已有片段重复或重叠。"))
        form.addRow("", self.chk_allow_overlap)

        # 日志有效期：可直接键入数字，1–365 天，保存后立刻清理
        self.label_log_days = QLabel(tr("日志有效期（天）"))
        self.spin_log_days = QSpinBox()
        self.spin_log_days.setRange(LOG_RETENTION_MIN, LOG_RETENTION_MAX)
        self.spin_log_days.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.spin_log_days.setFixedWidth(ui_px(88))
        self.spin_log_days.setValue(int(log_retention_days))
        self.spin_log_days.setToolTip(tr("日志有效期提示"))
        form.addRow(self.label_log_days, self.spin_log_days)

        self.label_dir = QLabel(tr("视频保存目录"))
        dir_widget = QWidget()
        dir_widget.setLayout(QHBoxLayout())
        dir_widget.layout().setContentsMargins(0, 0, 0, 0)
        self.edit_dir = QLineEdit(native_path(output_dir))
        self.btn_browse = QPushButton(tr("浏览"))
        self.btn_browse.clicked.connect(self._browse)
        dir_widget.layout().addWidget(self.edit_dir, 1)
        dir_widget.layout().addWidget(self.btn_browse)
        form.addRow(self.label_dir, dir_widget)
        root.addLayout(form)

        self.hint = QLabel(tr("更改语言与界面缩放后立即生效，保存目录将在下次导出时使用；日志有效期保存后立即清理。"))
        self.hint.setProperty("muted", True)
        self.hint.setWordWrap(True)
        root.addWidget(self.hint)

        self.btn_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        # 确定 / 取消按钮居中显示（恢复默认仍在左侧）
        self.btn_box.setCenterButtons(True)
        self.btn_reset = QPushButton(tr("恢复默认"))
        self.btn_reset.clicked.connect(self._restore)
        self.btn_box.addButton(self.btn_reset, QDialogButtonBox.ButtonRole.ResetRole)
        self.btn_box.accepted.connect(self.accept)
        self.btn_box.rejected.connect(self.reject)
        root.addWidget(self.btn_box)

        self.btn_ok = self.btn_box.button(QDialogButtonBox.StandardButton.Ok)
        self.btn_cancel = self.btn_box.button(QDialogButtonBox.StandardButton.Cancel)
        self._retranslate_buttons()

        self.default_dir = native_path(output_dir)

    def _browse(self) -> None:
        path = QFileDialog.getExistingDirectory(self, tr("选择输出目录"), self.edit_dir.text())
        if path:
            self.edit_dir.setText(native_path(path))

    def _restore(self) -> None:
        self.edit_dir.setText(self.default_dir)
        self.combo_lang.setCurrentIndex(0)
        self.combo_theme.setCurrentIndex(0)
        self.combo_scale_mode.setCurrentIndex(0)
        self.spin_scale.setValue(100)
        self.chk_allow_overlap.setChecked(True)
        self.spin_log_days.setValue(LOG_RETENTION_DEFAULT)

    def values(self) -> tuple[str, str, str, bool, str, int, int]:
        return (
            native_path(self.edit_dir.text().strip()),
            self.combo_lang.currentData(),
            self.combo_theme.currentData(),
            self.chk_allow_overlap.isChecked(),
            self.combo_scale_mode.currentData(),
            self.spin_scale.value(),
            self.spin_log_days.value(),
        )

    def _retranslate_buttons(self) -> None:
        self.btn_ok.setText(tr("确定"))
        self.btn_cancel.setText(tr("取消"))

    def retranslate(self) -> None:
        self.setWindowTitle(tr("设置"))
        self.label_lang.setText(tr("界面语言"))
        self.label_theme.setText(tr("主题"))
        self.label_scale.setText(tr("界面缩放"))
        self.combo_scale_mode.setItemText(0, tr("自动"))
        self.combo_scale_mode.setItemText(1, tr("手动"))
        self.combo_scale_mode.setToolTip(tr("界面缩放提示"))
        self.chk_allow_overlap.setText(tr("允许片段重叠"))
        self.chk_allow_overlap.setToolTip(tr("关闭后，新片段不能与已有片段重复或重叠。"))
        self.label_log_days.setText(tr("日志有效期（天）"))
        self.spin_log_days.setToolTip(tr("日志有效期提示"))
        self.label_dir.setText(tr("视频保存目录"))
        self.btn_browse.setText(tr("浏览"))
        self.hint.setText(tr("更改语言与界面缩放后立即生效，保存目录将在下次导出时使用；日志有效期保存后立即清理。"))
        self.btn_reset.setText(tr("恢复默认"))
        self._retranslate_buttons()
        for i, (_code, name) in enumerate(LANGUAGES):
            self.combo_lang.setItemText(i, name)
        for i, (_code, name) in enumerate(THEME_CHOICES):
            self.combo_theme.setItemText(i, tr(name))
