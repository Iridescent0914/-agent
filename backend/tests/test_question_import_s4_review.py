from __future__ import annotations

import uuid
import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.database import engine
from app.models import Question, QuestionImportBatch, QuestionImportItem
from app.schemas.question_import_s5 import S5AnswerSourceRequest
from app.services.question_fingerprint_v2 import catalog_content_key, fingerprint
from app.services.question_import import (
    CATALOG_PATH, ImportProblem, delete_teacher_candidate, update_candidate,
)
from app.services.question_import_s4_review import (
    decide_catalog_match, read_catalog_review, revoke_skipped_duplicate, run_catalog_review,
)
from app.services.question_import_s4_near import catalog_near_matches
from app.services.question_import_s3_images import upload_candidate_image
from app.services.question_import_figure_review import set_figure_text_confirmation
from app.services.question_import_s5_review import confirm_answer_source


@pytest.fixture
def db():
    with engine.connect() as connection:
        transaction = connection.begin()
        session = Session(bind=connection, expire_on_commit=False,
                          join_transaction_mode="create_savepoint")
        try:
            yield session
        finally:
            session.close()
            transaction.rollback()


def _scenario(db: Session, *, candidate_text: str, catalog_text: str):
    source = db.scalar(select(Question).where(Question.has_image.is_(False),
                                             Question.archived_at.is_(None)))
    assert source is not None
    values = {column.name: getattr(source, column.name) for column in Question.__table__.columns
              if column.name not in {"id", "original_qid", "created_at", "updated_at",
                                     "import_batch_id", "import_item_id"}}
    question = Question(id=uuid.uuid4(), original_qid="s4-review-" + uuid.uuid4().hex, **values)
    question.question_text = catalog_text
    question.options = []
    question.assets = []
    question.has_image = False
    question.exact_fingerprint_v2 = fingerprint(catalog_content_key(catalog_text, [], []))
    db.add(question)
    batch_id = uuid.uuid4()
    db.add(QuestionImportBatch(
        id=batch_id, owner_scope="internal-demo", request_fingerprint=uuid.uuid4().hex,
        catalog_snapshot_sha256=hashlib.sha256(CATALOG_PATH.read_bytes()).hexdigest(), source_mode="questions_only",
        status="review_pending", stage="s2_completed", files=[],
        checkpoint={"s3": {"global_dedupe": {"status": "completed"}}},
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    ))
    db.flush()
    item = QuestionImportItem(batch_id=batch_id, ordinal=1, revision=1, is_fake=False,
                              payload={"content": {"question_text": candidate_text,
                                                   "options": [], "asset_ids": []},
                                       "teacher_decision": "pending", "revision": 1})
    db.add(item)
    db.flush()
    return batch_id, item, question


@pytest.mark.parametrize("candidate_text, options", [
    ("（2026•重庆）3的倒数是（ ）", ["-3", "-1/3", "1/3", "3"]),
    ("（2026•陕西）计算：|-6|=（ ）", ["-6", "6", "1/6", "-1/6"]),
    ("（2026•天津）计算5+（-2）的结果等于（ ）", ["-7", "7", "-3", "3"]),
    ("（2026•南充）计算2+（-2）结果是（ ）", ["-4", "-1", "0", "4"]),
])
def test_shared_choice_values_do_not_make_unrelated_stems_near(db, candidate_text, options):
    formal_text = "3、计算−16÷(−2)^(3)−2^(2)×(−(1)/(2))，结果应是（ ）\n（A）0； （B）-4； （C）-3； （D）4."
    batch_id, item, formal = _scenario(db, candidate_text=candidate_text, catalog_text=formal_text)
    formal.options = {"A": "0", "B": "-4", "C": "-3", "D": "4."}
    formal.exact_fingerprint_v2 = fingerprint(catalog_content_key(formal.question_text, formal.options, []))
    item.payload = {**item.payload, "content": {
        "question_text": candidate_text,
        "options": [{"key": chr(65 + index), "text": option} for index, option in enumerate(options)],
        "asset_ids": [],
    }}
    db.flush()

    result = catalog_near_matches(db, batch_id)
    assert all(match["question_id"] != str(formal.id)
               for match in result["results"][0]["near_matches"])


@pytest.mark.parametrize("candidate_text, catalog_text", [
    ("如果 $|a|=2$，$|b|=3$，且 $ab>0$，那么 $a-b=$ ________.",
     "9、如果定义运算a⊗b=(a×b，a>b，a÷b，a<b，)那么(−3)⊗2×(2⊗(−3))= ."),
    ("计算：$\\left(\\frac{3}{4}\\right)^{2024} \\cdot "
     "\\left(-\\frac{4}{3}\\right)^{2025} =$______",
     "（2026·河北）计算：4-(-6)= ___．"),
    ("计算：$\\frac{1}{4} \\div (-2^2) = $______；"
     "$\\left(-\\frac{1}{4}\\right)^3 \\div "
     "\\left(-\\frac{1}{2}\\right)^2 = $______；",
     "3、计算−16÷(−2)^(3)−2^(2)×(−(1)/(2))，结果应是（ ）"),
    ("计算：（1）$1-\\frac{1}{3}+\\frac{1}{6}-\\frac{1}{12}$；"
     "（2）$-0.875-\\left(-1 \\frac{2}{5}\\right)+\\frac{3}{5}+1 \\frac{7}{8}$；"
     "（3）$4\\frac{5}{6}+2\\frac{1}{7}-\\left(12\\frac{1}{7}-7\\frac{1}{6}\\right)$；"
     "（4）$2^{2}-\\left[-(-5)-(-1)^{2}\\right] \\times \\frac{3}{4}$；"
     "（5）$\\left(-3 \\frac{1}{3}\\right)^{2}-\\frac{4}{13} \\times(-6.5)+(-2)^{4} \\div(-6)$；"
     "（6）$(-3)^{2}-\\left(1 \\frac{1}{2}\\right)^{3} \\times \\frac{2}{9}$；"
     "（7）$(-1)^{1}+(-1)^{2}+(-1)^{3}+\\cdots+(-1)^{2024}$；"
     "（8）$2^{2025} - 2^{2024} - 2^{2023} - \\cdots - 2 - 1$",
     "8、计算：（1）(−2)^(2)−(−7)+3−2×(−(1)/(2)) "
     "（2）−1^(4)+(1−(3)/(8))+[9−(−2)^(2)]×(−(1)/(2)) "
     "（3）(−3(1)/(3))^(2)−(4)/(13)×(−6.5)+(−2)^(4)÷(−6) "
     "4）(−3)^(2)−(1(1)/(2))^(3)×(2)/(9)−‖(−2)^(3)‖÷(−(2)/(3))^(3)"),
])
def test_shared_math_symbols_do_not_make_unrelated_questions_near(db, candidate_text, catalog_text):
    batch_id, _, formal = _scenario(db, candidate_text=candidate_text, catalog_text=catalog_text)

    result = catalog_near_matches(db, batch_id)
    assert all(match["question_id"] != str(formal.id)
               for match in result["results"][0]["near_matches"])


def test_numeric_variant_remains_near_when_old_stem_embeds_choices(db):
    batch_id, item, formal = _scenario(
        db, candidate_text="计算 1+3 米，结果是多少？",
        catalog_text="计算 1+2 米，结果是多少？\n（A）3；（B）4")
    formal.options = {"A": "3", "B": "4"}
    formal.exact_fingerprint_v2 = fingerprint(catalog_content_key(formal.question_text, formal.options, []))
    item.payload = {**item.payload, "content": {
        "question_text": "计算 1+3 米，结果是多少？",
        "options": [{"key": "A", "text": "4"}, {"key": "B", "text": "5"}],
        "asset_ids": [],
    }}
    db.flush()

    result = catalog_near_matches(db, batch_id)
    assert any(match["question_id"] == str(formal.id)
               for match in result["results"][0]["near_matches"])


_LONG_COMPOSITE_FORMAL = (
    "8、计算： （1）(−2)^(2)−(−7)+3−2×(−(1)/(2)) "
    "（2）−1^(4)+(1−(3)/(8))+[9−(−2)^(2)]×(−(1)/(2)) "
    "（3）(−3(1)/(3))^(2)−(4)/(13)×(−6.5)+(−2)^(4)÷(−6) "
    "（4）(−3)^(2)−(1(1)/(2))^(3)×(2)/(9)−‖(−2)^(3)‖÷(−(2)/(3))^(3)"
)


@pytest.mark.parametrize("candidate_text", [
    "计算： （1）(-5)×4；（2）1×(-7)；（3）(-2/5)×(-1/4)；",
    "计算：（1）5^{3}；（2）(-6)^{2}；（3）0^{4}；（4）(-1)^{5}；",
])
def test_unrelated_composite_calculations_do_not_match_long_formal(db, candidate_text):
    batch_id, _, formal = _scenario(db, candidate_text=candidate_text,
                                    catalog_text=_LONG_COMPOSITE_FORMAL)

    result = catalog_near_matches(db, batch_id)
    assert all(match["question_id"] != str(formal.id)
               for match in result["results"][0]["near_matches"])


def test_composite_calculation_does_not_match_single_expression_with_exponents(db):
    candidate_text = "计算：（1）(-5)×4；（2）1×(-7)；（3）(-2/5)×(-1/4)；"
    formal_text = "3、计算−16÷(−2)^(3)−2^(2)×(−(1)/(2))，结果应是（ ）\n（A）0；（B）-4；（C）-3；（D）4."
    batch_id, _, formal = _scenario(db, candidate_text=candidate_text,
                                    catalog_text=formal_text)
    formal.options = {"A": "0", "B": "-4", "C": "-3", "D": "4."}
    formal.exact_fingerprint_v2 = fingerprint(catalog_content_key(formal_text, formal.options, []))
    db.flush()

    result = catalog_near_matches(db, batch_id)
    assert all(match["question_id"] != str(formal.id)
               for match in result["results"][0]["near_matches"])


def test_composite_calculation_does_not_match_short_equation(db):
    batch_id, _, formal = _scenario(
        db,
        candidate_text="计算：（1）(-5)×4；（2）1×(-7)；（3）(-2/5)×(-1/4)；",
        catalog_text="5、解方程：x÷(−4)=1(7)/(8)×(−2).",
    )

    result = catalog_near_matches(db, batch_id)
    assert all(match["question_id"] != str(formal.id)
               for match in result["results"][0]["near_matches"])


def test_long_composite_calculation_with_one_changed_operand_remains_near(db):
    candidate_text = _LONG_COMPOSITE_FORMAL.replace("(−7)+3", "(−8)+3")
    batch_id, _, formal = _scenario(db, candidate_text=candidate_text,
                                    catalog_text=_LONG_COMPOSITE_FORMAL)

    result = catalog_near_matches(db, batch_id)
    assert any(match["question_id"] == str(formal.id)
               for match in result["results"][0]["near_matches"])


def test_same_composite_calculation_structure_with_changed_numbers_remains_near(db):
    candidate_text = _LONG_COMPOSITE_FORMAL.translate(
        str.maketrans("0123456789", "1234567890")
    )
    batch_id, _, formal = _scenario(db, candidate_text=candidate_text,
                                    catalog_text=_LONG_COMPOSITE_FORMAL)

    result = catalog_near_matches(db, batch_id)
    assert any(match["question_id"] == str(formal.id)
               for match in result["results"][0]["near_matches"])


def test_composite_fraction_variant_with_latex_notation_remains_near(db):
    batch_id, _, formal = _scenario(
        db,
        candidate_text="计算：（1）(-3)^2+5/6×(-7)；（2）(-2/3)^3-8/9÷(-4)。",
        catalog_text=("计算：（1）(-2)^{2}+\\frac{3}{4}×(-5)；"
                      "（2）(-\\frac{1}{2})^{3}-\\frac{4}{5}÷(-6)。"),
    )

    result = catalog_near_matches(db, batch_id)
    assert any(match["question_id"] == str(formal.id)
               for match in result["results"][0]["near_matches"])


def test_expired_batch_cannot_save_catalog_review_or_decision(db):
    batch_id, item, question = _scenario(
        db, candidate_text="计算 1+2 米，结果是多少？",
        catalog_text="计算 1+2 米，结果是多少？")
    review = run_catalog_review(db, batch_id)
    match = next(row for row in review["items"][0]["matches"]
                 if row["question_id"] == str(question.id))
    batch = db.get(QuestionImportBatch, batch_id)
    batch.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.flush()

    with pytest.raises(ImportProblem) as check_error:
        run_catalog_review(db, batch_id)
    assert check_error.value.code == "FILE_EXPIRED"
    with pytest.raises(ImportProblem) as decision_error:
        decide_catalog_match(db, batch_id, item.id, uuid.UUID(match["id"]),
                             expected_revision=item.revision, decision="skip_existing", reason=None)
    assert decision_error.value.code == "FILE_EXPIRED"


def test_exact_decision_is_saved_and_content_change_invalidates_it(db):
    batch_id, item, question = _scenario(db, candidate_text="计算 1+2 米，结果是多少？",
                                         catalog_text="计算 1+2 米，结果是多少？")
    review = run_catalog_review(db, batch_id)
    row = review["items"][0]
    match = next(value for value in row["matches"] if value["question_id"] == str(question.id))
    assert match["kind"] == "exact" and match["decision"] == "skip_existing"
    assert item.payload["teacher_decision"] == "skipped_duplicate"
    assert item.revision == 2 and row["current_revision"] == 2
    assert not row["candidate_stale"] and not row["catalog_stale"]

    for decision in ("not_duplicate", "pending"):
        with pytest.raises(ImportProblem) as invalid:
            decide_catalog_match(db, batch_id, item.id, uuid.UUID(match["id"]),
                                 expected_revision=item.revision, decision=decision, reason="不同")
        assert invalid.value.code == "EXACT_DUPLICATE"

    saved = decide_catalog_match(db, batch_id, item.id, uuid.UUID(match["id"]),
                                 expected_revision=item.revision, decision="skip_existing", reason=None)
    assert saved["items"][0]["matches"][0]["decision"] == "skip_existing"
    assert item.payload["teacher_decision"] == "skipped_duplicate"
    with pytest.raises(ImportProblem) as bypass:
        update_candidate(db, batch_id, item.id, expected_revision=item.revision,
                         changes={"teacher_decision": "approved"})
    assert bypass.value.code == "INVALID_CANDIDATE"
    again = run_catalog_review(db, batch_id)
    assert again["items"][0]["matches"][0]["decision"] == "skip_existing"
    assert item.revision == 2

    item.payload = {**item.payload, "content": {"question_text": "计算 1+3 米，结果是多少？",
                                                 "options": [], "asset_ids": []}}
    item.revision += 1
    db.flush()
    assert read_catalog_review(db, batch_id)["items"][0]["candidate_stale"]
    with pytest.raises(ImportProblem) as stale:
        decide_catalog_match(db, batch_id, item.id,
                             uuid.UUID(again["items"][0]["matches"][0]["id"]),
                             expected_revision=item.revision, decision="pending", reason=None)
    assert stale.value.code == "DUPLICATE_DECISION_REQUIRED"
    refreshed = run_catalog_review(db, batch_id)
    assert refreshed["items"][0]["matches"][0]["decision"] == "pending"
    assert item.payload["teacher_decision"] == "pending"


@pytest.mark.parametrize("exact", [True, False])
def test_skipped_candidate_without_answer_requires_explicit_revoke_before_edit(db, exact):
    candidate_text = "计算 1+2 米，结果是多少？"
    batch_id, item, _ = _scenario(
        db, candidate_text=candidate_text,
        catalog_text=candidate_text if exact else "计算 1+3 米，结果是多少？",
    )
    row = run_catalog_review(db, batch_id)["items"][0]
    match = row["matches"][0]
    if not exact:
        decide_catalog_match(db, batch_id, item.id, uuid.UUID(match["id"]),
                             expected_revision=item.revision, decision="skip_existing", reason=None)
        with pytest.raises(ImportProblem) as error:
            decide_catalog_match(db, batch_id, item.id, uuid.UUID(match["id"]),
                                 expected_revision=item.revision, decision="not_duplicate", reason=None)
        assert error.value.code == "DUPLICATE_DECISION_REQUIRED"
    assert item.payload["teacher_decision"] == "skipped_duplicate"
    assert not item.payload.get("answers")

    for changes in (
        {"content": {"question_text": "计算 1+4 米，结果是多少？", "options": [], "asset_ids": []}},
        {"teacher_answer_text": "6"},
        {"tags": {"is_required": True}},
    ):
        with pytest.raises(ImportProblem) as error:
            update_candidate(db, batch_id, item.id, expected_revision=item.revision, changes=changes)
        assert error.value.code == "DUPLICATE_DECISION_REQUIRED"
    with pytest.raises(ImportProblem) as error:
        delete_teacher_candidate(db, batch_id, item.id, expected_revision=item.revision)
    assert error.value.code == "DUPLICATE_DECISION_REQUIRED"
    for action in (
        lambda: upload_candidate_image(db, batch_id, item.id, b"image",
                                       expected_revision=item.revision),
        lambda: set_figure_text_confirmation(db, batch_id, item.id,
                                             expected_revision=item.revision, confirmed=True),
        lambda: confirm_answer_source(db, batch_id, item.id, S5AnswerSourceRequest(
            expected_revision=item.revision, selected_answer_id="missing")),
    ):
        with pytest.raises(ImportProblem) as error:
            action()
        assert error.value.code == "DUPLICATE_DECISION_REQUIRED"

    reopened = revoke_skipped_duplicate(db, batch_id, item.id,
                                        expected_revision=item.revision)
    assert item.payload["teacher_decision"] == "pending"
    assert all(match["decision"] == "pending" for match in reopened["items"][0]["matches"])
    update_candidate(db, batch_id, item.id, expected_revision=item.revision,
                     changes={"teacher_answer_text": "3"})
    assert any(answer["text"] == "3" for answer in item.payload["answers"])


def test_revoke_skipped_candidate_rejects_stale_revision(db):
    batch_id, item, _ = _scenario(db, candidate_text="计算 1+2 米，结果是多少？",
                                  catalog_text="计算 1+2 米，结果是多少？")
    run_catalog_review(db, batch_id)
    with pytest.raises(ImportProblem) as error:
        revoke_skipped_duplicate(db, batch_id, item.id, expected_revision=item.revision - 1)
    assert error.value.code == "REVISION_CONFLICT"
    assert item.payload["teacher_decision"] == "skipped_duplicate"


def test_exact_match_hides_new_and_previously_decided_near_matches(db):
    candidate_text = "计算 1+3 米，结果是多少？"
    batch_id, item, near_question = _scenario(
        db, candidate_text=candidate_text,
        catalog_text="计算 1+2 米，结果是多少？",
    )
    first = run_catalog_review(db, batch_id)
    near_match = next(row for row in first["items"][0]["matches"]
                      if row["question_id"] == str(near_question.id))
    assert near_match["kind"] == "nearby"
    decide_catalog_match(db, batch_id, item.id, uuid.UUID(near_match["id"]),
                         expected_revision=item.revision, decision="not_duplicate", reason=None)

    values = {column.name: getattr(near_question, column.name)
              for column in Question.__table__.columns
              if column.name not in {"id", "original_qid", "created_at", "updated_at",
                                     "import_batch_id", "import_item_id"}}
    exact_question = Question(id=uuid.uuid4(), original_qid="s4-exact-" + uuid.uuid4().hex, **values)
    exact_question.question_text = candidate_text
    exact_question.exact_fingerprint_v2 = fingerprint(catalog_content_key(candidate_text, [], []))
    db.add(exact_question)
    db.flush()

    lookup = catalog_near_matches(db, batch_id)
    assert lookup["results"][0]["near_matches"] == []
    assert lookup["results"][0]["query_ms"] == 0
    refreshed = run_catalog_review(db, batch_id)
    assert [(match["question_id"], match["kind"], match["decision"])
            for match in refreshed["items"][0]["matches"]] == [
                (str(exact_question.id), "exact", "skip_existing")]
    assert item.payload["teacher_decision"] == "skipped_duplicate"


def test_fill_in_line_spacing_is_exact_and_auto_skipped(db):
    candidate = "有理数混合运算顺序：先 ________，后 ________，再 ________."
    catalog = "1、有理数混合运算顺序：先________，后________，再________."
    batch_id, item, formal = _scenario(db, candidate_text=candidate, catalog_text=catalog)

    review = run_catalog_review(db, batch_id)
    assert [(match["question_id"], match["kind"], match["decision"])
            for match in review["items"][0]["matches"]] == [
                (str(formal.id), "exact", "skip_existing")]
    assert item.payload["teacher_decision"] == "skipped_duplicate"


def test_s4_review_blocks_concurrent_catalog_writes_until_transaction_finishes(db):
    source = db.scalar(select(Question).where(Question.archived_at.is_(None)))
    assert source is not None
    batch = QuestionImportBatch(
        id=uuid.uuid4(), owner_scope="internal-demo", request_fingerprint=uuid.uuid4().hex,
        catalog_snapshot_sha256=hashlib.sha256(CATALOG_PATH.read_bytes()).hexdigest(),
        source_mode="questions_only", status="review_pending", stage="s2_completed", files=[],
        checkpoint={"s3": {"global_dedupe": {"status": "completed"}}},
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    db.add(batch)
    db.flush()
    db.add(QuestionImportItem(
        batch_id=batch.id, ordinal=1, revision=1, is_fake=False,
        payload={"content": {"question_text": "并发检查用的独立题干", "options": [],
                             "asset_ids": []}, "teacher_decision": "pending", "revision": 1},
    ))
    db.flush()

    run_catalog_review(db, batch.id)
    with Session(engine) as contender:
        contender.execute(text("SET LOCAL lock_timeout = '200ms'"))
        with pytest.raises(OperationalError) as blocked:
            contender.execute(text(
                "UPDATE questions SET question_text = question_text WHERE id = :id"
            ), {"id": source.id})
        assert blocked.value.orig.sqlstate == "55P03"
        contender.rollback()


def test_near_not_duplicate_reason_optional_and_formal_content_change_invalidates(db):
    batch_id, item, question = _scenario(db, candidate_text="计算 1+3 米，结果是多少？",
                                         catalog_text="计算 1+2 米，结果是多少？")
    review = run_catalog_review(db, batch_id)
    match = next(value for value in review["items"][0]["matches"]
                 if value["question_id"] == str(question.id))
    assert match["kind"] == "nearby"
    saved = decide_catalog_match(db, batch_id, item.id, uuid.UUID(match["id"]),
                                 expected_revision=item.revision, decision="not_duplicate",
                                 reason=" ")
    selected = next(value for value in saved["items"][0]["matches"]
                    if value["question_id"] == str(question.id))
    assert selected["decision"] == "not_duplicate"
    assert selected["reason"] is None
    assert item.payload["teacher_decision"] == "pending"

    question.question_text = "计算 1+4 米，结果是多少？"
    question.exact_fingerprint_v2 = fingerprint(catalog_content_key(question.question_text, [], []))
    question.review_revision += 1
    db.flush()
    assert read_catalog_review(db, batch_id)["items"][0]["catalog_stale"]
    with pytest.raises(ImportProblem) as changed:
        decide_catalog_match(db, batch_id, item.id, uuid.UUID(match["id"]),
                             expected_revision=item.revision, decision="unrelated", reason=None)
    assert changed.value.code == "CATALOG_CHANGED"


def test_unverifiable_near_match_accepts_decision_without_reason(db, monkeypatch):
    batch_id, item, question = _scenario(
        db, candidate_text="计算 1+3 的结果是多少？",
        catalog_text="计算 1+2 的结果是多少？")
    question.has_image = True
    question.assets = []
    question.exact_fingerprint_v2 = None
    db.flush()
    row = run_catalog_review(db, batch_id)["items"][0]
    match = next(value for value in row["matches"] if value["question_id"] == str(question.id))
    assert match["kind"] == "nearby" and match["catalog_unverifiable"]
    assert not row["catalog_stale"]

    saved = decide_catalog_match(db, batch_id, item.id, uuid.UUID(match["id"]),
                                 expected_revision=item.revision, decision="unrelated",
                                 reason=None)
    assert saved["items"][0]["matches"][0]["decision"] == "unrelated"
    assert saved["items"][0]["matches"][0]["reason"] is None
    assert run_catalog_review(db, batch_id)["items"][0]["matches"][0]["decision"] == "unrelated"

    current = read_catalog_review(db, batch_id)["items"][0]["matches"][0]
    decide_catalog_match(db, batch_id, item.id, uuid.UUID(current["id"]),
                         expected_revision=item.revision, decision="skip_existing",
                         reason=None)
    monkeypatch.setattr("app.services.question_import_s4_near.NEAR_REVIEW_MIN_SIMILARITY", 0.999)
    assert run_catalog_review(db, batch_id)["items"][0]["matches"][0]["decision"] == "skip_existing"

    question.question_text = "计算 1+4 的结果是多少？"
    db.flush()
    assert read_catalog_review(db, batch_id)["items"][0]["catalog_stale"]


def test_existing_near_skip_survives_tighter_display_threshold(db, monkeypatch):
    batch_id, item, question = _scenario(db, candidate_text="计算 1+3 米，结果是多少？",
                                         catalog_text="计算 1+2 米，结果是多少？")
    first = run_catalog_review(db, batch_id)
    match = next(row for row in first["items"][0]["matches"]
                 if row["question_id"] == str(question.id))
    assert match["kind"] == "nearby"
    decide_catalog_match(db, batch_id, item.id, uuid.UUID(match["id"]),
                         expected_revision=item.revision, decision="skip_existing",
                         reason="教师核对后认为属于已有题")
    monkeypatch.setattr("app.services.question_import_s4_near.NEAR_REVIEW_MIN_SIMILARITY", 0.999)

    refreshed = run_catalog_review(db, batch_id)
    retained = next(row for row in refreshed["items"][0]["matches"]
                    if row["question_id"] == str(question.id))
    assert retained["decision"] == "skip_existing"
    assert item.payload["teacher_decision"] == "skipped_duplicate"


def test_generic_candidate_patch_cannot_bypass_duplicate_evidence(db):
    batch_id, item, _ = _scenario(db, candidate_text="计算 1+2 米，结果是多少？",
                                  catalog_text="计算 1+2 米，结果是多少？")
    with pytest.raises(ImportProblem) as error:
        update_candidate(db, batch_id, item.id, expected_revision=item.revision,
                         changes={"teacher_decision": "skipped_duplicate"})
    assert error.value.code == "INVALID_CANDIDATE"


def test_answer_edit_refreshes_conflict_hint_without_invalidating_content_check(db):
    batch_id, item, question = _scenario(db, candidate_text="计算 1+2，结果是多少？",
                                         catalog_text="计算 1+2，结果是多少？")
    question.reference_answer_raw = "3"
    item.payload = {**item.payload, "answers": [{"answer_id": "a1", "text": "3"}],
                    "selected_answer_id": "a1"}
    db.flush()
    checked = run_catalog_review(db, batch_id)
    assert checked["items"][0]["matches"][0]["evidence"]["answer_text_differs"] is False

    item.payload = {**item.payload, "answers": [{"answer_id": "a1", "text": "4"}]}
    item.revision += 1
    db.flush()
    current = read_catalog_review(db, batch_id)
    assert not current["items"][0]["candidate_stale"]
    assert current["items"][0]["matches"][0]["evidence"]["answer_text_differs"] is True
