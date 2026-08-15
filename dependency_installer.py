# -*- coding: utf-8 -*-
"""依赖安装模块 (dependency_installer.py)

首次运行时自动检查并安装第三方依赖：
    1. Tesseract OCR 引擎（drivers/tesseract-ocr-w64-setup-*.exe）

检测逻辑：
    - Tesseract：检查默认安装路径 tesseract.exe 是否存在，或是否在 PATH 中

安装方式：
    - 静默安装（/S 参数），安装驱动需要管理员权限（安装包会触发 UAC 提示）
"""

import glob
import logging
import os
import shutil
import subprocess
import time
import urllib.request

logger = logging.getLogger(__name__)

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_DRIVERS_DIR = os.path.join(_BASE_DIR, "drivers")

# Tesseract 默认安装路径（UB-Mannheim 安装包默认目录）
_DEFAULT_TESSERACT_EXE = r"C:\Program Files\Tesseract-OCR\tesseract.exe"

# 应用目录下的 tessdata 目录（用户可写，无需管理员权限）
# tesseract 安装目录的 tessdata 需要管理员权限，故语言包放在此处
_APP_TESSDATA_DIR = os.path.join(_BASE_DIR, "tessdata")

# 需要的语言包及其下载地址（多源回退，按优先级排序）
# 使用 tessdata_fast（体积小、速度快），适合实时 OCR
# 镜像源优先级：jsDelivr CDN > 清华 TUNA > Gitee > GitHub
_TESSDATA_LANG_URLS = {
    "chi_sim.traineddata": [
        "https://cdn.jsdelivr.net/gh/tesseract-ocr/tessdata_fast@main/chi_sim.traineddata",
        "https://mirrors.tuna.tsinghua.edu.cn/github/tesseract-ocr/tessdata_fast/raw/main/chi_sim.traineddata",
        "https://gitee.com/mirrors/tessdata/raw/main/chi_sim.traineddata",
        "https://github.com/tesseract-ocr/tessdata_fast/raw/main/chi_sim.traineddata",
    ],
    "eng.traineddata": [
        "https://cdn.jsdelivr.net/gh/tesseract-ocr/tessdata_fast@main/eng.traineddata",
        "https://mirrors.tuna.tsinghua.edu.cn/github/tesseract-ocr/tessdata_fast/raw/main/eng.traineddata",
        "https://gitee.com/mirrors/tessdata/raw/main/eng.traineddata",
        "https://github.com/tesseract-ocr/tessdata_fast/raw/main/eng.traineddata",
    ],
}


def _download_with_retry(urls: list, dest: str,
                         on_progress=None,
                         max_retries: int = 3,
                         timeout: int = 30) -> tuple:
    """多源回退下载：按 URL 顺序尝试，每个 URL 重试 max_retries 次。

    Args:
        urls: 候选 URL 列表（按优先级排序）
        dest: 目标文件路径
        on_progress: 进度回调 (message: str) -> None
        max_retries: 每个 URL 的重试次数
        timeout: 单次请求超时（秒）

    Returns:
        (success: bool, last_error: Exception or None)
    """
    last_error = None
    for url in urls:
        for attempt in range(1, max_retries + 1):
            try:
                if on_progress:
                    on_progress(f"尝试 {url} (第 {attempt}/{max_retries} 次)")
                req = urllib.request.Request(
                    url, headers={"User-Agent": "Auto_ETS/1.0"}
                )
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = resp.read()
                if len(data) < 1024:
                    raise IOError(f"下载文件过小 ({len(data)} 字节)")
                # 用临时文件写入，成功后原子重命名
                tmp = dest + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(data)
                os.replace(tmp, dest)
                return True, None
            except Exception as e:
                last_error = e
                logger.warning("下载失败 %s 第 %d 次: %s", url, attempt, e)
                # 清理临时文件
                tmp = dest + ".tmp"
                if os.path.isfile(tmp):
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                # 短暂等待后重试（仅同 URL 内重试）
                if attempt < max_retries:
                    time.sleep(1.0 * attempt)  # 退避：1s, 2s
        # 当前 URL 所有重试失败，尝试下一个 URL
    return False, last_error


def _find_installer(pattern: str) -> str:
    """在 drivers 目录下用通配符查找安装包，返回第一个匹配的完整路径。"""
    matches = glob.glob(os.path.join(_DRIVERS_DIR, pattern))
    return matches[0] if matches else ""


def is_tesseract_installed() -> bool:
    """检查 Tesseract OCR 是否已安装。

    检查默认安装路径与 PATH 中的 tesseract。
    """
    if os.path.isfile(_DEFAULT_TESSERACT_EXE):
        return True
    if shutil.which("tesseract"):
        return True
    return False


def is_tessdata_langs_installed() -> bool:
    """检查应用目录 tessdata/ 下是否已有所需语言包。

    检查 chi_sim.traineddata 和 eng.traineddata 是否都存在且非空。
    """
    if not os.path.isdir(_APP_TESSDATA_DIR):
        return False
    for fname in _TESSDATA_LANG_URLS:
        path = os.path.join(_APP_TESSDATA_DIR, fname)
        if not os.path.isfile(path) or os.path.getsize(path) < 1024:
            return False
    return True


def ensure_tessdata_langs(on_progress=None) -> bool:
    """下载缺失的 tesseract 语言包到应用目录 tessdata/。

    使用多源回退下载（jsDelivr CDN → 清华 TUNA → Gitee → GitHub），
    每个源重试 3 次，避免单一网络故障导致下载失败。

    Args:
        on_progress: 可选回调 (message: str) -> None

    Returns:
        是否全部语言包就绪
    """
    def report(msg: str) -> None:
        logger.debug(msg)
        if on_progress:
            try:
                on_progress(msg)
            except Exception:
                pass

    if is_tessdata_langs_installed():
        report("Tesseract 语言包已就绪，跳过下载")
        return True

    os.makedirs(_APP_TESSDATA_DIR, exist_ok=True)

    all_ok = True
    for fname, urls in _TESSDATA_LANG_URLS.items():
        dest = os.path.join(_APP_TESSDATA_DIR, fname)
        if os.path.isfile(dest) and os.path.getsize(dest) >= 1024:
            report(f"{fname} 已存在，跳过")
            continue
        report(f"正在下载语言包 {fname} ...")
        ok, err = _download_with_retry(
            urls, dest, on_progress=report, max_retries=3, timeout=30
        )
        if ok:
            report(f"{fname} 下载完成")
        else:
            report(f"{fname} 下载失败: {err}")
            all_ok = False

    return all_ok and is_tessdata_langs_installed()


def needs_install() -> bool:
    """是否需要安装 Tesseract 或语言包。"""
    return ((not is_tesseract_installed())
            or (not is_tessdata_langs_installed()))


def install_tesseract() -> bool:
    """静默安装 Tesseract OCR 引擎。

    运行 drivers/tesseract-ocr-w64-setup-*.exe /S。

    Returns:
        是否安装成功
    """
    installer = _find_installer("tesseract-ocr-w64-setup-*.exe")
    if not installer or not os.path.isfile(installer):
        logger.error("未找到 Tesseract 安装包")
        return False

    logger.debug("开始静默安装 Tesseract: %s", installer)
    try:
        result = subprocess.run(
            [installer, "/S"],
            capture_output=True,
            timeout=300,
        )
        success = result.returncode == 0
        if not success:
            logger.error(
                "Tesseract 安装返回码 %d, stderr: %s",
                result.returncode,
                result.stderr.decode("utf-8", errors="ignore"),
            )
        return success
    except subprocess.TimeoutExpired:
        logger.error("Tesseract 安装超时")
        return False
    except Exception as e:
        logger.error("Tesseract 安装异常: %s", e)
        return False


def ensure_dependencies(on_progress=None) -> dict:
    """检查并安装缺失的依赖。

    Args:
        on_progress: 可选回调 (message: str) -> None，用于报告进度

    Returns:
        dict: {
            "tesseract": {"already": bool, "success": bool},
            "tessdata_langs": {"already": bool, "success": bool},
        }
    """
    result = {
        "tesseract": {"already": False, "success": False},
        "tessdata_langs": {"already": False, "success": False},
    }

    def report(msg: str) -> None:
        logger.debug(msg)
        if on_progress:
            try:
                on_progress(msg)
            except Exception:
                pass

    # Tesseract
    report("正在检查 Tesseract OCR 引擎...")
    if is_tesseract_installed():
        report("Tesseract 已安装，跳过")
        result["tesseract"]["already"] = True
        result["tesseract"]["success"] = True
    else:
        report("正在安装 Tesseract OCR 引擎（请同意 UAC 提示）...")
        ok = install_tesseract()
        report("Tesseract 安装" + ("成功" if ok else "失败"))
        result["tesseract"]["already"] = False
        result["tesseract"]["success"] = ok

    # Tesseract 语言包（chi_sim + eng）
    report("正在检查 Tesseract 语言包...")
    if is_tessdata_langs_installed():
        report("Tesseract 语言包已就绪，跳过")
        result["tessdata_langs"]["already"] = True
        result["tessdata_langs"]["success"] = True
    else:
        report("正在下载 Tesseract 语言包（chi_sim + eng）...")
        ok = ensure_tessdata_langs(on_progress=on_progress)
        report("Tesseract 语言包" + ("下载完成" if ok else "下载失败"))
        result["tessdata_langs"]["already"] = False
        result["tessdata_langs"]["success"] = ok

    return result


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    print("Tesseract 已安装:", is_tesseract_installed())
    print("需要安装:", needs_install())
    r = ensure_dependencies(on_progress=print)
    print("安装结果:", r)
