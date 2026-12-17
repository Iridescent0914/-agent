from __future__ import annotations

from io import BytesIO
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import SessionLocal, get_db
from app.api.routes.questions import _question_text_with_assets
from app.main import app
from app.models import ExamPoint, KnowledgePoint, Question
from app.services.exam_point_catalog import catalog_points, chapter_key
from app.services.knowledge_catalog import load_catalog


def _client(session: Session) -> TestClient:
    app.dependency_overrides[get_db] = lambda: session
    return TestClient(app)


def test_question_text_keeps_existing_image_placement_and_does_not_reveal_unplaced_images():
    placed = 'assets/teacher/' + 'a' * 32 + '.png'
    unplaced = 'assets/teacher/' + 'b' * 32 + '.png'
    added = 'assets/teacher/' + 'c' * 32 + '.png'
    previous = [{'path': placed}, {'path': unplaced}]
    text = f'看图：[ASSET:{placed}]\n回答问题'
    assert _question_text_with_assets(text, previous, previous) == text
    assert _question_text_with_assets(text, previous + [{'path': added}], previous) == (
        text + f'\n[ASSET:{added}]'
    )
    assert _question_text_with_assets(text, [{'path': unplaced}], previous) == '看图：\n回答问题'


def test_single_question_upload_with_optional_text_and_answer():
    key, chapter, point = next((key, chapter, point) for key, chapter, point in catalog_points()
                               if point['code'])
    uploaded_path = None
    with SessionLocal() as db:
        try:
            kp = KnowledgePoint(code=key, name=point['name'], chapter_code=chapter['code'],
                                chapter_name=chapter['name'], section=point['section'],
                                sort_order=0, core_competencies=point['core_competencies'])
            db.add(kp)
            db.flush()
            exam_point = ExamPoint(knowledge_point_key=key,
                                   name=f'单题上传考点-{uuid4().hex}', is_default=False, sort_order=99)
            db.add(exam_point)
            db.flush()
            with _client(db) as client:
                base = {
                    'question_type': 'fill_blank', 'difficulty': 3,
                    'main_knowledge_point_code': key, 'exam_point_id': str(exam_point.id),
                    'operator_name': '测试教师',
                }
                assert client.post('/api/v1/questions', json=base).status_code == 422
                assert client.post('/api/v1/questions', json=base | {
                    'question_text': '[ASSET:assets/teacher/unattached.png]',
                }).status_code == 422
                assert client.post('/api/v1/questions', json=base | {
                    'question_text': '题目见附图（待补充文字题干）',
                }).status_code == 422
                qid = f'test-single-{uuid4().hex}'
                created = client.post('/api/v1/questions', json=base | {
                    'original_qid': qid, 'question_text': '计算 1+1=____。',
                })
                assert created.status_code == 201, created.text
                assert created.json()['original_qid'] == qid
                assert created.json()['exam_point_id'] == str(exam_point.id)
                assert created.json()['grading_readiness'] == 'raw_answer_only'
                assert created.json()['correct_answer'] is None
                assert 'missing_reference_answer' in created.json()['import_issues']
                legacy_without_answer = client.post(f"/api/v1/questions/{created.json()['id']}/promote", json={
                    'expected_review_revision': created.json()['review_revision'],
                    'reviewer_name': '测试教师',
                    'items': [{'item_id': 'sub_1.blank_1', 'subquestion_no': 1,
                               'blank_no': 1, 'answer': '2', 'answer_match_type': 'exact'}],
                })
                assert legacy_without_answer.status_code == 422
                scored_upload = client.post('/api/v1/questions', json=base | {
                    'question_text': '计算 1+2=____。', 'reference_answer_raw': '3',
                    'answer_items': [{'item_id': 'sub_1.blank_1', 'subquestion_no': 1,
                                      'blank_no': 1, 'answer': '3', 'answer_match_type': 'numeric'}],
                })
                assert scored_upload.status_code == 201, scored_upload.text
                assert scored_upload.json()['grading_readiness'] == 'raw_answer_only'
                assert scored_upload.json()['correct_answer']['items'][0]['answer'] == '3'
                assert 'answer_items_not_structured' not in scored_upload.json()['import_issues']
                confirmed = client.post(f"/api/v1/questions/{scored_upload.json()['id']}/confirm-pool", json={
                    'expected_review_revision': scored_upload.json()['review_revision'],
                    'reviewer_name': '测试教师',
                })
                assert confirmed.status_code == 200, confirmed.text
                assert confirmed.json()['grading_readiness'] == 'machine_ready'
                duplicate_upload = client.post('/api/v1/questions', json=base | {
                    'original_qid': f'test-duplicate-{uuid4().hex}',
                    'question_text': '计算 1+2=____。', 'reference_answer_raw': '3',
                })
                assert duplicate_upload.status_code == 409, duplicate_upload.text
                assert scored_upload.json()['original_qid'] in duplicate_upload.json()['message']
                duplicate_edit = client.put(f"/api/v1/questions/{created.json()['id']}", json={
                    'expected_review_revision': created.json()['review_revision'],
                    'question_type': 'fill_blank', 'difficulty': 3,
                    'main_knowledge_point_code': key, 'exam_point_id': str(exam_point.id),
                    'operator_name': '测试教师', 'question_text': '计算 1+2=____。',
                    'reference_answer_raw': '3',
                })
                assert duplicate_edit.status_code == 409, duplicate_edit.text
                assert db.get(Question, UUID(created.json()['id'])).question_text == '计算 1+1=____。'
                # Simulate an older pending duplicate already in the catalog.
                pending_duplicate = db.get(Question, UUID(created.json()['id']))
                ready_question = db.get(Question, UUID(scored_upload.json()['id']))
                pending_duplicate.question_text = ready_question.question_text
                pending_duplicate.exact_fingerprint_v2 = ready_question.exact_fingerprint_v2
                pending_duplicate.reference_answer_raw = '3'
                pending_duplicate.correct_answer = ready_question.correct_answer
                pending_duplicate.answer_normalization_rule = ready_question.answer_normalization_rule
                db.flush()
                duplicate_confirm = client.post(f"/api/v1/questions/{created.json()['id']}/confirm-pool", json={
                    'expected_review_revision': created.json()['review_revision'],
                    'reviewer_name': '测试教师',
                })
                assert duplicate_confirm.status_code == 409, duplicate_confirm.text
                duplicate_promote = client.post(f"/api/v1/questions/{created.json()['id']}/promote", json={
                    'expected_review_revision': created.json()['review_revision'],
                    'reviewer_name': '测试教师',
                    'items': ready_question.correct_answer['items'],
                })
                assert duplicate_promote.status_code == 409, duplicate_promote.text
                mismatched = client.post('/api/v1/questions', json=base | {
                    'question_text': '计算 2+2=____。', 'reference_answer_raw': '4',
                    'answer_items': [{'item_id': 'sub_1.blank_1', 'subquestion_no': 1,
                                      'blank_no': 1, 'answer': '5', 'answer_match_type': 'numeric'}],
                })
                assert mismatched.status_code == 201, mismatched.text
                mismatch_id = mismatched.json()['id']
                mismatch_revision = mismatched.json()['review_revision']
                assert client.post(f'/api/v1/questions/{mismatch_id}/confirm-pool', json={
                    'expected_review_revision': mismatch_revision, 'reviewer_name': '测试教师',
                }).status_code == 422
                assert client.post(f'/api/v1/questions/{mismatch_id}/promote', json={
                    'expected_review_revision': mismatch_revision, 'reviewer_name': '测试教师',
                    'items': [{'item_id': 'sub_1.blank_1', 'subquestion_no': 1,
                               'blank_no': 1, 'answer': '5', 'answer_match_type': 'numeric'}],
                }).status_code == 422
                draft_upload = client.post('/api/v1/questions', json=base | {
                    'question_text': '计算 1+3=____。', 'reference_answer_raw': '4',
                    'answer_items_draft': [{'item_id': 'sub_1.blank_1', 'subquestion_no': 1,
                                            'blank_no': 1, 'answer': '', 'answer_match_type': 'numeric'}],
                })
                assert draft_upload.status_code == 201, draft_upload.text
                assert draft_upload.json()['grading_readiness'] == 'raw_answer_only'
                assert 'answer_units_need_review' in draft_upload.json()['import_issues']
                no_reference_draft = client.post('/api/v1/questions', json=base | {
                    'question_text': '计算 2+4=____。',
                    'answer_items_draft': [{'item_id': 'sub_1.blank_1', 'subquestion_no': 1,
                                            'blank_no': 1, 'answer': '', 'answer_match_type': 'numeric'}],
                })
                assert no_reference_draft.status_code == 201, no_reference_draft.text
                assert no_reference_draft.json()['correct_answer']['items'][0]['answer'] == ''
                assert 'missing_reference_answer' in no_reference_draft.json()['import_issues']
                assert client.post(f"/api/v1/questions/{no_reference_draft.json()['id']}/confirm-pool", json={
                    'expected_review_revision': no_reference_draft.json()['review_revision'],
                    'reviewer_name': '测试教师',
                }).status_code == 422
                assert client.post('/api/v1/questions', json=base | {
                    'question_text': '计算 2+3=____。',
                    'answer_items': [{'item_id': 'sub_1.blank_1', 'subquestion_no': 1,
                                      'blank_no': 1, 'answer': '5', 'answer_match_type': 'numeric'}],
                }).status_code == 422
                unknown = client.post('/api/v1/questions', json=base | {
                    'question_type': 'unknown', 'question_text': '待确认题型的原始题干',
                })
                assert unknown.status_code == 201, unknown.text
                unknown_edited = client.put(f"/api/v1/questions/{unknown.json()['id']}", json={
                    'expected_review_revision': unknown.json()['review_revision'],
                    'question_type': 'unknown', 'difficulty': 3,
                    'question_text': '补充文字后仍待确认题型',
                    'main_knowledge_point_code': key, 'exam_point_id': str(exam_point.id),
                    'operator_name': '测试教师',
                })
                assert unknown_edited.status_code == 200, unknown_edited.text
                assert unknown_edited.json()['question_type'] == 'unknown'
                assert unknown_edited.json()['grading_readiness'] == 'raw_answer_only'
                two_option = client.post('/api/v1/questions', json=base | {
                    'question_type': 'choice', 'question_text': '选择正确答案',
                    'options': ['正确', '错误'], 'reference_answer_raw': 'A',
                })
                assert two_option.status_code == 201, two_option.text
                assert two_option.json()['options'] == ['正确', '错误']
                inline_option = client.post('/api/v1/questions', json=base | {
                    'question_type': 'choice', 'question_text': 'A. 正确 B. 错误',
                })
                assert inline_option.status_code == 201, inline_option.text
                assert inline_option.json()['options'] is None
                assert client.post('/api/v1/questions', json=base | {
                    'original_qid': qid, 'question_text': '另一题',
                }).status_code == 409
                missing_kp = next(candidate for candidate, _, _ in catalog_points() if candidate != key)
                assert db.scalar(select(KnowledgePoint.id).where(KnowledgePoint.code == missing_kp)) is None
                expanded = client.post('/api/v1/questions', json={
                    **base, 'main_knowledge_point_code': missing_kp,
                    'exam_point_id': None, 'question_text': '新章节单题',
                })
                assert expanded.status_code == 201, expanded.text
                assert expanded.json()['main_knowledge_point']['code'] == missing_kp
                assert db.scalar(select(KnowledgePoint.id).where(KnowledgePoint.code == missing_kp)) is not None

                image = BytesIO()
                Image.new('RGB', (8, 8), 'white').save(image, format='PNG')
                upload = client.post('/api/v1/questions/assets', files={
                    'file': ('single.png', image.getvalue(), 'image/png'),
                })
                assert upload.status_code == 201, upload.text
                uploaded_path = upload.json()['path']
                photo_only = client.post('/api/v1/questions', json=base | {
                    'question_type': 'unknown', 'assets': [{'path': uploaded_path}],
                })
                assert photo_only.status_code == 201, photo_only.text
                assert photo_only.json()['has_image'] is True
                assert f'[ASSET:{uploaded_path}]' in photo_only.json()['question_text']
                assert 'missing_question_text' in photo_only.json()['import_issues']
                assert photo_only.json()['grading_readiness'] == 'raw_answer_only'
                update = {
                    'expected_review_revision': photo_only.json()['review_revision'],
                    'question_type': 'fill_blank', 'difficulty': 3,
                    'main_knowledge_point_code': key, 'exam_point_id': str(exam_point.id),
                    'operator_name': '测试教师',
                }
                assert client.put(f"/api/v1/questions/{photo_only.json()['id']}", json=update | {
                    'question_text': '题目见附图（待补充文字题干）', 'assets': [],
                }).status_code == 422
                scored = client.put(f"/api/v1/questions/{photo_only.json()['id']}", json=update | {
                    'question_text': f'题目见附图（待补充文字题干）\n[ASSET:{uploaded_path}]',
                    'assets': [{'path': uploaded_path}], 'reference_answer_raw': '2',
                    'answer_items': [{'item_id': 'sub_1.blank_1', 'subquestion_no': 1,
                                      'blank_no': 1, 'answer': '2', 'answer_match_type': 'exact'}],
                })
                assert scored.status_code == 200, scored.text
                blocked = client.post(f"/api/v1/questions/{photo_only.json()['id']}/confirm-pool", json={
                    'expected_review_revision': scored.json()['review_revision'],
                    'reviewer_name': '测试教师',
                })
                assert blocked.status_code == 422
                assert '补充题干文字' in blocked.json()['message']
                legacy_blocked = client.post(f"/api/v1/questions/{photo_only.json()['id']}/promote", json={
                    'expected_review_revision': scored.json()['review_revision'],
                    'reviewer_name': '测试教师',
                    'items': [{'item_id': 'sub_1.blank_1', 'subquestion_no': 1,
                               'blank_no': 1, 'answer': '2', 'answer_match_type': 'exact'}],
                })
                assert legacy_blocked.status_code == 422
                completed = client.put(f"/api/v1/questions/{photo_only.json()['id']}", json=update | {
                    'expected_review_revision': scored.json()['review_revision'],
                    'question_text': f'看图填空 [ASSET:{uploaded_path}]',
                    'assets': [{'path': uploaded_path}],
                })
                assert completed.status_code == 200, completed.text
                assert 'missing_question_text' not in completed.json()['import_issues']
                placeholder_again = client.put(f"/api/v1/questions/{photo_only.json()['id']}", json=update | {
                    'expected_review_revision': completed.json()['review_revision'],
                    'question_text': f'题目见附图（待补充文字题干）\n[ASSET:{uploaded_path}]',
                    'assets': [{'path': uploaded_path}],
                })
                assert placeholder_again.status_code == 200, placeholder_again.text
                assert 'missing_question_text' in placeholder_again.json()['import_issues']
                completed_again = client.put(f"/api/v1/questions/{photo_only.json()['id']}", json=update | {
                    'expected_review_revision': placeholder_again.json()['review_revision'],
                    'question_text': f'看图填空 [ASSET:{uploaded_path}]',
                    'assets': [{'path': uploaded_path}], 'reference_answer_raw': '2',
                    'answer_items': [{'item_id': 'sub_1.blank_1', 'subquestion_no': 1,
                                      'blank_no': 1, 'answer': '2', 'answer_match_type': 'exact'}],
                })
                assert completed_again.status_code == 200, completed_again.text
                (get_settings().teacher_asset_dir / uploaded_path.split('/')[-1]).unlink()
                unavailable = client.post(f"/api/v1/questions/{photo_only.json()['id']}/confirm-pool", json={
                    'expected_review_revision': completed_again.json()['review_revision'],
                    'reviewer_name': '测试教师',
                })
                assert unavailable.status_code == 422
                assert '图片不可用' in unavailable.json()['message']
        finally:
            app.dependency_overrides.pop(get_db, None)
            db.rollback()
            if uploaded_path:
                (get_settings().teacher_asset_dir / uploaded_path.split('/')[-1]).unlink(missing_ok=True)


def test_tree_defaults_and_global_name_rule():
    with SessionLocal() as db:
        try:
            with _client(db) as client:
                tree = client.get('/api/v1/exam-points/tree')
                assert tree.status_code == 200
                assert [grade['name'] for grade in tree.json()['grades']] == load_catalog()['grades']
                assert [chapter['code'] for grade in tree.json()['grades'] for chapter in grade['chapters']] == [
                    chapter_key(chapter) for chapter in load_catalog()['chapters']
                ]
                points = [kp for grade in tree.json()['grades'] for chapter in grade['chapters']
                          for section in chapter['sections'] for kp in section['knowledge_points']]
                assert len(points) == 345
                assert all(len(kp['exam_points']) >= 1 for kp in points)
                assert sum(kp['name'] == '合并同类项' for kp in points) == 2

                first, second = points[:2]
                name = f'测试考点-{uuid4().hex}'
                added = client.post('/api/v1/exam-points', json={
                    'knowledge_point_key': first['key'], 'name': name,
                })
                assert added.status_code == 201
                point_id = added.json()['id']
                assert client.post('/api/v1/exam-points', json={
                    'knowledge_point_key': second['key'], 'name': name,
                }).status_code == 409
                assert client.put(f'/api/v1/exam-points/{point_id}', json={
                    'name': second['exam_points'][0]['name'],
                }).status_code == 409
                assert client.delete(f"/api/v1/exam-points/{second['exam_points'][0]['id']}").status_code == 409
                assert client.delete(f"/api/v1/exam-points/{first['exam_points'][0]['id']}").status_code == 204
                remaining = client.get(f"/api/v1/exam-points/knowledge/{first['key']}").json()
                assert remaining[0]['id'] == point_id and remaining[0]['is_default']
                assert client.delete(f'/api/v1/exam-points/{point_id}').status_code == 409
        finally:
            app.dependency_overrides.pop(get_db, None)
            db.rollback()


def test_assigned_questions_follow_rename_but_block_delete_until_reassigned():
    key, chapter, catalog_point = next((key, chapter, point) for key, chapter, point in catalog_points()
                                       if point['code'])
    with SessionLocal() as db:
        try:
            kp = KnowledgePoint(code=key, name=catalog_point['name'], chapter_code=chapter['code'],
                                chapter_name=chapter['name'], section=catalog_point['section'],
                                sort_order=0, core_competencies=catalog_point['core_competencies'])
            db.add(kp)
            db.flush()
            question = Question(
                original_qid=f'test-exam-{uuid4().hex}', schema_version='v1',
                chapter_code=chapter['code'], chapter_name=chapter['name'], grade=chapter['grade'],
                section=catalog_point['section'], question_type='fill_blank', difficulty=2,
                main_knowledge_point_id=kp.id, question_text='填空测试', options=None,
                correct_answer={'items': []}, reference_answer_raw='1', answer_match_type='exact',
                answer_normalization_rule={}, source_file='test', source_question_number=1,
                source_review_status='reviewed', grading_readiness='machine_ready',
            )
            db.add(question)
            db.flush()
            with _client(db) as client:
                options = client.get(f'/api/v1/exam-points/knowledge/{key}').json()
                default = next(item for item in options if item['is_default'])
                assert default['question_count'] == 1
                assert client.get('/api/v1/questions', params={'exam_point_id': default['id']}).json()['total'] == 1
                original_detail = client.get(f'/api/v1/questions/{question.id}').json()
                default_name = f'默认考点改名-{uuid4().hex}'
                renamed_default = client.put(f"/api/v1/exam-points/{default['id']}", json={
                    'name': default_name,
                })
                assert renamed_default.status_code == 200
                assert renamed_default.json()['question_count'] == 1
                renamed_detail = client.get(f'/api/v1/questions/{question.id}').json()
                assert renamed_detail['exam_point_id'] == default['id']
                assert renamed_detail['exam_point_name'] == default_name
                assert renamed_detail['review_revision'] == original_detail['review_revision']
                listed_default = client.get('/api/v1/questions').json()['items']
                assert listed_default[0]['exam_point_name'] == default_name
                new = client.post('/api/v1/exam-points', json={
                    'knowledge_point_key': key, 'name': f'细分-{uuid4().hex}',
                }).json()
                changed = client.put(f'/api/v1/questions/{question.id}/exam-point', json={
                    'exam_point_id': new['id'], 'expected_review_revision': renamed_detail['review_revision'],
                })
                assert changed.status_code == 200
                assert changed.json()['correct_answer'] == {'items': []}
                assert changed.json()['exam_point_id'] == new['id']
                assert client.delete(f"/api/v1/exam-points/{new['id']}").status_code == 409
                assert client.put(f"/api/v1/exam-points/{new['id']}", json={
                    'name': default_name,
                }).status_code == 409
                custom_name = f'细分考点改名-{uuid4().hex}'
                assert client.put(f"/api/v1/exam-points/{new['id']}", json={
                    'name': custom_name,
                }).status_code == 200
                detail_after_rename = client.get(f'/api/v1/questions/{question.id}').json()
                assert detail_after_rename['exam_point_id'] == new['id']
                assert detail_after_rename['exam_point_name'] == custom_name
                assert detail_after_rename['correct_answer'] == changed.json()['correct_answer']
                assert detail_after_rename['review_revision'] == changed.json()['review_revision']
                listed_custom = client.get('/api/v1/questions').json()['items']
                assert listed_custom[0]['exam_point_name'] == custom_name
                restored = client.put(f'/api/v1/questions/{question.id}/exam-point', json={
                    'exam_point_id': default['id'],
                    'expected_review_revision': changed.json()['review_revision'],
                })
                assert restored.status_code == 200
                assert client.get('/api/v1/questions', params={'exam_point_id': default['id']}).json()['total'] == 1
                assert client.get('/api/v1/questions', params={'exam_point_id': new['id']}).json()['total'] == 0
                assert client.delete(f"/api/v1/exam-points/{new['id']}").status_code == 204
                archived_point = client.post('/api/v1/exam-points', json={
                    'knowledge_point_key': key, 'name': f'归档测试-{uuid4().hex}',
                }).json()
                assert client.put(f'/api/v1/questions/{question.id}/exam-point', json={
                    'exam_point_id': archived_point['id'],
                    'expected_review_revision': restored.json()['review_revision'],
                }).status_code == 200
                assert client.request('DELETE', f'/api/v1/questions/{question.id}', json={
                    'operator_name': '测试老师',
                }).status_code == 200
                assert client.delete(f"/api/v1/exam-points/{archived_point['id']}").status_code == 204
        finally:
            app.dependency_overrides.pop(get_db, None)
            db.rollback()


def test_content_edit_saves_exam_point_and_answer_draft_before_pool_confirmation():
    key, chapter, catalog_point = next((key, chapter, point) for key, chapter, point in catalog_points()
                                       if point['code'])
    with SessionLocal() as db:
        try:
            kp = KnowledgePoint(code=key, name=catalog_point['name'], chapter_code=chapter['code'],
                                chapter_name=chapter['name'], section=catalog_point['section'],
                                sort_order=0, core_competencies=catalog_point['core_competencies'])
            db.add(kp)
            db.flush()
            custom = ExamPoint(knowledge_point_key=key, name=f'编辑考点-{uuid4().hex}',
                               is_default=False, sort_order=99)
            db.add(custom)
            question = Question(
                original_qid=f'test-edit-{uuid4().hex}', schema_version='v1',
                chapter_code=chapter['code'], chapter_name=chapter['name'], grade=chapter['grade'],
                section=catalog_point['section'], question_type='fill_blank', difficulty=2,
                main_knowledge_point_id=kp.id, question_text='原题', options=None,
                reference_answer_raw='旧答案', answer_normalization_rule={},
                source_file='test', source_question_number=1,
                source_review_status='reviewed', grading_readiness='raw_answer_only',
            )
            db.add(question)
            db.flush()
            with _client(db) as client:
                body = {
                    'expected_review_revision': question.review_revision,
                    'original_qid': question.original_qid, 'question_type': 'fill_blank',
                    'difficulty': 2, 'question_text': '计算一半。',
                    'main_knowledge_point_code': key, 'exam_point_id': str(custom.id),
                    'operator_name': '测试教师',
                }
                empty = client.put(f'/api/v1/questions/{question.id}', json=body | {'reference_answer_raw': ''})
                assert empty.status_code == 200, empty.text
                assert empty.json()['grading_readiness'] == 'raw_answer_only'
                assert empty.json()['reference_answer_raw'] == ''
                assert empty.json()['correct_answer'] is None
                assert empty.json()['exam_point_id'] == str(custom.id)
                assert client.post(f'/api/v1/questions/{question.id}/confirm-pool', json={
                    'expected_review_revision': empty.json()['review_revision'], 'reviewer_name': '测试教师',
                }).status_code == 422

                raw_only = client.put(f'/api/v1/questions/{question.id}', json=body | {
                    'expected_review_revision': empty.json()['review_revision'],
                    'reference_answer_raw': r'\(\frac{1}{2}\)',
                })
                assert raw_only.status_code == 200, raw_only.text
                assert raw_only.json()['grading_readiness'] == 'raw_answer_only'
                assert raw_only.json()['reference_answer_raw'] == r'\(\frac{1}{2}\)'
                assert raw_only.json()['correct_answer'] is None
                assert 'answer_items_not_structured' in raw_only.json()['import_issues']
                assert client.post(f'/api/v1/questions/{question.id}/confirm-pool', json={
                    'expected_review_revision': raw_only.json()['review_revision'], 'reviewer_name': '测试教师',
                }).status_code == 422

                partial = client.put(f'/api/v1/questions/{question.id}', json=body | {
                    'expected_review_revision': raw_only.json()['review_revision'],
                    'reference_answer_raw': r'\(\frac{1}{2}\)',
                    'answer_items_draft': [
                        {'item_id': 'sub_1.blank_1', 'subquestion_no': 1, 'blank_no': 1,
                         'answer': r'\frac{1}{2}', 'answer_match_type': 'latex_exact'},
                        {'item_id': 'sub_1.blank_2', 'subquestion_no': 1, 'blank_no': 2,
                         'answer': '', 'answer_match_type': 'exact'},
                    ],
                })
                assert partial.status_code == 200, partial.text
                assert partial.json()['grading_readiness'] == 'raw_answer_only'
                assert partial.json()['correct_answer']['items'][1]['answer'] == ''
                assert 'answer_units_need_review' in partial.json()['import_issues']
                assert client.post(f'/api/v1/questions/{question.id}/confirm-pool', json={
                    'expected_review_revision': partial.json()['review_revision'], 'reviewer_name': '测试教师',
                }).status_code == 422

                draft = client.put(f'/api/v1/questions/{question.id}', json=body | {
                    'expected_review_revision': partial.json()['review_revision'],
                    'reference_answer_raw': r'\(\frac{1}{2}\)',
                    'answer_items': [{'item_id': 'sub_1.blank_1', 'subquestion_no': 1, 'blank_no': 1,
                                      'answer': r'\frac{1}{2}', 'answer_match_type': 'latex_exact'}],
                })
                assert draft.status_code == 200, draft.text
                assert draft.json()['grading_readiness'] == 'raw_answer_only'
                assert draft.json()['correct_answer']['items'][0]['answer_match_type'] == 'latex_exact'
                confirmed = client.post(f'/api/v1/questions/{question.id}/confirm-pool', json={
                    'expected_review_revision': draft.json()['review_revision'], 'reviewer_name': '测试教师',
                })
                assert confirmed.status_code == 200, confirmed.text
                assert confirmed.json()['grading_readiness'] == 'machine_ready'
                withdrawn = client.post(f'/api/v1/questions/{question.id}/withdraw', json={
                    'expected_review_revision': confirmed.json()['review_revision'], 'reviewer_name': '测试教师',
                })
                assert withdrawn.status_code == 200, withdrawn.text
                assert withdrawn.json()['correct_answer'] == confirmed.json()['correct_answer']
                assert withdrawn.json()['grading_readiness'] == 'raw_answer_only'
                db.refresh(question)
                question.answer_normalization_rule = {
                    **question.answer_normalization_rule,
                    'allow_equivalent_fraction': True,
                    'partial_credit': True,
                }
                question.import_issues = ['answer_units_need_review', 'missing_reference_answer']
                db.flush()
                reconfirmed = client.post(f'/api/v1/questions/{question.id}/confirm-pool', json={
                    'expected_review_revision': withdrawn.json()['review_revision'], 'reviewer_name': '测试教师',
                })
                assert reconfirmed.status_code == 200, reconfirmed.text
                assert reconfirmed.json()['answer_normalization_rule']['allow_equivalent_fraction'] is True
                assert reconfirmed.json()['answer_normalization_rule']['partial_credit'] is True
                assert reconfirmed.json()['import_issues'] == []
                withdrawn_again = client.post(f'/api/v1/questions/{question.id}/withdraw', json={
                    'expected_review_revision': reconfirmed.json()['review_revision'], 'reviewer_name': '测试教师',
                })
                assert withdrawn_again.status_code == 200, withdrawn_again.text
                edited = client.put(f'/api/v1/questions/{question.id}', json=body | {
                    'expected_review_revision': withdrawn_again.json()['review_revision'],
                    'reference_answer_raw': r'\(\frac{1}{2}\)',
                    'answer_items': [{'item_id': 'sub_1.blank_1', 'subquestion_no': 1, 'blank_no': 1,
                                      'answer': r'\frac{1}{2}', 'answer_match_type': 'latex_exact'}],
                })
                assert edited.status_code == 200, edited.text
                assert edited.json()['answer_normalization_rule']['allow_equivalent_fraction'] is True
                assert edited.json()['answer_normalization_rule']['partial_credit'] is True
                embedded_options = client.put(f'/api/v1/questions/{question.id}', json=body | {
                    'expected_review_revision': edited.json()['review_revision'],
                    'question_type': 'choice',
                    'question_text': '选出正确答案。\nA．1；B．2；C．3；D．4。',
                    'reference_answer_raw': 'B',
                    'options': None,
                })
                assert embedded_options.status_code == 200, embedded_options.text
                assert embedded_options.json()['question_type'] == 'choice'
                assert embedded_options.json()['options'] is None
                assert embedded_options.json()['grading_readiness'] == 'raw_answer_only'
                db.refresh(question)
                question.options = [{'key': key, 'text': text} for key, text in
                                    zip('ABCD', ['1', '2', '3', '4'])]
                db.flush()
                structured_options = client.put(f'/api/v1/questions/{question.id}', json=body | {
                    'expected_review_revision': embedded_options.json()['review_revision'],
                    'question_type': 'choice',
                    'question_text': '选出正确答案。',
                    'reference_answer_raw': 'B',
                    'options': ['1', '2', '3', '4'],
                })
                assert structured_options.status_code == 200, structured_options.text
                assert structured_options.json()['options'] == [
                    {'key': key, 'text': text} for key, text in zip('ABCD', ['1', '2', '3', '4'])
                ]
                invalid_choice = client.put(f'/api/v1/questions/{question.id}', json=body | {
                    'expected_review_revision': structured_options.json()['review_revision'],
                    'question_type': 'choice', 'question_text': '选出正确答案。',
                    'reference_answer_raw': 'B', 'options': ['1', '2', '3', '4'],
                    'answer_items': [{'item_id': 'sub_1.blank_1', 'subquestion_no': 1,
                                      'blank_no': 1, 'answer': 'E', 'answer_match_type': 'choice'}],
                })
                assert invalid_choice.status_code == 200, invalid_choice.text
                assert client.post(f'/api/v1/questions/{question.id}/confirm-pool', json={
                    'expected_review_revision': invalid_choice.json()['review_revision'],
                    'reviewer_name': '测试教师',
                }).status_code == 422
                inconsistent = client.put(f'/api/v1/questions/{question.id}', json=body | {
                    'expected_review_revision': invalid_choice.json()['review_revision'],
                    'question_type': 'choice', 'question_text': '选出正确答案。',
                    'reference_answer_raw': 'B', 'options': ['1', '2', '3', '4'],
                    'answer_items': [{'item_id': 'sub_1.blank_1', 'subquestion_no': 1,
                                      'blank_no': 1, 'answer': 'A', 'answer_match_type': 'choice'}],
                })
                assert inconsistent.status_code == 200, inconsistent.text
                assert client.post(f'/api/v1/questions/{question.id}/confirm-pool', json={
                    'expected_review_revision': inconsistent.json()['review_revision'],
                    'reviewer_name': '测试教师',
                }).status_code == 422
                consistent = client.put(f'/api/v1/questions/{question.id}', json=body | {
                    'expected_review_revision': inconsistent.json()['review_revision'],
                    'question_type': 'choice', 'question_text': '选出正确答案。',
                    'reference_answer_raw': 'B', 'options': ['1', '2', '3', '4'],
                    'answer_items': [{'item_id': 'sub_1.blank_1', 'subquestion_no': 1,
                                      'blank_no': 1, 'answer': 'B', 'answer_match_type': 'choice'}],
                })
                assert consistent.status_code == 200, consistent.text
                assert client.post(f'/api/v1/questions/{question.id}/confirm-pool', json={
                    'expected_review_revision': consistent.json()['review_revision'],
                    'reviewer_name': '测试教师',
                }).status_code == 200
        finally:
            app.dependency_overrides.pop(get_db, None)
            db.rollback()
