# -*- coding: utf-8 -*-
"""audio_capture.py - 声卡劫持（WASAPI Loopback）+ 讯飞 WebSocket 实时语音识别模块

架构：
    系统扬声器输出 → soundcard loopback 采集 → PCM 数据 → 讯飞 WebSocket → 实时转写回调

特点：
    - 使用 soundcard 库以 WASAPI loopback 模式采集系统声卡输出（声卡劫持）
    - 讯飞语音听写流式 WebAPI 实时识别
    - TTS 注入时可暂停采集（避免 TTS 内容被识别）
    - 支持中英文混合识别 + 动态修正 + 标点

依赖：
    - soundcard: WASAPI loopback 声卡劫持采集
    - websocket-client: WebSocket 通信
    - numpy: 音频数据处理

配置：
    - 通过 XFYUN_APPID / XFYUN_API_KEY / XFYUN_API_SECRET 环境变量
      或 config_manager.get_config()["asr"] 读取
"""

from __future__ import annotations

import base64
import collections
import hashlib
import hmac
import json
import logging
import os
import threading
import time
import urllib.request
from datetime import datetime
from typing import Callable, Deque, Dict, Optional

import numpy as np

logger = logging.getLogger(__name__)


# #region debug-point H1:H2:H3:runtime-state
def _debug_report(hypothesis_id: str, location: str, message: str, data: dict) -> None:
    def _send() -> None:
        try:
            env_path = os.path.join(os.path.dirname(__file__), ".dbg", "audio-lag-log-errors.env")
            url = "http://127.0.0.1:7777/event"
            session_id = "audio-lag-log-errors"
            with open(env_path, encoding="utf-8") as env_file:
                for line in env_file:
                    if line.startswith("DEBUG_SERVER_URL="):
                        url = line.split("=", 1)[1].strip()
                    elif line.startswith("DEBUG_SESSION_ID="):
                        session_id = line.split("=", 1)[1].strip()
            payload = json.dumps({
                "sessionId": session_id,
                "runId": "pre-fix",
                "hypothesisId": hypothesis_id,
                "location": location,
                "msg": "[DEBUG] " + message,
                "data": data,
                "ts": int(time.time() * 1000),
            }).encode("utf-8")
            request = urllib.request.Request(
                url, data=payload, headers={"Content-Type": "application/json"}
            )
            urllib.request.urlopen(request, timeout=0.5).read()
        except Exception:
            pass
    threading.Thread(target=_send, name="AudioDebugReporter", daemon=True).start()
# #endregion

# 可选导入（缺失时给出清晰错误而非崩溃）
# 注意：soundcard 会在导入时初始化 COM 为 MTA 模式，与 Qt 的 STA 模式冲突，
# 导致 "OleInitialize() failed: RPC_E_CHANGED_MODE" 错误。
# 因此不在模块顶部导入 soundcard，只用 find_spec 检查是否安装，
# 实际导入延迟到 _capture_loop 采集线程中（不影响主线程 Qt）。
import importlib.util
_SOUNDCARD_AVAILABLE = importlib.util.find_spec('soundcard') is not None
if not _SOUNDCARD_AVAILABLE:
    logger.warning("未安装 soundcard，声卡劫持采集不可用")

try:
    import websocket
    _WEBSOCKET_AVAILABLE = True
except ImportError:
    websocket = None  # type: ignore
    _WEBSOCKET_AVAILABLE = False
    logger.warning("未安装 websocket-client，讯飞识别不可用，请执行: pip install websocket-client")


# ---------------------------------------------------------------------- #
# 讯飞 ASR 配置
# ---------------------------------------------------------------------- #
XFYUN_WS_URL = "wss://iat-api.xfyun.cn/v2/iat"
XFYUN_HOST = "iat-api.xfyun.cn"

# 音频参数
TARGET_SAMPLE_RATE = 16000  # 讯飞要求 16kHz
TARGET_CHANNELS = 1          # 单声道
FRAME_INTERVAL_MS = 40       # 每帧发送间隔 40ms
FRAME_BYTES = 1280           # 每帧字节数 (16kHz * 2bytes * 40ms) = 1280
MAX_BUFFER_FRAMES = 25       # 最多保留约1秒音频，优先保证实时性

# 静音帧参数（没声音时发送，保持 WebSocket 连接活跃）
# 讯飞文档："超过10s未发送数据，服务端会主动断开连接"
# 静音帧（全零）也算"发送数据"，不会触发断开；同时 VAD 判定为静音，
# vad_eos 正常触发，识别结果实时返回。且全零帧不会被 ASR 识别为任何文字。

# 讯飞配置（可被 config_manager 覆盖）
_DEFAULT_XFYUN_CONFIG = {
    "app_id": os.environ.get("XFYUN_APPID", ""),
    "api_key": os.environ.get("XFYUN_API_KEY", ""),
    "api_secret": os.environ.get("XFYUN_API_SECRET", ""),
}


class AudioCapture:
    """麦克风直采 + 讯飞 WebSocket 实时语音识别"""

    def __init__(
        self,
        on_transcript: Callable[[str], None],
        xfyun_config: Optional[Dict[str, str]] = None,
        sample_rate: int = TARGET_SAMPLE_RATE,
        pause_event: Optional[threading.Event] = None,
        on_speaking: Optional[Callable[[bool], None]] = None,
    ) -> None:
        """
        初始化音频捕获器

        :param on_transcript: 转写文本回调（参数为累计识别文本）
        :param xfyun_config: 讯飞配置 {"app_id", "api_key", "api_secret"}
        :param sample_rate: 目标采样率
        :param pause_event: 暂停事件（TTS 注入时设为 True 暂停采集）
        :param on_speaking: 声音状态回调（True=有声音，False=无声音）
        """
        self._on_transcript = on_transcript
        self._on_speaking = on_speaking
        self._sample_rate = sample_rate
        self._pause_event = pause_event or threading.Event()
        self._pause_event.clear()  # 初始未暂停
        self._speaking_state = False  # 当前声音状态（防抖：只在变化时回调）

        # 识别参数（可通过 switch_params 动态切换，切换时重连 WebSocket）
        self._language: str = "zh_cn"  # 识别语言: zh_cn / en_us
        self._vad_eos: int = 1200      # 分句阈值(ms): 中文1200, 英文800
        # 主动切换参数标志（区分"主动重连"与"异常断开重试"）
        self._switch_requested: bool = False

        # 讯飞配置
        config = xfyun_config or _DEFAULT_XFYUN_CONFIG
        self._xfyun_appid = config.get("app_id", "")
        self._xfyun_apikey = config.get("api_key", "")
        self._xfyun_apisecret = config.get("api_secret", "")

        # 检查讯飞配置
        self._xfyun_configured = bool(
            self._xfyun_appid
            and self._xfyun_apikey
            and self._xfyun_apisecret
        )
        if not self._xfyun_configured:
            logger.warning(
                "讯飞配置不完整（app_id=%s, api_key=%s, api_secret=%s），"
                "语音识别不可用。请在配置中填写或设置环境变量 XFYUN_APPID/XFYUN_API_KEY/XFYUN_API_SECRET",
                "✓" if self._xfyun_appid else "✗",
                "✓" if self._xfyun_apikey else "✗",
                "✓" if self._xfyun_apisecret else "✗",
            )

        # soundcard 采集状态
        self._capture_thread: Optional[threading.Thread] = None
        self._capture_running = False  # 采集线程运行标志

        # 音频缓冲（累积原始 PCM 数据）
        self._buffer: Deque[np.ndarray] = collections.deque()
        self._buffer_lock = threading.Lock()

        # 状态
        self._running = False
        self._ws: Optional["websocket.WebSocketApp"] = None  # 活跃会话（发送目标）
        self._ws_thread: Optional[threading.Thread] = None
        self._ws_connected = False  # 活跃会话是否已连接
        self._ws_lock = threading.Lock()  # 保护 _ws / _ws_connected

        # 多会话管理（切换语言时新旧会话并行）
        self._session_counter: int = 0  # 会话 ID 计数器
        self._session_ended = threading.Event()  # 活跃会话结束信号
        self._switch_requested: bool = False  # 主动切换标志（重连不计重试）
        # 排空中的旧会话：{ws: (session_id, deadline)}
        # 旧会话发结束帧后不立即关闭，等剩余转写结果返回或超时再关闭
        self._draining_ws: Dict = {}
        self._drain_lock = threading.Lock()

        # 识别结果累积
        self._transcript: str = ""
        self._last_result: str = ""
        self._result_lock = threading.Lock()

        # 帧计数与时间戳
        self._frame_count: int = 0
        self._last_send_time: float = 0.0
        self._send_success_count: int = 0

        # 音量诊断
        self._rms_frame_count: int = 0
        self._rms_last_log: float = 0.0

        # 预生成静音帧：全零 int16（没声音时发送保持连接）
        self._silence_frame = np.zeros(FRAME_BYTES // 2, dtype=np.int16)

    # ------------------------------------------------------------------ #
    # 公共接口
    # ------------------------------------------------------------------ #
    def start(self) -> bool:
        """启动声卡劫持采集与讯飞 WebSocket 识别"""
        if self._running:
            logger.warning("音频采集已在运行")
            return False

        if not _SOUNDCARD_AVAILABLE:
            logger.error("soundcard 不可用，无法启动声卡劫持采集")
            return False

        if not self._xfyun_configured:
            logger.error("讯飞配置不完整，无法启动语音识别")
            return False

        try:
            self._running = True
            self._capture_running = True

            # 启动声卡劫持采集线程（soundcard 在线程内导入，避免 COM 冲突）
            self._capture_thread = threading.Thread(
                target=self._capture_loop,
                name="LoopbackCapture",
                daemon=True,
            )
            self._capture_thread.start()
            logger.debug(
                "声卡劫持采集已启动: rate=%d, channels=1, frames_per_buffer=%d",
                self._sample_rate, FRAME_BYTES // 2,
            )

            # 启动讯飞 WebSocket 连接
            self._ws_thread = threading.Thread(
                target=self._ws_loop,
                name="XfyunWS",
                daemon=True,
            )
            self._ws_thread.start()
            logger.debug("讯飞 WebSocket 连接线程已启动")

            return True

        except Exception as e:
            logger.error("启动声卡劫持采集失败: %s", e, exc_info=True)
            self._cleanup()
            return False

    def stop(self) -> None:
        """停止音频采集与识别"""
        if not self._running:
            return

        self._running = False
        self._capture_running = False
        logger.debug("正在停止声卡劫持采集...")

        # 等待采集线程结束
        if self._capture_thread:
            self._capture_thread.join(timeout=2.0)

        # 关闭活跃会话
        with self._ws_lock:
            active_ws = self._ws
            self._ws = None
            self._ws_connected = False
        if active_ws:
            try:
                active_ws.close()
            except Exception as e:
                logger.warning("关闭活跃 WebSocket 异常: %s", e)

        # 关闭所有排空中的旧会话
        with self._drain_lock:
            draining = list(self._draining_ws.keys())
            self._draining_ws.clear()
        for ws in draining:
            try:
                ws.close()
            except Exception:
                pass

        # 唤醒 _ws_loop 让其退出
        self._session_ended.set()

        # 等待 WebSocket 主线程结束
        if self._ws_thread:
            self._ws_thread.join(timeout=2.0)

        self._cleanup()
        logger.debug("声卡劫持采集已停止")

    def get_transcript(self) -> str:
        """获取当前累计的识别文本"""
        with self._result_lock:
            return self._transcript

    def pause(self) -> None:
        """暂停采集（TTS 注入时调用，避免 TTS 内容被识别）"""
        self._pause_event.set()
        logger.debug("声卡劫持采集已暂停")

    def resume(self) -> None:
        """恢复采集"""
        self._pause_event.clear()
        logger.debug("声卡劫持采集已恢复")

    def switch_params(self, language: str, vad_eos: int) -> bool:
        """切换识别语言和分句阈值。

        切换时**新建会话**，**不再向原会话发送数据**，但原会话**不立即关闭**——
        先发送结束帧让讯飞处理剩余音频，等转写结果全部返回（或超时）后再关闭。

        实现要点：
        1. 旧会话发送结束帧（status=2），标记为 draining
        2. 清空 _ws（发送线程检测到后停止向旧会话发送）
        3. 通知 _ws_loop 立即创建新会话（用新参数）
        4. 旧会话的 run_forever 在原子线程继续接收剩余结果
        5. 收到全部结果（on_close/status=2）或 10 秒超时后关闭旧会话

        :param language: 识别语言 ("zh_cn" / "en_us")
        :param vad_eos: 语音后端点静音超时(ms)
        :return: True 表示参数已变化并触发了切换；False 表示参数未变化
        """
        if language == self._language and vad_eos == self._vad_eos:
            return False

        old_lang = self._language
        old_vad = self._vad_eos
        self._language = language
        self._vad_eos = vad_eos

        logger.debug(
            "切换识别参数: language %s→%s, vad_eos %d→%d",
            old_lang, language, old_vad, vad_eos,
        )

        # 取出旧会话，清空活跃引用（发送线程将停止向其发送数据）
        with self._ws_lock:
            old_ws = self._ws
            self._ws = None
            self._ws_connected = False

        with self._buffer_lock:
            dropped_frames = len(self._buffer)
            self._buffer.clear()
        if dropped_frames:
            logger.debug("切换识别参数时清理积压音频: %d 帧", dropped_frames)

        if old_ws is not None:
            try:
                old_ws.close()
                logger.debug("旧会话已关闭，准备建立新识别会话")
            except Exception as e:
                logger.warning("关闭旧会话异常: %s", e)

        # 通知 _ws_loop 创建新会话（用新参数）
        self._switch_requested = True
        self._session_ended.set()

        return True

    def _drain_timeout_check(self, ws, deadline: float) -> None:
        """排空超时检查：旧会话超时仍未结束则强制关闭。

        :param ws: 排空中的旧 WebSocket
        :param deadline: 超时时间戳（time.monotonic）
        """
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)

        with self._drain_lock:
            if ws not in self._draining_ws:
                return  # 已正常结束并清理
            del self._draining_ws[ws]

        logger.warning("旧会话排空超时，强制关闭")
        try:
            ws.close()
        except Exception:
            pass

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_paused(self) -> bool:
        return self._pause_event.is_set()

    # ------------------------------------------------------------------ #
    # 声卡劫持采集循环（soundcard WASAPI loopback）
    # ------------------------------------------------------------------ #
    def _capture_loop(self) -> None:
        """声卡劫持采集循环

        使用 soundcard 库以 WASAPI loopback 模式采集系统扬声器输出。
        采集 float32 数据，转换为 int16 存入缓冲，供 WebSocket 线程发送。
        暂停时跳过采集（TTS 注入期间）。

        注意：soundcard 在此处导入（而非模块顶部），避免其 COM 初始化
        （MTA 模式）与 Qt 的 STA 模式冲突。
        """
        import soundcard as sc  # 延迟导入，避免 COM 冲突

        try:
            speaker = sc.default_speaker()
            logger.debug(
                "声卡劫持目标: id=%s, name=%s",
                speaker.id, speaker.name,
            )
            loopback_mic = sc.get_microphone(
                id=str(speaker.id), include_loopback=True
            )

            with loopback_mic.recorder(
                samplerate=self._sample_rate, channels=1
            ) as rec:
                logger.debug("声卡劫持采集循环已进入")
                frames_per_read = FRAME_BYTES // 2  # 640 样本 = 40ms @ 16kHz

                while self._capture_running:
                    # 采集一帧（同步阻塞，约 40ms）
                    # 即使暂停也调用 record 消费音频数据，防止 soundcard
                    # 录音器内部缓冲溢出导致恢复后 record 失败
                    data = rec.record(numframes=frames_per_read)

                    # 暂停时（TTS 注入中）：消费数据但不存入缓冲
                    if self._pause_event.is_set():
                        if self._speaking_state:
                            self._speaking_state = False
                            if self._on_speaking:
                                try:
                                    self._on_speaking(False)
                                except Exception:
                                    pass
                        continue  # 不 sleep，record 已阻塞 ~40ms

                    # data: float32, shape=(640, 1)，范围 [-1.0, 1.0]
                    # 转换为 int16
                    arr = (data.flatten() * 32767).astype(np.int16)

                    # 存入缓冲
                    with self._buffer_lock:
                        if len(self._buffer) >= MAX_BUFFER_FRAMES:
                            self._buffer.popleft()
                        self._buffer.append(arr)

                    # 检测是否有声音（RMS > 阈值），状态变化时回调
                    # loopback 采集的是声卡数字输出，没声音时严格为0
                    try:
                        rms = float(np.sqrt(np.mean(arr.astype(np.float64) ** 2)))
                    except Exception:
                        rms = 0.0
                    is_speaking = rms > 10.0  # 阈值10，过滤极微小噪声
                    if is_speaking != self._speaking_state:
                        self._speaking_state = is_speaking
                        if self._on_speaking:
                            try:
                                self._on_speaking(is_speaking)
                            except Exception:
                                pass

                    # 音量诊断（每秒打印一次）
                    self._rms_frame_count += frames_per_read
                    now = time.monotonic()
                    if (self._rms_frame_count >= self._sample_rate
                            and now - self._rms_last_log >= 1.0):
                        logger.debug(
                            "声卡劫持活跃: RMS=%.1f (累计 %d 帧)",
                            rms, self._rms_frame_count,
                        )
                        self._rms_frame_count = 0
                        self._rms_last_log = now

        except Exception as e:
            # #region debug-point H1:capture-exception
            _debug_report("H1", "audio_capture.py:_capture_loop", "capture loop exception", {
                "error": type(e).__name__,
                "capture_running": self._capture_running,
                "running": self._running,
            })
            # #endregion
            logger.error("声卡劫持采集循环异常: %s", e, exc_info=True)
        finally:
            # #region debug-point H1:capture-exit
            _debug_report("H1", "audio_capture.py:_capture_loop", "capture loop exit", {
                "capture_running": self._capture_running,
                "running": self._running,
                "capture_thread_alive": bool(self._capture_thread and self._capture_thread.is_alive()),
            })
            # #endregion
            logger.debug("声卡劫持采集循环已退出")

    # ------------------------------------------------------------------ #
    # 讯飞 WebSocket 通信
    # ------------------------------------------------------------------ #
    def _ws_loop(self) -> None:
        """WebSocket 主循环：创建会话并在子线程中运行 run_forever。

        每次创建新会话后，run_forever 在独立子线程中阻塞接收消息。
        主循环通过 _session_ended Event 等待"需要新会话"信号
       （会话断开或 switch_params 触发）。
        """
        retry_count = 0
        while self._running:
            try:
                # 创建新会话
                self._session_counter += 1
                session_id = self._session_counter
                auth_url = self._build_auth_url()
                logger.debug("正在连接讯飞 WebSocket (会话 #%d)...", session_id)

                ws = websocket.WebSocketApp(
                    auth_url,
                    on_open=lambda w, sid=session_id: self._on_ws_open(w, sid),
                    on_message=lambda w, msg, sid=session_id: self._on_ws_message(w, msg, sid),
                    on_error=lambda w, err, sid=session_id: self._on_ws_error(w, err, sid),
                    on_close=lambda w, code, msg, sid=session_id: self._on_ws_close(w, code, msg, sid),
                )

                with self._ws_lock:
                    self._ws = ws
                    self._ws_connected = False

                # 重置会话结束信号
                self._session_ended.clear()

                # 在子线程中运行 run_forever（不阻塞主循环）
                ws_thread = threading.Thread(
                    target=self._run_ws_in_thread,
                    args=(ws, session_id),
                    name=f"XfyunWS-{session_id}",
                    daemon=True,
                )
                ws_thread.start()

                # 防止 clear() 丢失 switch_params 在创建会话期间发出的 set() 信号
                # 如果 switch_params 在 clear() 前后调用了 set()，clear() 会清掉它，
                # 导致 wait() 永远阻塞。此处检查 _switch_requested 补救。
                if self._switch_requested:
                    self._switch_requested = False
                    retry_count = 0
                    # 关闭刚创建的会话（它已不是活跃会话）
                    with self._ws_lock:
                        if self._ws is ws:
                            self._ws = None
                            self._ws_connected = False
                    try:
                        ws.close()
                    except Exception:
                        pass
                    continue

                # 等待活跃会话结束信号（switch_params 或断开会触发）
                self._session_ended.wait()

                if not self._running:
                    break

                # 主动切换参数：重置重试计数，立即创建新会话
                if self._switch_requested:
                    self._switch_requested = False
                    retry_count = 0
                    continue

                retry_count += 1
                wait = min(0.5 * (2 ** min(retry_count - 1, 4)), 8)
                logger.warning(
                    "WebSocket 断开，%.1fs 后进行第 %d 次重连...",
                    wait, retry_count + 1
                )
                time.sleep(wait)

            except Exception as e:
                logger.error("WebSocket 循环异常: %s", e, exc_info=True)
                time.sleep(2)

    def _run_ws_in_thread(self, ws, session_id: int) -> None:
        """在子线程中运行 WebSocket run_forever。

        会话结束后，只有当前活跃会话才通知 _ws_loop（通过 _session_ended）。
        旧会话（draining）结束只清理引用，不触发新会话创建。

        :param ws: WebSocketApp 实例
        :param session_id: 会话 ID
        """
        try:
            ws.run_forever(ping_interval=10, ping_timeout=5)
        except Exception as e:
            logger.error("WebSocket run_forever 异常 (会话 #%d): %s", session_id, e)

        # 判断是否为活跃会话
        with self._ws_lock:
            is_active = (self._ws is ws)

        if is_active:
            # 活跃会话结束，通知 _ws_loop 创建新会话
            self._session_ended.set()
        else:
            # 旧会话（draining）结束，清理引用
            with self._drain_lock:
                self._draining_ws.pop(ws, None)
            logger.debug("旧会话 #%d 已结束并清理", session_id)

    def _build_auth_url(self) -> str:
        """构建讯飞鉴权 URL"""
        from urllib.parse import urlencode

        date = datetime.utcnow().strftime("%a, %d %b %Y %H:%M:%S GMT")
        signature_origin = (
            f"host: {XFYUN_HOST}\n"
            f"date: {date}\n"
            f"GET /v2/iat HTTP/1.1"
        )

        # HMAC-SHA256 签名
        signature_sha = hmac.new(
            self._xfyun_apisecret.encode("utf-8"),
            signature_origin.encode("utf-8"),
            digestmod=hashlib.sha256,
        ).digest()
        signature = base64.b64encode(signature_sha).decode("utf-8")

        # 拼接 authorization
        authorization_origin = (
            f'api_key="{self._xfyun_apikey}", '
            f'algorithm="hmac-sha256", '
            f'headers="host date request-line", '
            f'signature="{signature}"'
        )
        authorization = base64.b64encode(
            authorization_origin.encode("utf-8")
        ).decode("utf-8")

        # 使用 urlencode 编码参数
        params = urlencode({
            "authorization": authorization,
            "date": date,
            "host": XFYUN_HOST,
        })

        url = f"{XFYUN_WS_URL}?{params}"
        return url

    def _on_ws_open(self, ws, session_id: int) -> None:
        """WebSocket 连接成功回调

        只有活跃会话才启动发送线程。draining 会话不启动（已发结束帧）。
        不重置 transcript：让 draining 会话的剩余结果继续累积，
        新会话的差分基于当前 transcript，不会重复。
        """
        with self._ws_lock:
            is_active = (self._ws is ws)
            if is_active:
                self._ws_connected = True

        if not is_active:
            logger.debug("旧会话 #%d 连接成功（draining，不启动发送线程）", session_id)
            return

        self._frame_count = 0
        self._last_send_time = 0.0
        self._send_success_count = 0
        logger.debug("讯飞 WebSocket 连接成功 (会话 #%d)", session_id)

        # 发送首帧（包含 common + business 参数）
        try:
            first_frame = self._build_first_frame()
            ws.send(json.dumps(first_frame), opcode=websocket.ABNF.OPCODE_TEXT)
            logger.debug("已发送首帧 (会话 #%d)", session_id)

            # 启动发送线程
            send_thread = threading.Thread(
                target=self._send_audio_loop,
                args=(ws, session_id),
                name=f"XfyunSend-{session_id}",
                daemon=True,
            )
            send_thread.start()

        except Exception as e:
            logger.error("发送首帧失败 (会话 #%d): %s", session_id, e, exc_info=True)

    def _on_ws_message(self, ws, message: str, session_id: int) -> None:
        """接收讯飞识别结果

        活跃会话和 draining 会话的结果都正常处理（回调增量给 controller）。
        draining 会话收到 status=2（转写完毕）时从 draining 列表移除并关闭。
        """
        try:
            # message 可能是字符串或已解析的 dict
            if isinstance(message, str):
                result = json.loads(message)
            elif isinstance(message, dict):
                result = message
            else:
                logger.warning("未知消息类型: %s", type(message))
                return

            code = result.get("code", -1)

            if code != 0:
                logger.error(
                    "讯飞识别错误: code=%d, message=%s",
                    code, result.get("message", "?")
                )
                if code == 10003:
                    # 超时等可重试错误
                    pass
                return

            # 解析数据
            data = result.get("data", {})
            if isinstance(data, str):
                data = json.loads(data)

            # 解析识别结果 - 讯飞格式: data.result.ws[].cw[].w
            result_data = data.get("result", {})
            if isinstance(result_data, str):
                result_data = json.loads(result_data)

            ws_list = result_data.get("ws", [])
            if not ws_list:
                return

            # 提取识别文本
            texts = []
            for ws_item in ws_list:
                cw_list = ws_item.get("cw", [])
                for cw in cw_list:
                    text = cw.get("w", "")
                    if text:
                        texts.append(text)

            if not texts:
                return

            current_text = "".join(texts)
            pgs = result_data.get("pgs", "")

            # 统一结果处理（不依赖 dwa 模式的 pgs 差异）：
            # 1. 先按 pgs 更新本端 transcript
            # 2. 用"差分法"只回调与上一版 transcript 相比新增的尾部
            with self._result_lock:
                prev_transcript = self._transcript

                if pgs == "rpl":
                    rg = result_data.get("rg", [0, 0])
                    start = rg[0] if rg and len(rg) > 0 else 0
                    self._transcript = self._transcript[:start] + current_text
                else:
                    # apd / sinfo 及默认模式：current_text 是本帧新增的字
                    self._transcript = self._transcript + current_text

                self._last_result = current_text

                # 计算增量：transcript 与上一版相比尾部新增的部分
                delta = ""
                if self._transcript.startswith(prev_transcript):
                    # 纯尾部增长 → 增量就是新增的尾部
                    delta = self._transcript[len(prev_transcript):]
                elif len(self._transcript) > 0:
                    # rpl 修正后 transcript 整体变短/不同（替换了内容）
                    # 保守起见，不回调避免重复，修正只改本地 transcript
                    pass

                # 诊断日志：记录每帧返回的详细内容（排查识别不全问题）
                logger.debug(
                    "ASR帧: pgs=%s, rg=%s, current_text=%r, prev_len=%d, new_len=%d, delta=%r",
                    pgs, result_data.get("rg", []),
                    current_text, len(prev_transcript),
                    len(self._transcript), delta,
                )

            # 只回传增量，不回传完整 transcript，避免 controller 重复追加
            if delta and self._on_transcript:
                try:
                    self._on_transcript(delta)
                except Exception as e:
                    logger.error("转写回调异常: %s", e, exc_info=True)

            # 检查会话结束
            if data.get("status") == 2:
                with self._drain_lock:
                    was_draining = ws in self._draining_ws
                    if was_draining:
                        del self._draining_ws[ws]
                if was_draining:
                    logger.debug("讯飞旧识别会话 #%d 转写完毕", session_id)
                    logger.debug("旧会话 #%d 转写完毕，已清理", session_id)
                    try:
                        ws.close()
                    except Exception:
                        pass

        except json.JSONDecodeError as e:
            logger.warning("JSON 解析失败: %s, raw=%s", e, str(message)[:200])
        except Exception as e:
            logger.error("处理识别结果异常: %s", e, exc_info=True)

    def _on_ws_error(self, ws, error, session_id: int) -> None:
        """WebSocket 错误回调"""
        logger.error("讯飞 WebSocket 错误 (会话 #%d): %s", session_id, error)
        with self._ws_lock:
            if self._ws is ws:
                self._ws_connected = False

    def _on_ws_close(self, ws, close_status_code, close_msg, session_id: int) -> None:
        """WebSocket 关闭回调"""
        with self._ws_lock:
            if self._ws is ws:
                self._ws_connected = False

        # 清理 draining 引用
        with self._drain_lock:
            was_draining = ws in self._draining_ws
            if was_draining:
                del self._draining_ws[ws]

        if was_draining:
            logger.debug("旧会话 #%d 已关闭并清理 (code=%s)", session_id, close_status_code)
        else:
            logger.debug(
                "讯飞 WebSocket 关闭 (会话 #%d): code=%s, msg=%s",
                session_id, close_status_code, close_msg
            )

    def _build_first_frame(self) -> dict:
        """构建首帧（包含公共参数和业务参数）

        language / vad_eos 为实例变量，可通过 switch_params 动态切换。
        accent 仅中文有效，英文模式下不设置。
        """
        business = {
            "language": self._language,     # zh_cn / en_us（可通过 switch_params 切换）
            "domain": "game_iaq_biz",       # 教育/考试领域
            "dwa": "sinfo",                 # 简单追加模式
            "ptt": 1,                       # 开启标点
            "ltc": 1,                       # 不过滤中英文
            "vinfo": 1,                     # 返回端点帧偏移
            "nunum": 1,                     # 数字转阿拉伯数字
            "vad_eos": self._vad_eos,       # 语音后端点静音超时(ms)
        }
        # accent 仅中文有效，英文模式下不设置
        if self._language == "zh_cn":
            business["accent"] = "mandarin"  # 普通话

        return {
            "common": {
                "app_id": self._xfyun_appid,
            },
            "business": business,
            "data": {
                "status": 0,  # 首帧配置
                "format": "audio/L16;rate=16000",
                "encoding": "raw",  # 原始 PCM 编码
                "audio": "",  # 首帧音频为空
            },
        }

    def _send_audio_loop(self, ws, session_id: int) -> None:
        """从缓冲读取音频数据并发送到讯飞活跃会话

        策略：
        - 有声音时：发送真实音频，讯飞实时返回识别结果
        - 没声音时：发送静音帧（全零），保持 WebSocket 连接活跃
        - TTS 注入暂停时：发静音帧保持连接，不录入 TTS 声音
        - 会话被切换（_ws 不再是当前 ws）时：立即停止发送
        """
        logger.debug("开始发送音频数据 (会话 #%d)...", session_id)

        try:
            while self._running and self._ws_connected:
                # 检查是否仍是活跃会话（switch_params 后停止发送）
                with self._ws_lock:
                    if self._ws is not ws:
                        logger.debug(
                            "会话 #%d 已被切换，停止发送数据", session_id
                        )
                        break

                # 从缓冲读取数据，没声音或暂停时用静音帧填充
                if self._pause_event.is_set():
                    # TTS 注入中：发静音保持连接，不录入 TTS 声音
                    chunk = self._silence_frame
                else:
                    chunk = self._read_from_buffer(FRAME_BYTES)
                    if chunk is None:
                        # 缓冲为空（用户没说话）：发静音帧保持连接
                        chunk = self._silence_frame
                    else:
                        self._frame_count += 1

                # 控制发送节奏：每 40ms 一帧
                now = time.monotonic()
                elapsed = now - self._last_send_time
                if elapsed < FRAME_INTERVAL_MS / 1000.0:
                    time.sleep(FRAME_INTERVAL_MS / 1000.0 - elapsed)

                self._last_send_time = time.monotonic()

                # 编码为 base64 发送
                audio_b64 = base64.b64encode(chunk.tobytes()).decode("utf-8")

                frame = {
                    "data": {
                        "status": 1,  # 音频数据帧
                        "format": "audio/L16;rate=16000",
                        "encoding": "raw",
                        "audio": audio_b64,
                    }
                }

                try:
                    ws.send(json.dumps(frame), opcode=websocket.ABNF.OPCODE_TEXT)
                    self._send_success_count += 1
                    if self._send_success_count % 25 == 0:
                        logger.debug(
                            "音频帧发送正常 (会话 #%d): count=%d, buffer=%d",
                            session_id, self._send_success_count, len(self._buffer),
                        )
                except Exception as e:
                    # #region debug-point H3:send-error
                    _debug_report("H3", "audio_capture.py:_send_audio_loop", "audio frame send error", {
                        "error": type(e).__name__,
                        "session_id": session_id,
                        "buffer_depth": len(self._buffer),
                        "ws_connected": self._ws_connected,
                    })
                    # #endregion
                    logger.error("发送音频帧失败 (会话 #%d): %s", session_id, e)
                    break

        except Exception as e:
            logger.error("发送循环异常 (会话 #%d): %s", session_id, e, exc_info=True)
        finally:
            logger.debug(
                "发送循环退出 (会话 #%d): sent=%d, running=%s, ws_connected=%s",
                session_id, self._send_success_count, self._running, self._ws_connected,
            )

    def _send_end_frame(self, ws) -> None:
        """发送结束帧到指定 WebSocket（让讯飞处理剩余音频并返回最后结果）"""
        try:
            end_frame = {
                "data": {
                    "status": 2,  # 结束帧
                    "format": "audio/L16;rate=16000",
                    "encoding": "raw",
                    "audio": "",
                }
            }
            ws.send(json.dumps(end_frame), opcode=websocket.ABNF.OPCODE_TEXT)
            logger.debug("已发送结束帧")
        except Exception as e:
            logger.error("发送结束帧失败: %s", e)

    def _read_from_buffer(self, target_bytes: int) -> Optional[np.ndarray]:
        """从缓冲读取指定字节数的 PCM 数据"""
        with self._buffer_lock:
            if not self._buffer:
                return None

            result_parts = []
            total_bytes = 0

            while self._buffer and total_bytes < target_bytes:
                arr = self._buffer.popleft()
                result_parts.append(arr)
                total_bytes += len(arr) * 2  # int16 = 2 bytes

            if not result_parts:
                return None

            # 合并数组
            combined = np.concatenate(result_parts)

            # 如果超过目标字节数，放回多余部分
            if total_bytes > target_bytes:
                excess_bytes = total_bytes - target_bytes
                excess_samples = excess_bytes // 2
                excess = combined[len(combined) - excess_samples:]
                # #region debug-point H3:buffer-overread
                _debug_report("H3", "audio_capture.py:_read_from_buffer", "buffer chunk exceeded target", {
                    "buffer_depth": len(self._buffer),
                    "target_bytes": target_bytes,
                    "total_bytes": total_bytes,
                })
                # #endregion
                self._buffer.appendleft(excess)
                combined = combined[:len(combined) - excess_samples]

            return combined

    # ------------------------------------------------------------------ #
    # 内部清理
    # ------------------------------------------------------------------ #
    def _cleanup(self) -> None:
        """释放资源"""
        # soundcard 的 recorder 在 with 语句退出时自动释放，无需手动清理

        # 清空缓冲
        with self._buffer_lock:
            self._buffer.clear()

        # 清空结果
        with self._result_lock:
            self._transcript = ""
            self._last_result = ""

        # 清空会话管理状态
        with self._ws_lock:
            self._ws = None
            self._ws_connected = False
        with self._drain_lock:
            self._draining_ws.clear()
        self._switch_requested = False
        self._session_ended.clear()


def set_system_volume_to_max() -> bool:
    """将系统默认扬声器音量调到最大（pycaw）

    用于 E听说 播放音量可能过小的场景。
    失败不抛异常，仅打印警告。

    Returns:
        bool: 是否调整成功
    """
    try:
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
        from comtypes import CLSCTX_ALL
    except ImportError:
        logger.warning("pycaw/comtypes 不可用，无法调整音量")
        return False

    try:
        speakers = AudioUtilities.GetSpeakers()
        interface = speakers.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        volume = interface.QueryInterface(IAudioEndpointVolume)

        # 设置到最大
        volume.SetMasterVolumeLevelScalar(1.0, None)
        logger.debug("已将系统默认扬声器音量调到最大")
        return True
    except Exception as e:
        logger.warning("调整系统音量失败: %s", e)
        return False
