# -*- coding: utf-8 -*-
"""程序主入口 (main.py)

E听说小助手 (Auto_ETS) 的启动脚本，负责：
1. 加载配置（config_manager.load_config，首次运行自动生成默认 config.json）
2. 启动 QApplication，显示主窗口（MainWindow）
3. 程序退出时清理音频设备（controller.cleanup）

参考开发文档第 10 节用户流程与 Task 10。
"""

# 最先加载 pydub 补丁（必须在导入任何 pydub 相关模块之前）
import patch_pydub

import ctypes
import logging
import logging.handlers
import os
import sys
import threading
import traceback


def _ensure_admin() -> bool:
    """无管理员权限时，以隐藏窗口方式重新启动当前脚本或 exe。"""
    try:
        is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        is_admin = False
    if is_admin:
        return True

    if getattr(sys, "frozen", False):
        executable = sys.executable
        parameters = " ".join(
            '"{}"'.format(arg.replace('"', '\\"')) for arg in sys.argv[1:]
        )
    else:
        # 脚本模式使用 python.exe，保留提权后控制台，便于显示启动异常；
        # 打包 exe 模式仍然由 console=False 保持无命令行窗口。
        executable = sys.executable
        script = os.path.abspath(sys.argv[0])
        parameters = " ".join(
            ['"{}"'.format(script)]
            + ['"{}"'.format(arg.replace('"', '\\"')) for arg in sys.argv[1:]]
        )

    # 提权重启后必须正常显示主窗口，不能使用 SW_HIDE。
    show_command = 1
    result = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", executable, parameters,
        os.path.dirname(os.path.abspath(sys.argv[0])), show_command
    )
    if result <= 32:
        return False
    return False


# 提权前预解析 ffmpeg 路径，通过环境变量传递给提权后的子进程
# （提权前 pkg_resources 可用；提权后可能不可用，故需预解析作为兜底）
def _preload_ffmpeg_path() -> None:
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe:
            os.environ["FFMPEG_BINARY"] = exe
    except Exception:
        pass


_preload_ffmpeg_path()
_ELEVATION_STARTED = _ensure_admin()
if not _ELEVATION_STARTED:
    sys.exit(1)

from PyQt5.QtCore import QObject, Qt, pyqtSignal
from PyQt5.QtGui import QIcon
from PyQt5.QtWidgets import QApplication, QMessageBox, QProgressDialog

import dependency_installer
from ui_main import MainWindow


# 程序根目录（main.py 所在目录），用于定位资源文件
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 应用图标路径
_ICON_PATH = os.path.join(_BASE_DIR, "assets", "icon.ico")

# 模块日志器
logger = logging.getLogger(__name__)


# 全局 CRITICAL 弹窗转发器（在 main() 中创建并连接槽函数）
_critical_emitter = None


class _CriticalEmitter(QObject):
    """跨线程转发 CRITICAL 日志到主线程显示弹窗。

    后台线程 emit 信号，Qt 自动通过 QueuedConnection 投递到主线程
    槽函数显示 QMessageBox.critical，避免后台线程直接操作 UI。
    """

    critical = pyqtSignal(str, str)  # (title, message)


class _CriticalDialogHandler(logging.Handler):
    """CRITICAL 级别日志处理器：转发到主线程弹窗。

    excepthook 来源的记录跳过（由 excepthook 同步弹窗，避免主线程
    异常时程序已退出、信号来不及处理导致弹窗丢失）。
    """

    def __init__(self):
        super().__init__()
        self.setLevel(logging.CRITICAL)

    def emit(self, record):
        try:
            if getattr(record, "_from_excepthook", False):
                return
            if _critical_emitter is None:
                return
            msg = self.format(record)
            title = "严重错误 - " + record.name
            _critical_emitter.critical.emit(title, msg)
        except Exception:
            self.handleError(record)


def _show_critical_dialog(title, message):
    """主线程槽函数：显示 CRITICAL 错误弹窗。"""
    QMessageBox.critical(None, title, message)


def _setup_logging() -> None:
    """配置日志系统：同时输出到文件 logs/auto_ets.log 和 stderr。"""
    logs_dir = os.path.join(_BASE_DIR, "logs")
    os.makedirs(logs_dir, exist_ok=True)
    log_file = os.path.join(logs_dir, "auto_ets.log")

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    )

    file_handler = logging.handlers.RotatingFileHandler(
        log_file, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(formatter)

    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setLevel(logging.INFO)
    stream_handler.setFormatter(formatter)

    logging.basicConfig(
        level=logging.INFO,
        handlers=[file_handler, stream_handler],
        force=True,
    )

    # 第三方噪声库降级
    for noisy in ("comtypes", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    logging.info("日志系统已启动，日志文件: %s", log_file)


def _install_excepthook() -> None:
    """安装全局异常钩子，避免程序静默崩溃。

    捕获未处理的异常并记录到日志，便于定位问题。
    excepthook 来源的 CRITICAL 记录由本函数同步弹窗，避免主线程
    异常时程序已退出、信号来不及处理导致弹窗丢失。
    """
    def _excepthook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        # 创建带标记的 CRITICAL record，让 _CriticalDialogHandler 跳过
        # 信号转发，改由 excepthook 同步弹窗
        root_logger = logging.getLogger()
        record = root_logger.makeRecord(
            root_logger.name,
            logging.CRITICAL,
            __file__,
            0,
            "未处理的异常",
            None,
            (exc_type, exc_value, exc_tb),
        )
        record._from_excepthook = True
        root_logger.handle(record)
        # 同步弹窗（确保主线程异常时立即显示）
        if QApplication.instance() is not None:
            tb_text = "".join(
                traceback.format_exception(exc_type, exc_value, exc_tb)
            )
            QMessageBox.critical(None, "未处理的异常", tb_text)

    sys.excepthook = _excepthook


def _setup_high_dpi() -> None:
    """启用高 DPI 支持（必须在创建 QApplication 之前调用）。

    PyQt5 5.6+ 默认启用高 DPI 缩放，此处显式设置以确保
    在高 DPI 屏幕上 UI 不模糊。
    """
    # 高 DPI 属性必须在 QApplication 实例化之前设置
    try:
        # AA_EnableHighDpiScaling：让 Qt 自动按系统 DPI 缩放
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
        # AA_UseHighDpiPixmaps：使用高分辨率位图
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    except AttributeError:
        # 极少数 Qt 版本可能没有这些属性，忽略
        pass


def _install_dependencies_if_needed(app: QApplication) -> None:
    """首次运行时检查并安装依赖（Tesseract）。

    若依赖已全部安装则直接返回；否则弹出模态进度对话框，
    在后台线程执行静默安装（安装包会触发 UAC），完成后提示结果。

    Args:
        app: 已创建的 QApplication 实例（用于 processEvents 保持响应）
    """
    if not dependency_installer.needs_install():
        return

    progress = QProgressDialog("正在准备依赖环境...", None, 0, 0)
    progress.setWindowTitle("首次运行 - 依赖安装")
    progress.setWindowModality(Qt.ApplicationModal)
    progress.setCancelButton(None)
    progress.setMinimumDuration(0)
    progress.setAutoClose(False)
    progress.setValue(0)
    progress.show()

    messages = []
    result_holder = [None]

    def worker() -> None:
        def on_progress(msg: str) -> None:
            messages.append(msg)
        result_holder[0] = dependency_installer.ensure_dependencies(
            on_progress=on_progress
        )

    t = threading.Thread(target=worker, daemon=True)
    t.start()

    msg_index = 0
    while t.is_alive():
        app.processEvents()
        while msg_index < len(messages):
            progress.setLabelText(messages[msg_index])
            msg_index += 1
        t.join(0.05)

    # 处理剩余消息
    while msg_index < len(messages):
        progress.setLabelText(messages[msg_index])
        msg_index += 1

    progress.close()

    # 显示安装结果
    r = result_holder[0]
    if not r:
        return
    lines = []
    if not r["tesseract"]["already"]:
        mark = "成功" if r["tesseract"]["success"] else "失败"
        lines.append(f"Tesseract OCR 引擎：安装{mark}")
    if not r["tessdata_langs"]["already"]:
        mark = "成功" if r["tessdata_langs"]["success"] else "失败"
        lines.append(f"Tesseract 中文/英文语言包：准备{mark}")
    if lines:
        all_ok = r["tesseract"]["success"] and r["tessdata_langs"]["success"]
        title = "依赖安装完成" if all_ok else "依赖安装结果（部分失败）"
        tip = ""
        if not all_ok:
            tip = "\n\n部分依赖安装失败，请尝试以管理员身份重新运行程序。"
        QMessageBox.information(None, title, "\n".join(lines) + tip)


def main() -> int:
    """主函数：启动 E听说小助手。

    流程：
        0. 配置日志系统（最早执行，保证后续模块日志可写）
        1. 安装异常钩子 + 设置高 DPI
        2. 加载配置（首次运行生成默认 config.json）
        3. 创建 QApplication 并设置应用名/图标
        4. 创建主窗口并显示
        5. 连接 aboutToQuit 信号，确保退出时清理音频设备
        6. 进入 Qt 事件循环

    Returns:
        int: QApplication.exec_() 返回的退出码，0 表示正常退出。
            供测试与外层 sys.exit 使用（本函数不直接 sys.exit）。
    """
    # 0. 配置日志系统（最早执行，保证所有模块日志可写）
    _setup_logging()
    logger.info("E听说小助手启动，PID=%d，工作目录=%s", os.getpid(), _BASE_DIR)

    # 1. 安装异常钩子 + 设置高 DPI（先于 QApplication）
    _install_excepthook()
    _setup_high_dpi()

    # 3. 创建 QApplication
    app = QApplication(sys.argv)
    app.setApplicationName("E听说小助手")
    if os.path.exists(_ICON_PATH):
        app.setWindowIcon(QIcon(_ICON_PATH))
    else:
        logger.warning("图标文件不存在: %s", _ICON_PATH)

    # 3.1 安装 CRITICAL 日志弹窗处理器（跨线程信号转发到主线程）
    global _critical_emitter
    _critical_emitter = _CriticalEmitter()
    _critical_emitter.critical.connect(_show_critical_dialog)
    critical_handler = _CriticalDialogHandler()
    critical_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    logging.getLogger().addHandler(critical_handler)

    # 3.5 首次运行检查并安装依赖
    try:
        _install_dependencies_if_needed(app)
    except Exception as exc:
        logger.error("依赖安装流程异常: %s", exc, exc_info=True)

    # 4. 创建主窗口
    window = MainWindow()
    window.show()
    logger.info("主窗口已创建并显示")

    # 5. 连接 aboutToQuit 信号，确保退出时清理
    def on_about_to_quit() -> None:
        try:
            window.controller.cleanup()
        except Exception as exc:
            logger.error("控制器清理失败: %s", exc, exc_info=True)
        logger.info("程序退出清理完成")

    app.aboutToQuit.connect(on_about_to_quit)

    # 6. 进入 Qt 事件循环
    return app.exec_()


if __name__ == "__main__":
    sys.exit(main())
