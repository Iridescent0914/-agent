import { expect, test, type Page } from '@playwright/test'

const assignmentId = '00000000-0000-4000-8000-000000000181'

async function workspace(page: Page, { empty = false, published = false, conflict = false } = {}) {
  const papers = Array.from({ length: 52 }, (_, index) => ({
    id: `00000000-0000-4000-8000-${String(index + 1).padStart(12, '0')}`,
    assignment_id: assignmentId, student_id: `student-${index}`, student_code: `S${String(index + 1).padStart(3, '0')}`,
    student_name: `示例学生${index + 1}`, version_no: 1,
    status: published || index === 0 ? 'published' : 'draft',
    item_count: empty && index === 51 ? 0 : index === 50 ? 2 : 3,
    requested_count: 3, edit_revision: index + 1, is_active: published || index === 0,
    instance_code: index === 0 ? 'ALREADY-PUBLISHED' : null,
    has_graded_attempts: false, can_withdraw: true,
  }))
  let fullReads = 0
  const posts: Array<{ papers: Array<{ paper_instance_id: string; expected_edit_revision: number; acknowledge_shortfall: boolean; acknowledgement_reason: string | null }> }> = []
  const unexpected: string[] = []
  const detail = (includePapers: boolean) => ({
    id: assignmentId, title: '整班发布练习', class_name: '六年级', chapter_code: 'rational', assignment_type: 'practice',
    student_count: 52, draft_count: papers.filter(p => p.status === 'draft').length,
    published_count: papers.filter(p => p.status === 'published').length, invalidated_count: 0,
    teaching_scope: {}, generation_config: {}, created_at: '2026-12-02T00:00:00Z', papers: includePapers ? papers : [],
  })
  await page.route('**/api/v1/**', async route => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.pathname === '/api/v1/auth/me') return route.fulfill({ json: {
      id: 'fixture-teacher', username: '测试教师', is_admin: false, auth_enabled: true,
    } })
    if (url.pathname === `/api/v1/assignments/${assignmentId}/export-jobs`) return route.fulfill({ json: { items: [] } })
    if (url.pathname === `/api/v1/assignments/${assignmentId}`) {
      const include = url.searchParams.get('include_papers') === 'true'
      if (include) fullReads++
      return route.fulfill({ json: detail(include) })
    }
    if (url.pathname === `/api/v1/assignments/${assignmentId}/papers`) {
      const current = Number(url.searchParams.get('page') || 1)
      const size = Number(url.searchParams.get('page_size') || 50)
      return route.fulfill({ json: { items: papers.slice((current - 1) * size, current * size), total: papers.length, page: current, page_size: size } })
    }
    if (url.pathname === `/api/v1/assignments/${assignmentId}/publish`) {
      posts.push(request.postDataJSON())
      if (conflict) return route.fulfill({ status: 409, json: { message: '试卷已被修改，请刷新后重新发布' } })
      const targets = new Set(posts.at(-1)!.papers.map(p => p.paper_instance_id))
      for (const paper of papers) if (targets.has(paper.id)) { paper.status = 'published'; paper.is_active = true }
      return route.fulfill({ json: detail(false) })
    }
    unexpected.push(`${request.method()} ${url.pathname}`)
    return route.fulfill({ status: 404, json: { message: 'unexpected request' } })
  })
  await page.goto(`/assignments/${assignmentId}`)
  await expect(page.getByRole('heading', { name: '整班发布练习' })).toBeVisible()
  return { posts, papers, unexpected, fullReads: () => fullReads }
}

async function confirmPublish(page: Page) {
  const dialog = page.getByRole('dialog')
  await expect(dialog).toBeVisible()
  // Wait for Ant Design's opening transform before clicking its confirm button.
  await expect(dialog).not.toHaveClass(/ant-zoom-appear|ant-zoom-enter/)
  await dialog.getByRole('button', { name: '确认发布' }).click()
}

test('one click publishes all drafts across pages, keeping revisions and shortfall acknowledgement', async ({ page }) => {
  const state = await workspace(page)
  await expect(page.getByRole('button', { name: '发布所选草稿' })).toBeDisabled()
  await page.getByRole('button', { name: '一键发布作业' }).click()
  await expect(page.getByText(/将发布本次作业全部 51 份学生草稿/)).toBeVisible()
  await expect(page.getByText(/包含题量不足或教师删题的试卷/)).toBeVisible()
  expect(state.posts).toHaveLength(0)
  await confirmPublish(page)
  await expect(page.getByRole('button', { name: '一键发布作业' })).toBeDisabled()
  await expect(page.getByRole('button', { name: '一键导出全班个性作业' })).toBeEnabled()
  await expect(page.getByRole('button', { name: '打印必做题' })).toBeEnabled()
  expect(state.fullReads()).toBe(1)
  expect(state.posts).toHaveLength(1)
  const targets = state.posts[0].papers
  expect(targets).toHaveLength(51)
  expect(targets.some(target => target.paper_instance_id === state.papers[0].id)).toBe(false)
  expect(targets.at(-1)?.paper_instance_id).toBe(state.papers[51].id)
  expect(targets.every(target => target.expected_edit_revision === Number(target.paper_instance_id.slice(-12)))).toBe(true)
  expect(targets.find(target => target.paper_instance_id === state.papers[50].id)).toMatchObject({ acknowledge_shortfall: true, acknowledgement_reason: '教师在批量发布时确认当前题量' })
  expect(state.unexpected).toEqual([])
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBeTruthy()
})

test('an empty draft on another page blocks whole-assignment publication', async ({ page }) => {
  const state = await workspace(page, { empty: true })
  await page.getByRole('button', { name: '一键发布作业' }).click()
  await expect(page.getByText('存在空白草稿（S052），请先补全或删除后再一键发布')).toBeVisible()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  expect(state.posts).toHaveLength(0)
  await expect(page.getByRole('button', { name: '一键发布作业' })).toBeEnabled()
})

test('already-published assignments have no publication action', async ({ page }) => {
  const state = await workspace(page, { published: true })
  await expect(page.getByRole('button', { name: '一键发布作业' })).toBeDisabled()
  expect(state.fullReads()).toBe(0)
  expect(state.posts).toHaveLength(0)
})

test('server revision conflicts stay visible and do not report publication success', async ({ page }) => {
  const state = await workspace(page, { conflict: true })
  await page.getByRole('button', { name: '一键发布作业' }).click()
  await confirmPublish(page)
  await expect(page.getByText('试卷已被修改，请刷新后重新发布')).toBeVisible()
  await expect(page.getByText('作业已发布', { exact: true })).toHaveCount(0)
  await expect(page.getByRole('button', { name: '一键导出全班个性作业' })).toBeDisabled()
  await expect(page.getByRole('button', { name: '打印必做题' })).toBeDisabled()
  expect(state.posts).toHaveLength(1)
})
