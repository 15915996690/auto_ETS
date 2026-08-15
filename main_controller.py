# -*- coding: utf-8 -*-
"""主状态机控制器 (main_controller.py)

协调音频捕获、屏幕监控、TTS 注入与 ETS 自动流程，实现 E听说小助手的自动答题流程。

参考开发文档第 8.4 节，状态机逻辑：
    1. 屏幕检测到"提示音" → 自动装填答案 → 阻塞等待"开始录音"出现
       → 等待 0.5s → 注入答案 → 等待"开始录音"消失 → 解除阻塞
    2. 手动装填仅生成答案，不进入阻塞态，不触发录音等待
    3. 屏幕出现"提交时间"或用户点击"退出答题" → 退出答题状态，恢复音频默认设备

线程安全：
    - audio_record / screen_record / loaded_answer / running / _blocking / _status
      等共享状态用 self._lock 保护
    - 自动装填流程在独立线程运行，不阻塞屏幕监控回调
    - on_state_change 回调在锁外调用，避免死锁
"""

import ctypes
import logging
import os
import re
import threading
import winsound
import time
from typing import Callable, List, Optional, Tuple

import pyautogui
from screen_monitor import ScreenMonitor, has_unquoted_marker
from tts_injector import TTSInjector
from ets_automation import ETSAutomation, ETSAutomationError

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
# 状态颜色
COLOR_GREEN = "green"    # 正常运行 / 注入中
COLOR_ORANGE = "orange"  # 等待 / 装填中
COLOR_RED = "red"        # 错误 / 失败
COLOR_GRAY = "gray"      # 待机 / 已卸载

# 触发词
TRIGGER_PROMPT = "提示音"      # 题目即将开始，需预先装填答案
TRIGGER_RECORD = "开始录音"    # E听说开始录音，此时注入答案
TRIGGER_SUBMIT = "提交时间"    # 训练结束，退出答题
TRIGGER_QUESTION_PATTERN = re.compile(
    r"第\s*[0-9一二三四五六七八九十百千万]+\s*小题"
)

# 自动装填流程超时（秒）
TIMEOUT_WAIT_RECORD_APPEAR = 30.0   # 等待"开始录音"出现
TIMEOUT_WAIT_RECORD_GONE = 180.0    # 等待"开始录音"消失（录音可能较长）
RECORD_APPEAR_DELAY = 0.5           # 检测到"开始录音"后的等待时长

# 轮询间隔（秒）
POLL_INTERVAL = 0.1


class ScreenLogHandler(logging.Handler):
    """将 info+ 级别日志推送到 UI 屏幕日志面板"""

    def __init__(self, controller: "MainController") -> None:
        super().__init__(level=logging.INFO)
        self._controller = controller

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self._controller._push_log(msg)
        except Exception:
            pass


class MainController:
    """主状态机控制器

    协调 AudioCapture / ScreenMonitor / TTSInjector / ETSAutomation 四大子模块，
    实现自动装填-注入状态机。

    Args:
        on_state_change: UI 状态回调，签名 (state: dict) -> None。
            state 包含 running / status / status_color / audio_record /
            screen_record / loaded_answer 六个字段。
        on_mouse_monitor: 鼠标监听控制回调，签名 (active: bool) -> None。
            True=启动主线程 QTimer 轮询，False=停止。用于特殊流程的鼠标点击监听。
    """

    def __init__(
        self,
        on_state_change: Callable[[dict], None],
        on_mouse_monitor: Optional[Callable[[bool], None]] = None,
    ) -> None:
        self._on_state_change = on_state_change
        self._on_mouse_monitor = on_mouse_monitor

        # 共享状态锁：保护以下所有字段
        self._lock = threading.Lock()
        self._audio_record: str = ""
        self._screen_record: str = ""
        self._logs: List[str] = []
        self._loaded_answer: str = ""          # 已装填答案
        self._running: bool = False            # 是否在答题中
        self._blocking: bool = False           # 自动逻辑阻塞标志
        self._status: str = "待机"             # 当前状态文字
        self._status_color: str = COLOR_GRAY   # 当前状态颜色
        # 最新一次的屏幕文本（ScreenMonitor 传入的是完整窗口文本）
        # 用于轮询检查"开始录音"等触发词的当前出现/消失状态
        self._latest_screen_text: str = ""
        self._last_recorded_screen_text: str = ""
        self._initial_screen_sent = False
        self._prompt_armed: bool = True
        self._record_armed: bool = True
        self._auto_marker_armed: bool = True

        # 装填好的答案文本；模仿朗读时可能为空（因为用现成 mp3）
        self._loaded_answer: str = ""
        # 装填好的现成音频路径（模仿朗读的 content.mp3），优先播放
        self._loaded_audio_path: str = ""

        # 声音状态：有声音时在音频记录末尾显示 "..." 表示正在识别中
        self._speaking: bool = False
        # 当前识别语言模式（"zh" / "en"），用于检测切换
        # zh → language=zh_cn, vad_eos=1200；en → language=en_us, vad_eos=800
        self._lang_mode: str = "zh"
        self._pending_lang_mode: Optional[str] = None
        self._pending_lang_count: int = 0

        # 子模块实例（start_quiz 时创建）
        self._screen_monitor: Optional[ScreenMonitor] = None
        self._tts_injector: Optional[TTSInjector] = None
        self._ets_automation: Optional[ETSAutomation] = None

        # 自动装填线程引用（用于 stop_quiz 时 join）
        self._auto_fill_thread: Optional[threading.Thread] = None
        self._auto_fill_token = 0
        # 倒计时线程引用（start_quiz 后3秒倒计时，用于 stop_quiz 时 join）
        self._countdown_thread: Optional[threading.Thread] = None
        # 自动装填流程停止信号（stop_quiz 时 set，用于唤醒等待中的轮询）
        self._auto_stop_event = threading.Event()
        # 装填完成事件：答案/音频已准备好，但尚未发射
        self._fill_ready_event = threading.Event()
        # 自动发射线程完成一轮录音等待和注入后的事件
        self._auto_round_complete_event = threading.Event()

        # 特殊流程控制器（练习匹配成功后触发）
        self._special_flow: Optional["SpecialFlowController"] = None

        # 屏幕日志处理器：捕获 info+ 日志推送到 UI
        self._screen_handler = ScreenLogHandler(self)
        self._screen_handler.setFormatter(logging.Formatter("%(message)s"))
        logging.getLogger().addHandler(self._screen_handler)

        # 发射初始状态
        self._emit_state()

    # ------------------------------------------------------------------
    # 内部：清理残留实例（防重入）
    # ------------------------------------------------------------------
    def _cleanup_old_instances(self) -> None:
        """安全停止可能残留的旧 AudioCapture/ScreenMonitor 实例。

        日志曾显示 AudioCapture 和 ScreenMonitor 被启动两次，
        原因是 start_quiz() 被重复调用。此方法在创建新实例前
        先停止旧实例，避免资源泄漏和重复采集。
        """
        if self._screen_monitor is not None:
            try:
                self._screen_monitor.stop()
                logger.debug("已停止残留的 ScreenMonitor 实例")
            except Exception:
                logger.warning("停止残留 ScreenMonitor 异常")
            self._screen_monitor = None

    # ------------------------------------------------------------------
    # 公共接口
    # ------------------------------------------------------------------
    def start_quiz(self) -> bool:
        """开始答题

        流程：
            1. 检查是否已有实例在运行，如有则先安全停止
            2. 创建 AudioCapture（麦克风直采 + 讯飞 ASR），设置暂停事件
            3. 创建 TTSInjector（默认扬声器播放），绑定暂停/恢复回调
            4. 将系统默认扬声器音量调到最大
            5. 启动音频捕获
            6. 启动屏幕监控
            7. running=True，状态"监听中"

        Returns:
            是否成功启动（至少一个子模块启动成功即视为成功）
        """
        with self._lock:
            if self._running:
                # 已在运行，直接返回成功
                logger.debug("已在运行中，忽略重复 start_quiz()")
                return True

        # 防重入：安全停止可能残留的旧实例
        self._cleanup_old_instances()

        # 0. 创建 TTS 注入器
        # 重置声音状态和语言模式，避免上次会话残留
        with self._lock:
            self._speaking = False
            self._lang_mode = "zh"  # 重置为中文模式
        try:
            self._tts_injector = TTSInjector(
                voice="en-US-JennyNeural",
                rate="-20%",
                volume="+0%",
            )
        except Exception as exc:
            logger.error("创建 TTSInjector 失败: %s", exc, exc_info=True)
            self._tts_injector = None

        # 2. 校验并启动 ETS 自动流程
        try:
            self._ets_automation = ETSAutomation(
                tts=self._tts_injector,
                on_status=lambda status: self._set_status(status, COLOR_ORANGE),
            )
            self._ets_automation.start()
        except ETSAutomationError as exc:
            logger.error("ETS 自动流程启动失败: %s", exc)
            if self._tts_injector is not None:
                self._tts_injector.shutdown()
                self._tts_injector = None
            return False
        except Exception as exc:
            logger.error("ETS 自动流程启动异常: %s", exc, exc_info=True)
            return False

        # 重置自动停止信号和自动轮次完成事件
        self._auto_stop_event.clear()
        self._auto_round_complete_event.clear()

        # 5. 设置 running，启动3秒倒计时后开始屏幕监控
        #    倒计时给用户时间切换到 E听说中学窗口，并避免监控到自身窗口
        with self._lock:
            self._running = True

        self._set_status(
            status="5秒后开始监控屏幕，请切换到E听说中学窗口",
            color=COLOR_ORANGE,
        )
        logger.info("答题流程已启动，5秒后采集首次屏幕内容")
        self._countdown_thread = threading.Thread(
            target=self._countdown_then_monitor,
            name="CountdownThread",
            daemon=True,
        )
        self._countdown_thread.start()

        return True

    def _countdown_then_monitor(self) -> None:
        """5秒倒计时后启动屏幕监控

        给用户5秒时间切换到 E听说中学窗口，避免监控到自身窗口。
        倒计时结束后获取当前前台窗口句柄并锁定，作为屏幕监控的目标窗口。
        倒计时可通过 _auto_stop_event（stop_quiz 触发）中断。
        """
        for i in range(5, 0, -1):
            if self._auto_stop_event.is_set():
                return
            with self._lock:
                running = self._running
            if not running:
                return
            self._set_status(
                status=f"{i}秒后开始监控屏幕，请切换到E听说中学窗口",
                color=COLOR_ORANGE,
            )
            # 可中断的1秒等待
            self._auto_stop_event.wait(1.0)

        # 倒计时结束，检查是否被停止
        if self._auto_stop_event.is_set():
            return
        with self._lock:
            running = self._running
        if not running:
            return

        target_handle = 0
        try:
            target_handle = ctypes.windll.user32.GetForegroundWindow()
        except Exception as exc:
            logger.error("获取前台窗口句柄失败: %s", exc, exc_info=True)

        if target_handle:
            logger.debug("已锁定前台窗口句柄: %d", target_handle)
            logger.info("已锁定目标窗口")
        else:
            logger.warning("未获取到前台窗口句柄，将使用前台窗口降级模式")

        # 启动屏幕监控，锁定前台窗口（排除自身进程，避免监控到自身窗口）
        try:
            self._screen_monitor = ScreenMonitor(
                on_update=self._on_screen_update,
                on_marker_update=self._on_screen_markers,
                exclude_pids={os.getpid()},
                target_handle=target_handle if target_handle else None,
            )
            self._screen_monitor.start()
        except Exception as exc:
            logger.error("ScreenMonitor 启动异常: %s", exc, exc_info=True)

        # 启动首次练习 ID 匹配线程（不依赖 on_update 是否被调用）。
        # on_update 只在 merged 非空时触发，若锁定的窗口暂时采集不到文本，
        # on_update 不会被调用，匹配线程永远不启动 → "一开始不识别屏幕寻找ID"。
        # 这里在屏幕监控启动后立即启动匹配线程，每3秒用最新的
        # _latest_screen_text 重试，直到成功或被停止。
        self._request_initial_match("")

        self._set_status(status="监听中", color=COLOR_GREEN)

    def stop_quiz(self) -> None:
        """退出答题

        流程：
            1. 停止 AudioCapture、ScreenMonitor
            2. running=False，_blocking=False，清空 loaded_answer，状态"待机"
            3. 触发 on_state_change
        """
        # 先唤醒自动装填线程的轮询等待
        self._auto_stop_event.set()
        self._fill_ready_event.clear()
        self._auto_round_complete_event.set()

        with self._lock:
            self._running = False
            self._blocking = False
            self._auto_fill_token += 1
            # 清空所有累积记录（音频/屏幕/答案），避免下一场训练串数据
            self._loaded_answer = ""
            self._loaded_audio_path = ""
            self._audio_record = ""
            self._screen_record = ""
            self._logs = []
            self._latest_screen_text = ""
            self._last_recorded_screen_text = ""
            self._initial_screen_sent = False
            self._prompt_armed = True
            self._record_armed = True
            self._auto_marker_armed = True
            self._speaking = False  # 重置声音状态，避免 "..." 残留
            self._lang_mode = "zh"  # 重置语言模式为中文
            self._pending_lang_mode = None
            self._pending_lang_count = 0

        # 1. 停止音频捕获
        # 2. 停止屏幕监控
        if self._screen_monitor is not None:
            try:
                self._screen_monitor.stop()
            except Exception:
                logger.exception("ScreenMonitor.stop 异常")
            self._screen_monitor = None

        # 3. 清理 TTS 注入器
        if self._tts_injector is not None:
            try:
                self._tts_injector.shutdown()
            except Exception:
                logger.exception("TTSInjector.shutdown 异常")
        self._tts_injector = None

        if self._ets_automation is not None:
            try:
                self._ets_automation.stop()
            except Exception:
                logger.exception("ETSAutomation.stop 异常")
            self._ets_automation = None

        # 4. 等待自动装填线程退出（避免遗留后台线程）
        thread_to_join = self._auto_fill_thread
        if thread_to_join is not None and thread_to_join.is_alive():
            try:
                thread_to_join.join(timeout=2.0)
            except Exception:
                pass
        self._auto_fill_thread = None

        # 4.1 等待倒计时线程退出（若仍在倒计时阶段被停止）
        countdown_thread = self._countdown_thread
        if countdown_thread is not None and countdown_thread.is_alive():
            try:
                countdown_thread.join(timeout=2.0)
            except Exception:
                pass
        self._countdown_thread = None

        # 4.2 停止特殊流程控制器
        self._stop_special_flow()

        # 5. 状态更新为待机
        self._set_status(status="待机", color=COLOR_GRAY)

    def manual_fill(self) -> None:
        """手动装填答案（异步）

        在后台线程调用 _generate_answer() 生成答案，不阻塞 UI。
        生成过程中状态显示"正在装填答案..."，完成后更新为装填结果。
        """
        with self._lock:
            if self._blocking:
                self._set_status(status="自动装填进行中，请稍候", color=COLOR_ORANGE)
                return
            self._blocking = True  # 防止重复触发

        self._set_status(status="正在装填答案...", color=COLOR_ORANGE)

        def _async_fill():
            try:
                ok = self._generate_answer()
                if ok:
                    self._set_status(status="已装填答案（手动）", color=COLOR_ORANGE)
                # 失败时 _generate_answer 已设置红色错误状态
            except Exception as exc:
                logger.error("异步装填异常: %s", exc, exc_info=True)
                self._set_status(
                    status=f"装填异常：{exc}", color=COLOR_RED
                )
            finally:
                with self._lock:
                    self._blocking = False

        thread = threading.Thread(
            target=_async_fill, name="ManualFillThread", daemon=True
        )
        self._auto_fill_thread = thread  # 复用引用，便于 stop_quiz 时 join
        thread.start()

    def manual_fire(self) -> None:
        """手动发射答案

        优先级：
        1. 装填了现成 audio_path（模仿朗读 content.mp3）→ 直接播该音频
        2. 有 loaded_answer 文本 → TTS 合成后注入
        否则提示"无可发射的答案"。
        """
        with self._lock:
            answer = self._loaded_answer
            audio_path = self._loaded_audio_path

        tts = self._tts_injector
        injected = False
        if audio_path and tts is not None:
            try:
                # 装填时已存 mp3 路径，发射时先转 wav 再播放
                wav_path = tts.convert_to_wav(audio_path)
                if wav_path:
                    injected = tts.play_prepared(wav_path)
                    # 只删除临时生成的 wav，不删除原始 mp3
                    if wav_path != audio_path:
                        tts.discard_prepared(wav_path)
            except Exception:
                logger.exception("manual_fire 播放现成音频异常: %s", audio_path)
        if not injected and answer and tts is not None:
            try:
                tts.inject(answer)
                injected = True
            except Exception:
                logger.exception("manual_fire inject 异常")

        if not (audio_path or answer):
            self._set_status(status="无可发射的答案", color=COLOR_RED)
            return

        self._set_status(status="已手动发射", color=COLOR_GREEN)

    def manual_unload(self) -> None:
        """手动卸载答案

        清空 loaded_answer 与 loaded_audio_path，状态"已卸载"。
        """
        with self._lock:
            self._loaded_answer = ""
            self._loaded_audio_path = ""
        self._set_status(status="已卸载", color=COLOR_GRAY)

    def cleanup(self) -> None:
        """程序退出时调用，确保 stop_quiz + restore_device。"""
        try:
            self.stop_quiz()
        except Exception:
            logger.exception("cleanup stop_quiz 异常")
        # 移除屏幕日志处理器
        try:
            logging.getLogger().removeHandler(self._screen_handler)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 子模块回调
    # ------------------------------------------------------------------
    def _on_screen_update(self, text: str) -> None:
        """屏幕更新回调

        screen_record += "\\n" + text，更新 _latest_screen_text，
        触发 on_state_change 更新显示，并调用 _check_triggers 检查触发词。

        注意：ScreenMonitor 实际传入的 text 是本次检测到的完整窗口文本
        （UIA + OCR 合并去重后的结果），不是增量。_latest_screen_text 用于
        轮询检查触发词的当前出现/消失状态。
        """
        if not text:
            return
        # region debug-point prompt-trigger-context-screen
        logger.debug(
            "诊断屏幕回调: text_len=%d, has_prompt=%s, has_record=%s, running=%s, blocking=%s, loaded_len=%d",
            len(text),
            TRIGGER_PROMPT in text,
            TRIGGER_RECORD in text,
            self._running,
            self._blocking,
            len(self._loaded_answer),
        )
        # endregion
        with self._lock:
            self._latest_screen_text = text
            first_screen = not self._initial_screen_sent
            if first_screen:
                self._screen_record = text
                self._initial_screen_sent = True
        if self._ets_automation is not None:
            try:
                self._ets_automation.feed_screen(text)
            except Exception:
                logger.exception("ETS 屏幕匹配异常")
        if first_screen:
            logger.info("已完成首次屏幕内容采集")
            # 首次匹配线程已在 _countdown_then_monitor 中启动，此处不再重复触发
        # 检查触发词（锁外调用，避免阻塞屏幕监控回调）
        try:
            self._check_triggers(text)
        except Exception:
            logger.exception("_check_triggers 异常")

    def _request_initial_match(self, text: str) -> None:
        """首次屏幕采集后本地匹配练习 ID（失败每3秒重试）

        匹配度 >= 90% 直接采用；< 90% 快速重试最多 10 次，仍低于 90%
        则取最高分并输出警告日志。
        """
        HIGH_SCORE = 0.90          # 高匹配阈值
        MAX_LOW_RETRIES = 10       # 低匹配度最大快速重试次数

        def match() -> None:
            automation = self._ets_automation
            if automation is None:
                logger.info("ETS 自动化未启动")
                return
            logger.info("正在匹配练习...")
            while True:
                with self._lock:
                    current_screen = self._latest_screen_text
                # 屏幕尚未采集到内容时静默等待，不报"匹配失败"
                has_content = bool(current_screen and len(current_screen.strip()) >= 5)
                if has_content:
                    try:
                        result = automation.find_exercise_by_screen_text(current_screen)
                    except Exception as exc:
                        logger.error("练习匹配异常: %s", exc, exc_info=True)
                        result = None
                else:
                    result = None

                if result:
                    folder, exercise_id, score = result
                    # 高匹配度：直接采用
                    if score >= HIGH_SCORE:
                        logger.info(
                            "已识别练习ID：%s（匹配度 %.0f%%）" % (exercise_id, score * 100)
                        )
                        logger.info(
                            "已找到%d道题的答案" % automation.answer_count
                        )
                        self._set_status(status="监听中", color=COLOR_GREEN)
                        # 触发特殊流程
                        self._start_special_flow()
                        return

                    # 低匹配度（< 90%）：快速重试最多 10 次，间隔 0.3*n 秒递增
                    best_result = result
                    for n in range(1, MAX_LOW_RETRIES + 1):
                        if self._auto_stop_event.wait(0.3 * n):
                            return
                        with self._lock:
                            current_screen = self._latest_screen_text
                            if not self._running:
                                return
                        if not current_screen or len(current_screen.strip()) < 5:
                            continue
                        try:
                            retry_result = automation.find_exercise_by_screen_text(current_screen)
                        except Exception:
                            retry_result = None
                        if retry_result:
                            if retry_result[2] > best_result[2]:
                                best_result = retry_result
                            if retry_result[2] >= HIGH_SCORE:
                                break

                    # 重试结束，取最高分
                    folder, exercise_id, score = best_result
                    if score >= HIGH_SCORE:
                        logger.info(
                            "已识别练习ID：%s（匹配度 %.0f%%）" % (exercise_id, score * 100)
                        )
                    else:
                        preview = automation.get_material_preview(folder)
                        logger.info(
                            "没有准确找到练习，系统将暂时使用练习(%s)，"
                            "匹配度%.0f%%，模仿朗读材料：%s"
                            % (exercise_id, score * 100, preview)
                        )
                    logger.info(
                        "已找到%d道题的答案" % automation.answer_count
                    )
                    self._set_status(status="监听中", color=COLOR_GREEN)
                    # 触发特殊流程
                    self._start_special_flow()
                    return

                # 屏幕有内容但匹配失败 → 红字提示；屏幕无内容 → 橙色等待
                if has_content:
                    self._set_status(
                        status="练习匹配失败，请确保练习已经开始，并显示模仿朗读材料",
                        color=COLOR_RED,
                    )
                else:
                    self._set_status(
                        status="等待屏幕内容...",
                        color=COLOR_ORANGE,
                    )
                if self._auto_stop_event.wait(3):
                    return
                with self._lock:
                    if not self._running:
                        return

        threading.Thread(target=match, name="InitialMatchThread", daemon=True).start()

    def _start_special_flow(self) -> None:
        """启动特殊流程控制器

        在练习匹配成功后调用，启动5秒倒计时+鼠标监听。
        用户点击后记录坐标A，3秒后进入特殊程序执行流程。
        """
        logger.info("【特殊流程】初始化特殊流程控制器")
        # 如果已有特殊流程在运行，先停止
        if self._special_flow is not None:
            self._special_flow.stop()

        self._special_flow = SpecialFlowController(self)
        self._special_flow.start()

    def _stop_special_flow(self) -> None:
        """停止特殊流程控制器"""
        if self._special_flow is not None:
            self._special_flow.stop()
            self._special_flow = None

    def _start_special_fill(self) -> bool:
        """由特殊流程显式启动一次装填，避免依赖屏幕标志的边沿触发。"""
        with self._lock:
            if not self._running or self._blocking or self._loaded_answer or self._loaded_audio_path:
                return False
            self._auto_round_complete_event.clear()
            self._blocking = True
            self._auto_fill_token += 1
            token = self._auto_fill_token
            thread = threading.Thread(
                target=self._auto_fill_flow,
                args=(token, False),
                name="SpecialAutoFillThread",
                daemon=True,
            )
            self._auto_fill_thread = thread
        thread.start()
        logger.info("【特殊流程】已显式启动自动装填")
        return True

    def _push_log(self, message: str) -> None:
        """由 ScreenLogHandler 调用，将日志推送到 UI 面板"""
        if not message:
            return
        timestamp = time.strftime("%H:%M:%S")
        with self._lock:
            self._logs.append("[%s] %s" % (timestamp, message))
        self._emit_state()

    def _on_screen_markers(
        self, text: str, has_prompt: bool, has_record: bool, has_submit: bool
    ) -> None:
        marker_started = time.perf_counter()
        logger.debug(
            "自动装填标志诊断: prompt=%s, record=%s, has_read_aloud=%s, has_question=%s, has_answer=%s, special_context=%s",
            has_prompt,
            has_record,
            "准备朗读" in text,
            bool(TRIGGER_QUESTION_PATTERN.search(text)),
            "准备回答" in text,
            "第一节" in text and "信息转述" in text,
        )
        # 无论是否检测到“提交/下一步”，都必须先保存最新 OCR 文本。
        # 特殊流程的等待函数依赖该文本；提前 return 会让它一直读取旧画面。
        with self._lock:
            if not self._running:
                return
            self._latest_screen_text = text

        if has_submit:
            self._check_triggers(text)
            return
        thread = None
        with self._lock:
            if not self._running:
                return
            # 特殊流程运行期间只禁止屏幕监控自动创建装填线程，
            # 但仍需继续维护触发状态和最新 OCR 文本。
            special_flow = self._special_flow
            special_running = special_flow is not None and special_flow.is_running()
            has_read_aloud = "准备朗读" in text
            has_question_marker = bool(TRIGGER_QUESTION_PATTERN.search(text))
            has_answer_marker = "准备回答" in text
            special_context = "第一节" in text and "信息转述" in text
            prompt_allowed = has_prompt and not special_context
            if special_context:
                auto_marker_present = has_answer_marker
            else:
                auto_marker_present = (
                    prompt_allowed
                    or has_read_aloud
                    or has_question_marker
                    or has_answer_marker
                )
            if not auto_marker_present:
                self._auto_marker_armed = True
            if not has_prompt:
                self._prompt_armed = True
            if not has_record:
                self._record_armed = True
            prompt_trigger = prompt_allowed and self._prompt_armed
            record_trigger = has_record and self._record_armed
            marker_trigger = auto_marker_present and self._auto_marker_armed
            if special_running:
                return
            if self._blocking or self._loaded_answer:
                return
            if not marker_trigger and not record_trigger:
                return
            if marker_trigger:
                self._auto_marker_armed = False
            if prompt_trigger:
                self._prompt_armed = False
            if record_trigger:
                self._record_armed = False
            self._blocking = True
            self._auto_fill_token += 1
            token = self._auto_fill_token
            immediate = record_trigger
            thread = threading.Thread(
                target=self._auto_fill_flow,
                args=(token, immediate),
                name="AutoFillThread",
                daemon=True,
            )
            self._auto_fill_thread = thread
            logger.debug(
                "提示音延迟诊断: controller_trigger_ms=%.1f, prompt=%s, record=%s, blocking=%s, loaded_len=%d",
                (time.perf_counter() - marker_started) * 1000,
                has_prompt,
                has_record,
                self._blocking,
                len(self._loaded_answer),
            )
        if immediate:
            logger.info("检测到'开始录音'，启动自动发射流程")
        else:
            logger.info("检测到自动装填标志，启动自动装填流程")
        thread.start()

    @staticmethod
    def _has_standalone_play(text: str) -> bool:
        """检查文本中是否有独立的"播放"（不包含在"播放两遍"中）

        遍历所有"播放"出现位置，若任意一处后面不跟着"两遍"，
        则视为存在独立的"播放"。

        Examples:
            "播放录音" → True（独立的"播放"）
            "播放两遍" → False（"播放"在"播放两遍"中）
            "播放两遍后播放录音" → True（第二个"播放"是独立的）
            "无相关内容" → False

        Args:
            text: 屏幕文本

        Returns:
            True 表示存在独立的"播放"
        """
        text = re.sub(r"各段\s*播放", "", text)
        idx = 0
        while True:
            pos = text.find("播放", idx)
            if pos == -1:
                return False
            if text[pos:pos + 4] == "播放两遍":
                idx = pos + 2
                continue
            return True
            idx = pos + 2

    # ------------------------------------------------------------------
    # 状态机核心：触发词检测
    # ------------------------------------------------------------------
    def _check_triggers(self, text: str) -> None:
        """触发词检测（核心状态机）

        - 若 text 含"提交时间" → 调用 stop_quiz()，返回
        - 若 text 含"提示音" 且 非 _blocking 且 loaded_answer 为空
          → 启动自动装填流程（在后台线程执行，避免阻塞屏幕监控回调）

        Args:
            text: 本次屏幕更新文本（ScreenMonitor 传入的完整窗口文本）
        """
        if not text:
            return

        # 1. 提交时间 → 退出答题
        if TRIGGER_SUBMIT in text:
            logger.info("检测到'提交时间'，退出答题")
            self.stop_quiz()
            return

        return

    # ------------------------------------------------------------------
    # 自动装填流程（在后台线程运行）
    # ------------------------------------------------------------------
    def _auto_fill_flow(self, token: int, immediate: bool = False) -> None:
        """自动装填流程

        immediate=False（提示音/准备朗读触发）：
            1. 装填答案 2. 等待"开始录音" 3. 发射 4. 立即卸载
        immediate=True（"开始录音"直接触发）：
            只发射已装填内容，不重新装填；无内容则跳过
        """
        prepared_wav_path = ""
        wav_to_cleanup = ""
        try:
            if not immediate:
                self._fill_ready_event.clear()
            with self._lock:
                if not self._running or token != self._auto_fill_token:
                    return

            # === immediate=True：只发射，不装填 ===
            if immediate:
                with self._lock:
                    answer = self._loaded_answer
                    loaded_audio = self._loaded_audio_path
                    tts_injector = self._tts_injector
                if not answer and not loaded_audio:
                    # 没有已装填内容，不发射
                    logger.info("【发射】无已装填内容，跳过发射")
                    with self._lock:
                        if token == self._auto_fill_token:
                            self._blocking = False
                    self._set_status(status="监听中", color=COLOR_GREEN)
                    return
                # 有内容，准备 WAV
                if loaded_audio and tts_injector is not None:
                    prepared_wav_path = tts_injector.convert_to_wav(loaded_audio)
                if not prepared_wav_path and answer and tts_injector is not None:
                    prepared_wav_path = tts_injector.prepare(answer)
                wav_to_cleanup = prepared_wav_path

            # === immediate=False：正常装填流程 ===
            else:
                self._set_status(
                    status="检测到提示音，装填答案中", color=COLOR_ORANGE
                )
                logger.info("【装填】开始装填答案")

                # 生成答案
                ok = self._generate_answer(token)
                if not ok:
                    with self._lock:
                        if token == self._auto_fill_token:
                            self._blocking = False
                    return
                with self._lock:
                    answer = self._loaded_answer
                    loaded_audio = self._loaded_audio_path
                    tts_injector = self._tts_injector

                # 转换/预生成 WAV
                if loaded_audio:
                    if tts_injector is not None:
                        prepared_wav_path = tts_injector.convert_to_wav(loaded_audio)
                    if not prepared_wav_path and answer and tts_injector is not None:
                        logger.warning("mp3转换失败，降级TTS: %s", loaded_audio)
                        prepared_wav_path = tts_injector.prepare(answer)
                    if not prepared_wav_path:
                        logger.error("装填音频转换失败且TTS降级也失败")
                        with self._lock:
                            if token == self._auto_fill_token:
                                self._blocking = False
                                self._loaded_answer = ""
                                self._loaded_audio_path = ""
                        self._set_status(status="音频装填失败，继续监听", color=COLOR_RED)
                        return
                    wav_to_cleanup = prepared_wav_path
                    self._fill_ready_event.set()
                    if self._special_flow is not None:
                        try:
                            self._special_flow.start_step4_after_fill()
                        except Exception:
                            logger.exception("【模仿朗读】启动步骤4线程失败")
                    self._set_status(status="已装填模仿朗读音频，等待录音", color=COLOR_ORANGE)
                    logger.info("【装填】已装填模仿朗读音频")
                elif answer and tts_injector is not None:
                    prepared_wav_path = tts_injector.prepare(answer)
                    if not prepared_wav_path:
                        logger.error("答案音频预生成失败")
                        with self._lock:
                            if token == self._auto_fill_token:
                                self._blocking = False
                                self._loaded_answer = ""
                                self._loaded_audio_path = ""
                        self._set_status(status="音频预生成失败，继续监听", color=COLOR_RED)
                        return
                    wav_to_cleanup = prepared_wav_path
                    self._fill_ready_event.set()
                    if self._special_flow is not None:
                        try:
                            self._special_flow.start_step4_after_fill()
                        except Exception:
                            logger.exception("【模仿朗读】启动步骤4线程失败")
                    self._set_status(status="音频已预生成，等待录音", color=COLOR_ORANGE)
                    logger.info("【装填】已装填答案音频")
                else:
                    logger.warning("装填跳过：既无现成音频也无答案文本")
                    with self._lock:
                        if token == self._auto_fill_token:
                            self._blocking = False
                            self._loaded_answer = ""
                            self._loaded_audio_path = ""
                    return

                # 等待"开始录音"出现（不超时，等到出现为止）
                appeared = self._wait_for_text(
                    TRIGGER_RECORD, 0
                )
                if not appeared:
                    # 只有 _running 变 False 或 stop_event 被设置才会到这里
                    with self._lock:
                        if token == self._auto_fill_token:
                            self._blocking = False
                            self._loaded_answer = ""
                            self._loaded_audio_path = ""
                    return

                # 检测到"开始录音" → 等待 0.5s → 注入
                time.sleep(RECORD_APPEAR_DELAY)
                with self._lock:
                    if (self._auto_stop_event.is_set()
                            or not self._running
                            or token != self._auto_fill_token):
                        return

            # === 公共发射逻辑 ===
            # 完成事件由特殊流程在启动新一轮前清理，不能在这里清理，
            # 否则屏幕监控可能立即启动下一条装填线程并覆盖本轮完成通知。
            # 退出后不再播放
            if not self._running or self._auto_stop_event.is_set():
                logger.debug("已退出答题，跳过注入")
                with self._lock:
                    if token == self._auto_fill_token:
                        self._blocking = False
                        self._loaded_answer = ""
                        self._loaded_audio_path = ""
                return

            injected = False
            if prepared_wav_path and tts_injector is not None:
                self._set_status(
                    status="录音中注入答案", color=COLOR_GREEN
                )
                logger.info("【发射】开始注入答案")
                try:
                    injected = tts_injector.play_prepared(prepared_wav_path)
                    logger.info("【发射】播放完成" if injected else "【发射】播放失败")
                    self._set_status(
                        status="播放完成，等待录音结束" if injected else "播放失败，继续监听",
                        color=COLOR_GREEN if injected else COLOR_RED
                    )
                    if injected and answer:
                        self._append_answer_reminder(answer)
                except Exception as exc:
                    logger.exception("inject 异常: %s", exc)
                    injected = False
            else:
                logger.warning("注入跳过：无预生成音频或 TTSInjector 不可用")

            # 发射后：等"开始录音"连续5秒不出现才视为注入完成
            # 期间保持 _blocking=True，防止 OCR 漏帧导致重复触发
            ABSENT_REQUIRED = 5.0  # 连续不出现的秒数
            absent_start = None
            deadline = time.monotonic() + TIMEOUT_WAIT_RECORD_GONE
            while time.monotonic() < deadline:
                if self._auto_stop_event.is_set():
                    break
                with self._lock:
                    latest = self._latest_screen_text
                    running = self._running
                if not running:
                    break
                has_record = has_unquoted_marker(latest, TRIGGER_RECORD)
                if has_record:
                    absent_start = None  # 还在录音，重置计时
                else:
                    if absent_start is None:
                        absent_start = time.monotonic()
                    elif time.monotonic() - absent_start >= ABSENT_REQUIRED:
                        break  # 连续5秒没看到"开始录音"，视为完成
                self._auto_stop_event.wait(POLL_INTERVAL)

            # 解除阻塞，清空答案；本轮装填完成事件只对当前一轮有效
            with self._lock:
                if token == self._auto_fill_token:
                    self._blocking = False
                    self._loaded_answer = ""
                    self._loaded_audio_path = ""
            self._fill_ready_event.clear()
            self._auto_round_complete_event.set()
            if self._special_flow is not None:
                try:
                    self._special_flow.notify_round_complete()
                except Exception:
                    logger.exception("【特殊流程】通知自动发射完成失败")
            logging.info("【发射】注入完成，继续监听" if injected else "【发射】注入失败，继续监听")
            self._set_status(
                status="注入完成，继续监听" if injected else "注入失败，继续监听",
                color=COLOR_GREEN if injected else COLOR_RED,
            )

        except Exception:
            logger.exception("_auto_fill_flow 异常")
            with self._lock:
                if token == self._auto_fill_token:
                    self._blocking = False
                    self._loaded_answer = ""
                    self._loaded_audio_path = ""
            self._set_status(
                status="自动装填异常，继续监听", color=COLOR_RED
            )
        finally:
            if wav_to_cleanup and self._tts_injector is not None:
                self._tts_injector.discard_prepared(wav_to_cleanup)

    def _wait_for_text(
        self, keyword: str, timeout: float, require_edge: bool = False
    ) -> bool:
        """轮询等待最新屏幕文本中出现 keyword

        用 _auto_stop_event.wait 实现可中断的短轮询，stop_quiz 时立即返回 False。
        timeout=0 表示无限等待，直到 keyword 出现或被停止。

        Args:
            keyword: 待检测的关键词
            timeout: 超时秒数，0 表示无限等待

        Returns:
            True 表示检测到关键词；False 表示超时或被停止
        """
        deadline = time.monotonic() + timeout if timeout > 0 else float("inf")
        absent_seen = False
        while time.monotonic() < deadline:
            # 检查停止信号
            if self._auto_stop_event.is_set():
                return False
            with self._lock:
                latest = self._latest_screen_text
                running = self._running
            if not running:
                return False
            keyword_present = (
                has_unquoted_marker(latest, keyword)
                if keyword == TRIGGER_RECORD
                else keyword in latest
            )
            if not keyword_present:
                absent_seen = True
            if keyword_present and (not require_edge or absent_seen):
                return True
            # 可中断的短轮询
            self._auto_stop_event.wait(POLL_INTERVAL)
        return False

    def _append_answer_reminder(self, answer: str) -> None:
        """将已完成的回答写入屏幕记录，供下一轮 AI 避免重复回答。"""
        reminder = (
            f"已回答1个问题，回答内容：{answer}，请勿重复回答同一问题"
        )
        with self._lock:
            if self._screen_record:
                self._screen_record += "\n" + reminder
            else:
                self._screen_record = reminder
        self._emit_state()

    def _wait_for_text_gone(self, keyword: str, timeout: float) -> bool:
        """轮询等待最新屏幕文本中 keyword 消失

        Args:
            keyword: 待检测的关键词
            timeout: 超时秒数

        Returns:
            True 表示关键词已消失；False 表示超时或被停止
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._auto_stop_event.is_set():
                return False
            with self._lock:
                latest = self._latest_screen_text
                running = self._running
            if not running:
                return False
            keyword_present = (
                has_unquoted_marker(latest, keyword)
                if keyword == TRIGGER_RECORD
                else keyword in latest
            )
            if not keyword_present:
                return True
            self._auto_stop_event.wait(POLL_INTERVAL)
        return False

    def _wait_for_text_gone_debounced(
        self, keyword: str, timeout: float, required_count: int = 3
    ) -> bool:
        """轮询等待 keyword 消失，需连续 required_count 帧都不存在才算真正消失

        防止 OCR 短暂漏帧导致误判"开始录音"已消失。

        Args:
            keyword: 待检测的关键词
            timeout: 超时秒数
            required_count: 连续消失的帧数要求

        Returns:
            True 表示关键词已连续消失；False 表示超时或被停止
        """
        deadline = time.monotonic() + timeout
        gone_count = 0
        while time.monotonic() < deadline:
            if self._auto_stop_event.is_set():
                return False
            with self._lock:
                latest = self._latest_screen_text
                running = self._running
            if not running:
                return False
            keyword_present = (
                has_unquoted_marker(latest, keyword)
                if keyword == TRIGGER_RECORD
                else keyword in latest
            )
            if not keyword_present:
                gone_count += 1
                if gone_count >= required_count:
                    return True
            else:
                gone_count = 0
            self._auto_stop_event.wait(POLL_INTERVAL)
        return False

    def _generate_answer(self, token: Optional[int] = None) -> bool:
        """本地匹配生成答案

        通过 ETSAutomation 本地匹配屏幕内容获取答案。

        成功 → loaded_answer = 答案文本，返回 True
        失败 → loaded_answer = ""，状态"装填失败：<错误>"，status_color="red"
        返回 False

        Returns:
            是否成功生成答案
        """
        with self._lock:
            current_screen = self._latest_screen_text

        automation = self._ets_automation
        if automation is None:
            with self._lock:
                self._loaded_answer = ""
            self._set_status(
                status="装填失败：ETS 自动化未启动", color=COLOR_RED
            )
            return False

        # 匹配失败时每 3 秒重试，直到成功或被停止
        while True:
            try:
                payload = automation.get_answer_payload(current_screen)
            except Exception as exc:
                payload = None
                logger.error("本地匹配答案异常: %s", exc, exc_info=True)

            answer_text: Optional[str] = None
            mp3_path: Optional[str] = None
            if payload is not None:
                answer_text, mp3_path = payload

            if mp3_path or answer_text:
                with self._lock:
                    if token is None or token == self._auto_fill_token:
                        self._loaded_answer = answer_text or ""
                        self._loaded_audio_path = mp3_path or ""
                    else:
                        return False
                if mp3_path:
                    logger.debug("装填模仿朗读现成音频: %s", mp3_path)
                return True

            # 匹配失败：红字提示，等 3 秒后重试
            self._set_status(
                status="练习匹配失败，请确保练习已经开始，并显示模仿朗读材料",
                color=COLOR_RED,
            )
            # 检查是否被停止或 token 失效
            if self._auto_stop_event.wait(3):
                return False
            with self._lock:
                if not self._running or (
                    token is not None and token != self._auto_fill_token
                ):
                    return False
                current_screen = self._latest_screen_text

    # ------------------------------------------------------------------
    # 状态发射
    # ------------------------------------------------------------------
    def _set_status(
        self,
        running: Optional[bool] = None,
        status: Optional[str] = None,
        color: Optional[str] = None,
    ) -> None:
        """更新内部状态（running / status / color）并触发 on_state_change

        传入 None 的参数保持原值不变。

        Args:
            running: 是否在答题中（None 表示不更新）
            status: 状态文字（None 表示不更新）
            color: 状态颜色（None 表示不更新）
        """
        with self._lock:
            if running is not None:
                self._running = running
            if status is not None:
                self._status = status
            if color is not None:
                self._status_color = color
        # 锁外发射状态
        self._emit_state()

    def _emit_state(self) -> None:
        """构造状态字典并调用 on_state_change 回调

        状态字典包含：
            - running: bool，是否在答题中
            - status: str，状态文字
            - status_color: str，状态颜色
            - loaded_answer: str，已装填答案（无则"无"）
            - logs: str，运行日志
        """
        # 锁内读取所有状态快照
        with self._lock:
            running = self._running
            loaded_answer = self._loaded_answer
            status = self._status
            color = self._status_color
            logs = "\n".join(self._logs)

        state = {
            "running": running,
            "status": status,
            "status_color": color,
            "loaded_answer": loaded_answer if loaded_answer else "无",
            "logs": logs,
        }
        # 锁外调用回调，避免回调内操作引发死锁
        try:
            self._on_state_change(state)
        except Exception:
            logger.exception("on_state_change 回调异常")


# ---------------------------------------------------------------------------
# 特殊流程控制器
# ---------------------------------------------------------------------------
class SpecialFlowController:
    """特殊程序执行流程控制器

    实现用户要求的多阶段自动化操作流程：
    1. 初始化阶段：显示提示文本 + 5秒倒计时
    2. 交互监听：监听鼠标点击，记录坐标A
    3. 五阶段流程：模仿朗读→听选信息→回答问题→信息转述→询问信息

    Args:
        controller: MainController 实例，用于调用装填/发射等功能
        on_status: 状态栏更新回调
    """

    # 阶段常量
    PHASE_IMITATION_READING = "imitation_reading"  # 模仿朗读
    PHASE_LISTEN_SELECTION = "listen_selection"     # 听选信息
    PHASE_ANSWER_QUESTION = "answer_question"       # 回答问题
    PHASE_INFO_REPORT = "info_report"               # 信息转述
    PHASE_ASK_INFO = "ask_info"                     # 询问信息
    PHASE_COMPLETE = "complete"                     # 完成

    def __init__(self, controller: "MainController") -> None:
        self._controller = controller
        self._lock = threading.Lock()
        self._running = False
        self._phase = self.PHASE_IMITATION_READING
        self._coordinate_a: Optional[Tuple[int, int]] = None  # (x, y)
        self._mouse_clicked = False
        self._stop_event = threading.Event()
        self._countdown_thread: Optional[threading.Thread] = None
        self._flow_thread: Optional[threading.Thread] = None
        self._step4_thread: Optional[threading.Thread] = None
        self._step4_clicked = threading.Event()
        self._phase7_thread: Optional[threading.Thread] = None
        self._phase7_clicked = threading.Event()
        self._imitation_click_count = 0  # 模仿朗读阶段点击次数计数
        self._listen_iteration = 0       # 听选信息阶段迭代计数
        self._answer_iteration = 0       # 回答问题阶段迭代计数
        self._ask_iteration = 0          # 询问信息阶段迭代计数

    # ------------------------------------------------------------------
    # 公共接口
    # ------------------------------------------------------------------
    def start(self) -> None:
        """启动特殊流程"""
        with self._lock:
            if self._running:
                logger.info("特殊流程已在运行，忽略重复启动")
                return
            self._running = True
            self._stop_event.clear()
            self._phase = self.PHASE_IMITATION_READING
            self._coordinate_a = None
            self._mouse_clicked = False
            self._imitation_click_count = 0
            self._listen_iteration = 0
            self._answer_iteration = 0
            self._ask_iteration = 0
            self._step4_clicked.clear()
            self._step4_thread = None
            self._phase7_clicked.clear()
            self._phase7_thread = None

        logger.info("【特殊流程】启动")
        self._controller._set_status(
            status="如果E听说中下一步按钮可用，请在7s内单击一次，否则不操作。请勿进行其他操作",
            color=COLOR_ORANGE,
        )

        # 通过 UI 层的 QTimer 在主线程中轮询鼠标点击
        # 避免子线程 GIL 争用导致检测不到其他窗口点击
        if self._controller._on_mouse_monitor:
            self._controller._on_mouse_monitor(True)

        # 启动7秒倒计时
        self._countdown_thread = threading.Thread(
            target=self._countdown_loop,
            name="CountdownThread",
            daemon=True,
        )
        self._countdown_thread.start()

    def is_running(self) -> bool:
        """返回特殊流程是否仍在运行。"""
        with self._lock:
            return self._running

    def stop(self) -> None:
        """停止特殊流程"""
        self._stop_event.set()
        with self._lock:
            self._running = False

        # 通知 UI 层停止 QTimer 鼠标轮询
        if self._controller._on_mouse_monitor:
            self._controller._on_mouse_monitor(False)

        # 等待线程退出
        for thread in [
            self._countdown_thread,
            self._flow_thread,
            self._step4_thread,
            self._phase7_thread,
        ]:
            if thread is not None and thread.is_alive():
                try:
                    thread.join(timeout=2.0)
                except Exception:
                    pass
        self._countdown_thread = None
        self._flow_thread = None
        logger.info("【特殊流程】已停止")

    # ------------------------------------------------------------------
    # 鼠标点击处理（由 UI 层 QTimer 主线程轮询调用）
    # ------------------------------------------------------------------
    def _on_mouse_click(self, x: int = None, y: int = None) -> None:
        """处理鼠标点击事件

        Args:
            x: 点击的X坐标
            y: 点击的Y坐标
        """
        with self._lock:
            if self._mouse_clicked:
                return  # 已记录过坐标，忽略后续点击
            self._mouse_clicked = True
            if x is not None and y is not None:
                self._coordinate_a = (x, y)
            else:
                pos = pyautogui.position()
                self._coordinate_a = (int(pos.x), int(pos.y))
            logger.info("【特殊流程】记录坐标A: (%d, %d)",
                        self._coordinate_a[0], self._coordinate_a[1])

        # 终止倒计时并显示新状态
        self._controller._set_status(
            status="感谢您的配合，接下来请勿操作设备",
            color=COLOR_GREEN,
        )

    # ------------------------------------------------------------------
    # 倒计时
    # ------------------------------------------------------------------
    def _play_beep(self) -> None:
        """响铃提醒用户"""
        for _ in range(3):
            winsound.Beep(1000, 500)
            time.sleep(0.5)

    def _countdown_loop(self) -> None:
        """7秒倒计时循环"""
        beep_thread = threading.Thread(target=self._play_beep, daemon=True)
        beep_thread.start()

        for i in range(7, 0, -1):
            if self._stop_event.is_set():
                # 倒计时被中断，停止鼠标监听
                if self._controller._on_mouse_monitor:
                    self._controller._on_mouse_monitor(False)
                return
            with self._lock:
                if self._mouse_clicked:
                    # 用户已点击，终止倒计时
                    break
                if not self._running:
                    return
            self._controller._set_status(
                status=f"如果E听说中下一步按钮可用，请在{i}s内单击一次，否则不操作。请勿进行其他操作",
                color=COLOR_ORANGE,
            )
            self._stop_event.wait(1.0)

        # 倒计时结束或用户已点击，停止鼠标监听（QTimer）
        if self._controller._on_mouse_monitor:
            self._controller._on_mouse_monitor(False)

        with self._lock:
            if not self._running:
                return
            user_clicked = self._mouse_clicked

        if user_clicked:
            # 用户点击过，3秒后进入特殊流程
            logger.info("【特殊流程】用户已点击，3秒后启动特殊流程")
            self._stop_event.wait(3.0)
        else:
            # 用户未点击，恢复正常状态
            logger.info("【特殊流程】5秒内无点击，继续正常流程")
            self._controller._set_status(status="监听中", color=COLOR_GREEN)
            with self._lock:
                self._running = False
            return

        # 启动特殊流程
        if not self._stop_event.is_set() and self._running:
            self._flow_thread = threading.Thread(
                target=self._execute_flow,
                name="SpecialFlowThread",
                daemon=True,
            )
            self._flow_thread.start()

    # ------------------------------------------------------------------
    # 模拟点击辅助方法
    # ------------------------------------------------------------------
    def _click_at_coordinate_a(self, count: int, interval: float = 1.0) -> bool:
        """在坐标A处连续点击

        Args:
            count: 点击次数
            interval: 点击间隔（秒）
        """
        coord = self._coordinate_a
        if coord is None:
            logger.error("【特殊流程】坐标A为空，跳过点击（次数=%d）", count)
            return False

        x, y = coord
        logger.info("【特殊流程】准备点击坐标A，共%d次，当前阶段=%s", count, self._phase)
        for i in range(count):
            if self._stop_event.is_set():
                logger.warning("【特殊流程】点击坐标A被停止信号中断，已完成%d/%d次", i, count)
                return False
            if not self._running:
                logger.warning("【特殊流程】点击坐标A被流程状态中断，已完成%d/%d次", i, count)
                return False
            pyautogui.click(x, y)
            logger.info("【特殊流程】点击坐标A (%d, %d) - 第%d次", x, y, i + 1)
            if i < count - 1:
                self._stop_event.wait(interval)
        return True

    # ------------------------------------------------------------------
    # 等待标志辅助方法
    # ------------------------------------------------------------------
    def _wait_for_marker_fill(self, timeout: float = 0.0) -> bool:
        """持续等待装填标志出现，直到检测到或流程被停止。"""
        logger.info("【特殊流程】等待装填标志（无限等待）...")
        while not self._stop_event.is_set() and self._running:
            with self._controller._lock:
                text = self._controller._latest_screen_text
            has_fill_marker = (
                "装填" in text
                or "提示音" in text
                or "准备朗读" in text
                or bool(TRIGGER_QUESTION_PATTERN.search(text))
                or "准备回答" in text
            )
            if has_fill_marker:
                logger.info("【特殊流程】检测到装填标志")
                return True
            self._stop_event.wait(0.1)
        logger.info("【特殊流程】等待装填标志被流程停止")
        return False

    def _wait_for_marker_fire(self, timeout: float = 120.0) -> bool:
        """等待发射标志出现

        Args:
            timeout: 超时时间（秒）

        Returns:
            True 表示检测到发射标志
        """
        logger.info("【特殊流程】等待发射标志...")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._stop_event.is_set() or not self._running:
                return False
            with self._controller._lock:
                text = self._controller._latest_screen_text
            if "发射" in text:
                logger.info("【特殊流程】检测到发射标志")
                return True
            self._stop_event.wait(0.1)
        logger.warning("【特殊流程】等待发射标志超时")
        return False

    def _wait_for_record_gone(self, timeout: float = 180.0) -> bool:
        """等待"开始录音"提示消失

        Args:
            timeout: 超时时间（秒）

        Returns:
            True 表示"开始录音"已消失
        """
        logger.info("【特殊流程】等待'开始录音'消失...")
        absent_start = None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._stop_event.is_set() or not self._running:
                return False
            with self._controller._lock:
                text = self._controller._latest_screen_text

            record_present = "开始录音" in text
            if record_present:
                absent_start = None
            else:
                if absent_start is None:
                    absent_start = time.monotonic()
                elif time.monotonic() - absent_start >= 5.0:
                    logger.info("【特殊流程】'开始录音'已消失")
                    return True

            self._stop_event.wait(0.1)
        logger.warning("【特殊流程】等待'开始录音'消失超时")
        return False

    def _click_step4_after_fill(self) -> None:
        """装填完成后独立执行模仿朗读步骤4。"""
        logger.info("【模仿朗读】步骤4线程已启动，等待装填完成")
        while not self._stop_event.is_set() and self._running:
            if self._controller._fill_ready_event.wait(0.2):
                if self._step4_clicked.is_set():
                    return
                logger.info("【模仿朗读】装填完成，步骤4线程立即点击坐标A")
                self._controller._set_status(
                    status="特殊流程：装填完成，点击坐标A",
                    color=COLOR_ORANGE,
                )
                self._click_at_coordinate_a(1, 0.0)
                self._step4_clicked.set()
                logger.info("【模仿朗读】步骤4点击坐标A完成")
                return
        logger.warning("【模仿朗读】步骤4线程在点击前被停止")

    def start_step4_after_fill(self) -> None:
        """由自动装填线程直接触发步骤4。"""
        if self._phase != self.PHASE_IMITATION_READING:
            return
        logger.info("【模仿朗读】自动装填已完成，直接启动步骤4线程")
        self._start_step4_thread()

    def _start_step4_thread(self) -> None:
        """启动独立的步骤4监控线程。"""
        if self._step4_thread is not None and self._step4_thread.is_alive():
            return
        self._step4_clicked.clear()
        self._step4_thread = threading.Thread(
            target=self._click_step4_after_fill,
            name="ImitationStep4Thread",
            daemon=True,
        )
        self._step4_thread.start()
        logger.info("【模仿朗读】已启动步骤4独立线程")

    def notify_round_complete(self) -> None:
        """接收自动发射完成通知，并启动阶段一的步骤7点击线程。"""
        logger.info("【特殊流程】收到自动发射线程完成通知")
        if self._phase != self.PHASE_IMITATION_READING:
            return
        if self._phase7_thread is not None and self._phase7_thread.is_alive():
            return
        self._phase7_clicked.clear()
        self._phase7_thread = threading.Thread(
            target=self._click_phase7,
            name="ImitationPhase7Thread",
            daemon=True,
        )
        self._phase7_thread.start()
        logger.info("【模仿朗读】已启动步骤7独立线程")

    def _click_phase7(self) -> None:
        """步骤7点击坐标A五次。"""
        logger.info("【模仿朗读】步骤7开始点击坐标A五次")
        clicked = self._click_at_coordinate_a(5, 1.0)
        if clicked:
            self._phase7_clicked.set()
            logger.info("【模仿朗读】步骤7点击坐标A完成")
        else:
            logger.warning("【模仿朗读】步骤7点击坐标A未完成")

    def _wait_for_round_complete(self, timeout: float = 240.0) -> bool:
        """等待自动装填线程完成本轮发射清理。"""
        logger.info("【特殊流程】等待自动发射线程完成...")
        if self._controller._auto_round_complete_event.wait(timeout):
            logger.info("【特殊流程】自动发射线程已完成")
            return True
        if self._stop_event.is_set() or not self._running:
            return False
        logger.warning("【特殊流程】等待自动发射线程完成超时")
        return False

    def _wait_for_unblock(self, timeout: float = 60.0) -> bool:
        """等待解锁（_blocking 变为 False）。

        Args:
            timeout: 超时时间（秒）

        Returns:
            True 表示已解锁
        """
        logger.info("【特殊流程】等待解锁...")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._stop_event.is_set() or not self._running:
                return False
            with self._controller._lock:
                blocking = self._controller._blocking
            if not blocking:
                logger.info("【特殊流程】已解锁")
                return True
            self._stop_event.wait(0.1)
        logger.warning("【特殊流程】等待解锁超时")
        return False

    def _trigger_auto_fill(self) -> bool:
        """显式启动自动装填，不再只等待屏幕回调触发。"""
        logger.info("【特殊流程】触发自动装填程序")
        started = self._controller._start_special_fill()
        if started:
            return True

        with self._controller._lock:
            already_running = (
                self._controller._blocking
                or bool(self._controller._loaded_answer)
                or bool(self._controller._loaded_audio_path)
            )
        if already_running:
            logger.info("【特殊流程】自动装填已由屏幕监控线程启动，继续等待")
            return True

        logger.warning("【特殊流程】自动装填未启动")
        self._controller._set_status(
            status="特殊流程：等待装填",
            color=COLOR_ORANGE,
        )
        return False

    def _trigger_auto_fire(self) -> None:
        """触发自动发射程序"""
        logger.info("【特殊流程】触发自动发射程序")
        self._controller._set_status(
            status="特殊流程：等待发射",
            color=COLOR_ORANGE,
        )

    def _run_standard_round(self, stage: str, iteration: int) -> bool:
        """执行一轮装填、发射和解锁。

        自动装填线程会自动等待"开始录音"、发射、播放、清理，
        完成后通过 _auto_round_complete_event 通知。
        """
        if not self._wait_for_marker_fill():
            logger.warning("【特殊流程】%s第%d轮等待装填标志失败", stage, iteration)
            return False
        if not self._trigger_auto_fill():
            logger.warning("【特殊流程】%s第%d轮启动装填失败", stage, iteration)
            return False
        if not self._wait_for_round_complete():
            logger.warning("【特殊流程】%s第%d轮等待自动发射完成失败", stage, iteration)
            return False
        if not self._wait_for_unblock():
            logger.warning("【特殊流程】%s第%d轮等待解锁失败", stage, iteration)
            return False
        return True

    # ------------------------------------------------------------------
    # 主流程执行
    # ------------------------------------------------------------------
    def _execute_flow(self) -> None:
        """执行特殊程序主流程"""
        logger.info("【特殊流程】开始执行特殊程序")
        self._controller._set_status(
            status="特殊流程执行中：模仿朗读阶段",
            color=COLOR_ORANGE,
        )

        try:
            # ===== 阶段一：模仿朗读阶段 =====
            if not self._phase_imitating_reading():
                logger.warning("【特殊流程】模仿朗读阶段未完成，停止后续阶段")
                return

            # ===== 阶段二：听选信息阶段 =====
            if not self._phase_listen_selection():
                logger.warning("【特殊流程】听选信息阶段未完成，停止后续阶段")
                return

            # ===== 阶段三：回答问题阶段 =====
            if not self._phase_answer_question():
                logger.warning("【特殊流程】回答问题阶段未完成，停止后续阶段")
                return

            # ===== 阶段四：信息转述阶段 =====
            if not self._phase_info_report():
                logger.warning("【特殊流程】信息转述阶段未完成，停止后续阶段")
                return

            # ===== 阶段五：询问信息阶段 =====
            if not self._phase_ask_info():
                logger.warning("【特殊流程】询问信息阶段未完成，停止后续阶段")
                return

            # 完成
            self._phase = self.PHASE_COMPLETE
            self._controller._set_status(
                status="特殊流程执行完毕",
                color=COLOR_GREEN,
            )
            logger.info("【特殊流程】所有阶段执行完毕")

        except Exception as exc:
            logger.error("【特殊流程】执行异常: %s", exc, exc_info=True)
            self._controller._set_status(
                status=f"特殊流程异常：{exc}",
                color=COLOR_RED,
            )
        finally:
            with self._lock:
                self._running = False

    # ------------------------------------------------------------------
    # 阶段一：模仿朗读阶段
    # ------------------------------------------------------------------
    def _phase_imitating_reading(self) -> bool:
        """阶段一：模仿朗读阶段

        步骤1：检测"播放录音"，点击2次或3次坐标A
        步骤2：等待装填标志
        步骤3：触发自动装填
        步骤4：装填完成后点击坐标A
        步骤5：等待发射标志
        步骤6：触发自动发射，等待"开始录音"消失
        步骤7：进入听选信息阶段，点击坐标A五次
        """
        logger.info("【特殊流程】=== 阶段一：模仿朗读阶段 ===")
        self._phase = self.PHASE_IMITATION_READING

        # 步骤1：检测"播放录音"
        with self._controller._lock:
            text = self._controller._latest_screen_text
        has_play_record = "播放录音" in text

        if has_play_record:
            logger.info("【特殊流程】检测到'播放录音'，点击坐标A两次")
            self._click_at_coordinate_a(2, 1.0)
        else:
            logger.info("【特殊流程】未检测到'播放录音'，点击坐标A三次")
            self._click_at_coordinate_a(3, 1.0)

        # 步骤2：等待装填标志
        if not self._wait_for_marker_fill():
            return False

        # 步骤3：先启动独立步骤4线程，再确认/启动自动装填
        self._start_step4_thread()
        with self._controller._lock:
            fill_thread = self._controller._auto_fill_thread
            fill_started = fill_thread is not None and fill_thread.is_alive()
        if not fill_started:
            if not self._trigger_auto_fill():
                return False

        # 步骤4：必须确认独立线程已经完成点击后，才能进入步骤5
        logger.info("【模仿朗读】等待步骤4点击完成")
        while not self._step4_clicked.wait(0.1):
            if self._stop_event.is_set() or not self._running:
                return False
        logger.info("【模仿朗读】步骤4已完成，继续等待发射标志")

        # 步骤5-6：自动装填线程会自动等待"开始录音"、发射、播放、清理，
        # 完成后通过 notify_round_complete() 通知并触发步骤7点击线程。
        logger.info("【模仿朗读】等待自动发射完成并触发步骤7")
        if not self._phase7_clicked.wait(240.0):
            logger.warning("【特殊流程】步骤7点击线程未完成")
            return False
        logger.info("【特殊流程】进入听选信息阶段，步骤7点击已完成")
        self._controller._set_status(
            status="特殊流程：进入听选信息阶段",
            color=COLOR_ORANGE,
        )
        return True

    # ------------------------------------------------------------------
    # 阶段二：听选信息阶段
    # ------------------------------------------------------------------
    def _phase_listen_selection(self) -> bool:
        """阶段二：听选信息阶段

        第一部分：阶段一结束时已点击A五次，不再点击，直接装填→发射→解锁。
        第二、第三部分：进入部分时先点击A四次，再装填→发射→解锁。
        """
        logger.info("【特殊流程】=== 阶段二：听选信息阶段 ===")
        self._phase = self.PHASE_LISTEN_SELECTION

        for self._listen_iteration in range(3):
            if self._stop_event.is_set() or not self._running:
                return False

            if self._listen_iteration > 0:
                logger.info(
                    "【特殊流程】听选信息第%d部分开始，先点击坐标A四次",
                    self._listen_iteration + 1,
                )
                if not self._click_at_coordinate_a(4, 1.0):
                    return False

            logger.info("【特殊流程】听选信息 - 第%d部分", self._listen_iteration + 1)
            self._controller._set_status(
                status=f"特殊流程：听选信息阶段 - 第{self._listen_iteration + 1}次",
                color=COLOR_ORANGE,
            )

            # 每个部分包含两道题，分别执行一次装填→发射→解锁。
            for question_index in range(2):
                if self._stop_event.is_set() or not self._running:
                    return False
                if not self._run_standard_round(
                    "听选信息",
                    self._listen_iteration * 2 + question_index + 1,
                ):
                    return False

        return True

    # ------------------------------------------------------------------
    # 阶段三：回答问题阶段
    # ------------------------------------------------------------------
    def _phase_answer_question(self) -> bool:
        """阶段三：回答问题阶段

        步骤12：执行装填→发射→解锁（四次）
        步骤13：点击坐标A八次
        """
        logger.info("【特殊流程】=== 阶段三：回答问题阶段 ===")
        self._phase = self.PHASE_ANSWER_QUESTION

        logger.info("【特殊流程】回答问题阶段开始，先点击坐标A四次")
        if not self._click_at_coordinate_a(4, 1.0):
            logger.warning("【特殊流程】回答问题阶段开始点击坐标A失败")
            return False

        for self._answer_iteration in range(4):
            if self._stop_event.is_set() or not self._running:
                return False

            logger.info("【特殊流程】回答问题 - 第%d次迭代", self._answer_iteration + 1)
            self._controller._set_status(
                status=f"特殊流程：回答问题阶段 - 第{self._answer_iteration + 1}次",
                color=COLOR_ORANGE,
            )

            # 步骤12：装填→发射→解锁
            if not self._run_standard_round("回答问题", self._answer_iteration + 1):
                return False

        # 步骤13：点击坐标A八次
        logger.info("【特殊流程】回答问题完成，点击坐标A八次")
        self._click_at_coordinate_a(8, 1.0)
        return True

    # ------------------------------------------------------------------
    # 阶段四：信息转述阶段
    # ------------------------------------------------------------------
    def _phase_info_report(self) -> bool:
        """阶段四：信息转述阶段

        步骤14：装填，装填完成后点击坐标A
        步骤15：发射→解锁，解锁后点击坐标A两次
        """
        logger.info("【特殊流程】=== 阶段四：信息转述阶段 ===")
        self._phase = self.PHASE_INFO_REPORT

        # 步骤14：装填
        self._controller._set_status(
            status="特殊流程：信息转述阶段 - 装填",
            color=COLOR_ORANGE,
        )
        if not self._wait_for_marker_fill():
            logger.warning("【特殊流程】信息转述等待装填标志失败")
            return False
        if not self._trigger_auto_fill():
            logger.warning("【特殊流程】信息转述启动装填失败")
            return False
        while not self._controller._fill_ready_event.wait(0.2):
            if self._stop_event.is_set() or not self._running:
                return False
        logger.info("【特殊流程】信息转述装填完成，点击坐标A一次")
        if not self._click_at_coordinate_a(1, 0.5):
            return False

        # 步骤15：发射→解锁
        # 自动装填线程会自动等待"开始录音"、发射、播放、清理，
        # 完成后通过 _auto_round_complete_event 通知。
        if not self._wait_for_round_complete():
            logger.warning("【特殊流程】信息转述等待自动发射完成失败")
            return False
        if not self._wait_for_unblock():
            logger.warning("【特殊流程】信息转述等待解锁失败")
            return False

        # 解锁后点击坐标A两次
        logger.info("【特殊流程】信息转述完成，点击坐标A两次")
        self._click_at_coordinate_a(2, 1.0)
        return True

    # ------------------------------------------------------------------
    # 阶段五：询问信息阶段
    # ------------------------------------------------------------------
    def _phase_ask_info(self) -> bool:
        """阶段五：询问信息阶段

        步骤16：装填→发射→解锁（两次）
        步骤17：完成后终止
        """
        logger.info("【特殊流程】=== 阶段五：询问信息阶段 ===")
        self._phase = self.PHASE_ASK_INFO

        for self._ask_iteration in range(2):
            if self._stop_event.is_set() or not self._running:
                return False

            logger.info("【特殊流程】询问信息 - 第%d次迭代", self._ask_iteration + 1)
            self._controller._set_status(
                status=f"特殊流程：询问信息阶段 - 第{self._ask_iteration + 1}次",
                color=COLOR_ORANGE,
            )

            # 步骤16：装填→发射→解锁
            if not self._run_standard_round("询问信息", self._ask_iteration + 1):
                return False

        # 步骤17：程序执行完毕并终止
        logger.info("【特殊流程】询问信息阶段完成，程序执行完毕")
        return True


# ---------------------------------------------------------------------------
# 自检测试
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    print("=" * 60)
    print("MainController 自检测试")
    print("=" * 60)

    def on_state(state: dict) -> None:
        """UI 回调：打印状态摘要"""
        audio_tail = state["audio_record"][-30:].replace("\n", " ")
        screen_tail = state["screen_record"][-30:].replace("\n", " ")
        print(
            f"[状态] running={state['running']} "
            f"status={state['status']!r} color={state['status_color']} "
            f"loaded={state['loaded_answer'][:20]!r} "
            f"audio_tail={audio_tail!r} screen_tail={screen_tail!r}"
        )

    controller = MainController(on_state_change=on_state)

    # 1. 启动答题（会真正启动音频/屏幕监控）
    print("\n--- start_quiz ---")
    ok = controller.start_quiz()
    print(f"start_quiz 返回: {ok}")

    # 2. 等待 2 秒，让子模块运行一会
    print("\n--- 等待 2 秒 ---")
    time.sleep(2)

    # 3. 手动装填（本地匹配，若屏幕无内容会失败，符合预期）
    print("\n--- manual_fill ---")
    controller.manual_fill()

    # 4. 测试手动卸载
    print("\n--- manual_unload ---")
    controller.manual_unload()

    # 5. 测试手动发射（应提示无可发射的答案）
    print("\n--- manual_fire ---")
    controller.manual_fire()

    # 6. 停止答题
    print("\n--- stop_quiz ---")
    controller.stop_quiz()

    print("\n" + "=" * 60)
    print("MainController 自检测试完成（无崩溃、设备已恢复）")
    print("=" * 60)
