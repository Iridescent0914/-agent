import { expect, test } from '@playwright/test'

const assignmentId = '00000000-0000-4000-8000-000000000081'
const paperId = '00000000-0000-4000-8000-000000000082'
test.beforeEach(async ({ page }) => {
  await page.route('**/api/v1/auth/me', route => route.fulfill({ json: {
    id: 'fixture-teacher', username: '测试教师', is_admin: false, auth_enabled: true,
  } }))
})
const detail = {
  id: assignmentId, title: '单元练习：第一课', chapter_code: 'rational', class_id: null, class_name: '六年级',
  assignment_type: 'practice', student_count: 51, draft_count: 0, published_count: 51, invalidated_count: 2,
  created_at: '2026-11-30T00:00:00Z', teaching_scope: {}, generation_config: null, papers: [],
}
const queuedJob = { id: 'export-job-1', status: 'queued', total_count: 51, completed_count: 0,
  export_kind: 'personalized',
  queue_position: 2, attempt_count: 0, expires_at: null as string | null, filename: '单元练习：第一课-个性作业.zip', error_message: null as string | null, can_download: false }
const view = {
  paper_instance_id: paperId, assignment_title: '单元练习：第一课', student_code: 'S001',
  instance_code: 'PRINT-TEST', version_no: 1, layout_version: 'answer-card-v2', assignment_type: 'practice', is_active: true,
  items: [{ id: 'item-1', order_no: 1, question_snapshot: { question_text: 'PRINT_QUESTION $\\frac{1}{2}$', question_type: 'fill_blank' }, options_snapshot: null, assets: [] }],
  answer_slots: [{ order_no: 1, kind: 'fill_blank', source_module: 'required', blank_ids: ['sub_1.blank_1'], subquestions: [{ subquestion_no: 1, blanks: [{ item_id: 'sub_1.blank_1', blank_no: 1, kind: 'fill_blank' }] }] }],
}

test('native print suggests assignment plus student filename and waits for math', async ({ page }) => {
  await page.route('**/api/v1/paper-instances/*/print-view', route => route.fulfill({ json: view }))
  await page.route('**/api/v1/internal/stage6/status', route => route.fulfill({ json: { enabled: false } }))
  await page.addInitScript(() => { window.print = () => { document.documentElement.dataset.printTitle = document.title } })
  await page.goto(`/paper-instances/${paperId}/print`)
  await expect(page).toHaveTitle('单元练习：第一课-S001')
  await page.getByRole('button', { name: '打印 / 保存 PDF' }).click()
  await expect(page.locator('html')).toHaveAttribute('data-print-title', '单元练习：第一课-S001')
  await expect(page.locator('.question-formula')).toHaveAttribute('data-math-ready', 'true')
  await page.getByRole('link', { name: '返回试卷' }).click()
  await expect(page).not.toHaveTitle('单元练习：第一课-S001')
})

test('all-student export uses class totals and downloads one ZIP regardless of table page', async ({ page }) => {
  let exports = 0
  let job: typeof queuedJob | null = null
  await page.route(`**/api/v1/assignments/${assignmentId}?*`, route => route.fulfill({ json: detail }))
  await page.route(`**/api/v1/assignments/${assignmentId}/papers?*`, route => route.fulfill({ json: { items: [], total: 53, page: 1, page_size: 50 } }))
  await page.route(`**/api/v1/assignments/${assignmentId}/export-jobs*`, route => {
    if (new URL(route.request().url()).searchParams.get('export_kind') === 'required') return route.fulfill({ json: { items: [] } })
    if (route.request().method() === 'GET') return route.fulfill({ json: { items: job ? [job] : [] } })
    expect(route.request().postDataJSON()).toEqual({ export_kind: 'personalized' })
    exports++; job = { ...queuedJob }
    return route.fulfill({ status: 202, json: job })
  })
  await page.route(`**/api/v1/assignments/${assignmentId}/export-jobs/*/download`, route => route.fulfill({ contentType: 'application/zip', body: Buffer.from('PK\x05\x06' + '\x00'.repeat(18), 'binary') }))
  await page.goto(`/assignments/${assignmentId}`)
  const button = page.getByRole('button', { name: '一键导出全班个性作业' })
  await expect(button).toBeEnabled()
  await button.click()
  await expect(page.getByText('等待生成，当前排队第 2 位。')).toBeVisible()
  await expect(button).toBeDisabled()
  // Reload recovers persisted state without creating another job.
  await page.reload()
  await expect(page.getByText('等待生成，当前排队第 2 位。')).toBeVisible()
  job = { ...queuedJob, status: 'rendering', completed_count: 27 }
  await expect(page.getByText('已生成 27 / 51 份学生 PDF')).toBeVisible()
  job = { ...queuedJob, status: 'completed', completed_count: 51, can_download: true, expires_at: '2030-01-01T00:00:00Z' }
  const downloadButton = page.getByRole('button', { name: '下载个性作业 ZIP' })
  await expect(downloadButton).toBeVisible()
  const download = page.waitForEvent('download')
  await downloadButton.click()
  expect((await download).suggestedFilename()).toBe('单元练习：第一课-个性作业.zip')
  expect(exports).toBe(1)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBeTruthy()
})

test('drafts disable export and server conflicts show a useful message', async ({ page }) => {
  let draft = true
  await page.route(`**/api/v1/assignments/${assignmentId}?*`, route => route.fulfill({ json: { ...detail, draft_count: draft ? 1 : 0 } }))
  await page.route(`**/api/v1/assignments/${assignmentId}/papers?*`, route => route.fulfill({ json: { items: [], total: 53, page: 1, page_size: 50 } }))
  await page.route(`**/api/v1/assignments/${assignmentId}/export-jobs*`, route => route.request().method() === 'GET'
    ? route.fulfill({ json: { items: [] } })
    : route.fulfill({ status: 409, json: { detail: '导出期间试卷版本已变化，请刷新后重新导出' } }))
  await page.goto(`/assignments/${assignmentId}`)
  await expect(page.getByRole('button', { name: '一键导出全班个性作业' })).toBeDisabled()
  await expect(page.getByRole('button', { name: '打印必做题' })).toBeDisabled()
  draft = false
  await page.getByRole('button', { name: /刷新/ }).click()
  await expect(page.getByRole('button', { name: '一键导出全班个性作业' })).toBeEnabled()
  await page.getByRole('button', { name: '一键导出全班个性作业' }).click()
  await expect(page.getByText('导出期间试卷版本已变化，请刷新后重新导出')).toBeVisible()
  await expect(page.getByRole('button', { name: '一键导出全班个性作业' })).toBeEnabled()
})

test('cancel and retry a failed export; expired files cannot be downloaded', async ({ page }) => {
  let job = { ...queuedJob }
  let submissions = 0
  await page.route(`**/api/v1/assignments/${assignmentId}?*`, route => route.fulfill({ json: detail }))
  await page.route(`**/api/v1/assignments/${assignmentId}/papers?*`, route => route.fulfill({ json: { items: [], total: 51, page: 1, page_size: 50 } }))
  await page.route(`**/api/v1/assignments/${assignmentId}/export-jobs*`, route => {
    if (new URL(route.request().url()).searchParams.get('export_kind') === 'required') return route.fulfill({ json: { items: [] } })
    if (route.request().method() === 'POST') { submissions++; job = { ...queuedJob, status: 'failed', error_message: '学生 S007：PDF 生成超时' } }
    return route.fulfill({ json: route.request().method() === 'GET' ? { items: [job] } : job })
  })
  await page.route(`**/api/v1/assignments/${assignmentId}/export-jobs/*/cancel`, route => {
    job = { ...queuedJob, status: 'cancelled' }; return route.fulfill({ json: job })
  })
  await page.goto(`/assignments/${assignmentId}`)
  await page.getByRole('button', { name: '取消导出' }).click()
  await expect(page.getByText('已取消本次导出，可重新提交')).toBeVisible()
  await page.getByRole('button', { name: '一键导出全班个性作业' }).click()
  await expect(page.getByText('学生 S007：PDF 生成超时')).toBeVisible()
  expect(submissions).toBe(1)
  job = { ...queuedJob, status: 'expired' }
  await page.reload()
  await expect(page.getByText('导出文件已过期，请重新点击“一键导出全班个性作业”')).toBeVisible()
  await expect(page.getByRole('button', { name: '下载个性作业 ZIP' })).toHaveCount(0)
})

test('server print mode freezes input, waits for formulas, and keeps answer pages separate', async ({ page }, testInfo) => {
  let apiCalls = 0
  await page.route('**/api/v1/**', route => { apiCalls++; return route.abort() })
  await page.addInitScript(bundle => { window.__PAPER_EXPORT__ = bundle }, {
    view, answerPages: ['data:image/svg+xml;base64,' + Buffer.from('<svg xmlns="http://www.w3.org/2000/svg" width="595" height="842"><text x="30" y="60">ANSWER_AREA</text></svg>').toString('base64')],
  })
  await page.goto(`/paper-instances/${paperId}/print`)
  await expect(page.locator('html')).toHaveAttribute('data-pdf-ready', 'true')
  await expect(page.locator('.question-formula math-field')).toHaveCount(1)
  await expect(page.locator('.frozen-answer-page')).toHaveCount(1)
  expect(apiCalls).toBe(0)
  await page.emulateMedia({ media: 'print' })
  expect(await page.locator('.frozen-answer-page').evaluate(el => getComputedStyle(el).breakBefore)).toBe('page')
  if (testInfo.project.name === 'desktop') await page.pdf({ path: testInfo.outputPath('student-export.pdf'), preferCSSPageSize: true, printBackground: true })
})

test('both export modes keep independent progress across reload and download a common PDF', async ({ page }) => {
  type Kind = 'required' | 'personalized'
  const jobs: Partial<Record<Kind, typeof queuedJob>> = {}
  const submitted: Kind[] = []
  await page.route(`**/api/v1/assignments/${assignmentId}?*`, route => route.fulfill({ json: detail }))
  await page.route(`**/api/v1/assignments/${assignmentId}/papers?*`, route => route.fulfill({ json: { items: [], total: 51, page: 1, page_size: 50 } }))
  await page.route(`**/api/v1/assignments/${assignmentId}/export-jobs*`, route => {
    const request = route.request()
    if (request.method() === 'GET') {
      const kind = new URL(request.url()).searchParams.get('export_kind') as Kind
      return route.fulfill({ json: { items: jobs[kind] ? [jobs[kind]] : [] } })
    }
    const kind = request.postDataJSON().export_kind as Kind
    submitted.push(kind)
    jobs[kind] = { ...queuedJob, id: kind, export_kind: kind, total_count: kind === 'required' ? 1 : 51,
      filename: kind === 'required' ? '单元练习-必做题.pdf' : '单元练习-个性作业.zip' }
    return route.fulfill({ status: 202, json: jobs[kind] })
  })
  await page.route(`**/api/v1/assignments/${assignmentId}/export-jobs/required/download`, route => route.fulfill({ contentType: 'application/pdf', body: Buffer.from('%PDF-1.7 fixture') }))
  await page.goto(`/assignments/${assignmentId}`)
  await page.getByRole('button', { name: '打印必做题', exact: true }).click()
  await expect(page.getByRole('button', { name: '一键导出全班个性作业' })).toBeEnabled()
  await page.getByRole('button', { name: '一键导出全班个性作业' }).click()
  await page.reload()
  const required = page.getByRole('region', { name: '必做题导出', exact: true })
  const personal = page.getByRole('region', { name: '个性作业导出', exact: true })
  await expect(required.getByText('等待生成，当前排队第 2 位。')).toBeVisible()
  await expect(personal.getByText('等待生成，当前排队第 2 位。')).toBeVisible()
  jobs.required = { ...jobs.required!, status: 'completed', completed_count: 1, can_download: true }
  await expect(required.getByText('已生成 1 / 1 份共用必做题 PDF')).toBeVisible()
  const download = page.waitForEvent('download')
  await required.getByRole('button', { name: '下载必做题 PDF' }).click()
  expect((await download).suggestedFilename()).toBe('单元练习-必做题.pdf')
  await expect(personal.getByRole('button', { name: '一键导出全班个性作业' })).toBeDisabled()
  expect(submitted).toEqual(['required', 'personalized'])
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBeTruthy()
})

test('required booklet prints no student identity or answer card and makes no API calls', async ({ page }) => {
  let apiCalls = 0
  await page.route('**/api/v1/**', route => { apiCalls++; return route.abort() })
  await page.addInitScript(bundle => { window.__PAPER_EXPORT__ = bundle }, { view, answerPages: [], exportKind: 'required' as const })
  await page.goto(`/paper-instances/${paperId}/print`)
  await expect(page.locator('html')).toHaveAttribute('data-pdf-ready', 'true')
  await expect(page).toHaveTitle('单元练习：第一课-必做题')
  await expect(page.getByText('全班共用题册。请按原题号在各自的答题卡上作答。')).toBeVisible()
  await expect(page.locator('.print-header')).not.toContainText('PRINT-TEST')
  await expect(page.locator('.print-header')).not.toContainText('S001')
  await expect(page.locator('.print-answer-zone')).toHaveCount(0)
  await expect(page.locator('.question-formula')).toHaveAttribute('data-math-ready', 'true')
  expect(apiCalls).toBe(0)
  await page.emulateMedia({ media: 'print' })
  expect(await page.locator('body').evaluate(el => getComputedStyle(el).minHeight)).toBe('0px')
})

test('personal booklet groups selected modules, keeps original numbers and a complete fallback card', async ({ page }) => {
  let apiCalls = 0
  await page.route('**/api/v1/**', route => { apiCalls++; return route.abort() })
  const personalView = { ...view, items: [
    { ...view.items[0], id: 'item-2', order_no: 2, question_snapshot: { question_text: 'PERSONAL_QUESTION', question_type: 'fill_blank' } },
    { ...view.items[0], id: 'item-3', order_no: 3, question_snapshot: { question_text: 'HISTORY_QUESTION', question_type: 'fill_blank' } },
  ], answer_slots: [view.answer_slots[0],
    { ...view.answer_slots[0], order_no: 2, source_module: 'personalized' },
    { ...view.answer_slots[0], order_no: 3, source_module: 'history' },
  ] }
  await page.addInitScript(bundle => { window.__PAPER_EXPORT__ = bundle }, {
    view: personalView as typeof view, answerPages: [], exportKind: 'personalized' as const,
  })
  await page.goto(`/paper-instances/${paperId}/print`)
  await expect(page.locator('html')).toHaveAttribute('data-pdf-ready', 'true')
  await expect(page.locator('main').getByRole('heading', { name: '第 2 题', exact: true })).toBeVisible()
  await expect(page.locator('main').getByRole('heading', { name: '第 3 题', exact: true })).toBeVisible()
  await expect(page.locator('main').getByRole('heading', { name: '第 1 题', exact: true })).toHaveCount(0)
  await expect(page.locator('main').getByRole('heading', { name: '个性化', exact: true })).toBeVisible()
  await expect(page.locator('main').getByRole('heading', { name: '历史回顾', exact: true })).toBeVisible()
  await expect(page.locator('.answer-card-question')).toHaveCount(3)
  await expect(page.locator('.answer-card-identity')).toContainText('PRINT-TEST')
  expect(apiCalls).toBe(0)
})
