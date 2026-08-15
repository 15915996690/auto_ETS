# -*- coding: utf-8 -*-
"""patch_pydub.py - 最早加载的补丁模块

必须在所有其他模块导入 pydub 之前执行此补丁。
用于配置 pydub 使用 imageio-ffmpeg 并抑制 ffmpeg 检测警告。
"""

import os
import warnings

# 确保 imageio-ffmpeg 的 ffmpeg 可用
try:
    import imageio_ffmpeg
    os.environ["FFMPEG_BINARY"] = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:
    pass

# 抑制 pydub 的 ffmpeg 检测警告
# (imageio-ffmpeg 的文件是 ffmpeg-win64-v4.2.2.exe，pydub 的 which() 找不到)
warnings.filterwarnings(
    "ignore",
    message="Couldn't find ffmpeg or avconv",
    category=RuntimeWarning,
    module="pydub"
)
