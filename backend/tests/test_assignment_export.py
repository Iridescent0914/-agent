from copy import deepcopy
from io import BytesIO
import json
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

from fastapi.testclient import TestClient
from PIL import Image
import pymupdf as fitz
import pytest

from app.core.config import get_settings
from app.core.database import get_db
from app.main import app
from app.models import Assignment, PaperInstance, PaperInstanceItem, Student
from app.services import assignment_export as service
from app.services.assessment import now
from app.services.paper_workflow import PaperConflict
from tests.test_stage6_s1 import context, protected_counts


def additional_paper(db, paper, item, *, student=None, version=1, status='published', invalidated=False):
    if student is None:
        student = Student(student_code='EX' + uuid4().hex[:20], display_name='fixture', class_name='export-test')
        db.add(student)
        db.flush()
    result = PaperInstance(assignment_id=paper.assignment_id, student_id=student.id, version_no=version,
                           status='draft', instance_code='EX-' + uuid4().hex if status == 'published' else None,
                           invalidated_at=now() if invalidated else None, published_at=now() if status == 'published' else None)
    db.add(result)
    db.flush()
    db.add(PaperInstanceItem(paper_instance_id=result.id, question_id=item.question_id, order_no=item.order_no,
        question_snapshot=deepcopy(item.question_snapshot), answer_snapshot=deepcopy(item.answer_snapshot),
        answer_rule_snapshot=deepcopy(item.answer_rule_snapshot), knowledge_point_snapshot={}, selection_audit={}))
    db.flush()
    result.status = status
    db.flush()
    return result


def test_export_snapshot_reuses_frozen_cards_and_excludes_superseded_versions(context):
    db, _, paper, item, _ = context
    before = protected_counts(db)
    assignment = db.get(Assignment, paper.assignment_id)
    assignment.title = '单元练习/第一课'
    paper.invalidated_at = now(); paper.invalidation_type = 'superseded'
    db.flush()
    newer = additional_paper(db, paper, item, student=db.get(Student, paper.student_id), version=2)
    filename, bundles = service.prepare_export(db, assignment.id)
    assert filename == '单元练习_第一课-全部学生.zip'
    assert len(bundles) == 1 and bundles[0]['view']['paper_instance_id'] == str(newer.id)
    assert bundles[0]['filename'] == f'单元练习_第一课-{db.get(Student, paper.student_id).student_code}.pdf'
    assert bundles[0]['answerPages'] and bundles[0]['answerPages'][0].startswith('data:image/svg+xml;base64,')
    serialized = json.dumps(bundles)
    for secret in ('PRIVATE_REFERENCE_RAW', 'PRIVATE_SOLUTION', 'PRIVATE_OTHER_ANSWER', 'correct_answer', 'answer_snapshot'):
        assert secret not in serialized
    assert service.prepare_export(db, assignment.id) == (filename, bundles)
    assert protected_counts(db) == before


def test_export_reads_all_students_beyond_table_pagination(context, monkeypatch):
    db, _, paper, item, _ = context
    monkeypatch.setattr(get_settings(), 'stage6_enabled', False)
    for _ in range(51):
        additional_paper(db, paper, item)
    _, bundles = service.prepare_export(db, paper.assignment_id)
    assert len(bundles) == 52
    assert len({bundle['filename'] for bundle in bundles}) == 52


@pytest.mark.parametrize('state', ['empty', 'draft', 'withdrawn', 'revision_draft', 'archived'])
def test_unconfirmed_or_unavailable_students_block_export(context, state):
    db, _, paper, item, _ = context
    if state == 'empty':
        empty = Assignment(title='empty', chapter_code='s1'); db.add(empty); db.flush()
        assignment_id = empty.id
    else:
        assignment_id = paper.assignment_id
        if state == 'draft':
            additional_paper(db, paper, item, status='draft')
        elif state == 'withdrawn':
            paper.invalidated_at = now()
        elif state == 'revision_draft':
            additional_paper(db, paper, item, student=db.get(Student, paper.student_id), version=2, status='draft')
        else:
            db.get(Student, paper.student_id).archived_at = now()
    db.flush()
    with pytest.raises(PaperConflict):
        service.prepare_export(db, assignment_id)


def test_atomic_download_headers_and_cleanup_and_concurrent_withdrawal(context, monkeypatch, tmp_path):
    from app.services import assignment_export_worker as worker
    db, factory, paper, _, _ = context
    path = tmp_path / 'packet.zip'
    monkeypatch.setattr(get_settings(), 'assignment_export_dir', tmp_path)
    def render(bundles, **kwargs):
        kwargs['progress']('rendering', len(bundles))
        with ZipFile(path, 'w') as archive:
            for bundle in bundles:
                archive.writestr(bundle['filename'], b'%PDF-1.7 fixture')
        return path
    monkeypatch.setattr(service, 'render_zip', render)
    app.dependency_overrides[get_db] = lambda: db
    try:
        client = TestClient(app)
        base = f'/api/v1/assignments/{paper.assignment_id}/export-jobs'
        assert client.post(f'/api/v1/assignments/{paper.assignment_id}/export').status_code == 410
        submitted = client.post(base)
        assert submitted.status_code == 202 and submitted.json()['status'] == 'queued'
        job_id = submitted.json()['id']
        assert client.get(base + '/' + job_id + '/download').status_code == 409
        assert worker.process_one(factory, render=render)
        response = client.get(base + '/' + job_id + '/download')
        assert response.status_code == 200
        assert response.headers['content-type'] == 'application/zip'
        assert 'filename*=utf-8' in response.headers['content-disposition']
        assert response.headers['cache-control'] == 'no-store'
        with ZipFile(BytesIO(response.content)) as archive:
            assert len(archive.namelist()) == 1 and archive.namelist()[0].endswith('.pdf')
        assert client.get(base + '/' + job_id + '/download').content == response.content
        assert client.post(base).json()['id'] == job_id  # Completed result reused.
        assignment = db.get(Assignment, paper.assignment_id)
        original_title = assignment.title
        assignment.title = original_title + ' temporary'; db.commit()
        newer = client.post(base).json()['id']
        assert newer != job_id
        client.post(base + '/' + newer + '/cancel')
        assignment.title = original_title; db.commit()
        assert client.post(base).json()['id'] == job_id
        assert client.get(base).json()['items'][0]['id'] == job_id
        paper.invalidated_at = now(); db.flush(); db.commit()
        assert client.get(base + '/' + job_id).json()['status'] == 'stale'
        assert client.get(base + '/' + job_id + '/download').status_code == 409
    finally:
        app.dependency_overrides.clear()


def test_real_chromium_zip_contains_full_student_pdf_and_separate_a4_answer_pages(context, monkeypatch, tmp_path):
    pytest.importorskip('playwright.sync_api')
    if not Path('/usr/bin/chromium').is_file():
        pytest.skip('Docker Chromium integration')
    db, _, paper, item, _ = context
    monkeypatch.setattr(get_settings(), 'print_frontend_url', 'http://frontend:5173')
    monkeypatch.setattr(get_settings(), 'print_chromium_executable', '/usr/bin/chromium')
    monkeypatch.setattr(get_settings(), 'web_asset_dir', tmp_path)
    with Image.new('RGB', (40, 40), 'black') as diagram:
        diagram.save(tmp_path / 'diagram.png')
    additional_paper(db, paper, item)
    # Exercise asynchronous math rendering too; no real answers/model calls.
    _, bundles = service.prepare_export(db, paper.assignment_id)
    bundles[0]['view']['items'][0]['question_snapshot']['question_text'] = r'PRINT_QUESTION $\frac{1}{2}$ [ASSET:assets/diagram.png]'
    bundles[0]['view']['items'][0]['assets'] = [{'path': 'assets/diagram.png', 'web_url': get_settings().public_asset_base_url.rstrip('/') + '/diagram.png', 'conversion_status': 'converted'}]
    progress = []
    path = service.render_zip(bundles, directory=tmp_path, progress=lambda phase, done: progress.append((phase, done)), heartbeat=lambda: True)
    assert progress == [('rendering', 0), ('rendering', 1), ('rendering', 2), ('packaging', 2)]
    try:
        with ZipFile(path) as archive:
            assert archive.namelist() == [bundle['filename'] for bundle in bundles]
            with fitz.open(stream=archive.read(archive.namelist()[0]), filetype='pdf') as document:
                assert len(document) == 1 + len(bundles[0]['answerPages'])
                assert 'PRINT_QUESTION' in document[0].get_text()
                assert len(document[0].get_images()) >= 1
                assert 'PRIVATE_OTHER_ANSWER' not in ''.join(page.get_text() for page in document)
                for page in document:
                    assert abs(page.rect.width - 595.28) < 1 and abs(page.rect.height - 841.89) < 1
            with fitz.open(stream=archive.read(archive.namelist()[1]), filetype='pdf') as other:
                assert bundles[1]['view']['student_code'] in other[0].get_text().replace('\n', '')
                assert 'PRINT_QUESTION' not in other[0].get_text()
    finally:
        path.unlink(missing_ok=True)
