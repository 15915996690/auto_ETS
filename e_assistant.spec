# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller spec 文件 - E听说小助手 (Auto_ETS)
===============================================
打包说明：
    pyinstaller e_assistant.spec
输出位置：
   - dist/e_assistant/              (onedir 模式，便于 NSIS 进一步打包)

datas 说明：
    - assets/*  -> assets    图标等资源
    - drivers/* -> drivers   Tesseract 等运行时依赖安装包
    - runtime/* -> runtime   运行时目录（含 .gitkeep 占位）

hiddenimports 说明：
    包含动态导入 / 延迟加载的库，避免打包后 ImportError。
"""

from PyInstaller.utils.hooks import collect_data_files

# 加密块（PyInstaller 5.x 起已弃用 cipher 参数，但保留变量兼容旧版）
block_cipher = None

# ---------------------------------------------------------------------
# Analysis 阶段：分析入口脚本及其依赖
# ---------------------------------------------------------------------
a = Analysis(
    ['main.py'],
    pathex=[],                # 额外的 Python 搜索路径（此处使用默认 sys.path）
    binaries=[],              # 额外的二进制文件（如 dll），通过 hooks 自动收集
    datas=[
        # (源, 目标目录) - 相对 spec 文件所在目录
        ('assets/*', 'assets'),
        ('drivers/tesseract-ocr-w64-setup-5.4.0.20240606.exe', 'drivers'),
        ('runtime', 'runtime'),
        ('tessdata/*', 'tessdata'),
        *collect_data_files('imageio_ffmpeg'),
    ],
    hiddenimports=[
        # ----- 音频相关 -----
        'sounddevice',        # 音频采集
        'soundfile',          # 音频文件读写（sounddevice 依赖）
        'soundcard',          # WASAPI loopback 采集
        'websocket',          # 讯飞 WebSocket 客户端
        'edge_tts',           # Edge TTS 合成
        'imageio_ffmpeg',     # 内置 ffmpeg
        'pydub',               # 音频格式转换和播放
        # ----- OCR 相关 -----
        'pytesseract',        # Tesseract Python 封装
        # ----- 语音识别 -----
        # ----- Windows UI 自动化 -----
        'uiautomation',       # Windows UIAutomation 接口
        'comtypes',           # COM 接口（uiautomation 依赖）
        # ----- Windows 音频会话 -----
        'pycaw.pycaw',        # Windows 音频会话控制
        # ----- 图像处理 -----
        'PIL',                # Pillow
        # ----- 编码（中文环境必备）-----
        'encodings',
        'encodings.gbk',
        'encodings.utf_8',
        'encodings.ascii',
        'encodings.mbcs',     # Windows MBCS 编码
    ],
    hookspath=[],             # 自定义 hook 路径
    hooksconfig={},           # hook 配置
    runtime_hooks=[],         # 运行时 hook
    excludes=[
        'pkg_resources',
        'setuptools',
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

# ---------------------------------------------------------------------
# PYZ 阶段：将 Python 模块打包为 PYZ 归档
# ---------------------------------------------------------------------
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

# ---------------------------------------------------------------------
# EXE 阶段：生成主可执行文件（onedir 模式 - exclude_binaries=True）
# ---------------------------------------------------------------------
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,    # onedir 模式：二进制文件由 COLLECT 收集到目录
    name='e_assistant',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,                 # 使用 UPX 压缩（如已安装）
    console=False,            # GUI 程序无控制台窗口
    icon='assets/icon.ico',
)

# ---------------------------------------------------------------------
# COLLECT 阶段：收集所有依赖到 dist/e_assistant/ 目录
# ---------------------------------------------------------------------
coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],           # 排除 UPX 压缩的文件（如某些 dll）
    name='e_assistant',
)
