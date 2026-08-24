# -*- coding: utf-8 -*-
"""tts_injector.py - 系统默认扬声器 TTS 注入模块

架构：
    AI 答案 → EdgeTTS 合成为 MP3 → pydub 播放到系统默认扬声器

特点：
    - 使用 EdgeTTS（Microsoft Azure 语音服务，离线可用）
    - 播放前通知 AudioCapture 暂停麦克风采集（避免自录）
    - 播放完成后恢复麦克风采集
    - 自动将系统默认扬声器音量调到最大（确保 E听说 麦克风能拾到）

依赖：
    - edge-tts: Edge TTS 语音合成
    - pydub: 音频格式转换和播放（需要 ffmpeg）
    - sounddevice: 备用播放后端
"""

import asyncio
import io
import json
import logging
import os
import subprocess
import tempfile
import threading
import time
import urllib.request
import warnings
from typing import Optional

logger = logging.getLogger(__name__)


# #region debug-point H1:H2:tts-timing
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
    threading.Thread(target=_send, name="TTSDebugReporter", daemon=True).start()
# #endregion

# 配置 pydub 使用 imageio-ffmpeg 的 ffmpeg
# ffmpeg 路径解析（不再静默吞掉异常，便于排查提权后环境异常）
_FFMPEG_PATH = ""
try:
    import imageio_ffmpeg
    _FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()
    os.environ["FFMPEG_BINARY"] = _FFMPEG_PATH
except Exception as _e:
    logger.warning("imageio_ffmpeg 解析 ffmpeg 失败: %s", _e)


def _find_ffmpeg_in_filesystem() -> str:
    """完全不 import imageio_ffmpeg（避免触发 pkg_resources 依赖），
    直接扫描 sys.path 和 sys.executable 附近的 site-packages 定位 ffmpeg.exe。
    """
    import sys as _sys
    search_dirs = list(_sys.path)
    # 基于 sys.executable 推导 site-packages，覆盖 conda/venv/系统安装
    exe_dir = os.path.dirname(_sys.executable)
    search_dirs.extend([
        os.path.join(exe_dir, "Lib", "site-packages"),
        os.path.join(exe_dir, "lib", "site-packages"),
        os.path.join(exe_dir, "..", "Lib", "site-packages"),
    ])
    for base in search_dirs:
        if not base or not os.path.isdir(base):
            continue
        bin_dir = os.path.join(base, "imageio_ffmpeg", "binaries")
        if os.path.isdir(bin_dir):
            for name in os.listdir(bin_dir):
                low = name.lower()
                if low.startswith("ffmpeg") and low.endswith(".exe"):
                    return os.path.join(bin_dir, name)
    return ""


def _resolve_ffmpeg_path() -> str:
    """实时解析 ffmpeg 可执行文件路径。

    优先级：
    1. 模块级 _FFMPEG_PATH（imageio_ffmpeg 解析结果）
    2. 环境变量 FFMPEG_BINARY
    3. shutil.which('ffmpeg')（系统 PATH）
    4. 直接扫描 imageio_ffmpeg/binaries 目录（绕过 pkg_resources）
    5. 重新尝试 imageio_ffmpeg.get_ffmpeg_exe()
    """
    global _FFMPEG_PATH
    if _FFMPEG_PATH and os.path.exists(_FFMPEG_PATH):
        return _FFMPEG_PATH
    env_path = os.environ.get("FFMPEG_BINARY", "")
    if env_path and os.path.exists(env_path):
        _FFMPEG_PATH = env_path
        return env_path
    try:
        import shutil
        which_path = shutil.which("ffmpeg")
        if which_path and os.path.exists(which_path):
            _FFMPEG_PATH = which_path
            return which_path
    except Exception:
        pass
    # 直接扫描 imageio_ffmpeg/binaries 目录，不 import imageio_ffmpeg（绕过 pkg_resources）
    direct_path = _find_ffmpeg_in_filesystem()
    if direct_path and os.path.exists(direct_path):
        _FFMPEG_PATH = direct_path
        os.environ["FFMPEG_BINARY"] = direct_path
        logger.info("已通过文件系统扫描定位 ffmpeg: %s", direct_path)
        return direct_path
    logger.error("无法定位 ffmpeg（所有解析方式均失败）")
    return "ffmpeg"  # 最后 fallback，可能触发 WinError 2

# 可选导入
AudioSegment = None
_SOUND_AVAILABLE = False
try:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Couldn't find ffmpeg or avconv")
        from pydub import AudioSegment
    try:
        import imageio_ffmpeg
        _ffmpeg_path = imageio_ffmpeg.get_ffmpeg_exe()
        AudioSegment.converter = _ffmpeg_path
        AudioSegment.ffmpeg = _ffmpeg_path
        AudioSegment.ffprobe = _ffmpeg_path
    except Exception:
        pass
except ImportError:
    pass

try:
    import sounddevice as _sd
    import soundfile as _sf
    _SOUND_AVAILABLE = True
except ImportError:
    _sd = None  # type: ignore
    _sf = None  # type: ignore


class TTSInjector:
    """TTS 注入器：合成语音 → 播放到系统默认扬声器"""

    def __init__(
        self,
        voice: str = "zh-CN-XiaoxiaoNeural",
        rate: str = "-20%",
        volume: str = "+0%",
        on_pause: Optional[callable] = None,
        on_resume: Optional[callable] = None,
    ) -> None:
        """
        初始化 TTS 注入器

        :param voice: EdgeTTS 语音名称（默认"晓晓"，中文女声）
        :param rate: 语速调整（"+20%" 加速20%，"-10%" 减速10%）
        :param volume: 音量调整（"+0%" 正常）
        :param on_pause: 播放前暂停采集的回调（如 audio_capture.pause）
        :param on_resume: 播放后恢复采集的回调（如 audio_capture.resume）
        """
        self.voice = voice
        self.rate = rate
        self.volume = volume
        self._on_pause = on_pause
        self._on_resume = on_resume

        # 正在播放的标志（防止并发注入）
        self._playing = False
        self._playing_lock = threading.Lock()
        # 停止标志：shutdown 时置 True，play 检测后中止
        self._stop_requested = False

        # EdgeTTS 的 synthesize 需要在事件循环中运行，
        # 在专用的后台线程中维护一个事件循环
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._loop_thread: Optional[threading.Thread] = None
        self._loop_ready = threading.Event()
        self._start_loop()

        logger.debug(
            "TTSInjector 初始化: voice=%s, rate=%s, volume=%s",
            voice, rate, volume
        )

    # ------------------------------------------------------------------ #
    # 事件循环管理
    # ------------------------------------------------------------------ #
    def _start_loop(self) -> None:
        """启动后台事件循环线程"""
        def run():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            self._loop_ready.set()
            loop.run_forever()

        self._loop_thread = threading.Thread(target=run, name="EdgeTTSLoop", daemon=True)
        self._loop_thread.start()
        self._loop_ready.wait()

    def _run_async(self, coro) -> None:
        """在后台事件循环中运行协程（不等待结果）"""
        if self._loop is None:
            return
        asyncio.run_coroutine_threadsafe(coro, self._loop)

    def _run_async_wait(self, coro):
        """在后台事件循环中运行协程并等待结果（用于 synthesize）"""
        if self._loop is None:
            raise RuntimeError("事件循环未启动")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout=60)

    # ------------------------------------------------------------------ #
    # 核心接口：注入
    # ------------------------------------------------------------------ #
    def inject(self, text: str) -> bool:
        """合成并播放答案（阻塞，直到播放完成）

        流程：
            1. 暂停麦克风采集（避免自录）
            2. EdgeTTS 合成 MP3
            3. pydub 播放到系统默认扬声器
            4. 恢复麦克风采集

        :param text: 要注入的答案文本
        :return: 是否成功
        """
        if not text:
            logger.warning("inject 收到空文本，跳过")
            return False

        if not _SOUND_AVAILABLE:
            logger.error("pydub/sounddevice 不可用，无法播放")
            return False

        # 防止并发
        with self._playing_lock:
            if self._playing:
                logger.warning("正在播放中，跳过本次注入")
                return False
            self._playing = True

        try:
            # #region debug-point H2:inject-start
            inject_started = time.monotonic()
            _debug_report("H2", "tts_injector.py:inject", "tts inject started", {
                "text_length": len(text),
                "pause_callback": bool(self._on_pause),
            })
            # #endregion
            wav_path = self.prepare(text)
            if not wav_path:
                logger.error("TTS 合成失败")
                return False

            ok = self.play_prepared(wav_path)
            if not ok:
                logger.error("TTS 播放失败")
                return False

            logger.info("TTS 注入完成: %s", text[:50])
            # #region debug-point H2:inject-complete
            _debug_report("H2", "tts_injector.py:inject", "tts inject completed", {
                "elapsed_ms": round((time.monotonic() - inject_started) * 1000),
            })
            # #endregion
            return True

        except Exception as e:
            logger.error("inject 异常: %s", e, exc_info=True)
            return False
        finally:
            with self._playing_lock:
                self._playing = False

    def prepare(self, text: str) -> str:
        """预生成可直接播放的 WAV 文件。"""
        if not text:
            return ""
        if not _SOUND_AVAILABLE:
            logger.error("sounddevice/soundfile 不可用，无法准备音频")
            return ""
        return self.synthesize(text)

    def play_prepared(self, wav_path: str) -> bool:
        """播放已预生成的 WAV 文件，并在播放期间暂停音频采集。"""
        if not wav_path or not os.path.exists(wav_path):
            logger.error("播放文件不存在: %s", wav_path)
            return False
        paused = False
        try:
            if self._on_pause:
                try:
                    self._on_pause()
                    paused = True
                except Exception as e:
                    logger.warning("暂停采集回调异常: %s", e)
            return self.play(wav_path)
        finally:
            if paused and self._on_resume:
                try:
                    self._on_resume()
                except Exception as e:
                    logger.warning("恢复采集回调异常: %s", e)

    # ------------------------------------------------------------------ #
    # TTS 合成
    # ------------------------------------------------------------------ #
    def synthesize(self, text: str) -> str:
        """使用 EdgeTTS 将文本合成为 WAV 临时文件（不依赖 ffmpeg）

        :param text: 待合成文本
        :return: WAV 文件路径；失败返回空字符串
        """
        if not text:
            return ""

        import edge_tts

        tmp = tempfile.NamedTemporaryFile(
            suffix=".mp3", delete=False, prefix="tts_inject_"
        )
        mp3_path = tmp.name
        tmp.close()
        wav_path = mp3_path[:-4] + ".wav"

        try:
            communicate = edge_tts.Communicate(text, self.voice, rate=self.rate, volume=self.volume)
            asyncio.run(communicate.save(mp3_path))
            ffmpeg_path = _resolve_ffmpeg_path()
            if not os.path.exists(ffmpeg_path):
                raise RuntimeError(f"ffmpeg 不存在: {ffmpeg_path}")
            command = [
                ffmpeg_path,
                "-y",
                "-loglevel", "error",
                "-i", mp3_path,
                "-f", "wav",
                wav_path,
            ]
            result = subprocess.run(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                check=False,
                timeout=30,
            )
            if result.returncode != 0:
                error = result.stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"ffmpeg 转换失败({result.returncode}): {error}")

        except Exception as e:
            logger.error("EdgeTTS 合成失败: %s", e)
            self._safe_remove(mp3_path)
            self._safe_remove(wav_path)
            return ""
        finally:
            self._safe_remove(mp3_path)

        # 校验产物
        if not os.path.exists(wav_path) or os.path.getsize(wav_path) == 0:
            logger.error("合成产物无效: %s", wav_path)
            self._safe_remove(wav_path)
            return ""

        logger.info("TTS 合成成功: %s (%d bytes)", wav_path, os.path.getsize(wav_path))
        return wav_path

    # ------------------------------------------------------------------ #
    # 音频播放
    # ------------------------------------------------------------------ #
    def play(self, wav_path: str) -> bool:
        """播放 WAV 到系统默认扬声器

        :param wav_path: WAV 文件路径
        :return: 是否成功
        """
        if not wav_path or not os.path.exists(wav_path):
            logger.error("play 收到无效路径: %s", wav_path)
            return False
        # shutdown 后不再播放
        if self._stop_requested:
            logger.info("已请求停止，跳过播放")
            return False

        try:
            if _SOUND_AVAILABLE:
                # 使用 sounddevice 直接播放 WAV（绕过 pydub 和 ffmpeg）
                import soundfile as sf
                data, samplerate = sf.read(wav_path, dtype="float32")
                
                # 声道处理
                if data.ndim == 1:
                    channels = 1
                else:
                    channels = data.shape[1]
                
                import sounddevice as sd
                with sd.OutputStream(device=None, samplerate=samplerate, channels=channels, dtype="float32") as stream:
                    # 分块写入，便于中途停止
                    chunk_size = samplerate * channels  # 每秒一块
                    offset = 0
                    total = len(data)
                    while offset < total:
                        if self._stop_requested:
                            logger.info("播放被停止请求中断")
                            stream.stop()
                            break
                        end = min(offset + chunk_size, total)
                        chunk = data[offset:end]
                        if data.ndim > 1:
                            stream.write(chunk)
                        else:
                            stream.write(chunk.reshape(-1, 1))
                        offset = end
                    if not self._stop_requested:
                        stream.stop()
                
                logger.info("TTS 播放成功")
                return True
            else:
                logger.error("sounddevice 不可用，无法播放")
                return False
        except Exception as e:
            logger.error("播放 WAV 失败: %s", e)
            return False
        finally:
            self._safe_remove(wav_path)

    def convert_to_wav(self, audio_path: str) -> str:
        """将音频文件（mp3 等）转换为 WAV（用 ffmpeg 命令行，不依赖 pydub）。

        :return: WAV 文件路径；失败返回空字符串
        """
        if not audio_path or not os.path.exists(audio_path):
            logger.error("转换音频文件不存在: %s", audio_path)
            return ""
        if audio_path.lower().endswith(".wav"):
            return audio_path  # 已是 WAV，无需转换

        wav_path = tempfile.NamedTemporaryFile(
            suffix=".wav", delete=False, prefix="tts_audio_"
        ).name
        try:
            ffmpeg_path = _resolve_ffmpeg_path()
            if not os.path.exists(ffmpeg_path):
                logger.error("ffmpeg 不存在: %s", ffmpeg_path)
                return ""
            command = [
                ffmpeg_path, "-y", "-loglevel", "error",
                "-i", audio_path, "-f", "wav", wav_path,
            ]
            result = subprocess.run(
                command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                check=False, timeout=30,
            )
            if result.returncode != 0:
                error = result.stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"ffmpeg 转换失败({result.returncode}): {error}")
            logger.debug("音频转换成功: %s -> %s", audio_path, wav_path)
            return wav_path
        except Exception as e:
            logger.error("音频转换失败: %s: %s", audio_path, e)
            self._safe_remove(wav_path)
            return ""

    def play_audio_file(self, audio_path: str) -> bool:
        if not audio_path or not os.path.exists(audio_path):
            logger.error("音频文件不存在: %s", audio_path)
            return False
        if audio_path.lower().endswith(".wav"):
            return self.play_prepared(audio_path)
        if AudioSegment is None:
            logger.error("pydub 不可用，无法播放音频文件: %s", audio_path)
            return False
        wav_path = tempfile.NamedTemporaryFile(suffix=".wav", delete=False, prefix="tts_audio_").name
        try:
            AudioSegment.from_file(audio_path).export(wav_path, format="wav")
            return self.play_prepared(wav_path)
        except Exception:
            logger.exception("音频文件转换或播放失败: %s", audio_path)
            self._safe_remove(wav_path)
            return False

    def discard_prepared(self, wav_path: str) -> None:
        self._safe_remove(wav_path)

    # ------------------------------------------------------------------ #
    # 音量调整
    # ------------------------------------------------------------------ #
    @staticmethod
    def set_volume_to_max() -> bool:
        """将系统默认扬声器音量调到最大"""
        try:
            from pycaw.pycaw import AudioUtilities

            volume = AudioUtilities.GetSpeakers().EndpointVolume
            volume.SetMasterVolumeLevelScalar(1.0, None)
            logger.debug("系统默认扬声器音量已调到最大")
            return True
        except Exception as e:
            logger.warning("调整音量失败: %s", e)
            return False

    @staticmethod
    def get_volume() -> Optional[float]:
        """获取系统默认扬声器当前音量（0.0~1.0）"""
        try:
            from pycaw.pycaw import AudioUtilities

            return AudioUtilities.GetSpeakers().EndpointVolume.GetMasterVolumeLevelScalar()
        except Exception as e:
            logger.warning("获取音量失败: %s", e)
            return None

    # ------------------------------------------------------------------ #
    # 工具方法
    # ------------------------------------------------------------------ #
    @staticmethod
    def _safe_remove(path: str) -> None:
        """安全删除文件"""
        try:
            if path and os.path.exists(path):
                os.remove(path)
        except Exception as e:
            logger.warning("删除临时文件失败: %s -> %s", path, e)

    def shutdown(self) -> None:
        """关闭事件循环，释放资源，中断正在播放的音频"""
        self._stop_requested = True
        # 尝试中断 sounddevice 播放
        try:
            import sounddevice as sd
            sd.stop()
        except Exception:
            pass
        if self._loop:
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._loop_thread:
            self._loop_thread.join(timeout=3)
        self._loop = None


# -------------------------------------------------------------------------- #
# pydub 播放辅助（解决 sounddevice 在 Python 3.9 上的兼容问题）
# -------------------------------------------------------------------------- #
def _play_audio_segment(audio: "AudioSegment") -> None:
    """播放 AudioSegment（兼容处理）"""
    try:
        import sounddevice as sd
        import numpy as np

        # 转为 numpy 数组 (float32, [-1, 1])
        samples = np.array(audio.get_array_of_samples(), dtype=np.float32)
        if audio.channels == 2:
            # 双声道：reshape 为 (samples, channels)
            samples = samples.reshape((-1, 2))
        else:
            # 单声道：reshape 为 (samples, 1)
            samples = samples.reshape((-1, 1))
        # 归一化到 [-1, 1]
        max_val = np.iinfo(audio.sample_width * 8 and (1 << (audio.sample_width * 8 - 1))).max
        samples = samples / max_val

        sr = audio.frame_rate
        sd.play(samples, samplerate=sr, device=None, blocking=True)
    except Exception as e:
        logger.error("sounddevice 播放失败: %s，尝试 pydub 内置播放", e)
        try:
            audio.play()
        except Exception as e2:
            logger.error("pydub 内置播放也失败: %s", e2)
            raise


# -------------------------------------------------------------------------- #
# 兼容旧接口
# -------------------------------------------------------------------------- #
def _play_with_sounddevice(audio: "AudioSegment") -> None:
    """pydub 兼容：_play_with_sounddevice"""
    _play_audio_segment(audio)
