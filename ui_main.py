# -*- coding: utf-8 -*-
"""主窗口模块 (ui_main.py)

实现 E听说小助手的主界面，包含：
- 初始页：开始答题 / 高级设置 两个按钮（居中）
- 答题运行页：手动装填/发射/卸载/退出答题 + 状态显示 + 记录显示

线程安全重点：
    MainController 的 on_state_change 回调来自后台线程（音频/屏幕监控
    线程、自动装填线程），绝对不能直接操作 QWidget。本模块通过
    pyqtSignal(dict) 把状态从后台线程派发到主线程，槽函数 _update_ui
    在主线程安全地更新 UI。
"""

import ctypes
from ctypes import wintypes
import logging
import os
import sys

from PyQt5.QtCore import Qt, QTimer, pyqtSignal, pyqtSlot
from PyQt5.QtGui import QColor, QIcon, QPalette, QPixmap
from PyQt5.QtWidgets import (
    QApplication,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from main_controller import MainController


# 状态颜色名 → QColor 映射
_STATUS_COLOR_MAP = {
    "green": QColor(0, 160, 0),
    "orange": QColor(255, 140, 0),
    "red": QColor(220, 0, 0),
    "gray": QColor(128, 128, 128),
}

# 图标路径（assets/icon.ico）
_ICON_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "assets", "icon.ico"
)


class MainWindow(QMainWindow):
    """主窗口

    通过 QStackedWidget 在"初始页"与"答题运行页"之间切换。
    MainController 的状态回调通过 state_changed 信号跨线程派发到主线程。
    """

    # 跨线程状态信号：MainController 回调（后台线程）emit，主线程槽函数接收
    # 使用 pyqtSignal(dict) 保证线程安全，避免后台线程直接操作 QWidget
    state_changed = pyqtSignal(dict)
    # 鼠标监听控制信号：从子线程 emit，主线程槽函数接收
    mouse_monitor_changed = pyqtSignal(bool)

    def __init__(self) -> None:
        super().__init__()

        # 窗口基础设置
        self.setWindowTitle("E听说小助手")
        if os.path.exists(_ICON_PATH):
            self.setWindowIcon(QIcon(_ICON_PATH))
        self.resize(600, 500)

        # 当前是否在答题中（供按钮处理函数判断）
        self._running = False

        # --- 先创建页面（_update_ui 依赖的控件在此创建）---
        # 必须在创建 MainController 之前完成，因为 controller.__init__
        # 末尾会 _emit_state 触发 _update_ui，此时所有控件需已就绪
        self._stack = QStackedWidget()
        self.setCentralWidget(self._stack)

        self._init_page = self._build_init_page()
        self._run_page = self._build_run_page()
        self._stack.addWidget(self._init_page)
        self._stack.addWidget(self._run_page)
        self._stack.setCurrentWidget(self._init_page)

        # --- 连接信号-槽 ---
        # state_changed 信号绑定到 _update_ui 槽函数
        # 由于信号发射源可能在后台线程，Qt 默认 AutoConnection 会自动
        # 使用 QueuedConnection 将槽函数调用投递到主线程执行
        self.state_changed.connect(self._update_ui)
        # 鼠标监听控制信号绑定到槽函数（跨线程安全）
        self.mouse_monitor_changed.connect(self._on_mouse_monitor_request)

        # --- 创建主控制器 ---
        # on_state_change 回调来自后台线程，传入 self.state_changed.emit
        # 让回调通过信号机制跨线程派发，绝不直接操作 UI
        # on_mouse_monitor 控制主线程 Win32 全局钩子的安装/卸载
        self.controller = MainController(
            on_state_change=self.state_changed.emit,
            on_mouse_monitor=self._on_mouse_monitor,
        )

        # --- 鼠标点击监听（Win32 全局钩子 WH_MOUSE_LL，主线程安装）---
        # 钩子安装在主线程中，Qt 事件循环作为消息循环触发钩子回调
        # 不需要 QTimer 轮询，不依赖 GIL，能捕获任意窗口的鼠标点击
        self._mouse_hook = None
        self._mouse_hook_proc = None  # 保持回调引用，防止 GC
        self._mouse_prev_pressed = False
        self._mouse_active = False

        # Win32 API 类型设置（64位兼容）
        self._user32 = ctypes.windll.user32
        self._kernel32 = ctypes.windll.kernel32

        self._kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        self._kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        self._kernel32.GetLastError.argtypes = []
        self._kernel32.GetLastError.restype = wintypes.DWORD

        self._user32.SetWindowsHookExW.argtypes = [
            ctypes.c_int,       # idHook
            ctypes.c_void_p,    # lpfn
            ctypes.c_void_p,    # hmod
            wintypes.DWORD,     # dwThreadId
        ]
        self._user32.SetWindowsHookExW.restype = ctypes.c_void_p

        self._user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
        self._user32.UnhookWindowsHookEx.restype = wintypes.BOOL

        self._user32.CallNextHookEx.argtypes = [
            ctypes.c_void_p,    # hhk
            ctypes.c_int,       # nCode
            ctypes.c_size_t,    # wParam (WPARAM)
            ctypes.c_ssize_t,   # lParam (LPARAM)
        ]
        self._user32.CallNextHookEx.restype = ctypes.c_ssize_t

        # MSLLHOOKSTRUCT 结构定义
        class MSLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [
                ("pt", wintypes.POINT),
                ("mouseData", wintypes.DWORD),
                ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_void_p),
            ]
        self._MSLLHOOKSTRUCT = MSLLHOOKSTRUCT

        # 钩子回调函数类型（64位: LRESULT/WPARAM/LPARAM 均为8字节）
        self._HOOKPROC = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t,  # LRESULT
            ctypes.c_int,      # nCode
            ctypes.c_size_t,   # WPARAM
            ctypes.c_ssize_t,  # LPARAM
        )

    def start_mouse_monitor(self) -> None:
        """安装 Win32 全局鼠标钩子（WH_MOUSE_LL）

        钩子在主线程中安装，Qt 事件循环作为消息循环触发钩子回调。
        不需要 QTimer 轮询，不依赖 GIL，能捕获任意窗口的鼠标点击。
        """
        if self._mouse_active:
            return
        WH_MOUSE_LL = 14
        WM_LBUTTONDOWN = 0x0201

        def _hook_proc(nCode, wParam, lParam):
            """钩子回调：检测 WM_LBUTTONDOWN"""
            if nCode >= 0 and wParam == WM_LBUTTONDOWN:
                try:
                    mouse_struct = ctypes.cast(
                        lParam, ctypes.POINTER(self._MSLLHOOKSTRUCT)
                    ).contents
                    x, y = int(mouse_struct.pt.x), int(mouse_struct.pt.y)
                    logging.info("检测到鼠标点击(钩子): (%d, %d)", x, y)
                    sf = getattr(self.controller, "_special_flow", None)
                    if sf is not None:
                        sf._on_mouse_click(x, y)
                except Exception:
                    logging.exception("鼠标钩子回调异常")
            return self._user32.CallNextHookEx(None, nCode, wParam, lParam)

        # 保持回调引用，防止被垃圾回收
        self._mouse_hook_proc = self._HOOKPROC(_hook_proc)

        hmod = self._kernel32.GetModuleHandleW(None)
        hook = self._user32.SetWindowsHookExW(
            WH_MOUSE_LL, self._mouse_hook_proc, hmod, 0
        )
        if not hook:
            err = self._kernel32.GetLastError()
            logging.error("SetWindowsHookEx 失败，错误码: %d", err)
            return

        self._mouse_hook = hook
        self._mouse_active = True
        logging.info("鼠标全局钩子已安装（主线程）")

    def stop_mouse_monitor(self) -> None:
        """卸载 Win32 全局鼠标钩子"""
        if not self._mouse_active:
            return
        if self._mouse_hook is not None:
            self._user32.UnhookWindowsHookEx(self._mouse_hook)
            self._mouse_hook = None
        self._mouse_hook_proc = None
        self._mouse_active = False
        logging.info("鼠标全局钩子已卸载")

    def _on_mouse_monitor(self, active: bool) -> None:
        """MainController 回调：从子线程调用，通过信号转发到主线程"""
        self.mouse_monitor_changed.emit(active)

    @pyqtSlot(bool)
    def _on_mouse_monitor_request(self, active: bool) -> None:
        """主线程槽函数：安装/卸载鼠标钩子"""
        if active:
            self.start_mouse_monitor()
        else:
            self.stop_mouse_monitor()

    # ------------------------------------------------------------------
    # 页面构建
    # ------------------------------------------------------------------
    def _build_init_page(self) -> QWidget:
        """构建初始页"""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setAlignment(Qt.AlignCenter)

        try:
            self.img_label = QLabel()
            self.img_label.setFixedSize(200, 200)
            pixmap = QPixmap(_ICON_PATH).scaled(
                200, 200, Qt.KeepAspectRatio, Qt.SmoothTransformation
            )
            self.img_label.setPixmap(pixmap)
            layout.addWidget(self.img_label, alignment=Qt.AlignCenter)
        except Exception as e:
            logging.error(f"加载logo图片失败: {e}")
            self.img_label = QLabel("logo图片加载失败")
            layout.addWidget(self.img_label, alignment=Qt.AlignCenter)

        self.btn_start = QPushButton("开始答题")
        self.btn_start.setFixedSize(280, 60)
        self.btn_start.clicked.connect(self._on_start_clicked)

        instruction = QLabel(
            "请提前在E听说中学中打开练习，并在开始后暂停，\n"
            "然后点击小助手的开始答题按钮，并点击E听说播放按钮"
        )
        instruction.setAlignment(Qt.AlignCenter)
        instruction.setWordWrap(False)

        layout.addStretch(1)
        layout.addWidget(self.btn_start, alignment=Qt.AlignCenter)
        layout.addSpacing(20)
        layout.addWidget(instruction, alignment=Qt.AlignCenter)
        layout.addStretch(1)
        return page

    def _build_run_page(self) -> QWidget:
        """构建答题运行页"""
        page = QWidget()
        layout = QVBoxLayout(page)

        # 顶部按钮栏
        btn_bar = QHBoxLayout()
        self.btn_fill = QPushButton("手动装填")
        self.btn_fire = QPushButton("手动发射")
        self.btn_unload = QPushButton("手动卸载")
        self.btn_exit = QPushButton("退出答题")
        btn_bar.addWidget(self.btn_fill)
        btn_bar.addWidget(self.btn_fire)
        btn_bar.addWidget(self.btn_unload)
        btn_bar.addStretch(1)
        btn_bar.addWidget(self.btn_exit)

        self.btn_fill.clicked.connect(self._on_fill_clicked)
        self.btn_fire.clicked.connect(self._on_fire_clicked)
        self.btn_unload.clicked.connect(self._on_unload_clicked)
        self.btn_exit.clicked.connect(self._on_exit_quiz)

        # 状态标签（大字号 + 彩色）
        self.status_label = QLabel("待机")
        font = self.status_label.font()
        font.setPointSize(15)
        font.setBold(True)
        self.status_label.setFont(font)
        self.status_label.setAlignment(Qt.AlignCenter)
        self.status_label.setWordWrap(True)

        # 初始化为灰色
        pal = self.status_label.palette()
        pal.setColor(QPalette.WindowText, _STATUS_COLOR_MAP["gray"])
        self.status_label.setPalette(pal)

        self.log_edit = self._build_record_edit()
        log_box = self._wrap_group("运行日志", self.log_edit)

        # 组装
        layout.addLayout(btn_bar)
        layout.addWidget(self.status_label)
        layout.addWidget(log_box, stretch=1)

        return page

    def _build_record_edit(self) -> QPlainTextEdit:
        """创建只读的记录显示框（带滚动条）

        - 垂直滚动条按需显示
        - 禁用横向滚动条（ScrollBarAlwaysOff）
        - 按窗口宽度自动换行（WidgetWidth），避免长行横向溢出
        """
        edit = QPlainTextEdit()
        edit.setReadOnly(True)
        edit.setPlaceholderText("暂无记录")
        # 垂直滚动条按需显示，禁用横向滚动条
        edit.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        edit.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        # 按窗口宽度自动换行，长行不再横向溢出
        edit.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        return edit

    def _wrap_group(self, title: str, widget: QWidget) -> QGroupBox:
        """用 QGroupBox 包裹控件并加标题"""
        box = QGroupBox(title)
        layout = QVBoxLayout(box)
        layout.addWidget(widget)
        return box

    # ------------------------------------------------------------------
    # 按钮事件
    # ------------------------------------------------------------------
    def _on_start_clicked(self) -> None:
        """开始答题：切换到运行页并启动 controller

        controller.start_quiz 内部已处理重复启动（已在运行时直接返回）。
        """
        started = self.controller.start_quiz()
        if started:
            self._stack.setCurrentWidget(self._run_page)
        else:
            QMessageBox.warning(
                self,
                "启动失败",
                "ETS 自动流程启动失败，请检查日志和 ETS 数据目录。",
            )

    def _on_fill_clicked(self) -> None:
        """手动装填：调用 controller.manual_fill"""
        self.controller.manual_fill()

    def _on_fire_clicked(self) -> None:
        """手动发射：调用 controller.manual_fire"""
        self.controller.manual_fire()

    def _on_unload_clicked(self) -> None:
        """手动卸载：调用 controller.manual_unload"""
        self.controller.manual_unload()

    def _on_exit_quiz(self) -> None:
        """退出答题：停止 controller，切回初始页"""
        self.controller.stop_quiz()
        self._stack.setCurrentWidget(self._init_page)

    # ------------------------------------------------------------------
    # UI 更新（主线程槽函数，线程安全）
    # ------------------------------------------------------------------
    @pyqtSlot(dict)
    def _update_ui(self, state: dict) -> None:
        """主线程槽函数：根据 state 更新 UI（线程安全）

        此槽函数通过 state_changed 信号触发。由于信号发射源（controller
        回调）可能在后台线程，Qt 自动使用 QueuedConnection 将槽函数调用
        投递到主线程的事件循环中执行，因此这里可以安全地操作 QWidget。

        Args:
            state: 状态字典，包含 running / status / status_color / logs /
                loaded_answer 字段
        """
        # 更新运行标志（供快捷键处理函数判断）
        self._running = bool(state.get("running", False))

        # 状态文字 + 颜色
        status = state.get("status", "")
        color_name = state.get("status_color", "gray")
        self.status_label.setText(status)
        color = _STATUS_COLOR_MAP.get(color_name, _STATUS_COLOR_MAP["gray"])
        pal = self.status_label.palette()
        pal.setColor(QPalette.WindowText, color)
        self.status_label.setPalette(pal)

        # 记录区更新：保存滚动位置 → 设置文本 → 智能自动滚动
        self._update_edit_with_smart_scroll(self.log_edit, state.get("logs", ""))

    def _update_edit_with_smart_scroll(
        self, edit: QPlainTextEdit, new_text: str
    ) -> None:
        """更新文本框内容，智能处理滚动位置。

        规则：
        - 如果用户当前滚动位置在底部 10% 区域内，则自动滚到底部
          （跟随最新内容）
        - 如果用户正在查看历史内容（已向上滚动），则保持当前位置
          不打扰用户阅读
        """
        sb = edit.verticalScrollBar()
        prev_max = sb.maximum()
        prev_value = sb.value()

        # 判断用户是否在底部 10% 区域内
        near_bottom = True
        if prev_max > 0:
            # 计算当前位置距底部的比例
            distance_from_bottom = prev_max - prev_value
            ten_percent = max(prev_max // 10, 50)
            near_bottom = distance_from_bottom <= ten_percent

        # 更新文本
        edit.setPlainText(new_text)

        # 根据之前的滚动状态决定是否自动滚动
        if near_bottom:
            # 用户在底部附近，自动滚到底部
            sb.setValue(sb.maximum())
        # 否则保持用户之前的滚动位置（向上查看历史时不打扰）

    # ------------------------------------------------------------------
    # 关闭事件
    # ------------------------------------------------------------------
    def closeEvent(self, event) -> None:
        """关闭窗口：先 stop_quiz，再 cleanup

        controller.cleanup 内部会调用 stop_quiz（含 restore_device），
        确保子模块停止、设备恢复。
        """
        try:
            self.controller.cleanup()
        except Exception as exc:
            print(f"[MainWindow] cleanup 异常：{exc}")
        super().closeEvent(event)


# ---------------------------------------------------------------------------
# Smoke test
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    # 2 秒后自动退出，验证窗口能创建不崩溃
    QTimer.singleShot(2000, app.quit)
    sys.exit(app.exec_())
