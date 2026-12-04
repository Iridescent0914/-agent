"""Bounded text context from the published stem, with a verified target blank.

No current question table, answer values, solutions, identity or asset URLs.
"""
import re

from app.schemas.assessment import AnswerContext
from app.services.assessment_protocol import canonical_json, input_hash

CONTEXT_VERSION = "published-answer-context-v2"
_MARKER = re.compile(r"(?<![/^_])[（(]\s*(\d{1,3})\s*[）)](?!\s*/)")
_BLANK = re.compile(r"_{2,}")
_ASSET = re.compile(r"\[ASSET:|<img\b|!\[[^\]]*\]\(|\\(?:includegraphics|placeholder)\b|如图|下图|图中|示意图|题目图片或公式", re.I)
_DEPENDENCY = re.compile(r"上述|上题|上一|前一|前面|以上|第[一二三四五六七八九十\d]+[小题问]|所有|各小题|均需|统一|注意|注[:：]|保留|精确到|最简|单位为|用分数|用小数|如图|下图|如表|下表")
_INDEPENDENT_NUMBER = re.compile(r"^\s*(\d{1,3})[、．.]\s*(?!\d)", re.M)


def _independent_text_part(text, target_start, target_end):
    """A legacy group may concatenate source questions such as 6、 and 7、.

    Crop only explicit line-start source numbers with no cross-part dependency;
    never remove an image/condition merely because it is on a different line.
    """
    markers = list(_INDEPENDENT_NUMBER.finditer(text))
    numbers = [int(marker[1]) for marker in markers]
    if len(markers) < 2 or numbers != sorted(set(numbers)):
        return None
    if _DEPENDENCY.search(text) or re.search(r"同上|前述|该运算|此运算|该法则|此法则|按此|根据.*规定", text):
        return None
    prefix = text[:markers[0].start()]
    if _BLANK.search(prefix):
        return None
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(text)
        if marker.start() <= target_start < target_end <= end:
            return prefix + text[marker.start():target_start] + "【本空】" + text[target_end:end]
    return None


class ContextUnavailable(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def build_context(item, coordinates, item_id):
    snapshot = item.question_snapshot or {}
    text = snapshot.get("question_text")
    if not isinstance(text, str) or not text.strip():
        raise ContextUnavailable("context_missing", "发布题干缺失，请人工复核本题")
    if len(text) > 24000 or "【本空】" in text:
        raise ContextUnavailable("context_ambiguous", "发布题干过长或含歧义目标标记，请人工复核本题")
    sub, blank = coordinates[item_id]
    source_text = text
    if len(coordinates) == 1 and (sub, blank) == (1, 1) and not _BLANK.search(text):
        # A scalar answer has one unambiguous response location even if the
        # source asks a question without printing an underline.
        text += "\n本题唯一作答位置：________"
    by_sub = {}
    for number, position in coordinates.values():
        by_sub.setdefault(number, []).append(position)
    for positions in by_sub.values():
        if sorted(positions) != list(range(1, len(positions) + 1)):
            raise ContextUnavailable("context_ambiguous", "空位编号不连续，无法可靠定位题干，请人工复核本题")
    markers = list(_MARKER.finditer(text))
    sections = {}
    if markers and [int(m[1]) for m in markers] == sorted(by_sub):
        prefix = text[:markers[0].start()]
        if _BLANK.search(prefix):
            raise ContextUnavailable("context_ambiguous", "公共题干中含未对应空位，请人工复核本题")
        for i, marker in enumerate(markers):
            end = markers[i + 1].start() if i + 1 < len(markers) else len(text)
            sections[int(marker[1])] = (marker.start(), end)
    elif len(by_sub) == 1:
        prefix = ""
        sections[sub] = (0, len(text))
    else:
        raise ContextUnavailable("context_ambiguous", "小题编号与发布空位无法可靠对应，请人工复核本题")
    for number, (start, end) in sections.items():
        if len(list(_BLANK.finditer(text[start:end]))) != len(by_sub[number]):
            raise ContextUnavailable("context_ambiguous", "题干空位数与发布清单不一致，请人工复核本题")
    start, end = sections[sub]
    matches = list(_BLANK.finditer(text[start:end]))
    target = matches[blank - 1]
    target_start, target_end = start + target.start(), start + target.end()
    # Keep the whole group if another clause or a trailing instruction might
    # qualify this answer. Otherwise retain all common conditions plus this part.
    line_markers = all(not text[text.rfind("\n", 0, m.start()) + 1:m.start()].strip() for m in markers)
    group = len(sections) == 1 or not line_markers or bool(_DEPENDENCY.search(text))
    if group:
        selected = text[:target_start] + "【本空】" + text[target_end:]
        scope = "question_group"
        independent = _independent_text_part(text, target_start, target_end)
        if independent is not None:
            selected, scope = independent, "subquestion"
    else:
        selected = prefix + text[start:target_start] + "【本空】" + text[target_end:end]
        scope = "subquestion"
    if _ASSET.search(selected) or (snapshot.get("assets") and not _ASSET.search(text)):
        raise ContextUnavailable("context_incomplete", "本空上下文包含未文本化的题图或公式，请人工复核本题")
    if len(selected) > 12000:
        raise ContextUnavailable("context_too_long", "本空上下文超出长度限制，请人工复核本题")
    context = AnswerContext(scope=scope, question_text=selected, target_subquestion_no=sub, target_blank_no=blank).model_dump()
    return {"version": CONTEXT_VERSION, "answer_context": context,
        "context_sha256": input_hash(context),
        "source_sha256": input_hash({"question_text": source_text, "assets": snapshot.get("assets") or [],
                                      "coordinates": coordinates})}


def build_automatic_context(item, coordinates, item_id, reference, rule):
    """Use answer-pair comparison when a text-only stem cannot locate the blank.

    The model sees the limitation explicitly. It can compare algebraic forms
    without inventing a missing figure or rewriting either answer.
    """
    if isinstance(reference, dict) and reference.get("kind") == "group":
        leaf = next(value for value in reference["items"] if value["item_id"] == item_id)
    else:
        leaf = {"answer_match_type": rule.get("answer_match_type")}
    normalization = rule.get("answer_normalization_rule") or {}
    metadata = {"latex_source_exact", "unparsed_items_use_reference_answer_raw", "answer_schema_version",
                "item_order_matters", "partial_credit"}
    constraints = {"answer_match_type": leaf.get("answer_match_type"),
                   "normalization": {key: value for key, value in normalization.items() if key not in metadata}}
    if leaf.get("accepted_answers"):
        constraints["accepted_answers"] = leaf["accepted_answers"]
    extra = "\n本空评分要求（写法限制只以明确配置和题干为准）：" + canonical_json(constraints)
    if len(extra) > 2000:
        raise ContextUnavailable("grading_constraints_too_long", "本空评分要求过长，暂不能完成模型判分")
    try:
        binding = build_context(item, coordinates, item_id)
        if len(binding["answer_context"]["question_text"] + extra) > 12000:
            raise ContextUnavailable("context_too_long", "题干超长")
        context = {**binding["answer_context"], "question_text": binding["answer_context"]["question_text"] + extra}
        limitation = None
    except ContextUnavailable as exc:
        snapshot = item.question_snapshot or {}
        text = snapshot.get("question_text") or "（题干未提供）"
        text = re.sub(r"\[ASSET:[^\]]*\]|<img\b[^>]*>|!\[[^\]]*\]\([^)]*\)", "（题图未提供）", text, flags=re.I)
        text = text.replace("【本空】", "（原题占位）")[:9000]
        sub, blank = coordinates[item_id]
        context = {"scope": "answer_pair", "target_subquestion_no": sub, "target_blank_no": blank,
            "question_text": f"仅比较第{sub}小题第{blank}空的标准答案和学生答案：【本空】。\n"
                f"题干参考可能缺图或不能精确定位，请优先比较两份答案本身的数学含义：\n{text}{extra}"}
        limitation = exc.code
    context = AnswerContext.model_validate(context).model_dump()
    return {"version": "automatic-answer-context-v1", "answer_context": context,
            "context_sha256": input_hash(context), "context_limitation": limitation,
            "source_sha256": input_hash({"question_snapshot": item.question_snapshot,
                "coordinates": coordinates, "grading_constraints": constraints})}
