import { expect, test, type Page } from '@playwright/test'
import type { AssignmentRequest } from '../src/types/assignment'

test.use({ actionTimeout: 10_000 })

const chapterCode = 'math.g6.exam-test'
const firstKp = `${chapterCode}.kp.01`
const secondKp = `${chapterCode}.kp.02`
const classId = '00000000-0000-4000-8000-000000000081'
const assignmentId = '00000000-0000-4000-8000-000000000082'
const firstPoint = { id: 'exam-first', name: '正负数的意义', knowledge_point_key: firstKp }
const secondPoint = { id: 'exam-second', name: '数轴上的比较', knowledge_point_key: secondKp }
const addedPoint = { id: 'exam-added', name: '动态新增考点', knowledge_point_key: firstKp }

async function workspace(page: Page) {
  const state = {
    points: [firstPoint, secondPoint], failTree: false, treeReads: 0,
    previews: [] as AssignmentRequest[], creates: [] as AssignmentRequest[], unexpected: [] as string[],
  }
  const detail = {
    id: assignmentId, title: '数学作业', class_id: classId, class_name: '考点测试班',
    chapter_code: chapterCode, assignment_type: 'practice', student_count: 1,
    draft_count: 1, published_count: 0, invalidated_count: 0, created_at: '2026-12-10T00:00:00Z',
    teaching_scope: {}, generation_config: null, papers: [],
  }
  await page.route('**/api/v1/**', async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname.replace('/api/v1', '')
    const method = request.method()
    if (method === 'GET') {
      if (path === '/auth/me' || path === '/teaching-auth/me' || path === '/import-auth/me') return route.fulfill({ json: {
        id: 'exam-test-teacher', username: 'exam_test', is_admin: false, auth_enabled: true,
      } })
      if (path === '/classes') return route.fulfill({ json: [{
        id: classId, name: '考点测试班', grade: '六年级', school_year: '2026-2027',
        teacher_name: null, student_count: 1, created_at: detail.created_at, updated_at: detail.created_at,
      }] })
      if (path === '/questions/catalog') return route.fulfill({ json: [{
        code: chapterCode, name: '考点测试章', sections: ['测试节'], grades: ['六年级上册'],
        core_literacies: ['运算能力'], knowledge_points: [
          { code: firstKp, name: '正负数', section: '测试节', mastery_level: '掌握', core_competencies: ['运算能力'] },
          { code: secondKp, name: '数轴', section: '测试节', mastery_level: '掌握', core_competencies: ['运算能力'] },
        ],
      }] })
      if (path === '/questions/literacy-dimensions') return route.fulfill({ json: ['运算能力'] })
      if (path === '/knowledge-points') return route.fulfill({ json: [
        { id: 'kp-first', code: firstKp, name: '正负数', chapter_code: chapterCode, available_question_count: 12, required_available_question_count: 8 },
        { id: 'kp-second', code: secondKp, name: '数轴', chapter_code: chapterCode, available_question_count: 12, required_available_question_count: 8 },
      ] })
      if (path === '/exam-points/tree') {
        state.treeReads++
        if (state.failTree) return route.fulfill({ status: 503, json: { message: '考点服务暂时不可用' } })
        return route.fulfill({ json: { grades: [{ name: '六年级上册', chapters: [{
          code: chapterCode, name: '考点测试章', sections: [{ name: '测试节', knowledge_points: [
            { key: firstKp, name: '正负数', exam_points: state.points.filter(point => point.knowledge_point_key === firstKp) },
            { key: secondKp, name: '数轴', exam_points: state.points.filter(point => point.knowledge_point_key === secondKp) },
          ] }],
        }] }] } })
      }
      if (path === '/assignments/recent-completed') return route.fulfill({ json: [] })
      if (path === `/assignments/${assignmentId}`) return route.fulfill({ json: detail })
      if (path === `/assignments/${assignmentId}/papers`) return route.fulfill({ json: { items: [], total: 0, page: 1, page_size: 50 } })
    }
    if (method === 'POST' && path === '/assignments/preview') {
      state.previews.push(request.postDataJSON() as AssignmentRequest)
      return route.fulfill({ json: {
        as_of: detail.created_at, student_count: 1, ready_count: 1, shortfall_student_count: 0,
        personalized_reused_question_count: 0, personalized_max_class_usage_count: 1, students: [],
      } })
    }
    if (method === 'POST' && path === '/assignments') {
      state.creates.push(request.postDataJSON() as AssignmentRequest)
      return route.fulfill({ status: 201, json: detail })
    }
    state.unexpected.push(`${method} ${path}`)
    return route.fulfill({ status: 500, json: { message: '未配置的离线测试请求' } })
  })
  await page.goto('/assignments/new')
  await expect(page.getByRole('heading', { name: '创建班级作业', exact: true })).toBeVisible()
  await expect(page.getByText('当前班级全部学生（1 人）', { exact: true })).toBeVisible()
  await expect.poll(() => state.treeReads).toBeGreaterThan(0)
  return state
}

const examSelect = (page: Page) => page.getByRole('combobox', { name: '考点（可选，可多选）', exact: true })
const examTags = (page: Page) => page.locator('.ant-form-item')
  .filter({ has: examSelect(page) }).locator('.ant-select-selection-item')

async function chooseExamPoint(page: Page, name: string) {
  const select = examSelect(page)
  await select.click()
  await page.locator('.ant-select-dropdown:visible .ant-select-item-option').getByText(name, { exact: true }).click()
  await select.press('Escape')
  await expect(examTags(page).filter({ hasText: name })).toBeVisible()
}

async function configurePersonalized(page: Page) {
  await page.getByRole('button', { name: /个性化/ }).click()
  const knowledgePoint = page.getByRole('combobox', { name: /节（知识点，必选）/ })
  await knowledgePoint.click()
  await page.locator('.ant-select-dropdown:visible .ant-select-item-option').getByText('正负数（12题）', { exact: true }).click()
  await knowledgePoint.press('Escape')
  const competency = page.getByRole('combobox', { name: /主要能力（任选其一）/ })
  await expect(competency).toBeEnabled()
  await competency.click()
  await page.locator('.ant-select-dropdown:visible .ant-select-item-option').getByText('运算能力', { exact: true }).click()
  await page.getByRole('button', { name: /必做题/ }).click()
}

test('new exam points appear without reloading and multiple IDs reach preview and creation', async ({ page }, testInfo) => {
  const state = await workspace(page)
  await configurePersonalized(page)
  await chooseExamPoint(page, firstPoint.name)
  state.points = [firstPoint, secondPoint, addedPoint]
  await chooseExamPoint(page, addedPoint.name)
  await expect(examTags(page)).toHaveCount(2)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBeTruthy()
  await page.screenshot({ path: testInfo.outputPath('required-exam-points.png'), fullPage: true })

  await page.getByRole('button', { name: /预检全部学生/ }).click()
  await expect(page.getByText('1 / 1 名学生可完整生成', { exact: true })).toBeVisible()
  expect(state.previews.at(-1)?.filter_config?.required.exam_point_ids).toEqual([firstPoint.id, addedPoint.id])
  await page.getByRole('button', { name: /确认并生成草稿/ }).click()
  await expect(page).toHaveURL(new RegExp(`/assignments/${assignmentId}$`))
  expect(state.creates).toHaveLength(1)
  expect(state.creates[0].filter_config?.required.exam_point_ids).toEqual([firstPoint.id, addedPoint.id])
  expect(state.unexpected).toEqual([])
})

test('optional exam points default to empty and scope changes or deleted points clear stale IDs', async ({ page }) => {
  const state = await workspace(page)
  await configurePersonalized(page)
  await page.getByRole('button', { name: /预检全部学生/ }).click()
  await expect.poll(() => state.previews.length).toBe(1)
  expect(state.previews[0].filter_config?.required.exam_point_ids).toEqual([])

  await chooseExamPoint(page, firstPoint.name)
  await chooseExamPoint(page, secondPoint.name)
  const knowledgePoint = page.getByRole('combobox', { name: '知识点（可选）', exact: true })
  await knowledgePoint.click()
  await page.locator('.ant-select-dropdown:visible .ant-select-item-option').getByText('数轴（8题）', { exact: true }).click()
  await knowledgePoint.press('Escape')
  await expect(examTags(page)).toHaveCount(1)
  await expect(examTags(page)).toContainText(secondPoint.name)
  await page.getByRole('button', { name: /预检全部学生/ }).click()
  await expect.poll(() => state.previews.length).toBe(2)
  expect(state.previews[1].filter_config?.required.exam_point_ids).toEqual([secondPoint.id])

  state.points = [firstPoint]
  await examSelect(page).click()
  await expect(examTags(page)).toHaveCount(0)
  await expect(page.locator('.ant-select-dropdown:visible .ant-select-item-option').getByText(secondPoint.name, { exact: true })).toHaveCount(0)
  await examSelect(page).press('Escape')
  await page.getByRole('button', { name: /预检全部学生/ }).click()
  await expect.poll(() => state.previews.length).toBe(3)
  expect(state.previews[2].filter_config?.required.exam_point_ids).toEqual([])
  expect(state.creates).toEqual([])
  expect(state.unexpected).toEqual([])
})

test('a failed exam point refresh preserves selected IDs and can be retried', async ({ page }) => {
  const state = await workspace(page)
  await configurePersonalized(page)
  await chooseExamPoint(page, firstPoint.name)
  state.failTree = true
  await examSelect(page).click()
  await expect(page.getByText('考点加载失败', { exact: true })).toBeVisible()
  await examSelect(page).press('Escape')
  await expect(examTags(page)).toHaveCount(1)
  await expect(examTags(page)).toContainText(firstPoint.name)
  await page.getByRole('button', { name: /预检全部学生/ }).click()
  await expect.poll(() => state.previews.length).toBe(1)
  expect(state.previews[0].filter_config?.required.exam_point_ids).toEqual([firstPoint.id])

  state.failTree = false
  state.points = [firstPoint, secondPoint, addedPoint]
  await page.getByRole('button', { name: '重新加载', exact: true }).click()
  await expect(page.getByText('考点加载失败', { exact: true })).toHaveCount(0)
  await expect(examTags(page)).toContainText(firstPoint.name)
  await examSelect(page).click()
  await expect(page.locator('.ant-select-dropdown:visible .ant-select-item-option').getByText(addedPoint.name, { exact: true })).toBeVisible()
  expect(state.creates).toEqual([])
  expect(state.unexpected).toEqual([])
})
