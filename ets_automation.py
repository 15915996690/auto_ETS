import difflib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

# 题号正则：第X小题 / 第X题
TRIGGER_QUESTION_PATTERN = re.compile(
    r"第\s*[0-9一二三四五六七八九十百千万]+\s*小?题"
)

# 中文数字映射
_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _parse_question_number(text: str) -> int:
    """从屏幕文本中解析当前题号（1-based），找不到返回 0"""
    m = TRIGGER_QUESTION_PATTERN.search(text)
    if not m:
        return 0
    raw = m.group()
    # 提取数字部分
    digits = re.findall(r"\d+", raw)
    if digits:
        return int(digits[0])
    # 中文数字
    cn = raw.replace("第", "").replace("小", "").replace("题", "").strip()
    if cn in _CN_NUM:
        return _CN_NUM[cn]
    # 十一到九十九
    if "十" in cn:
        parts = cn.split("十")
        tens = _CN_NUM.get(parts[0], 1) if parts[0] else 1
        ones = _CN_NUM.get(parts[1], 0) if len(parts) > 1 and parts[1] else 0
        return tens * 10 + ones
    return 0


class ETSAutomationError(Exception):
    pass


def setup_ets_logging() -> None:
    root = Path(os.environ.get("APPDATA", os.path.expanduser("~"))) / "ETS" / "logs"
    root.mkdir(parents=True, exist_ok=True)
    path = root / (datetime.now().strftime("%Y-%m-%d") + ".log")
    if not any(getattr(handler, "baseFilename", "") == str(path) for handler in logger.handlers):
        handler = logging.FileHandler(str(path), encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)


# 屏幕噪声关键词（UI 元素、状态提示等，非题目内容）
_SCREEN_NOISE_KEYWORDS = [
    "开始录音", "准备朗读", "准备回答", "提示音", "提交时间",
    "E听说", "小助手",
]


def extract_core_text(text: str) -> str:
    """从屏幕文本中移除噪声关键词和题号，保留核心题目内容。

    避免窗口标题、状态提示、按钮等无关内容拉低与练习材料的匹配度。
    """
    for kw in _SCREEN_NOISE_KEYWORDS:
        text = text.replace(kw, "")
    # 移除题号（第X小题 / 第X题）
    text = re.sub(TRIGGER_QUESTION_PATTERN, "", text)
    # 合并多余空白
    text = re.sub(r"\s+", " ", text).strip()
    return text


def clean_text(text: str) -> str:
    """清洗文本：删除 XML/HTML 标签，合并多余空白"""
    value = re.sub(r"<[^>]+>", "", str(text or ""))
    value = re.sub(r"\s+", " ", value).strip()
    return value


def normalize_match_text(text: str) -> str:
    """统一大小写、标点和空白，降低 OCR 标点差异对英文匹配的影响。"""
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", text.lower())


def load_json(path: Path) -> Dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8-sig") as stream:
            value = json.load(stream)
        if not isinstance(value, dict):
            raise ETSAutomationError("JSON 顶层结构不是对象: %s" % path)
        return value
    except FileNotFoundError:
        logger.error("文件不存在: %s", path)
        raise
    except PermissionError:
        logger.error("没有权限读取文件: %s", path)
        raise
    except json.JSONDecodeError:
        logger.error("JSON 格式错误: %s", path)
        raise
    except OSError:
        logger.exception("读取文件失败: %s", path)
        raise


def preprocess_ets(appdata: Optional[str] = None) -> Tuple[List[str], Dict[str, Any]]:
    root = Path(appdata or os.environ.get("APPDATA", os.path.expanduser("~"))) / "ETS"
    folders: List[str] = []
    values: Dict[str, Any] = {}
    if not root.is_dir():
        raise ETSAutomationError("ETS 目录不存在: %s" % root)
    numeric_roots = sorted(
        (path for path in root.iterdir() if path.is_dir() and path.name.isdigit()),
        key=lambda item: int(item.name),
    )
    candidates: List[Path] = []
    for path in numeric_roots:
        if (path / "content.json").is_file():
            candidates.append(path)
            continue
        candidates.extend(
            sorted(
                (child for child in path.iterdir() if child.is_dir() and (child / "content.json").is_file()),
                key=lambda item: item.name,
            )
        )
    for path in candidates:
        folders.append(str(path))
        content_path = path / "content.json"
        try:
            data = load_json(content_path)
            values[str(path)] = data["info"]["value"]
        except (FileNotFoundError, PermissionError, json.JSONDecodeError, KeyError, TypeError):
            logger.exception("跳过 value 读取失败的目录: %s", path)
    return folders, values


def _shortest(values: Sequence[Any]) -> str:
    texts = []
    for value in values:
        if isinstance(value, dict):
            value = value.get("value", "")
        if value is not None and str(value).strip():
            texts.append(str(value).strip())
    return min(texts, key=len) if texts else ""


def _get_std_answer(data: Dict[str, Any]) -> List[Any]:
    """获取 std 答案，支持 data["std"] 和 data["info"]["std"] 两种位置"""
    std = data.get("std", [])
    if not std:
        std = data.get("info", {}).get("std", [])
    if isinstance(std, list):
        return std
    return [std] if std else []


def _question_answers(data: Dict[str, Any]) -> List[str]:
    questions = data.get("info", {}).get("question", [])
    if isinstance(questions, dict):
        questions = list(questions.values())
    result = []
    for question in questions if isinstance(questions, list) else []:
        std = question.get("std", []) if isinstance(question, dict) else []
        answer = _shortest(std if isinstance(std, list) else [std])
        if answer:
            result.append(answer)
    return result


def build_answer(path: str, stage: int) -> str:
    data = load_json(Path(path) / "content.json")
    if stage == 3:
        std = _get_std_answer(data)
        return clean_text(_shortest(std if isinstance(std, list) else [std]))
    return clean_text("。".join(_question_answers(data)))


class ETSAutomation:
    def __init__(self, tts: Any, appdata: Optional[str] = None, timeout: float = 60.0, on_status: Optional[Callable[[str], None]] = None):
        self.tts = tts
        self.appdata = appdata
        self.timeout = timeout
        self.on_status = on_status
        self.folders: List[str] = []
        self.values: Dict[str, Any] = {}
        self._condition = threading.Condition()
        self._screen = ""
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._answer_count = 0
        # 缓存已匹配的练习 ID，避免后续装填重复匹配屏幕文本
        self._matched_exercise_id: str = ""
        self._matched_folder: str = ""
        # 当前小题序号（0-based），回答问题阶段逐题递增
        self._question_index: int = 0
        # 当前正在答题的文件夹
        self._current_question_folder: str = ""
        # 已答完所有小题的文件夹集合
        self._exhausted_folders: set = set()

    def start(self, run_thread: bool = False) -> bool:
        """初始化 ETS 数据

        Args:
            run_thread: True 时启动四阶段自动流程线程（旧行为）；
                        False 时仅加载数据，不启动流程线程（手动装填使用）。
        """
        setup_ets_logging()
        self.folders, self.values = preprocess_ets(self.appdata)
        if len(self.folders) < 7:
            raise ETSAutomationError("ETS 可用内容目录少于 7 个")
        for index in (0, 1, 2, 3, 5, 6):
            if not Path(self.folders[index], "content.json").is_file():
                raise ETSAutomationError("缺少必需文件: %s" % Path(self.folders[index], "content.json"))
        answer_count = 0
        for folder in self.folders:
            try:
                data = load_json(Path(folder) / "content.json")
                answer_count += len(_question_answers(data))
            except (FileNotFoundError, PermissionError, json.JSONDecodeError, KeyError, TypeError):
                logger.exception("统计答案数量失败: %s", folder)
        self._answer_count = answer_count
        # 重置缓存，每次 start 重新匹配
        self._matched_exercise_id = ""
        self._matched_folder = ""
        if run_thread:
            self._running = True
            self._thread = threading.Thread(target=self._run, name="ETSAutomationThread", daemon=True)
            self._thread.start()
        return True

    def stop(self) -> None:
        self._running = False
        with self._condition:
            self._condition.notify_all()

    @property
    def answer_count(self) -> int:
        return self._answer_count

    def get_exercise_catalog(self) -> str:
        rows = []
        for folder in self.folders:
            try:
                data = load_json(Path(folder) / "content.json")
                value = data.get("info", {}).get("value", "")
                exercise_id = Path(folder).parent.name
                rows.append("exercise_id=%s\nmaterial=%s" % (exercise_id, clean_text(value)))
            except (FileNotFoundError, PermissionError, json.JSONDecodeError, KeyError, TypeError):
                logger.exception("生成练习目录失败: %s", folder)
        return "\n\n".join(rows)

    def feed_screen(self, text: str) -> Optional[str]:
        with self._condition:
            self._screen = text or ""
            self._condition.notify_all()
        return None

    # ------------------------------------------------------------------ #
    # 本地文本匹配（替代 AI 识别练习 ID）
    # ------------------------------------------------------------------ #

    # 中文数字映射
    _CN_NUM = {
        "零": 0, "一": 1, "二": 2, "三": 3, "四": 4,
        "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
    }

    @classmethod
    def _extract_question_index(cls, text: str) -> Optional[int]:
        """从屏幕文本中提取题号（0起始）

        支持格式：第1小题 / 第一小题 / 第1题 / 第一题
        返回 0-indexed 题号；未找到返回 None。
        """
        m = re.search(r"第\s*(\d+|[一二三四五六七八九十])\s*(?:小)?题", text)
        if not m:
            return None
        raw = m.group(1)
        if raw.isdigit():
            return int(raw) - 1
        return cls._CN_NUM.get(raw, None)

    def find_exercise_by_screen_text(
        self, screen_text: str
    ) -> Optional[Tuple[str, str, float]]:
        """根据屏幕文本本地匹配练习 ID

        优化匹配逻辑：
        1. 提取屏幕核心文本（移除窗口标题/状态提示/题号等噪声）
        2. 优先判断材料是否完整出现在屏幕中，再按片段覆盖率匹配
        3. 覆盖率匹配：材料在屏幕核心文本中的匹配比例（不受噪声稀释）

        Returns:
            (folder_path, exercise_id, score) 元组；无匹配返回 None。
        """
        if not screen_text or not self.folders:
            return None

        cleaned_screen = clean_text(screen_text)
        if len(cleaned_screen) < 5:
            return None

        # 提取核心题目内容，过滤窗口标题/状态提示/题号等噪声
        core_screen = extract_core_text(cleaned_screen)
        if len(core_screen) < 5:
            core_screen = cleaned_screen  # 过滤后太短，退回原文

        best_folder = None
        best_eid = ""
        best_score = 0.0

        for folder in self.folders:
            try:
                data = load_json(Path(folder) / "content.json")
                material = clean_text(data.get("info", {}).get("value", ""))
            except (FileNotFoundError, PermissionError, json.JSONDecodeError, KeyError, TypeError):
                continue

            if not material:
                continue

            exercise_id = Path(folder).parent.name

            # 按句子分别计算覆盖率，不要求屏幕中的材料保持原始段落顺序。
            # OCR 可能把两段材料交错显示，整篇 SequenceMatcher 会因此误判。
            normalized_screen = normalize_match_text(core_screen)
            normalized_material = normalize_match_text(material)
            if normalized_material and normalized_material in normalized_screen:
                score = 1.0
                if score > best_score:
                    best_score = score
                    best_folder = folder
                    best_eid = exercise_id
                continue

            material_sentences = [
                part.strip()
                for part in re.split(r"(?<=[.!?])\s+", material)
                if len(part.strip()) >= 12
            ]
            if not material_sentences:
                material_sentences = [material]

            matched_length = 0
            total_length = 0
            for sentence in material_sentences:
                normalized_sentence = normalize_match_text(sentence)
                if not normalized_sentence:
                    continue
                total_length += len(normalized_sentence)
                if normalized_sentence in normalized_screen:
                    matched_length += len(normalized_sentence)
                    continue

                # 将句子拆成短片段。中间缺字时，只扣除缺失片段的分数。
                fragment_size = 12
                fragments = [
                    normalized_sentence[start:start + fragment_size]
                    for start in range(0, len(normalized_sentence), fragment_size)
                ]
                for fragment in fragments:
                    if not fragment:
                        continue
                    if fragment in normalized_screen:
                        matched_length += len(fragment)
                        continue

                    # OCR 少量错字时，对当前片段进行局部模糊匹配。
                    best_local = 0.0
                    window_size = len(fragment)
                    step = max(1, window_size // 3)
                    for start in range(
                        0, max(1, len(normalized_screen) - window_size + 1), step
                    ):
                        window = normalized_screen[start:start + window_size]
                        local_score = difflib.SequenceMatcher(
                            None, fragment, window, autojunk=False
                        ).ratio()
                        best_local = max(best_local, local_score)
                    # 短片段的模糊命中必须达到较高相似度，避免 UI 文本误命中。
                    if best_local >= 0.75:
                        matched_length += round(len(fragment) * best_local)

            # 以材料片段命中覆盖率作为主分，不受屏幕中其他 UI 文本影响。
            score = matched_length / total_length if total_length else 0

            if score > best_score:
                best_score = score
                best_folder = folder
                best_eid = exercise_id

        # 阈值：相似度 >= 0.7 才认为匹配
        if best_score >= 0.7 and best_folder:
            # 缓存匹配结果，后续装填直接用
            self._matched_exercise_id = best_eid
            self._matched_folder = best_folder
            logger.info(
                "本地匹配练习: id=%s, score=%.3f,",
                best_eid, best_score,
            )
            logger.info("question_folder=%s,", best_folder)
            logger.info("test_folder=%s,", os.path.dirname(best_folder))
            logger.info("core_len=%d,", len(core_screen))

            return (best_folder, best_eid, best_score)

        logger.warning(
            "本地匹配练习失败: best_score=%.3f (低于阈值0.7), core_len=%d",
            best_score, len(core_screen),
        )
        logger.warning("core_screen=%s,", core_screen)
        return None

    def get_material_mp3(self, folder: str) -> Optional[str]:
        """返回 folder/material/content.mp3，文件存在则返回路径，否则 None"""
        mp3 = Path(folder) / "material" / "content.mp3"
        if mp3.is_file():
            return str(mp3)
        return None

    def get_material_preview(self, folder: str, max_len: int = 50) -> str:
        """返回练习材料 info.value 的文本预览（用于日志展示）"""
        try:
            data = load_json(Path(folder) / "content.json")
            value = data.get("info", {}).get("value", "")
            return clean_text(value)[:max_len]
        except Exception:
            return ""

    def get_answer_payload(
        self, screen_text: str
    ) -> Optional[Tuple[Optional[str], Optional[str]]]:
        """根据屏幕文本获取答案文本 + 现成 mp3 路径

        根据屏幕当前阶段返回不同类型答案：
        - "第x小题" / "准备回答" → 回答问题阶段，返回 question/std 答案
        - "准备朗读" → 模仿朗读阶段，返回 content.mp3 + value 文本
        - 已缓存练习 ID 时直接用缓存查找

        Returns:
            (answer_text, mp3_path) 元组或 None
        """
        # 优先用缓存的练习 ID 直接查找
        if self._matched_folder:
            payload = self._get_answer_payload_for_folder(
                self._matched_folder, screen_text
            )
            if payload is not None:
                return payload

        # 缓存未命中或失效，重新匹配
        matched = self.find_exercise_by_screen_text(screen_text)
        if not matched:
            return None

        folder, exercise_id, score = matched
        # 新练习，重置小题状态
        if folder != self._matched_folder:
            self._question_index = 0
            self._current_question_folder = ""
            self._exhausted_folders = set()
        return self._get_answer_payload_for_folder(folder, screen_text)

    def _get_answer_payload_for_folder(
        self, folder: str, screen_text: str = ""
    ) -> Optional[Tuple[Optional[str], Optional[str]]]:
        """根据已知 folder 获取答案文本 + 现成 mp3 路径

        根据 screen_text 中的阶段标志决定返回哪种答案：
        - "第x小题" 或 "准备回答" → 回答问题/信息转述答案
        - "准备朗读" 或无阶段标志 → 模仿朗读优先 mp3
        """
        try:
            data = load_json(Path(folder) / "content.json")
        except (FileNotFoundError, PermissionError, json.JSONDecodeError):
            logger.exception("读取练习数据失败: %s", folder)
            return None

        exercise_id = Path(folder).parent.name

        # 判断当前阶段
        # 一旦开始答题（_current_question_folder 已设置），即使屏幕文本暂时没有
        # "第x小题"/"准备回答"，也继续走答题分支，避免误回退到模仿朗读。
        is_question_stage = bool(
            TRIGGER_QUESTION_PATTERN.search(screen_text)
            or "准备回答" in screen_text
            or self._current_question_folder
        )
        is_read_aloud_stage = "准备朗读" in screen_text

        # 回答问题阶段：优先返回 question/std 答案，不返回模仿朗读材料
        if is_question_stage:
            # 信息转述：std 答案（只答一次）
            if folder not in self._exhausted_folders:
                std_answer = _get_std_answer(data)
                if isinstance(std_answer, list) and std_answer:
                    text = clean_text(_shortest(std_answer))
                    if text:
                        logger.info("回答问题阶段-获取信息转述答案: %s", text[:80])
                        self._exhausted_folders.add(folder)
                        return (text, None)

            # 多题题型：info["question"] 非空，逐题返回
            answers = _question_answers(data)
            if answers and folder not in self._exhausted_folders:
                # 切换到新文件夹时重置题号
                if folder != self._current_question_folder:
                    self._current_question_folder = folder
                    self._question_index = 0

                # 按程序固定顺序递增取答案，不依赖 OCR 题号。
                idx = self._question_index
                self._question_index += 1

                if idx < len(answers):
                    text = clean_text(answers[idx])
                    logger.info(
                        "回答问题阶段-返回第%d/%d题答案: %s",
                        idx + 1, len(answers), text[:80] if text else "(空)"
                    )
                    if text:
                        return (text, None)
                    # 答案文本为空，跳过继续找下一个

                # 当前文件夹题目已答完
                logger.info("文件夹 %s 的 %d 题已答完，转向兄弟文件夹", folder, len(answers))
                self._exhausted_folders.add(folder)

            # 当前文件夹已答完或无答案，搜索兄弟文件夹
            sibling_payload = self._find_question_answer_in_siblings(folder, screen_text)
            if sibling_payload is not None:
                return sibling_payload

            logger.warning("回答问题阶段-未找到问题答案，练习 %s", exercise_id)
            return None

        # 模仿朗读、信息转述阶段（或无阶段标志时默认行为）
        # 1) 信息转述：顶层 data["std"] 非空（无阶段标志时的默认行为）
        if not is_read_aloud_stage and not is_question_stage:
            std_answer = _get_std_answer(data)
            if isinstance(std_answer, list) and std_answer:
                text = clean_text(_shortest(std_answer))
                if text:
                    logger.info("获取信息转述答案: %s", text[:80])
                    return (text, None)

            answers = _question_answers(data)
            if answers:
                text = clean_text("。".join(answers))
                if text:
                    return (text, None)

        # 2) 模仿朗读：先取现成 content.mp3，找不到降级为 value 文本 TTS
        value = data.get("info", {}).get("value", "")
        text = clean_text(value) if isinstance(value, str) and value.strip() else ""
        mp3_path = self.get_material_mp3(folder)
        if mp3_path:
            logger.debug("获取模仿朗读现成 MP3: %s", mp3_path)
            return (text if text else None, mp3_path)
        if text:
            logger.debug("模仿朗读无现成 MP3，降级 TTS: %s", text[:80])
            return (text, None)

        logger.warning("练习 %s 无可用答案（无 std/question/value）", exercise_id)
        return None

    def _find_question_answer_in_siblings(
        self, folder: str, screen_text: str = ""
    ) -> Optional[Tuple[Optional[str], Optional[str]]]:
        """在同练习目录下搜索兄弟文件夹，找含 question/std 答案的文件夹

        ETS 练习结构：同一个练习目录（如 142555）下有多个 content 文件夹，
        模仿朗读和回答问题可能分别在不同 content 文件夹中。
        """
        parent = Path(folder).parent
        if not parent.is_dir():
            return None

        # 遍历同目录下的其他 content 文件夹
        for sibling in sorted(parent.iterdir()):
            if not sibling.is_dir() or str(sibling) == folder:
                continue
            sibling_str = str(sibling)
            # 跳过已答完的文件夹
            if sibling_str in self._exhausted_folders:
                continue
            content_json = sibling / "content.json"
            if not content_json.is_file():
                continue
            try:
                data = load_json(content_json)
            except (FileNotFoundError, PermissionError, json.JSONDecodeError):
                continue

            # 检查是否有 std 答案（信息转述，只答一次）
            std_answer = _get_std_answer(data)
            if isinstance(std_answer, list) and std_answer:
                text = clean_text(_shortest(std_answer))
                if text:
                    logger.info("兄弟文件夹找到信息转述答案: %s", sibling)
                    # 信息转述只答一次，标记为已答完
                    self._exhausted_folders.add(sibling_str)
                    return (text, None)

            # 检查是否有 question 答案，逐题返回
            answers = _question_answers(data)
            if answers:
                # 切换到新文件夹时重置题号
                if sibling_str != self._current_question_folder:
                    self._current_question_folder = sibling_str
                    self._question_index = 0

                # 按程序固定顺序递增取答案，不依赖 OCR 题号。
                idx = self._question_index
                self._question_index += 1

                if idx < len(answers):
                    text = clean_text(answers[idx])
                    logger.info(
                        "兄弟文件夹找到第%d/%d题答案: %s",
                        idx + 1, len(answers), sibling
                    )
                    if text:
                        return (text, None)
                    # 答案文本为空，跳过继续找下一个
                    continue

                # 该兄弟文件夹也答完了
                logger.info("兄弟文件夹 %s 的 %d 题也已答完", sibling, len(answers))
                self._exhausted_folders.add(sibling_str)
                continue

        return None

    def get_answer_for_screen(self, screen_text: str) -> Optional[str]:
        """兼容接口：只返回答案文本，忽略现成 mp3（已由 get_answer_payload 替代）"""
        result = self.get_answer_payload(screen_text)
        return result[0] if result else None

    def _wait(self, keyword: str, occurrence: int = 1) -> bool:
        deadline = time.monotonic() + self.timeout
        seen = 0
        with self._condition:
            previous = self._screen
        while self._running and time.monotonic() < deadline:
            with self._condition:
                self._condition.wait(timeout=0.5)
                current = self._screen
            if keyword in current and keyword not in previous:
                seen += 1
                if seen >= occurrence:
                    return True
            previous = current
        logger.warning("等待屏幕状态超时: %s", keyword)
        return False

    def _play_material(self, path: str) -> None:
        """播放第一阶段固定背景音频"""
        audio = Path(path) / "material" / "content.mp3"
        if audio.is_file():
            self._log("开始播放练习材料：%s" % Path(path).name)
            self.tts.play_audio_file(str(audio))
            return
        logger.error("音频文件不存在: %s", audio)
        self._log("音频文件不存在：%s" % Path(path).name)

    def _play_questions(self, path: str) -> None:
        """逐题播放答案（第二、四阶段）

        对文件夹中每道题：
        1. 取最短答案 → 清洗文本
        2. 预生成音频
        3. 等"发射"
        4. 播放
        题与题之间不等"装填"，直接处理下一题。
        """
        try:
            data = load_json(Path(path) / "content.json")
        except (FileNotFoundError, PermissionError, json.JSONDecodeError):
            logger.exception("读取练习数据失败: %s", path)
            self._log("读取练习数据失败：%s" % Path(path).name)
            return

        answers = _question_answers(data)
        if not answers:
            self._log("未找到可播放答案：%s" % Path(path).name)
            return

        self._log("开始处理 %s（共%d题）" % (Path(path).name, len(answers)))
        for i, answer in enumerate(answers):
            if not self._running:
                return
            text = clean_text(answer)
            if not text:
                continue
            self._log("第%d题答案：%s" % (i + 1, text[:50]))
            wav = self.tts.prepare(text)
            if not wav:
                logger.warning("第%d题音频生成失败", i + 1)
                continue
            if not self._wait("发射"):
                self._log("等待'发射'超时，跳过第%d题" % (i + 1))
                return
            if self.tts.play_prepared(wav):
                self._log("已作答第%d题" % (i + 1))

    def _play_single(self, path: str) -> None:
        """播放单条最短答案（第三阶段）

        1. 从 data["std"] 取最短答案 → 清洗文本
        2. 预生成音频
        3. 等"发射"
        4. 播放
        """
        try:
            data = load_json(Path(path) / "content.json")
        except (FileNotFoundError, PermissionError, json.JSONDecodeError):
            logger.exception("读取练习数据失败: %s", path)
            self._log("读取练习数据失败：%s" % Path(path).name)
            return

        std = _get_std_answer(data)
        text = clean_text(_shortest(std if isinstance(std, list) else [std]))
        if not text:
            self._log("未找到可播放答案：%s" % Path(path).name)
            return

        self._log("答案：%s" % text[:50])
        wav = self.tts.prepare(text)
        if not wav:
            logger.warning("音频生成失败")
            return
        if not self._wait("发射"):
            self._log("等待'发射'超时")
            return
        if self.tts.play_prepared(wav):
            self._log("已作答：%s" % text[:50])

    def _run(self) -> None:
        try:
            # 第一阶段：等"装填" → 等"发射" → 播放 folders[0] 固定音频
            if not self._wait("装填") or not self._wait("发射"):
                return
            self._play_material(self.folders[0])

            # 第二阶段：folders[1] ~ folders[3]
            # 等"装填" → 逐题播放 → 等"装填" → 下一个文件夹
            if not self._wait("装填"):
                return
            for index in range(1, 4):
                self._play_questions(self.folders[index])
                if not self._wait("装填"):
                    return

            # 第三阶段：folders[5]
            # "装填"已由第二阶段末尾获得，直接生成音频 → 等"发射" → 播放
            self._play_single(self.folders[5])

            # 第四阶段：folders[6]
            # 等"装填" → 逐题播放 → 结束
            if not self._wait("装填"):
                return
            self._play_questions(self.folders[6])

            logger.debug("ETS 四阶段自动流程结束")
            self._log("ETS 四阶段自动流程结束")
        except Exception:
            logger.exception("ETS 自动流程失败")
            self._log("ETS 自动流程失败")
        finally:
            self._running = False

    def _log(self, message: str) -> None:
        """输出日志（info 级别，会被 ScreenLogHandler 捕获到 UI）"""
        if message:
            logger.info(message)
