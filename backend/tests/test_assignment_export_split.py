"""Split booklets retain published question numbers and original answer-card identities."""
from copy import deepcopy
from datetime import timedelta
from io import BytesIO
import json
import os
from uuid import UUID, uuid4
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pymupdf as fitz
import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.core.database import get_db
from app.main import app
from app.models import Assignment, AssignmentExportJob as Job, PaperInstance, PaperInstanceItem, Student
from app.services import assignment_export as renderer, assignment_export_jobs as queue, assignment_export_worker as worker
from app.services.answer_card_artifacts import create_artifact
from app.services.assessment import now
from app.services.paper_workflow import PaperConflict
from tests.test_stage6_s1 import context, protected_counts


def class_papers(context, *, codes=('001', '002'), change=None, modules=('required', 'personalized', 'history')):
    db, _, _, original, _ = context
    assignment = Assignment(title='拆分作业', chapter_code='s1')
    db.add(assignment); db.flush()
    papers = []
    for student_index, code in enumerate(codes):
        student = Student(student_code=code, display_name='PRIVATE_NAME', class_name='split-test')
        db.add(student); db.flush()
        paper = PaperInstance(assignment_id=assignment.id, student_id=student.id, version_no=1,
            status='draft', instance_code='SPLIT-' + uuid4().hex)
        db.add(paper); db.flush()
        for number, module in enumerate(modules, 1):
            item = PaperInstanceItem(paper_instance_id=paper.id, question_id=original.question_id, order_no=number,
                question_snapshot={'question_type': 'fill_blank', 'question_text': 'COMMON_REQUIRED' if module == 'required' else f'{module.upper()}_{code}'},
                options_snapshot=None, answer_snapshot=deepcopy(original.answer_snapshot),
                answer_rule_snapshot=deepcopy(original.answer_rule_snapshot), knowledge_point_snapshot={},
                selection_audit={'source_module': module})
            if change and student_index == 1 and module == 'required':
                change(item)
            db.add(item)
        db.flush(); paper.status = 'published'; paper.published_at = now(); db.flush()
        papers.append(paper)
    db.commit()
    return assignment, papers


def test_personalized_packet_keeps_all_frozen_answer_pages_and_original_numbers(context):
    db, _, _, _, _ = context
    assignment, papers = class_papers(context)
    original_cards = [create_artifact(db, paper.id, 1)[0] for paper in papers]
    before = protected_counts(db)
    filename, bundles = renderer.prepare_export(db, assignment.id, 'personalized')
    assert filename == '拆分作业-个性作业.zip'
    assert [bundle['filename'] for bundle in bundles] == ['001/拆分作业-001.pdf', '002/拆分作业-002.pdf']
    assert len(bundles) == 2
    for bundle, card, paper in zip(bundles, original_cards, papers):
        view = bundle['view']
        assert bundle['exportKind'] == 'personalized'
        assert [item['order_no'] for item in view['items']] == [2, 3]
        assert [slot['order_no'] for slot in view['answer_slots']] == [1, 2, 3]
        assert view['instance_code'] == paper.instance_code
        assert len(bundle['answerPages']) == card.total_pages
        assert create_artifact(db, paper.id, 1)[0].id == card.id
        assert 'COMMON_REQUIRED' not in json.dumps(view['items'])
        assert 'PRIVATE_OTHER_ANSWER' not in json.dumps(bundle)
    assert protected_counts(db) == before


def test_required_is_one_student_safe_booklet_without_any_student_identity_or_card(context):
    db, _, _, _, _ = context
    assignment, _ = class_papers(context)
    filename, bundles = renderer.prepare_export(db, assignment.id, 'required')
    assert filename == '拆分作业-必做题.pdf'
    assert len(bundles) == 1 and bundles[0]['answerPages'] == []
    view = bundles[0]['view']
    assert [item['order_no'] for item in view['items']] == [1]
    assert view['student_code'] == view['instance_code'] == '' and view['answer_slots'] == []
    assert 'PRIVATE_NAME' not in json.dumps(bundles)


@pytest.mark.parametrize('change', [
    lambda item: setattr(item, 'question_snapshot', {'question_type': 'fill_blank', 'question_text': 'DIFFERENT'}),
    lambda item: setattr(item, 'options_snapshot', {'A': 'DIFFERENT'}),
    lambda item: setattr(item, 'order_no', 4),
    lambda item: setattr(item, 'selection_audit', {'source_module': 'history'}),
])
def test_required_mismatch_reports_student_and_does_not_queue_wrong_common_booklet(context, change):
    db, _, _, _, _ = context
    assignment, _ = class_papers(context, change=change)
    with pytest.raises(PaperConflict, match='不一致.*001.*002'):
        queue.create(db, assignment.id, 'required')
    assert not list(db.scalars(select(Job).where(Job.assignment_id == assignment.id)))
    # Different required papers do not prevent distributing each student's own answer card.
    assert queue.create(db, assignment.id, 'personalized')['export_kind'] == 'personalized'


def test_missing_modules_and_no_required_questions_have_explicit_errors(context):
    db, _, _, _, _ = context
    assignment, _ = class_papers(context, modules=('personalized', 'history'))
    with pytest.raises(PaperConflict, match='没有必做题'):
        queue.create(db, assignment.id, 'required')
    old, _ = class_papers(context, codes=('003',), modules=('unclassified',))
    for kind in ('required', 'personalized'):
        with pytest.raises(PaperConflict, match='缺少题目模块记录'):
            queue.create(db, old.id, kind)


def test_no_personal_questions_still_exports_students_complete_answer_card(context):
    db, _, _, _, _ = context
    assignment, _ = class_papers(context, modules=('required',))
    _, bundles = renderer.prepare_export(db, assignment.id, 'personalized')
    assert len(bundles) == 2
    assert all(not bundle['view']['items'] and bundle['answerPages'] for bundle in bundles)


@pytest.mark.parametrize('conflicting_codes', [('A/B', 'A\\B'), ('CON', '_CON')])
def test_unsafe_student_folders_cannot_escape_or_collide(context, conflicting_codes):
    db, _, _, _, _ = context
    assignment, _ = class_papers(context, codes=('../A', 'NUL'))
    _, bundles = renderer.prepare_export(db, assignment.id, 'personalized')
    assert all(name.count('/') == 1 for name in [b['filename'] for b in bundles])
    assert any(b['filename'].startswith('_NUL/') for b in bundles)
    duplicate, _ = class_papers(context, codes=conflicting_codes)
    with pytest.raises(PaperConflict, match='重复文件名'):
        renderer.prepare_export(db, duplicate.id, 'personalized')


def test_both_modes_queue_independently_recover_download_correct_types_and_cleanup(context, monkeypatch, tmp_path):
    db, factory, _, _, _ = context
    assignment, _ = class_papers(context)
    monkeypatch.setattr(get_settings(), 'assignment_export_dir', tmp_path)
    app.dependency_overrides[get_db] = lambda: db
    def fake_render(bundles, **kwargs):
        target = tmp_path / ('math-assignment-' + uuid4().hex + '.tmp')
        if bundles[0]['exportKind'] == 'required':
            target.write_bytes(b'%PDF-1.7 fixture')
        else:
            with ZipFile(target, 'w') as archive:
                for bundle in bundles:
                    archive.writestr(bundle['filename'], b'%PDF-1.7 fixture')
        kwargs['progress']('rendering', len(bundles))
        return target
    try:
        client = TestClient(app)
        base = f'/api/v1/assignments/{assignment.id}/export-jobs'
        ids = {}
        for kind, count in [('required', 1), ('personalized', 2)]:
            response = client.post(base, json={'export_kind': kind})
            assert response.status_code == 202, response.text
            value = response.json(); ids[kind] = value['id']
            assert value['total_count'] == count and value['export_kind'] == kind
        assert len(set(ids.values())) == 2
        for kind in ids:
            assert client.post(base, json={'export_kind': kind}).json()['id'] == ids[kind]
            assert client.get(base, params={'export_kind': kind}).json()['items'][0]['id'] == ids[kind]
            assert db.get(Job, UUID(ids[kind])).status == 'queued'
        assert client.post(base, json={'export_kind': 'unsafe'}).status_code == 422
        assert worker.process_one(factory, render=fake_render)
        assert worker.process_one(factory, render=fake_render)
        db.expire_all()
        for kind, extension, media in [('required', '.pdf', 'application/pdf'), ('personalized', '.zip', 'application/zip')]:
            job = db.get(Job, UUID(ids[kind]))
            assert job.status == 'completed' and job.storage_key.endswith(extension)
            download = client.get(f'{base}/{job.id}/download')
            assert download.status_code == 200 and download.headers['content-type'] == media
            if kind == 'personalized':
                with ZipFile(BytesIO(download.content)) as archive:
                    assert archive.namelist() == ['001/拆分作业-001.pdf', '002/拆分作业-002.pdf']
            assert queue.create(db, assignment.id, kind)['id'] == str(job.id)
            job.expires_at = now() - timedelta(seconds=1)
        db.commit()
        orphan = tmp_path / f'{uuid4()}-{uuid4()}.pdf'
        orphan.write_bytes(b'old crashed PDF'); os.utime(orphan, (0, 0))
        unrelated = tmp_path / 'keep.pdf'; unrelated.write_bytes(b'keep')
        assert worker.cleanup(factory) == 3
        assert unrelated.is_file()
        unrelated.unlink()
        assert not list(tmp_path.iterdir())
    finally:
        app.dependency_overrides.clear()


def test_replacing_one_export_mode_does_not_cancel_the_other(context):
    db, _, _, _, _ = context
    assignment, _ = class_papers(context)
    required = queue.create(db, assignment.id, 'required')
    personal = queue.create(db, assignment.id, 'personalized')
    db.commit()
    assignment.title = '更新后的作业'; db.commit()
    replacement = queue.create(db, assignment.id, 'required')
    assert replacement['id'] != required['id']
    assert db.get(Job, UUID(required['id'])).status == 'stale'
    assert db.get(Job, UUID(personal['id'])).status == 'queued'


def test_real_split_pdfs_have_only_selected_questions_and_original_answer_cards(context, tmp_path):
    db, _, _, _, _ = context
    assignment, papers = class_papers(context)
    _, common = renderer.prepare_export(db, assignment.id, 'required')
    path = renderer.render_pdf(common, directory=tmp_path)
    try:
        with fitz.open(path) as document:
            assert len(document) == 1, [page.get_text() for page in document]
            text = ''.join(page.get_text() for page in document)
            assert 'COMMON_REQUIRED' in text and 'SPLIT-' not in text
            assert 'PERSONALIZED_' not in text and 'HISTORY_' not in text
    finally:
        path.unlink(missing_ok=True)
    _, personal = renderer.prepare_export(db, assignment.id, 'personalized')
    path = renderer.render_zip(personal, directory=tmp_path)
    try:
        with ZipFile(path) as archive:
            for bundle, paper in zip(personal, papers):
                with fitz.open(stream=archive.read(bundle['filename']), filetype='pdf') as document:
                    text = ''.join(page.get_text() for page in document)
                    assert f"PERSONALIZED_{bundle['view']['student_code']}" in text
                    assert f"HISTORY_{bundle['view']['student_code']}" in text
                    assert 'COMMON_REQUIRED' not in text
                    assert len(document) == 1 + len(bundle['answerPages'])
                    assert paper.instance_code in text.replace('\n', '')
                    assert 'PRIVATE_OTHER_ANSWER' not in text
    finally:
        path.unlink(missing_ok=True)


@pytest.mark.parametrize('line_count', [27, 70])
def test_required_long_question_flows_from_title_page_without_losing_content(context, tmp_path, line_count):
    db, _, _, _, _ = context
    assignment, _ = class_papers(context, modules=('required',))
    _, bundles = renderer.prepare_export(db, assignment.id, 'required')
    lines = [f'REQUIRED_LINE_{number:03d}' for number in range(1, line_count + 1)]
    bundles[0]['view']['items'][0]['question_snapshot']['question_text'] = '\n'.join(lines)
    path = renderer.render_pdf(bundles, directory=tmp_path)
    try:
        with fitz.open(path) as document:
            pages = [page.get_text() for page in document]
            assert len(pages) > 1
            assert lines[0] in pages[0], pages
            text = '\n'.join(pages)
            assert all(text.count(line) == 1 for line in lines), pages
            assert all(any(line in page for line in lines) for page in pages), pages
    finally:
        path.unlink(missing_ok=True)


@pytest.mark.parametrize('kind', ['required', 'personalized', 'full'])
def test_question_layout_update_replaces_cached_export_without_changing_answer_cards(context, monkeypatch, tmp_path, kind):
    db, _, _, _, _ = context
    assignment, papers = class_papers(context)
    cards = [create_artifact(db, paper.id, 1)[0].id for paper in papers]
    monkeypatch.setattr(get_settings(), 'assignment_export_dir', tmp_path)
    initial = queue.create(db, assignment.id, kind)
    job = db.get(Job, UUID(initial['id']))
    job.status = 'completed'
    job.completed_count = job.total_count
    job.storage_key = f"{job.id}{renderer.export_format(kind)[0]}"
    job.expires_at = now() + timedelta(hours=1)
    (tmp_path / job.storage_key).write_bytes(b'previous layout')
    db.commit()
    assert queue.create(db, assignment.id, kind)['id'] == initial['id']

    monkeypatch.setattr(renderer, 'PRINT_LAYOUT_VERSION', 'next-question-layout')
    assert queue.view(db, job)['status'] == 'stale'
    replacement = queue.create(db, assignment.id, kind)
    assert replacement['id'] != initial['id']
    assert replacement['status'] == 'queued'
    assert [create_artifact(db, paper.id, 1)[0].id for paper in papers] == cards
