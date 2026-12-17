from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from io import BytesIO
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.database import SessionLocal, get_db
from app.main import app
from app.models import KnowledgePoint, PaperInstance, PaperInstanceItem, Question, Student
from app.services.assets import cleanup_orphan_teacher_assets


@pytest.fixture
def db():
    with SessionLocal() as session:
        try:
            yield session
        finally:
            session.rollback()


@pytest.fixture
def client(db):
    app.dependency_overrides[get_db] = lambda: db
    try:
        with TestClient(app) as value:
            yield value
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.fixture
def catalog_question(db):
    """An existing catalog row for edit, review, and archive tests."""
    knowledge_point = db.scalar(select(KnowledgePoint).order_by(KnowledgePoint.code))
    question = Question(
        original_qid=f'q.catalog.test.{uuid4().hex[:12]}',
        schema_version='catalog-test-v1',
        chapter_code=knowledge_point.chapter_code,
        chapter_name=knowledge_point.chapter_name,
        grade='六年级上册', section='测试', question_type='fill_blank', difficulty=3,
        main_knowledge_point_id=knowledge_point.id,
        question_text='计算：1+1=____。', reference_answer_raw='2',
        answer_normalization_rule={}, core_literacy='运算能力',
        source_file='catalog_test_fixture', source_question_number=1,
        source_review_status='reviewed', grading_readiness='raw_answer_only',
        import_issues=['answer_items_not_structured'],
    )
    db.add(question)
    db.flush()
    return question


def test_single_question_creation_starts_pending(client, db):
    knowledge_point = db.scalar(select(KnowledgePoint).order_by(KnowledgePoint.code))
    before = db.scalar(select(func.count(Question.id)))
    response = client.post('/api/v1/questions', json={
        'question_type': 'fill_blank', 'difficulty': 3,
        'question_text': '1+1=____。', 'reference_answer_raw': '2',
        'main_knowledge_point_code': knowledge_point.code, 'operator_name': '测试教师',
    })
    assert response.status_code == 201, response.text
    assert response.json()['grading_readiness'] == 'raw_answer_only'
    assert response.json()['reference_answer_raw'] == '2'
    assert response.json()['correct_answer'] is None
    assert db.scalar(select(func.count(Question.id))) == before + 1
    schema = client.get('/openapi.json').json()
    assert 'post' in schema['paths']['/api/v1/questions']


def test_teacher_can_review_edit_and_archive_existing_question(client, db, catalog_question):
    knowledge_point = db.get(KnowledgePoint, catalog_question.main_knowledge_point_id)
    qid = catalog_question.original_qid
    before = int(db.scalar(
        select(func.count(Question.id)).where(Question.archived_at.is_(None))
    ) or 0)
    body = client.get(f'/api/v1/questions/{catalog_question.id}').json()
    question_id = body['id']
    assert body['original_qid'] == qid
    assert body['grading_readiness'] == 'raw_answer_only'
    assert body['source_number_kind'] == 'original_number'
    assert body['source_original_number'] is None

    promoted = client.post(f'/api/v1/questions/{question_id}/promote', json={
        'expected_review_revision': body['review_revision'],
        'reviewer_name': '测试教师',
        'items': [{'item_id': '1', 'answer': '2', 'answer_match_type': 'numeric'}],
    })
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()['grading_readiness'] == 'machine_ready'
    assert client.get('/api/v1/questions', params={'keyword': qid}).json()['total'] == 1

    alternative_knowledge_point = next(
        item for item in db.scalars(select(KnowledgePoint).order_by(KnowledgePoint.code))
        if item.id != knowledge_point.id
        and item.chapter_code == knowledge_point.chapter_code
    )
    updated = client.put(f'/api/v1/questions/{question_id}', json={
        'expected_review_revision': promoted.json()['review_revision'],
        'original_qid': qid,
        'question_type': 'fill_blank',
        'difficulty': 4,
        'section': '教师编辑测试',
        'grade': '错误年级',
        'question_text': '计算：1+2=____。',
        'reference_answer_raw': '3',
        'main_knowledge_point_code': alternative_knowledge_point.code,
        'core_literacy': '待标注',
        'solution': '直接计算得到 3。',
        'wrong_analysis': '注意加法符号。',
        'estimated_score_rate': '65%',
        'operator_name': '测试教师',
        'assets': [],
    })
    assert updated.status_code == 200, updated.text
    edited = updated.json()
    assert edited['difficulty'] == 4
    assert edited['question_text'] == '计算：1+2=____。'
    assert edited['grading_readiness'] == 'raw_answer_only'
    assert edited['correct_answer'] is None
    assert edited['main_knowledge_point']['code'] == alternative_knowledge_point.code
    assert edited['section'] == alternative_knowledge_point.section
    assert edited['grade'] == '六年级上册'
    assert edited['core_literacy'] == '、'.join(alternative_knowledge_point.core_competencies)
    assert edited['estimated_score_rate'] == '65%'
    assert edited['review_history'][-1]['type'] == 'content_updated'

    deleted = client.request(
        'DELETE',
        f'/api/v1/questions/{question_id}',
        json={'operator_name': '测试教师'},
    )
    assert deleted.status_code == 200, deleted.text
    assert client.get(f'/api/v1/questions/{question_id}').status_code == 404
    assert client.get('/api/v1/questions', params={'keyword': qid}).json()['total'] == 0
    assert int(db.scalar(
        select(func.count(Question.id)).where(Question.archived_at.is_(None))
    ) or 0) == before - 1
    archived = db.get(Question, body['id'])
    assert archived is not None and archived.archived_by == '本地开发'


def test_teacher_can_upload_images_when_editing_existing_question(client, db, catalog_question, tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, 'teacher_asset_dir', tmp_path)
    monkeypatch.setattr(
        settings,
        'public_teacher_asset_base_url',
        'http://testserver/assets/teacher',
    )

    image_bytes = BytesIO()
    Image.new('RGB', (320, 180), color=(245, 248, 252)).save(image_bytes, format='JPEG')
    uploaded = client.post(
        '/api/v1/questions/assets',
        files={'file': ('geometry.jpg', image_bytes.getvalue(), 'image/jpeg')},
    )
    assert uploaded.status_code == 201, uploaded.text
    asset = uploaded.json()
    assert asset['path'].startswith('assets/teacher/')
    assert asset['path'].endswith('.png')
    assert (tmp_path / asset['path'].split('/')[-1]).is_file()

    knowledge_point = db.scalar(select(KnowledgePoint).order_by(KnowledgePoint.code))
    updated = client.put(f'/api/v1/questions/{catalog_question.id}', json={
        'expected_review_revision': catalog_question.review_revision,
        'question_type': 'fill_blank',
        'difficulty': 3,
        'section': '图片题测试',
        'question_text': '观察下图并填空。',
        'reference_answer_raw': '1',
        'main_knowledge_point_code': knowledge_point.code,
        'operator_name': '测试教师',
        'assets': [{'path': asset['path']}],
    })
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body['has_image'] is True
    assert body['asset_count'] == 1
    assert f"[ASSET:{asset['path']}]" in body['question_text']
    assert body['assets'][0]['web_url'] == asset['web_url']
    referenced_delete = client.delete(
        f"/api/v1/questions/assets/{asset['path'].split('/')[-1]}"
    )
    assert referenced_delete.status_code == 409

    orphan_bytes = BytesIO()
    Image.new('RGB', (80, 60), color='white').save(orphan_bytes, format='PNG')
    orphan = client.post(
        '/api/v1/questions/assets',
        files={'file': ('orphan.png', orphan_bytes.getvalue(), 'image/png')},
    ).json()
    orphan_target = tmp_path / orphan['path'].split('/')[-1]
    assert orphan_target.is_file()
    assert client.delete(
        f"/api/v1/questions/assets/{orphan_target.name}"
    ).status_code == 204
    assert not orphan_target.exists()

    stale_orphan = client.post(
        '/api/v1/questions/assets',
        files={'file': ('stale-orphan.png', orphan_bytes.getvalue(), 'image/png')},
    ).json()
    stale_target = tmp_path / stale_orphan['path'].split('/')[-1]
    stale_timestamp = (
        datetime.now(timezone.utc) - timedelta(hours=2)
    ).timestamp()
    os.utime(stale_target, (stale_timestamp, stale_timestamp))
    monkeypatch.setattr(settings, 'teacher_asset_orphan_grace_hours', 1)
    assert cleanup_orphan_teacher_assets(db) == 1
    assert not stale_target.exists()

    invalid = client.post(
        '/api/v1/questions/assets',
        files={'file': ('fake.png', b'not-an-image', 'image/png')},
    )
    assert invalid.status_code == 422


def test_imported_question_images_survive_content_edit(client, db):
    candidates = [
        question for question in db.scalars(select(Question).where(
            Question.archived_at.is_(None),
            Question.has_image.is_(True),
            Question.question_type != 'choice',
        ))
        if question.assets
        and all(asset.get('path', '').startswith('assets/rational/') for asset in question.assets)
    ]
    question = max(candidates, key=lambda item: len(item.assets or []))
    before = client.get(f'/api/v1/questions/{question.id}').json()
    updated = client.put(f'/api/v1/questions/{question.id}', json={
        'expected_review_revision': before['review_revision'],
        'original_qid': before['original_qid'],
        'question_type': before['question_type'],
        'difficulty': before['difficulty'],
        'section': before['section'],
        'question_text': before['question_text'],
        'reference_answer_raw': before['reference_answer_raw'],
        'main_knowledge_point_code': before['main_knowledge_point']['code'],
        'solution': before['solution'],
        'wrong_analysis': before['wrong_analysis'],
        'operator_name': '测试教师',
        'assets': [{'path': asset['path']} for asset in before['assets']],
    })
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body['question_text'] == before['question_text'].strip()
    assert [asset['path'] for asset in body['assets']] == [
        asset['path'] for asset in before['assets']
    ]


def test_archiving_referenced_question_preserves_paper_snapshot(client, db):
    item = db.scalar(select(PaperInstanceItem).limit(1))
    assert item is not None
    paper_id = item.paper_instance_id
    original_snapshot = item.question_snapshot
    deleted = client.request(
        'DELETE',
        f'/api/v1/questions/{item.question_id}',
        json={'operator_name': '测试教师'},
    )
    assert deleted.status_code == 200, deleted.text
    paper = client.get(f'/api/v1/paper-instances/{paper_id}')
    assert paper.status_code == 200, paper.text
    matching = next(value for value in paper.json()['items'] if value['id'] == str(item.id))
    assert matching['question_snapshot'] == original_snapshot


def test_teacher_can_create_and_archive_student_with_history_preserved(client, db):
    code = f'T{uuid4().hex[:10]}'
    created = client.post('/api/v1/students', json={
        'student_code': code,
        'display_name': '新增学生',
        'class_name': '六年级测试班',
    })
    assert created.status_code == 201, created.text
    body = created.json()
    student_id = body['id']
    assert body['is_demo'] is False and body['attempt_count'] == 0
    assert client.post('/api/v1/students', json={
        'student_code': code,
        'display_name': '重复学生',
        'class_name': '测试班',
    }).status_code == 409
    assert any(
        item['id'] == body['id']
        for item in client.get('/api/v1/students', params={'page_size': 100}).json()['items']
    )
    deleted = client.request(
        'DELETE',
        f'/api/v1/students/{student_id}',
        json={'operator_name': '测试教师'},
    )
    assert deleted.status_code == 200, deleted.text
    assert client.get(f'/api/v1/students/{student_id}').status_code == 404
    archived = db.get(Student, body['id'])
    assert archived is not None and archived.archived_by == '本地开发'

    paper = db.scalar(select(PaperInstance).limit(1))
    assert paper is not None
    referenced_student = db.get(Student, paper.student_id)
    assert referenced_student is not None
    archived_existing = client.request(
        'DELETE',
        f'/api/v1/students/{referenced_student.id}',
        json={'operator_name': '测试教师'},
    )
    assert archived_existing.status_code == 200, archived_existing.text
    historical_paper = client.get(f'/api/v1/paper-instances/{paper.id}')
    assert historical_paper.status_code == 200, historical_paper.text
    assert historical_paper.json()['student_id'] == str(referenced_student.id)
