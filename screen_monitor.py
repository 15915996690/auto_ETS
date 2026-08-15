# -*- coding: utf-8 -*-
"""
屏幕监控模块 (screen_monitor.py)

功能：
    每 interval 秒检测一次 E听说中学窗口内容：
    1. 优先通过 uiautomation.WindowControl 遍历控件获取文本
    2. 若 UIA 文本长度不足 uia_min_len 字符，则用 pyautogui 截取窗口
       并用 pytesseract OCR 识别，将结果与 UIA 文本按行合并去重
    3. 与上次记录相比，字数差 > min_diff 时视为有效更新，触发回调

作者：Auto_ETS 项目
"""

import logging
import os
import threading
import time
import unicodedata
from typing import Callable, List, Optional, Set

# Win32 API（用于 PrintWindow 捕获被遮挡的锁定窗口）
import ctypes
from ctypes import wintypes

# 抑制 comtypes 在 COM 初始化时产生的噪声日志
logging.getLogger("comtypes").setLevel(logging.WARNING)

# 第三方依赖（延迟/容错导入，避免缺失时整个模块不可用）
try:
    import uiautomation as ua
    _UIA_AVAILABLE = True
    _UIA_IMPORT_ERROR: Optional[Exception] = None
except Exception as e:  # pragma: no cover - 仅在异常环境下触发
    ua = None  # type: ignore
    _UIA_AVAILABLE = False
    _UIA_IMPORT_ERROR = e

try:
    import pyautogui
    _PYAUTOGUI_AVAILABLE = True
except Exception as e:  # pragma: no cover
    pyautogui = None  # type: ignore
    _PYAUTOGUI_AVAILABLE = False

try:
    import pytesseract
    _PYTESSERACT_AVAILABLE = True
except Exception as e:  # pragma: no cover
    pytesseract = None  # type: ignore
    _PYTESSERACT_AVAILABLE = False


# --------------------------------------------------------------------------- #
# 模块加载时配置 tesseract 路径
# 说明：pytesseract 需要 tesseract.exe 的可执行路径。按以下顺序尝试：
#   1) 环境变量 TESSDATA_PREFIX 已配置 → 假定 tesseract 已在 PATH
#   2) 默认安装路径 C:\Program Files\Tesseract-OCR\tesseract.exe
# 任何配置失败都不抛出异常，仅记录日志，运行时 OCR 会进一步降级。
# --------------------------------------------------------------------------- #
_DEFAULT_TESSERACT_CMD = r"C:\Program Files\Tesseract-OCR\tesseract.exe"

# 应用目录（本文件所在目录）与 tessdata 目录
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_APP_TESSDATA_DIR = os.path.join(_BASE_DIR, "tessdata")


def _configure_tesseract() -> Optional[str]:
    """配置 tesseract_cmd 并返回应用 tessdata 目录路径（若可用）。

    优先使用应用目录 tessdata/ 下的语言包（用户可写），并设置
    TESSDATA_PREFIX 环境变量让 tesseract 子进程也能找到。

    返回:
        应用 tessdata 目录路径（若存在非空 .traineddata 文件），否则 None。
    """
    if not _PYTESSERACT_AVAILABLE:
        return None

    app_tessdata = None
    # 优先用应用目录 tessdata/（如果其中存在 .traineddata 文件）
    if os.path.isdir(_APP_TESSDATA_DIR):
        try:
            traineddata_files = [
                f for f in os.listdir(_APP_TESSDATA_DIR)
                if f.endswith(".traineddata")
                and os.path.getsize(os.path.join(_APP_TESSDATA_DIR, f)) >= 1024
            ]
        except Exception:
            traineddata_files = []
        if traineddata_files:
            app_tessdata = _APP_TESSDATA_DIR
            # 设置 TESSDATA_PREFIX 让 tesseract 子进程也能找到语言包
            os.environ["TESSDATA_PREFIX"] = _APP_TESSDATA_DIR
            logging.getLogger(__name__).debug(
                "使用应用 tessdata 目录: %s (语言包: %s)",
                _APP_TESSDATA_DIR, ", ".join(sorted(traineddata_files))
            )

    # 配置 tesseract_cmd（原有逻辑，不覆盖用户显式配置）
    env_cmd = os.environ.get("TESSERACT_CMD") or os.environ.get("PYTESSERACT_CMD")
    if env_cmd and os.path.isfile(env_cmd):
        pytesseract.pytesseract.tesseract_cmd = env_cmd
    elif os.path.isfile(_DEFAULT_TESSERACT_CMD):
        pytesseract.pytesseract.tesseract_cmd = _DEFAULT_TESSERACT_CMD

    return app_tessdata


# 模块级：记录应用 tessdata 路径（供 ScreenMonitor 实例使用）
_APP_TESSDATA_DIR_RESOLVED: Optional[str] = _configure_tesseract()

_QUOTE_CHARS = frozenset('"\'“”‘’')


def has_unquoted_marker(text: str, marker: str) -> bool:
    """判断标志词是否存在且没有被中英文引号包裹。"""
    if not text or not marker:
        return False

    start = 0
    while True:
        position = text.find(marker, start)
        if position < 0:
            return False

        left = position - 1
        while left >= 0 and text[left].isspace():
            left -= 1
        right = position + len(marker)
        while right < len(text) and text[right].isspace():
            right += 1

        is_quoted = (
            left >= 0
            and right < len(text)
            and text[left] in _QUOTE_CHARS
            and text[right] in _QUOTE_CHARS
        )
        if not is_quoted:
            return True
        start = position + len(marker)


def has_standalone_marker(text: str, marker: str) -> bool:
    if not text or not marker:
        return False
    for line in text.splitlines():
        normalized = "".join(
            char for char in line
            if not char.isspace() and unicodedata.category(char)[0] != "P"
        )
        if normalized == marker:
            return True
    return False


# --------------------------------------------------------------------------- #
# 递归收集控件文本
# --------------------------------------------------------------------------- #
def _collect_control_text(control, texts: Set[str]) -> None:
    """
    递归遍历控件的子树，收集 Name / Value / HelpText 等文本属性。

    :param control: uiautomation 控件对象
    :param texts:   用于累积去重文本的集合
    """
    try:
        name = control.Name
        if name:
            texts.add(name)
    except Exception:
        pass

    # GetValue() 对部分控件不可用，需 try/except
    try:
        value = control.GetValue()
        if value:
            texts.add(value)
    except Exception:
        pass

    try:
        help_text = getattr(control, "HelpText", "")
        if help_text:
            texts.add(help_text)
    except Exception:
        pass

    # 递归遍历子控件
    try:
        children = control.GetChildren()
    except Exception:
        children = []

    for child in children:
        _collect_control_text(child, texts)


# --------------------------------------------------------------------------- #
# ScreenMonitor 主类
# --------------------------------------------------------------------------- #
class ScreenMonitor:
    """
    屏幕监控器：周期性检测目标窗口内容并触发回调。

    目标窗口确定方式（优先级递减）：
        1. 构造时传入 target_handle（倒计时结束时锁定的前台窗口 HWND）
        2. 当前前台窗口（降级方案）

    始终排除自身进程窗口和标题含"小助手"的窗口。

    :param on_update:       检测到有效更新时回调，参数为新的窗口文本
    :param window_title:    保留参数，不再用于窗口查找（仅兼容旧调用）
    :param interval:        检测周期（秒）
    :param min_diff:        短文本(<=long_threshold)新旧字数差超过该值才视为有效更新
    :param min_diff_long:   长文本(>long_threshold)新旧字数差超过该值才视为有效更新
    :param long_threshold:  区分短/长文本的字符数阈值
    :param uia_min_len:     UIA 文本长度小于该值时启用 OCR 补充
    :param exclude_pids:    需排除的进程 ID 集合
    :param target_handle:   锁定的目标窗口句柄（HWND），优先监控该窗口
    """

    def __init__(
        self,
        on_update: Callable[[str], None],
        window_title: str = "E听说",
        interval: float = 0.3,
        min_diff: int = 1,
        min_diff_long: int = 1,
        long_threshold: int = 100,
        uia_min_len: int = 5,  # 降低阈值：UIA 文本少于 5 字符就用 OCR 补充
        exclude_pids: Optional[Set[int]] = None,
        target_handle: Optional[int] = None,
        on_marker_update: Optional[Callable[[str, bool, bool, bool], None]] = None,
    ) -> None:
        self.on_update = on_update
        self.on_marker_update = on_marker_update
        self.window_title = window_title
        self.interval = interval
        self.min_diff = min_diff
        self.min_diff_long = min_diff_long
        self.long_threshold = long_threshold
        self.uia_min_len = uia_min_len
        # 需排除的进程 ID 集合（用于排除自身窗口），None 时仅排除当前进程
        self.exclude_pids: Set[int] = set(exclude_pids) if exclude_pids else set()
        # 锁定的目标窗口句柄（倒计时结束时获取的前台窗口 HWND）。
        # 提供时只监控该窗口，绝不降级到前台窗口（用户需求）；
        # 句柄失效（窗口关闭）则跳过检测。
        self._target_handle: Optional[int] = target_handle
        # 标记是否曾经锁定过窗口（用于区分"从未锁定→可降级前台"与"锁定后失效→不降级"）
        self._ever_locked: bool = target_handle is not None
        # 句柄失效警告去重（避免每轮都打 warning）
        self._handle_dead_warned: bool = False

        # 线程控制
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

        # 上次记录文本，用于变化检测
        self._last_text: str = ""

        # 模块加载状态
        self._uia_available = _UIA_AVAILABLE
        self._pyautogui_available = _PYAUTOGUI_AVAILABLE
        self._pytesseract_available = _PYTESSERACT_AVAILABLE
        # 应用 tessdata 目录路径（_configure_tesseract 解析结果）
        self._tessdata_dir: Optional[str] = _APP_TESSDATA_DIR_RESOLVED

        self._logger = logging.getLogger(__name__)

    # ------------------------------------------------------------------ #
    # 启动 / 停止
    # ------------------------------------------------------------------ #
    def start(self) -> None:
        """启动后台检测线程（如已运行则忽略）。"""
        if self._thread is not None and self._thread.is_alive():
            self._logger.warning("监控线程已在运行，忽略重复 start()")
            return

        if not self._uia_available:
            self._logger.warning(
                "uiautomation 模块不可用，屏幕监控将无法获取控件文本: %s",
                _UIA_IMPORT_ERROR,
            )

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="ScreenMonitorThread",
            daemon=True,
        )
        self._thread.start()
        self._logger.info("屏幕监控已启动 (interval=%ss)", self.interval)

    def stop(self) -> None:
        """停止后台检测线程并等待退出。"""
        if self._thread is None or not self._thread.is_alive():
            self._logger.debug("监控线程未运行，无需停止")
            return

        self._stop_event.set()
        self._thread.join(timeout=self.interval * 3 + 1.0)
        self._thread = None
        self._logger.debug("屏幕监控已停止")

    # ------------------------------------------------------------------ #
    # 主循环
    # ------------------------------------------------------------------ #
    def _run_loop(self) -> None:
        """
        后台线程主循环，每 interval 秒检测一次。

        注意：uiautomation 在子线程中使用时必须先初始化 COM（CoInitialize），
        否则会抛出 [WinError -2147221008] 尚未调用 CoInitialize。
        这里使用 uiautomation.UIAutomationInitializerInThread 上下文管理器
        自动处理初始化与反初始化。
        """
        if not self._uia_available:
            # 没有可用的 uiautomation，仍运行循环（窗口查找会返回 None）
            self._run_loop_inner()
            return

        try:
            initializer = ua.UIAutomationInitializerInThread()
        except Exception as e:
            self._logger.warning(
                "创建 UIAutomationInitializerInThread 失败，将以未初始化方式运行: %s", e
            )
            self._run_loop_inner()
            return

        with initializer:
            self._run_loop_inner()

    def _run_loop_inner(self) -> None:
        """实际的检测循环体。"""
        while not self._stop_event.is_set():
            cycle_started = time.perf_counter()
            try:
                self.detect_once()
            except Exception as e:
                self._logger.exception("detect_once 出现未捕获异常: %s", e)

            elapsed = time.perf_counter() - cycle_started
            self._stop_event.wait(max(0.0, self.interval - elapsed))

    # ------------------------------------------------------------------ #
    # 窗口查找
    # ------------------------------------------------------------------ #
    def _is_excluded(self, control) -> bool:
        """判断控件是否为需排除的窗口（自身进程或标题含"小助手"）。

        :param control: uiautomation 控件对象
        :return: True 表示需排除
        """
        try:
            name = control.Name or ""
        except Exception:
            name = ""
        if "小助手" in name:
            return True
        # 合并排除 PID：始终排除当前进程
        exclude_pids: Set[int] = set(self.exclude_pids)
        exclude_pids.add(os.getpid())
        try:
            pid = control.ProcessId
        except Exception:
            pid = 0
        if pid in exclude_pids:
            return True
        return False

    def find_target_window(self):
        """查找目标窗口。

        锁定策略（用户需求：只记录一开始锁定的窗口）：
            - 若曾经锁定过窗口（_ever_locked=True），则**只**使用该句柄，
              绝不降级到前台窗口。句柄失效（窗口关闭）则跳过本轮检测
              （返回 None），等待用户重新开始答题。
            - 若从未锁定（_ever_locked=False，如锁定失败），降级到当前
              前台窗口（兼容旧逻辑）。

        句柄判活用 Win32 IsWindow（无需 COM，快速），避免 ControlFromHandle
        短暂失败时误清空句柄。

        :return: WindowControl 实例，找不到时返回 None
        """
        if not self._uia_available:
            self._logger.warning("uiautomation 不可用，无法查找窗口")
            return None

        # 1) 曾锁定过窗口：严格只用该句柄，不降级前台
        if self._ever_locked:
            handle = self._target_handle
            if not handle:
                # 句柄从未获取到（锁定失败但 _ever_locked 为 True 不会发生，
                # 此分支仅作防御）
                return None

            # Win32 IsWindow 快速判活（无需 COM，不会因 UIA 短暂异常误判）
            try:
                alive = bool(ctypes.windll.user32.IsWindow(handle))
            except Exception:
                alive = True  # API 异常时假设存活，交给 ControlFromHandle 复核

            if not alive:
                # 窗口已关闭：警告一次，跳过本轮，不降级前台
                if not self._handle_dead_warned:
                    self._logger.warning(
                        "锁定的窗口句柄 %d 已失效（窗口可能已关闭），"
                        "跳过检测。如需重新监控请重新开始答题。",
                        handle,
                    )
                    self._handle_dead_warned = True
                return None

            # 句柄存活，通过 UIA 取控件
            try:
                win = ua.ControlFromHandle(handle)
            except Exception as e:
                self._logger.debug("ControlFromHandle 异常: %s", e)
                win = None

            if win is None:
                # 句柄存活但 UIA 暂时取不到控件（罕见），跳过本轮，下轮重试
                # 不清空 _target_handle，不降级前台
                self._logger.debug(
                    "句柄 %d 存活但 ControlFromHandle 返回 None，下轮重试",
                    handle,
                )
                return None

            # 锁定的是自身窗口（不应发生）：跳过，不降级前台
            if self._is_excluded(win):
                self._logger.warning(
                    "锁定的窗口属于自身进程或标题含'小助手'，跳过检测"
                )
                return None

            # 重置失效警告（窗口恢复）
            self._handle_dead_warned = False
            return win

        # 2) 从未锁定过：降级到当前前台窗口（兼容锁定失败的场景）
        try:
            fg = ua.GetForegroundControl()
        except Exception as e:
            self._logger.warning("降级失败：无法获取前台窗口 (GetForegroundControl 异常: %s)", e)
            return None
        if fg is None:
            self._logger.warning("降级失败：当前无前台窗口")
            return None
        # 确保返回的是窗口控件
        try:
            if fg.ControlType != ua.ControlType.WindowControl:
                # 前台控件不是窗口（如聚焦到子控件），取其所在顶层窗口
                top = fg.GetTopWindowControl() if hasattr(
                    fg, "GetTopWindowControl") else None
                if top is None:
                    try:
                        top = fg.GetParentControl()
                    except Exception:
                        top = None
                if top is None:
                    return None
                fg = top
        except Exception:
            pass
        if self._is_excluded(fg):
            self._logger.warning(
                "降级失败：前台窗口仍为自身进程或标题含'小助手'，请切换到 E听说中学窗口"
            )
            return None
        return fg

    # ------------------------------------------------------------------ #
    # UIA 方式获取文本
    # ------------------------------------------------------------------ #
    def get_text_via_uia(self, window) -> str:
        """
        递归遍历窗口的所有子控件，拼接 Name / Value / HelpText 属性。

        :param window: WindowControl 实例
        :return: 去重后的合并文本（每条文本一行）
        """
        if window is None:
            return ""

        texts: Set[str] = set()
        try:
            _collect_control_text(window, texts)
        except Exception as e:
            self._logger.debug("UIA 遍历异常: %s", e)

        # 过滤掉纯空白行，按行合并
        lines = [t.strip() for t in texts if t and t.strip()]
        return "\n".join(lines)

    # ------------------------------------------------------------------ #
    # OCR 方式获取文本
    # ------------------------------------------------------------------ #
    def get_text_via_ocr(self, window) -> str:
        """截取窗口并用 pytesseract 识别。

        锁定窗口（_ever_locked=True）时的截图策略：
        - **锁定窗口在前台** → 屏幕区域截图。此时屏幕该区域显示的就是
          锁定窗口本身，不会截到其他窗口内容，且对 Electron 应用可靠
          （PrintWindow 对 Electron 窗口常返回黑图）。
        - **锁定窗口不在前台**（被其他窗口遮挡/切走）→ PrintWindow 捕获
          窗口自身内容。PrintWindow 失败则**跳过**本轮 OCR（返回空），
          绝不用屏幕区域截图（那会截到上层其他窗口，违反需求）。

        未锁定窗口（降级模式）时用屏幕区域截图。

        :param window: WindowControl 实例
        :return: OCR 识别到的文本
        """
        if not self._pytesseract_available:
            self._logger.debug("pytesseract 不可用，跳过 OCR")
            return ""

        if window is None:
            return ""

        # 获取窗口 BoundingRectangle (left, top, right, bottom)
        try:
            rect = window.BoundingRectangle
            left = rect.left
            top = rect.top
            right = rect.right
            bottom = rect.bottom
        except Exception as e:
            self._logger.debug("获取窗口 BoundingRectangle 失败: %s", e)
            return ""
        width = right - left
        height = bottom - top
        if width <= 0 or height <= 0:
            self._logger.debug("窗口尺寸异常: rect=%s", rect)
            return ""

        image = None

        if self._ever_locked and self._target_handle:
            # 判断锁定窗口是否为当前前台窗口
            try:
                fg_handle = ctypes.windll.user32.GetForegroundWindow()
            except Exception:
                fg_handle = 0
            is_foreground = (fg_handle == self._target_handle)

            if is_foreground:
                # 只有目标窗口在前台时才截图（区域截图对 Electron 可靠）
                if not self._pyautogui_available:
                    self._logger.debug("pyautogui 不可用，无法屏幕截图")
                    return ""
                try:
                    image = pyautogui.screenshot(
                        region=(left, top, width, height)
                    )
                except Exception as e:
                    self._logger.debug("截图失败: %s", e)
                    return ""
            else:
                # 窗口不在前台，直接用 PrintWindow，不再临时置顶（既慢又干扰用户）
                image = self._capture_window_via_printwindow(
                    self._target_handle, width, height
                )
                if image is None:
                    self._logger.debug(
                        "窗口不在前台且 PrintWindow 捕获失败，跳过本轮 OCR"
                    )
                    return ""
        else:
            # 未锁定（降级模式）：屏幕区域截图
            if not self._pyautogui_available:
                self._logger.debug("pyautogui 不可用，无法屏幕截图")
                return ""
            try:
                image = pyautogui.screenshot(region=(left, top, width, height))
            except Exception as e:
                self._logger.warning("截图失败: %s", e)
                return ""

        # OCR 识别：优先 chi_sim+eng，若 chi_sim 未安装则降级为 eng
        return self._ocr_image(image)

    def _capture_window_via_printwindow(self, hwnd: int, width: int, height: int):
        """用 Win32 PrintWindow 捕获窗口自身内容（即使被遮挡）。

        PW_RENDERFULLCONTENT=2 对现代浏览器/Electron 窗口成功率更高。
        返回 PIL.Image；失败（含全黑图）返回 None。

        :param hwnd: 窗口句柄（Python int，64 位系统上可能很大）
        :param width: 窗口宽度
        :param height: 窗口高度
        :return: PIL.Image 实例或 None
        """
        if not self._pyautogui_available:
            return None
        try:
            from PIL import Image
        except ImportError:
            return None

        # 绑定 Win32 API 函数签名，确保 64 位句柄正确传递
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32

        user32.GetWindowDC.argtypes = [ctypes.c_void_p]
        user32.GetWindowDC.restype = ctypes.c_void_p
        user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        user32.ReleaseDC.restype = ctypes.c_int
        user32.PrintWindow.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        user32.PrintWindow.restype = ctypes.c_int
        gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
        gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
        gdi32.CreateCompatibleBitmap.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
        ]
        gdi32.CreateCompatibleBitmap.restype = ctypes.c_void_p
        gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        gdi32.SelectObject.restype = ctypes.c_void_p
        gdi32.GetDIBits.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        gdi32.GetDIBits.restype = ctypes.c_int
        gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
        gdi32.DeleteObject.restype = ctypes.c_int
        gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
        gdi32.DeleteDC.restype = ctypes.c_int

        hwnd_ptr = ctypes.c_void_p(hwnd)

        # 限制尺寸，避免极端大窗口耗尽内存
        width = max(1, min(width, 4096))
        height = max(1, min(height, 4096))

        hwnd_dc = None
        mem_dc = None
        bitmap = None
        old_bitmap = None
        try:
            hwnd_dc = user32.GetWindowDC(hwnd_ptr)
            if not hwnd_dc:
                return None
            mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
            if not mem_dc:
                return None
            bitmap = gdi32.CreateCompatibleBitmap(hwnd_dc, width, height)
            if not bitmap:
                return None
            old_bitmap = gdi32.SelectObject(mem_dc, bitmap)

            # PrintWindow: 0=普通, 2=PW_RENDERFULLCONTENT（现代应用更好）
            ret = user32.PrintWindow(hwnd_ptr, mem_dc, 2)
            if ret == 0:
                ret = user32.PrintWindow(hwnd_ptr, mem_dc, 0)
            if ret == 0:
                return None

            # 取位图数据
            bmi = self._make_bitmapinfo(width, height)
            buf = ctypes.create_string_buffer(width * height * 4)
            rows = gdi32.GetDIBits(
                mem_dc, bitmap, 0, height, buf, ctypes.byref(bmi), 0
            )
            if rows == 0:
                return None

            # BGRA → RGBA，组装 PIL Image
            img = Image.frombuffer("RGBA", (width, height), buf.raw, "raw", "BGRA", 0, 1)

            # 检测全黑（PrintWindow 对部分窗口返回黑图）
            extrema = img.getextrema()
            if all(mx == 0 for _, mx in extrema):
                return None
            return img
        except Exception as e:
            self._logger.debug("PrintWindow 捕获异常: %s", e)
            return None
        finally:
            # 严格释放 GDI 资源，避免泄漏
            try:
                if old_bitmap and mem_dc:
                    gdi32.SelectObject(mem_dc, old_bitmap)
            except Exception:
                pass
            if bitmap:
                gdi32.DeleteObject(bitmap)
            if mem_dc:
                gdi32.DeleteDC(mem_dc)
            if hwnd_dc:
                user32.ReleaseDC(hwnd_ptr, hwnd_dc)

    @staticmethod
    def _bring_to_foreground_temp(hwnd: int) -> Optional[int]:
        """临时将窗口设为前台（绕过 SetForegroundWindow 限制）。

        使用 AttachThreadInput 将当前线程附加到前台线程的输入队列，
        使 SetForegroundWindow 可用。返回原前台窗口句柄（供恢复用）；
        失败返回 None。

        :param hwnd: 要设为前台的窗口句柄
        :return: 原前台窗口句柄，或 None（失败时）
        """
        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32

            fg_hwnd = user32.GetForegroundWindow()
            if fg_hwnd == hwnd:
                return None  # 已经是前台，无需切换

            current_tid = kernel32.GetCurrentThreadId()
            fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None)

            # 附加到前台线程的输入队列
            if fg_tid and fg_tid != current_tid:
                user32.AttachThreadInput(current_tid, fg_tid, True)

            try:
                user32.SetForegroundWindow(hwnd)
                user32.BringWindowToTop(hwnd)
            finally:
                if fg_tid and fg_tid != current_tid:
                    user32.AttachThreadInput(current_tid, fg_tid, False)

            return fg_hwnd
        except Exception as e:
            _logger = logging.getLogger(__name__)
            _logger.debug("临时置顶窗口失败: %s", e)
            return None

    @staticmethod
    def _make_bitmapinfo(width: int, height: int):
        """构造 BITMAPINFO 结构（32bit BGRA, 自上而下）。"""
        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD),
                ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG),  # 负值=自上而下
                ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        class BITMAPINFO(ctypes.Structure):
            _fields_ = [
                ("bmiHeader", BITMAPINFOHEADER),
                ("bmiColors", wintypes.DWORD * 3),
            ]

        bi = BITMAPINFO()
        bi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bi.bmiHeader.biWidth = width
        bi.bmiHeader.biHeight = -height  # 负值：自上而下，避免上下翻转
        bi.bmiHeader.biPlanes = 1
        bi.bmiHeader.biBitCount = 32
        bi.bmiHeader.biCompression = 0  # BI_RGB
        bi.bmiHeader.biSizeImage = width * height * 4
        return bi

    def _ocr_image(self, image) -> str:
        """
        对 PIL Image 执行 OCR，自动尝试多种语言组合。

        :param image: PIL.Image 实例
        :return: 识别到的文本
        """
        # 候选语言配置，按优先级尝试
        lang_candidates: List[str] = ["chi_sim+eng", "chi_sim", "eng"]
        last_error: Optional[Exception] = None

        # 如果已设置 TESSDATA_PREFIX 环境变量，tesseract 会自动使用
        # 仅在未设置时才通过 --tessdata-dir 指定路径（不加引号）
        env_prefix = os.environ.get("TESSDATA_PREFIX", "")
        config_parts = ["--psm", "11"]
        if self._tessdata_dir and not env_prefix:
            config_parts.extend(["--tessdata-dir", self._tessdata_dir])
        config_str = " ".join(config_parts)

        for lang in lang_candidates:
            try:
                text = pytesseract.image_to_string(image, lang=lang, config=config_str)
                return text or ""
            except Exception as e:
                last_error = e
                # 若错误信息包含 lang 缺失关键字，则继续尝试下一个候选
                msg = str(e).lower()
                if "tesseract" in msg or "lang" in msg or "not in the path" in msg \
                        or "traineddata" in msg or "can't" in msg:
                    self._logger.debug("OCR 语言 %s 不可用，尝试下一个: %s", lang, e)
                    continue
                # 其它错误直接返回空
                self._logger.warning("OCR 识别失败 (lang=%s): %s", lang, e)
                return ""

        self._logger.warning(
            "所有 OCR 语言配置均失败，请检查 tesseract 安装与语言包: %s", last_error
        )
        return ""

    # ------------------------------------------------------------------ #
    # 单次检测
    # ------------------------------------------------------------------ #
    def detect_once(self) -> Optional[str]:
        """
        执行一次完整检测流程：

        1. 查找目标窗口（锁定句柄优先，否则前台窗口）
        2. 通过 UIA 获取窗口文本
        3. 始终用 OCR 补充（浏览器/Electron 应用的 UIA 树通常只有窗口标题）
        4. 与上次记录比较字数差，若 > min_diff 则触发回调并返回新文本

        :return: 有效更新返回新文本字符串，否则返回 None
        """
        # region debug-point prompt-marker-lag
        detect_started = time.perf_counter()
        window = self.find_target_window()
        if window is None:
            self._logger.warning(
                "屏幕识别诊断: 未找到目标窗口, target_handle=%s, ever_locked=%s",
                self._target_handle,
                self._ever_locked,
            )
            return None

        self._logger.debug(
            "屏幕识别诊断: 已找到目标窗口, target_handle=%s, window_type=%s",
            self._target_handle,
            type(window).__name__,
        )

        # UIA 和 OCR 串行采集（必须在当前线程，COM 已通过
        # UIAutomationInitializerInThread 初始化；子线程跨线程访问 COM
        # 对象会失败，导致返回空文本）
        uia_text: str = ""
        ocr_text: str = ""
        uia_elapsed = 0.0
        ocr_elapsed = 0.0

        t = time.perf_counter()
        try:
            uia_text = self.get_text_via_uia(window)
        except Exception as exc:
            self._logger.debug("UIA 异常: %s", exc)
            uia_text = ""
        uia_elapsed = time.perf_counter() - t

        t = time.perf_counter()
        try:
            ocr_text = self.get_text_via_ocr(window)
        except Exception as exc:
            self._logger.debug("OCR 异常: %s", exc)
            ocr_text = ""
        ocr_elapsed = time.perf_counter() - t

        merged = self._merge_texts(uia_text, ocr_text)
        self._logger.debug(
            "提示音延迟诊断: uia_ms=%.1f, ocr_ms=%.1f, total_to_merge_ms=%.1f",
            uia_elapsed * 1000,
            ocr_elapsed * 1000,
            (time.perf_counter() - detect_started) * 1000,
        )
        self._logger.debug(
            "文本检测: UIA=%d字, OCR=%d字, 合并=%d字",
            len(uia_text), len(ocr_text), len(merged)
        )
        self._logger.debug(
            "屏幕识别诊断: UIA=%d字, OCR=%d字, merged=%d字, merged_preview=%r",
            len(uia_text),
            len(ocr_text),
            len(merged),
            merged[:120],
        )
        # endregion debug-point screen-empty-runtime

        merged = merged.strip()
        if self.on_marker_update is not None:
            try:
                self._logger.debug(
                    "诊断回调入口: merged_len=%d, marker_prompt=%s, marker_record=%s, last_len=%d",
                    len(merged),
                    has_standalone_marker(merged, "提示音"),
                    has_unquoted_marker(merged, "开始录音"),
                    len(self._last_text),
                )
                self.on_marker_update(
                    merged,
                    has_standalone_marker(merged, "提示音"),
                    has_unquoted_marker(merged, "开始录音"),
                    "提交时间" in merged,
                )
                self._logger.debug(
                    "提示音延迟诊断: marker_callback_ms=%.1f, prompt=%s",
                    (time.perf_counter() - detect_started) * 1000,
                    has_standalone_marker(merged, "提示音"),
                )
            except Exception:
                self._logger.exception("on_marker_update 回调异常")
        if not merged:
            self._logger.debug("检测到的文本为空，跳过")
            return None

        with self._lock:
            last_text = self._last_text
            # region debug-point prompt-trigger-context-dedup
            self._logger.debug(
                "诊断屏幕去重: merged_len=%d, last_len=%d, has_prompt=%s, has_record=%s",
                len(merged),
                len(last_text),
                "提示音" in merged,
                "开始录音" in merged,
            )
            # endregion
            # 首次检测：last_text 为空时，任何非空文本都触发
            is_first_detection = (last_text == "")
            if not is_first_detection:
                diff = abs(len(merged) - len(last_text))
                trigger_present = (
                    has_standalone_marker(merged, "提示音")
                    or has_unquoted_marker(merged, "开始录音")
                    or "提交时间" in merged
                    or "装填" in merged
                    or "发射" in merged
                    or "准备朗读" in merged
                    or "准备回答" in merged
                )
                # 智能去重（用户需求）：
                # - 长文本(>long_threshold=100) 变化 <= min_diff_long(20) 时跳过
                # - 短文本(<=long_threshold)   变化 <= min_diff(10)     时跳过
                # 过滤光标闪烁、微小字数波动等无效更新
                total_len = len(merged)
                threshold = (self.min_diff_long
                             if total_len > self.long_threshold
                             else self.min_diff)
                trigger_changed = (
                    (
                        has_standalone_marker(merged, "提示音")
                        or has_standalone_marker(last_text, "提示音")
                        or has_unquoted_marker(merged, "开始录音")
                        or has_unquoted_marker(last_text, "开始录音")
                        or "提交时间" in merged
                        or "提交时间" in last_text
                        or "装填" in merged
                        or "装填" in last_text
                        or "发射" in merged
                        or "发射" in last_text
                        or "准备朗读" in merged
                        or "准备朗读" in last_text
                        or "准备回答" in merged
                        or "准备回答" in last_text
                    )
                    and merged != last_text
                )
                if trigger_changed or trigger_present:
                    self._logger.debug("触发词相关文本变化，跳过字数阈值过滤")
                elif diff <= threshold:
                    self._logger.debug(
                        "诊断普通记录去重返回: merged_len=%d, last_len=%d, diff=%d, threshold=%d",
                        len(merged), len(last_text), diff, threshold,
                    )
                    self._logger.debug(
                        "智能去重：总字数 %d, 阈值 %d, 变化 %d <= %d，忽略更新",
                        total_len, threshold, diff, threshold,
                    )
                    return None
            self._last_text = merged

        # 在锁外触发回调，避免回调内可能引发重入死锁
        try:
            self._logger.debug("诊断普通记录回调: text_len=%d", len(merged))
            self.on_update(merged)
            self._logger.debug(
                "提示音延迟诊断: detect_once_total_ms=%.1f",
                (time.perf_counter() - detect_started) * 1000,
            )
        except Exception as e:
            self._logger.exception("on_update 回调异常: %s", e)

        return merged

    # ------------------------------------------------------------------ #
    # 文本合并去重
    # ------------------------------------------------------------------ #
    @staticmethod
    def _merge_texts(*texts: str) -> str:
        """
        将多段文本按行合并并去重，保留首次出现顺序。

        :param texts: 多段文本
        :return: 合并去重后的文本
        """
        seen: Set[str] = set()
        result: List[str] = []
        for text in texts:
            if not text:
                continue
            for line in text.splitlines():
                line = line.strip()
                if not line or line in seen:
                    continue
                seen.add(line)
                result.append(line)
        return "\n".join(result)


# --------------------------------------------------------------------------- #
# 模块自测
# --------------------------------------------------------------------------- #
def _default_on_update(text: str) -> None:
    """默认回调：打印检测到的新文本前 200 字符。"""
    preview = text.replace("\n", " | ")[:200]
    print(f"[屏幕更新] {preview}")


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    monitor = ScreenMonitor(on_update=_default_on_update, interval=0.5)
    monitor.start()
    try:
        time.sleep(3)
    finally:
        monitor.stop()
    print("自测完成。")
