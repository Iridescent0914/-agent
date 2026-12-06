import { expect, test } from '@playwright/test'

const assignmentId = '00000000-0000-4000-8000-000000000081'
const paperId = '00000000-0000-4000-8000-000000000082'
test.beforeEach(async ({ page }) => {
  await page.route('**/api/v1/teaching-auth/me', route => route.fulfill({ json: {
    id: 'fixture-teacher', username: '测试教师', is_admin: false, auth_enabled: true,
  } }))
})
const detail = {
  id: assignmentId, title: '单元练习：第一课', chapter_code: 'rational', class_id: null, class_name: '六年级',
  assignment_type: 'practice', student_count: 51, draft_count: 0, published_count: 51, invalidated_count: 2,
  created_at: '2026-11-30T00:00:00Z', teaching_scope: {}, generation_config: null, papers: [],
}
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
  await page.route(`**/api/v1/assignments/${assignmentId}?*`, route => route.fulfill({ json: detail }))
  await page.route(`**/api/v1/assignments/${assignmentId}/papers?*`, route => route.fulfill({ json: { items: [], total: 53, page: 1, page_size: 50 } }))
  await page.route(`**/api/v1/assignments/${assignmentId}/export`, route => {
    expect(route.request().method()).toBe('POST')
    exports++
    return route.fulfill({ contentType: 'application/zip', body: Buffer.from('PK\x05\x06' + '\x00'.repeat(18), 'binary') })
  })
  await page.goto(`/assignments/${assignmentId}`)
  const button = page.getByRole('button', { name: '一键导出作业' })
  await expect(button).toBeEnabled()
  const download = page.waitForEvent('download')
  await button.click()
  expect((await download).suggestedFilename()).toBe('单元练习：第一课-全部学生.zip')
  expect(exports).toBe(1)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBeTruthy()
})

test('drafts disable export and server conflicts show a useful message', async ({ page }) => {
  let draft = true
  await page.route(`**/api/v1/assignments/${assignmentId}?*`, route => route.fulfill({ json: { ...detail, draft_count: draft ? 1 : 0 } }))
  await page.route(`**/api/v1/assignments/${assignmentId}/papers?*`, route => route.fulfill({ json: { items: [], total: 53, page: 1, page_size: 50 } }))
  await page.route(`**/api/v1/assignments/${assignmentId}/export`, route => route.fulfill({ status: 409, json: { detail: '导出期间试卷版本已变化，请刷新后重新导出' } }))
  await page.goto(`/assignments/${assignmentId}`)
  await expect(page.getByRole('button', { name: '一键导出作业' })).toBeDisabled()
  draft = false
  await page.getByRole('button', { name: /刷新/ }).click()
  await expect(page.getByRole('button', { name: '一键导出作业' })).toBeEnabled()
  await page.getByRole('button', { name: '一键导出作业' }).click()
  await expect(page.getByText('导出期间试卷版本已变化，请刷新后重新导出')).toBeVisible()
  await expect(page.getByRole('button', { name: '一键导出作业' })).toBeEnabled()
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
