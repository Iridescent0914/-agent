"""Render the existing student print page; never build PDFs from teacher data."""
from __future__ import annotations

import base64
import asyncio
import json
import mimetypes
from contextlib import nullcontext
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from time import monotonic
from urllib.parse import unquote, urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

from sqlalchemy import select

from app.core.config import get_settings
from app.models import Assignment, PaperInstance, Student
from app.services.answer_card_artifacts import artifact_page_svg, create_artifact
from app.services.paper_workflow import PaperConflict
from app.services.print_view import build_print_view


class ExportUnavailable(RuntimeError):
    pass


class ExportInterrupted(RuntimeError):
    """Lease lost, cancellation or orderly shutdown; never publish this attempt."""


EXPORT_FORMATS = {
    'full': ('.zip', 'application/zip'),
    'required': ('.pdf', 'application/pdf'),
    'personalized': ('.zip', 'application/zip'),
}

# Question-page CSS revisions invalidate downloads without changing frozen answer cards.
PRINT_LAYOUT_VERSION = 'question-flow-v2'


def export_format(kind):
    if kind not in EXPORT_FORMATS:
        raise ValueError('导出类型无效')
    return EXPORT_FORMATS[kind]


def filename_part(value: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', '_', value).strip().rstrip('. ')[:80] or '未命名'


def export_papers(db, assignment_id):
    assignment = db.get(Assignment, assignment_id)
    if assignment is None:
        raise LookupError("作业不存在")
    papers = list(db.scalars(select(PaperInstance).where(PaperInstance.assignment_id == assignment_id)
                             .order_by(PaperInstance.student_id, PaperInstance.version_no)))
    students = {paper.student_id for paper in papers}
    active = [paper for paper in papers if paper.status == 'published' and paper.invalidated_at is None]
    if not students or any(paper.status == 'draft' for paper in papers) or len(active) != len(students):
        raise PaperConflict("请先确认并发布所有学生的试卷；存在草稿、未发布或已撤回试卷时不能导出全部学生")
    if len({paper.student_id for paper in active}) != len(students):
        raise PaperConflict("学生的有效试卷版本不唯一，请刷新并核对")
    return assignment, active


def split_views(db, papers, kind):
    """Split only published module assignments, never mutable question-bank flags."""
    views = [build_print_view(db, paper.id).model_dump(mode='json') for paper in papers]
    unknown = [view['student_code'] for view in views
               if any(slot['source_module'] == 'unclassified' for slot in view['answer_slots'])]
    if unknown:
        raise PaperConflict('以下学生的历史试卷缺少题目模块记录，无法安全拆分，请重新组卷：' + '、'.join(unknown[:10]))
    if kind == 'required':
        def required_content(view):
            slots = {slot['order_no']: slot for slot in view['answer_slots'] if slot['source_module'] == 'required'}
            return [{'order_no': item['order_no'], 'question_snapshot': item['question_snapshot'],
                     'options_snapshot': item['options_snapshot'], 'assets': item['assets'],
                     'answer_slot': slots[item['order_no']]}
                    for item in view['items'] if item['order_no'] in slots]
        reference = min(views, key=lambda view: view['student_code'])
        common = required_content(reference)
        different = sorted(view['student_code'] for view in views if required_content(view) != common)
        if different:
            raise PaperConflict('全班必做题的内容、顺序或题号不一致，请先统一。与学号 '
                                + reference['student_code'] + ' 不同：' + '、'.join(different[:10])
                                + (f' 等 {len(different)} 人' if len(different) > 10 else ''))
        if not common:
            raise PaperConflict('本次作业没有必做题，无需打印共用题册')
    return views


def prepare_export(db, assignment_id, export_kind='full'):
    export_format(export_kind)
    assignment, papers = export_papers(db, assignment_id)
    views = split_views(db, papers, export_kind) if export_kind != 'full' else None
    if export_kind == 'required':
        view = views[0]
        required_nos = {slot['order_no'] for slot in view['answer_slots'] if slot['source_module'] == 'required'}
        view['items'] = [item for item in view['items'] if item['order_no'] in required_nos]
        # This PDF is a class question booklet, never a particular student's answer card.
        view['student_code'] = view['instance_code'] = ''
        view['answer_slots'] = []
        name = f"{filename_part(assignment.title)}-必做题.pdf"
        return name, [{'filename': name, 'view': view, 'answerPages': [], 'exportKind': export_kind}]
    bundles, names, folders = [], set(), set()
    for index, paper in enumerate(papers):
        student = db.get(Student, paper.student_id)
        if student is None or student.archived_at is not None:
            raise PaperConflict("作业中存在已停用学生，请先核对学生和试卷状态")
        view = views[index] if views is not None else build_print_view(db, paper.id).model_dump(mode='json')
        name = f"{filename_part(assignment.title)}-{filename_part(view['student_code'])}.pdf"
        if export_kind == 'personalized':
            folder = filename_part(view['student_code'])
            if re.fullmatch(r'(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?', folder, re.I):
                folder = '_' + folder
            if folder.casefold() in folders:
                raise PaperConflict('学生编号生成了重复文件夹或重复文件名，请先检查学生编号')
            folders.add(folder.casefold())
            name = f'{folder}/{name}'
            selected_nos = {slot['order_no'] for slot in view['answer_slots']
                            if slot['source_module'] in {'personalized', 'history', 'weekly_summary'}}
            view['items'] = [item for item in view['items'] if item['order_no'] in selected_nos]
        if name.casefold() in names:
            raise PaperConflict("学生编号生成了重复文件名，请先检查学生编号或作业名称")
        names.add(name.casefold())
        pages = []
        if get_settings().stage6_enabled:
            artifact, _ = create_artifact(db, paper.id, paper.version_no)
            pages = ['data:image/svg+xml;base64,' + base64.b64encode(artifact_page_svg(artifact, number)).decode('ascii')
                     for number in range(1, artifact.total_pages + 1)]
        bundle = {'filename': name, 'view': view, 'answerPages': pages}
        if export_kind != 'full':
            bundle['exportKind'] = export_kind
        bundles.append(bundle)
    bundles.sort(key=lambda bundle: bundle['view']['student_code'])
    suffix = '个性作业' if export_kind == 'personalized' else '全部学生'
    return f"{filename_part(assignment.title)}-{suffix}.zip", bundles


def _asset_files(bundles):
    """Allow only assets actually referenced by these student-safe snapshots."""
    settings = get_settings()
    result = {}
    for bundle in bundles:
        for item in bundle['view']['items']:
            for asset in item['assets']:
                url = asset.get('web_url')
                if not url:
                    raise ExportUnavailable("试卷包含缺失的题目图片，请先修复图片后再导出")
                for base, directory in [(settings.public_teacher_asset_base_url, settings.teacher_asset_dir),
                                        (settings.public_asset_base_url, settings.web_asset_dir)]:
                    prefix = base.rstrip('/') + '/'
                    if url.startswith(prefix):
                        root = Path(directory).resolve()
                        target = (root / unquote(url[len(prefix):])).resolve()
                        if target.is_relative_to(root) and target.is_file():
                            result[url] = target
                            break
                if url not in result:
                    raise ExportUnavailable("题目图片不存在或无法读取，请先检查图片资源")
    return result


def render_zip(bundles, *, directory=None, progress=None, heartbeat=None):
    """Sequential PDFs, bounded time/memory, no model/API calls, atomic ZIP."""
    return _render(bundles, directory=directory, progress=progress, heartbeat=heartbeat)


def render_pdf(bundles, *, directory=None, progress=None, heartbeat=None):
    if len(bundles) != 1 or bundles[0].get('exportKind') != 'required':
        raise ValueError('共用必做题必须为单份题册')
    return _render(bundles, directory=directory, progress=progress, heartbeat=heartbeat, single_pdf=True)


def _render(bundles, *, directory=None, progress=None, heartbeat=None, single_pdf=False):
    try:
        from playwright.async_api import Error as BrowserError
    except ImportError as exc:
        raise ExportUnavailable("后端缺少 PDF 打印组件，请执行 docker compose up -d --build backend") from exc

    settings = get_settings()
    frontend = settings.print_frontend_url.rstrip('/')
    origin = urlsplit(frontend)
    if origin.scheme not in {'http', 'https'} or not origin.netloc:
        raise ExportUnavailable("打印服务的前端地址配置无效")
    assets = _asset_files(bundles)
    deadline = monotonic() + settings.print_export_timeout_seconds
    with NamedTemporaryFile(prefix='math-assignment-', suffix='.tmp', dir=directory, delete=False) as temporary:
        target = Path(temporary.name)
    try:
        async def render():
            task = asyncio.current_task()
            interrupted = False
            async def watch():
                nonlocal interrupted
                while True:
                    await asyncio.sleep(min(15, settings.assignment_export_lease_seconds / 3))
                    try:
                        alive = await asyncio.to_thread(heartbeat)
                    except Exception:
                        alive = False
                    if not alive:
                        interrupted = True
                        task.cancel()
                        return
            monitor = asyncio.create_task(watch()) if heartbeat else None
            async with asyncio.timeout(settings.print_export_timeout_seconds):
                try:
                    await _render_browser(bundles, target, assets, frontend, origin, deadline, progress, single_pdf)
                except asyncio.CancelledError:
                    if interrupted:
                        raise ExportInterrupted() from None
                    raise
                finally:
                    if monitor:
                        monitor.cancel()
                        await asyncio.gather(monitor, return_exceptions=True)
        asyncio.run(render())
        return target
    except (BrowserError, TimeoutError) as exc:
        target.unlink(missing_ok=True)
        raise ExportUnavailable("PDF 生成失败或超时，请检查前端服务，并重新构建后端以安装打印组件") from exc
    except BaseException:
        target.unlink(missing_ok=True)
        raise


async def _render_browser(bundles, target, assets, frontend, origin, deadline, progress=None, single_pdf=False):
    from playwright.async_api import async_playwright

    settings = get_settings()
    async with async_playwright() as playwright:
        options = {'headless': True, 'args': ['--disable-dev-shm-usage']}
        if settings.print_chromium_executable:
            options['executable_path'] = settings.print_chromium_executable
        browser = await playwright.chromium.launch(**options)
        try:
            if progress:
                await asyncio.to_thread(progress, 'rendering', 0)
            with (nullcontext(None) if single_pdf else ZipFile(target, 'w', ZIP_DEFLATED)) as archive:
                for index, bundle in enumerate(bundles):
                    remaining = int((deadline - monotonic()) * 1000)
                    if remaining <= 0:
                        raise ExportUnavailable("整份作业导出超时，请稍后重试")
                    context = await browser.new_context(viewport={'width': 1440, 'height': 1000}, service_workers='block')
                    try:
                        await context.add_init_script('window.__PAPER_EXPORT__ = ' + json.dumps(bundle, ensure_ascii=True) + ';')

                        async def route_request(route):
                            url = route.request.url
                            if url in assets:
                                await route.fulfill(body=assets[url].read_bytes(), content_type=mimetypes.guess_type(assets[url].name)[0] or 'application/octet-stream',
                                                    headers={'Access-Control-Allow-Origin': '*'})
                            elif urlsplit(url).path.startswith('/api/'):
                                await route.abort()  # Frozen input; no model/write requests.
                            elif urlsplit(url).netloc == origin.netloc:
                                await route.continue_()
                            else:
                                await route.abort()

                        await context.route('**/*', route_request)
                        page = await context.new_page()
                        page.set_default_timeout(min(60_000, remaining))
                        response = await page.goto(f"{frontend}/paper-instances/{bundle['view']['paper_instance_id']}/print", wait_until='domcontentloaded')
                        if response is None or not response.ok:
                            raise ExportUnavailable("打印页面无法访问，请检查 PRINT_FRONTEND_URL 和前端服务")
                        await page.wait_for_function("['true', 'error'].includes(document.documentElement.dataset.pdfReady)")
                        if await page.locator('html').get_attribute('data-pdf-ready') != 'true':
                            raise ExportUnavailable("试卷图片或数学公式加载失败，请检查资源后重新导出")
                        await page.emulate_media(media='print')
                        pdf = await page.pdf(prefer_css_page_size=True, print_background=True)
                        if single_pdf:
                            target.write_bytes(pdf)
                        else:
                            archive.writestr(bundle['filename'], pdf)
                        if (len(pdf) if single_pdf else archive.fp.tell()) > settings.assignment_export_max_zip_bytes:
                            raise ExportUnavailable("导出文件超过大小上限，请拆分作业后再导出")
                    except ExportUnavailable as exc:
                        label = '共用必做题' if single_pdf else f"学生 {bundle['view']['student_code']}"
                        raise ExportUnavailable(f"{label}：{exc}") from exc
                    except Exception as exc:
                        label = '共用必做题' if single_pdf else f"学生 {bundle['view']['student_code']}"
                        raise ExportUnavailable(f"{label}：PDF 生成失败，请检查打印服务后重试") from exc
                    finally:
                        await context.close()
                    if progress:
                        await asyncio.to_thread(progress, 'rendering', index + 1)
                if progress and not single_pdf:
                    await asyncio.to_thread(progress, 'packaging', len(bundles))
            if target.stat().st_size > settings.assignment_export_max_zip_bytes:
                raise ExportUnavailable("导出文件超过大小上限，请拆分作业后再导出")
        finally:
            await browser.close()
