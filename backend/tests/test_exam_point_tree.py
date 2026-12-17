from __future__ import annotations

from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.database import SessionLocal, get_db
from app.main import app
from app.models import ExamPoint, KnowledgePoint, Question
from app.services.exam_point_catalog import catalog_points, chapter_key
from app.services.knowledge_catalog import load_catalog


def _client(session: Session) -> TestClient:
    app.dependency_overrides[get_db] = lambda: session
    return TestClient(app)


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
        finally:
            app.dependency_overrides.pop(get_db, None)
            db.rollback()
