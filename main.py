"""CXVideoCutter - 程序入口。"""

import os
import sys

# 保证从任意目录启动都能找到 app 包
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _enable_dpi_awareness() -> None:
    """必须在创建任何 Qt 对象前声明 DPI 感知。

    PyInstaller 单文件程序若未显式声明，Windows 会把它当作 DPI 未感知进程，
    Qt 只能拿到 96 DPI，导致高分屏上图标、按钮、文字都偏小。
    """
    if sys.platform != "win32":
        return
    import ctypes
    try:
        # PROCESS_PER_MONITOR_DPI_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PER_MONITOR_AWARE_V2
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


_enable_dpi_awareness()

from PySide6.QtWidgets import QApplication  # noqa: E402

from app.core.cache_cleanup import cleanup_stale_cache  # noqa: E402
from app.core.cleanup import cleanup_legacy_temp_cache  # noqa: E402
from app.core.logger import cleanup_old_logs, log_info  # noqa: E402
from app.core.settings import AppSettings  # noqa: E402
from app.core.theme import apply_theme  # noqa: E402
from app.core.ui_scale import configure_high_dpi, init_metrics  # noqa: E402
from app.ui.app_icon import app_icon  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402
from app.version import APP_VERSION  # noqa: E402


def main() -> None:
    configure_high_dpi()
    app = QApplication(sys.argv)
    app.setWindowIcon(app_icon())
    app.setApplicationName("CXVideoCutter")
    app.setApplicationVersion(APP_VERSION)
    app.setOrganizationName("CXVideoCutter")
    settings = AppSettings()
    # 启动即按用户设置的有效期清理一次过期日志
    removed = cleanup_old_logs(settings.log_retention_days())
    if removed:
        log_info(f"启动清理过期日志 {removed} 个")
    # 启动即清理超过 7 天未使用的缓存（关键帧、帧预览、缩略图等）
    removed = cleanup_stale_cache(7)
    if removed:
        log_info(f"启动清理过期缓存 {removed} 个")
    # v1.2.2 一次性清理旧版散落在 TEMP 根的缓存与历史 _MEI 残留
    removed = cleanup_legacy_temp_cache()
    if removed:
        log_info(f"启动清理旧版残留缓存 {removed} 项")
    ui_metrics = init_metrics(settings)
    apply_theme(app, settings.theme(), ui_metrics)
    ui_metrics.apply_font(app)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
