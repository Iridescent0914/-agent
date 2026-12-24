import { expect, test, type Page } from '@playwright/test'

test.use({ actionTimeout: 10_000 })

type Teacher = { id: string; username: string; is_admin: boolean; auth_enabled: boolean }
const question = {
  id: 'shared-question', original_qid: 'SHARED-001', question_type: 'fill_blank', difficulty: 2,
  grade: '六年级', section: '有理数', question_text: '共享题干：1 + 1 = ____',
  main_knowledge_point: { code: 'rational.kp', name: '有理数' }, exam_point_id: 'exam-shared', exam_point_name: '共享考点',
  core_literacy: '运算能力', is_required: true, has_image: false, has_equation: false, asset_count: 0,
  grading_readiness: 'machine_ready', import_status: 'completed', import_issue_count: 0,
  chapter: { code: 'rational', name: '有理数' }, options: null, correct_answer: '2', reference_answer_raw: '2',
  answer_match_type: 'numeric', answer_normalization_rule: {}, solution: null, wrong_analysis: null,
  estimated_score_rate: null, assets: [], source_file: 'fixture.pdf', source_question_number: 1,
  source_number_kind: 'original_number', source_original_number: '1', source_review_status: 'approved',
  import_issues: [], review_revision: 1, review_history: [], reviewed_by: 'fixture', reviewed_at: null,
  created_at: '2026-12-10T00:00:00Z', updated_at: '2026-12-10T00:00:00Z',
}

async function teaching(page: Page) {
  const state = {
    teacher: null as Teacher | null, logins: 0, registrations: 0, meStatus: 0, meReads: 0, logoutStatus: 0,
    reads: [] as string[], writes: [] as string[], unexpected: [] as string[],
    failures: new Map<string, number>(),
  }
  await page.context().route('**/api/v1/**', async route => {
    const request = route.request(), method = request.method()
    const path = new URL(request.url()).pathname.replace('/api/v1', '')
    if (path === '/auth/registration-policy') return route.fulfill({ json: {
      registration_enabled: true, invite_required: false, password_min_length: 15, password_max_length: 128,
    } })
    if (path === '/auth/me') {
      state.meReads++
      if (state.meStatus) return route.fulfill({ status: state.meStatus, json: { message: '无法确认会话' } })
      return route.fulfill(state.teacher ? { json: state.teacher } : { status: 401, json: { message: '请先登录' } })
    }
    if (path === '/auth/login' || path === '/auth/register') {
      const body = request.postDataJSON()
      if (path.endsWith('/register')) {
        state.registrations++
        if (body.username === 'existing_teacher') return route.fulfill({ status: 409, json: { message: '该账号已存在，请登录或使用其他账号' } })
      } else {
        state.logins++
        if (body.password !== 'offline-test-password') return route.fulfill({ status: 401, json: { message: '账号或密码错误' } })
      }
      state.teacher = { id: body.username, username: body.username, is_admin: body.username === 'admin', auth_enabled: true }
      return route.fulfill({ status: path.endsWith('/register') ? 201 : 200, json: state.teacher })
    }
    if (path === '/auth/logout') {
      if (state.logoutStatus) return route.fulfill({ status: state.logoutStatus, json: { message: '退出服务暂时不可用' } })
      state.teacher = null; return route.fulfill({ status: 204 })
    }
    if (method === 'GET') state.reads.push(path)
    else state.writes.push(`${method} ${path}`)
    const failure = state.failures.get(path)
    if (failure) return route.fulfill({ status: failure, json: { message: failure === 403 ? '没有该操作权限' : '登录已失效' } })
    if (!state.teacher) return route.fulfill({ status: 401, json: { message: '请先登录' } })
    if (path === '/admin/invitations') return route.fulfill({ json: [] })
    if (path === '/questions/catalog') return route.fulfill({ json: [{ code: 'rational', name: '有理数', sections: ['有理数'], knowledge_points: [] }] })
    if (path === '/knowledge-points') return route.fulfill({ json: [{ id: 'kp-shared', code: 'rational.kp', name: '有理数',
      chapter_code: 'rational', chapter_name: '有理数', grade: '六年级', section: '有理数', core_competencies: ['运算能力'],
      available_question_count: 1, required_available_question_count: 0 }] })
    if (path === '/questions/literacy-dimensions'
      || path === '/classes' || path === '/analytics/classes' || path === '/assignments/recent-completed') return route.fulfill({ json: [] })
    if (path === '/questions/stats') return route.fulfill({ json: { total: 1, ready_count: 1, pending_count: 0, type_counts: {} } })
    if (path === '/questions') return route.fulfill({ json: { items: [question], total: 1, page: 1, page_size: 20 } })
    if (path === '/questions/shared-question' && method === 'DELETE') return route.fulfill({ json: { deleted_id: question.id } })
    if (path === '/questions/shared-question') return route.fulfill({ json: question })
    if (path === '/exam-points/knowledge/rational.kp') return route.fulfill({ json: [{ id: 'exam-shared', name: '共享考点', is_default: true }] })
    if (path === '/exam-points/tree') return route.fulfill({ json: { grades: [{ name: '六年级', chapters: [{ code: 'rational', name: '有理数', sections: [{ name: '有理数', knowledge_points: [{
      key: 'rational.kp', name: '有理数', exam_points: [{ id: 'exam-shared', name: '共享考点', knowledge_point_key: 'rational.kp', is_default: true, sort_order: 0, question_count: 1 }],
    }] }] }] }] } })
    if (path === '/question-imports/page') return route.fulfill({ json: { items: [], total: 0, page: 1, page_size: 10, imported_counts: {}, remaining_counts: {} } })
    if (path === '/question-imports/label-catalog') return route.fulfill({ json: [] })
    if (path === '/question-imports/s2-config') return route.fulfill({ json: { ready: false } })
    if (path === '/students') return route.fulfill({ json: { items: [{
      id: `${state.teacher.id}-student`, student_code: 'S001', display_name: `${state.teacher.username}的学生`,
      class_id: null, class_name: null, is_demo: false, attempt_count: 0, correct_count: 0,
      pending_review_count: 0, total_attempt_count: 0, latest_answered_at: null,
    }], total: 1, page: 1, page_size: 20 } })
    if (path === '/assignments') return route.fulfill({ json: { items: [], total: 0, page: 1, page_size: 20 } })
    if (path === '/grading/queue' || path === '/grading/assignments') return route.fulfill({ json: { items: [], total: 0 } })
    state.unexpected.push(`${method} ${path}`)
    return route.fulfill({ status: 500, json: { message: '未配置的离线测试请求' } })
  })
  return state
}

async function login(page: Page, username = 'teacher_a') {
  await page.getByRole('textbox', { name: '教师账号', exact: true }).fill(username)
  await page.getByLabel('密码', { exact: true }).fill('offline-test-password')
  await page.getByRole('button', { name: '登录', exact: true }).click()
  await expect(page.getByText(`当前教师：${username}`, { exact: true })).toBeVisible()
}

test('all modules require a standalone login before navigation or business reads', async ({ page }) => {
  const state = await teaching(page)
  for (const entry of ['/questions', '/questions/shared-question', '/knowledge-exam-tree', '/question-imports', '/students', '/assignments/new']) {
    await page.goto(entry)
    await expect(page).toHaveURL(/\/login\?returnTo=/)
    await expect(page.getByRole('heading', { name: '登录数学教学 Agent', exact: true })).toBeVisible()
    await expect(page.locator('.app-header')).toHaveCount(0)
  }
  expect(state.reads).toEqual([])
  expect(state.writes).toEqual([])
  expect(state.unexpected).toEqual([])
})

test('one login opens the shared library, imports and teaching modules and survives reload', async ({ page }) => {
  const state = await teaching(page)
  await page.goto('/questions?keyword=保留条件')
  await login(page)
  await expect(page).toHaveURL(/\/questions\?keyword=/)
  for (const [path, heading] of [['/analytics', '班级学情'], ['/students', '学生管理'], ['/grading', '作业批改'], ['/assignments', '个性化作业'], ['/questions', '题库'], ['/knowledge-exam-tree', '知识点-考点树']]) {
    await page.goto(path)
    await expect(page.getByRole('heading', { name: heading, exact: true })).toBeVisible()
    await expect(page.getByText('当前教师：teacher_a', { exact: true })).toBeVisible()
  }
  await page.goto('/question-imports')
  await expect(page.getByText('批量题目导入', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: '退出登录', exact: true })).toHaveCount(1)
  await page.reload()
  await expect(page.getByText('当前教师：teacher_a', { exact: true })).toBeVisible()
  expect(state.logins).toBe(1)
  expect(state.writes).toEqual([])
  expect(state.unexpected).toEqual([])
})

test('failed credentials stay on login and never read private data', async ({ page }) => {
  const state = await teaching(page)
  await page.goto('/students')
  await page.getByRole('textbox', { name: '教师账号', exact: true }).fill('teacher_a')
  await page.getByLabel('密码', { exact: true }).fill('wrong')
  await page.getByRole('button', { name: '登录', exact: true }).click()
  await expect(page.getByText('账号或密码错误', { exact: true })).toBeVisible()
  await expect(page.locator('.app-header')).toHaveCount(0)
  expect(state.reads).toEqual([])
  await login(page)
  await expect(page.getByText('teacher_a的学生', { exact: true })).toBeVisible()
})

test('registration uses its own page, validates existing rules and preserves the destination', async ({ page }) => {
  const state = await teaching(page)
  await page.goto('/question-imports')
  await page.getByRole('link', { name: '注册教师账号', exact: true }).click()
  await expect(page).toHaveURL(/\/register\?returnTo=/)
  await expect(page.locator('.app-header')).toHaveCount(0)
  await page.getByRole('textbox', { name: '教师账号', exact: true }).fill('existing_teacher')
  await page.getByLabel('密码', { exact: true }).fill('short')
  await page.getByLabel('确认密码', { exact: true }).fill('short')
  await page.getByRole('button', { name: '注册并登录', exact: true }).click()
  await expect(page.getByText('密码长度须为 15–128 位', { exact: true })).toBeVisible()
  expect(state.registrations).toBe(0)
  await page.getByLabel('密码', { exact: true }).fill('offline-test-password')
  await page.getByLabel('确认密码', { exact: true }).fill('different-test-password')
  await page.getByRole('button', { name: '注册并登录', exact: true }).click()
  await expect(page.getByText('两次输入的密码不一致', { exact: true })).toBeVisible()
  await page.getByLabel('确认密码', { exact: true }).fill('offline-test-password')
  await page.getByRole('button', { name: '注册并登录', exact: true }).click()
  await expect(page.getByText('该账号已存在，请登录或使用其他账号', { exact: true })).toBeVisible()
  expect(state.reads).toEqual([])
  await page.getByRole('textbox', { name: '教师账号', exact: true }).fill('teacher_new')
  await page.getByRole('button', { name: '注册并登录', exact: true }).click()
  await expect(page).toHaveURL(/\/question-imports$/)
  await expect(page.getByText('当前教师：teacher_new', { exact: true })).toBeVisible()
  expect(state.registrations).toBe(2)
  expect(state.logins).toBe(0)
  expect(state.unexpected).toEqual([])
})

test('a teacher registering after an admin leaves invitations opens the shared library immediately', async ({ page }) => {
  const state = await teaching(page)
  await page.goto('/admin/invitations')
  await login(page, 'admin')
  await expect(page.getByRole('heading', { name: '注册邀请', exact: true })).toBeVisible()
  await page.getByRole('button', { name: '退出登录', exact: true }).click()
  await expect(page).toHaveURL(/\/login\?returnTo=/)
  await page.getByRole('link', { name: '注册教师账号', exact: true }).click()
  await page.getByRole('textbox', { name: '教师账号', exact: true }).fill('new_teacher')
  await page.getByLabel('密码', { exact: true }).fill('offline-test-password')
  await page.getByLabel('确认密码', { exact: true }).fill('offline-test-password')
  await page.getByRole('button', { name: '注册并登录', exact: true }).click()
  await expect(page).toHaveURL(/\/questions$/)
  await expect(page.getByRole('heading', { name: '题库', exact: true })).toBeVisible()
  await expect(page.getByText('此页面需要管理员权限', { exact: true })).toHaveCount(0)
  expect(state.teacher?.is_admin).toBe(false)
  expect(state.registrations).toBe(1)
  expect(state.unexpected).toEqual([])
})

test('ordinary login filters an inherited admin destination and stays in the library on reload', async ({ page }) => {
  const state = await teaching(page)
  await page.goto(`/login?returnTo=${encodeURIComponent('/admin/invitations?status=active#history')}`)
  await login(page)
  await expect(page).toHaveURL(/\/questions$/)
  await expect(page.getByRole('heading', { name: '题库', exact: true })).toBeVisible()
  await page.reload()
  await expect(page.getByRole('heading', { name: '题库', exact: true })).toBeVisible()
  await expect(page.getByText('此页面需要管理员权限', { exact: true })).toHaveCount(0)
  expect(state.reads).not.toContain('/admin/invitations')
  expect(state.unexpected).toEqual([])
})

test('admin login retains the admin destination without highlighting the question library', async ({ page }) => {
  const state = await teaching(page)
  const target = '/admin/invitations?status=active#history'
  await page.goto(`/login?returnTo=${encodeURIComponent(target)}`)
  await login(page, 'admin')
  await expect(page).toHaveURL(new RegExp('/admin/invitations\\?status=active#history$'))
  await expect(page.getByRole('heading', { name: '注册邀请', exact: true })).toBeVisible()
  await expect(page.locator('.app-header .ant-menu-item-selected a[href="/questions"]')).toHaveCount(0)
  expect(state.unexpected).toEqual([])
})

test('an open admin tab follows a teacher session replacement to shared questions', async ({ page }) => {
  const state = await teaching(page)
  await page.goto('/admin/invitations')
  await login(page, 'admin')
  await expect(page.getByRole('heading', { name: '注册邀请', exact: true })).toBeVisible()
  const adminReads = state.reads.filter(path => path === '/admin/invitations').length
  state.teacher = { id: 'new_teacher', username: 'new_teacher', is_admin: false, auth_enabled: true }
  await page.evaluate(() => window.dispatchEvent(new StorageEvent('storage', {
    key: 'math-agent:auth-event', newValue: JSON.stringify({ source: 'another-tab', id: 'registered-teacher' }),
  })))
  await expect(page).toHaveURL(/\/questions$/)
  await expect(page.getByRole('heading', { name: '题库', exact: true })).toBeVisible()
  await expect(page.getByText('当前教师：new_teacher', { exact: true })).toBeVisible()
  await expect(page.getByText('此页面需要管理员权限', { exact: true })).toHaveCount(0)
  expect(state.reads.filter(path => path === '/admin/invitations')).toHaveLength(adminReads)
  expect(state.unexpected).toEqual([])
})

test('business and import 401s return to login without replaying any write', async ({ page }) => {
  const state = await teaching(page)
  await page.goto('/students')
  await login(page)
  state.failures.set('/question-imports/page', 401)
  await page.goto('/question-imports')
  await expect(page).toHaveURL(/\/login\?returnTo=%2Fquestion-imports/)
  await expect(page.locator('.app-header')).toHaveCount(0)
  state.failures.delete('/question-imports/page')
  await login(page)
  await expect(page.getByText('批量题目导入', { exact: true })).toBeVisible()
  state.failures.set('/students', 401)
  await page.goto('/students')
  await expect(page).toHaveURL(/\/login\?returnTo=%2Fstudents/)
  expect(state.writes).toEqual([])
})

test('403 preserves the account and navigation instead of treating it as logout', async ({ page }) => {
  const state = await teaching(page)
  await page.goto('/students')
  await login(page)
  state.failures.set('/students', 403)
  await page.reload()
  await expect(page.getByText('没有该操作权限', { exact: true })).toBeVisible()
  await expect(page.getByText('当前教师：teacher_a', { exact: true })).toBeVisible()
  await expect(page.locator('.app-header')).toBeVisible()
  await expect(page).toHaveURL(/\/students$/)
  expect(state.logins).toBe(1)
})

test('unconfirmed sessions hide all private content on server failure and recover by retry', async ({ page }) => {
  const state = await teaching(page)
  state.meStatus = 503
  await page.goto('/students')
  await expect(page.getByText('无法确认登录状态，请检查网络后重试', { exact: true })).toBeVisible()
  await expect(page.locator('.app-header')).toHaveCount(0)
  await expect(page.getByRole('textbox', { name: '教师账号' })).toHaveCount(0)
  expect(state.reads).toEqual([])
  state.meStatus = 0
  await page.getByRole('button', { name: '重试', exact: true }).click()
  await expect(page).toHaveURL(/\/login\?returnTo=/)
  await login(page)
  state.meStatus = 403
  await page.reload()
  await expect(page.getByText('当前账号无权进入系统，请联系管理员', { exact: true })).toBeVisible()
  await expect(page.getByRole('textbox', { name: '教师账号' })).toHaveCount(0)
  await expect(page.locator('.app-header')).toHaveCount(0)
})

test('logout clears private pages across tabs and another account receives fresh data', async ({ page }) => {
  const state = await teaching(page)
  await page.goto('/students')
  await login(page)
  await expect(page.getByText('teacher_a的学生', { exact: true })).toBeVisible()
  const other = await page.context().newPage()
  await other.goto('/question-imports')
  await expect(other.getByText('当前教师：teacher_a', { exact: true })).toBeVisible()
  await other.evaluate(() => {
    localStorage.setItem('math-agent:private:teacher_a:answer-card-upload:fixture', 'old-upload')
    localStorage.setItem('math-agent:private:teacher_b:answer-card-upload:fixture', 'other-upload')
    localStorage.setItem('answer-card-upload:legacy', 'unscoped-upload')
    localStorage.setItem('display-preference', 'compact')
  })
  await other.getByRole('button', { name: '退出登录', exact: true }).click()
  await expect(page).toHaveURL(/\/login\?returnTo=/)
  await expect(page.getByText('teacher_a的学生', { exact: true })).toHaveCount(0)
  await expect(other.locator('.app-header')).toHaveCount(0)
  expect(await other.evaluate(() => [
    localStorage.getItem('math-agent:private:teacher_a:answer-card-upload:fixture'),
    localStorage.getItem('answer-card-upload:legacy'),
    localStorage.getItem('math-agent:private:teacher_b:answer-card-upload:fixture'),
    localStorage.getItem('display-preference'),
  ])).toEqual([null, null, 'other-upload', 'compact'])
  await login(other, 'teacher_b')
  await expect(page.getByText('当前教师：teacher_b', { exact: true })).toBeVisible()
  await expect(page.getByText('teacher_b的学生', { exact: true })).toBeVisible()
  await expect(page.getByText('teacher_a的学生', { exact: true })).toHaveCount(0)
  expect(state.logins).toBe(2)
  expect(state.unexpected).toEqual([])
})

test('late responses from an old account cannot log out or overwrite the new account', async ({ page }) => {
  const state = await teaching(page)
  await page.goto('/students')
  await login(page)
  await expect(page.getByText('teacher_a的学生', { exact: true })).toBeVisible()
  let release!: () => void
  let held = false
  const ready = new Promise<void>(resolve => { release = resolve })
  await page.route('**/api/v1/students?**', async route => {
    held = true
    await ready
    await route.fulfill({ status: 401, json: { message: '旧账号已过期' } }).catch(() => undefined)
  }, { times: 1 })
  await page.getByLabel('搜索学生', { exact: true }).fill('延迟请求')
  await page.getByLabel('搜索学生', { exact: true }).press('Enter')
  await expect.poll(() => held).toBe(true)
  await page.getByRole('button', { name: '退出登录', exact: true }).click()
  await expect(page).toHaveURL(/\/login\?returnTo=/)
  await login(page, 'teacher_b')
  release()
  await expect(page.getByText('teacher_b的学生', { exact: true })).toBeVisible()
  await expect(page.getByText('当前教师：teacher_b', { exact: true })).toBeVisible()
  expect(state.logins).toBe(2)
})

test('failed logout stays hidden after focus and cross-tab events until explicit retry succeeds', async ({ page }) => {
  const state = await teaching(page)
  await page.goto('/students')
  await login(page)
  await expect(page.getByText('teacher_a的学生', { exact: true })).toBeVisible()
  state.logoutStatus = 503
  await page.getByRole('button', { name: '退出登录', exact: true }).click()
  await expect(page.getByText('退出登录未完成，请重试退出登录', { exact: true })).toBeVisible()
  const meReads = state.meReads
  state.logoutStatus = 0
  await page.evaluate(async () => {
    window.dispatchEvent(new Event('focus'))
    window.dispatchEvent(new StorageEvent('storage', {
      key: 'math-agent:auth-event', newValue: JSON.stringify({ source: 'another-tab', id: 'logout-retry-event' }),
    }))
    await new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))
  })
  await expect(page.getByText('退出登录未完成，请重试退出登录', { exact: true })).toBeVisible()
  await expect(page.locator('.app-header')).toHaveCount(0)
  await expect(page.getByText('teacher_a的学生', { exact: true })).toHaveCount(0)
  expect(state.meReads).toBe(meReads)
  expect(state.teacher?.username).toBe('teacher_a')
  await page.getByRole('button', { name: '重试', exact: true }).click()
  await expect(page).toHaveURL(/\/login\?returnTo=/)
  await expect(page.getByRole('heading', { name: '登录数学教学 Agent', exact: true })).toBeVisible()
  expect(state.teacher).toBeNull()
  expect(state.writes).toEqual([])
})

test('external and authentication return destinations are rejected', async ({ page }) => {
  await teaching(page)
  for (const target of ['//example.invalid/steal', 'https://example.invalid/steal', '/login', '/%2f%2fexample.invalid']) {
    await page.goto(`/login?returnTo=${encodeURIComponent(target)}`)
    await login(page)
    await expect(page).toHaveURL(/\/analytics$/)
    await page.getByRole('button', { name: '退出登录', exact: true }).click()
    await expect(page.getByRole('heading', { name: '登录数学教学 Agent', exact: true })).toBeVisible()
  }
})

test('an import 401 invalidates both tabs and a subsequent login refreshes their identities', async ({ page }) => {
  const state = await teaching(page)
  await page.goto('/students')
  await login(page)
  const other = await page.context().newPage()
  await other.goto('/question-imports')
  await expect(other.getByText('批量题目导入', { exact: true })).toBeVisible()
  state.teacher = null
  await other.getByRole('button', { name: /^刷\s*新$/ }).first().click()
  await expect(other).toHaveURL(/\/login\?returnTo=/)
  await expect(page).toHaveURL(/\/login\?returnTo=/)
  await expect(page.getByText('teacher_a的学生', { exact: true })).toHaveCount(0)
  await login(other, 'teacher_b')
  await expect(page.getByText('当前教师：teacher_b', { exact: true })).toBeVisible()
  await expect(page.getByText('teacher_b的学生', { exact: true })).toBeVisible()
  expect(state.writes).toEqual([])
})

test('ordinary teachers can open single-question upload and question deletion', async ({ page }) => {
  const state = await teaching(page)
  await page.goto('/questions')
  await login(page)
  await page.getByRole('button', { name: /上传单题/ }).click()
  const upload = page.getByRole('dialog', { name: '上传单题', exact: true })
  await expect(upload).toBeVisible()
  await upload.getByRole('button', { name: /^取\s*消$/ }).click()
  await page.goto('/questions/shared-question')
  await expect(page.getByText('共享题干：1 + 1 = ____', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: '编辑题目内容', exact: true })).toBeVisible()
  await page.goto('/questions')
  await page.getByRole('button', { name: /删\s*除$/ }).click()
  const deletion = page.getByRole('dialog', { name: '删除题目 SHARED-001？' })
  await expect(deletion.getByRole('button', { name: '确认删除' })).toBeVisible()
  await deletion.getByRole('button', { name: '确认删除' }).click()
  await expect(page.getByText('题目已删除')).toBeVisible()
  expect(state.writes).toEqual(['DELETE /questions/shared-question'])
  expect(state.unexpected).toEqual([])
})

test('upload and edit select grade, chapter, section and knowledge point before showing literacy', async ({ page }) => {
  const state = await teaching(page)
  await page.goto('/questions')
  await login(page)
  await page.getByRole('button', { name: /上传单题/ }).click()
  const upload = page.getByRole('dialog', { name: '上传单题', exact: true })
  for (const label of ['年级', '章', '节', '知识点', '核心素养（由知识点自动确定）']) {
    await expect(upload.getByText(label, { exact: true })).toBeVisible()
  }
  await expect(upload.getByText('易错分析')).toBeVisible()
  await expect(upload.getByText('预估得分率')).toBeVisible()
  await expect(upload.locator('#chapter_code')).toBeDisabled()
  await expect(upload.locator('#section')).toBeDisabled()
  await expect(upload.locator('#main_knowledge_point_code')).toBeDisabled()
  for (const field of ['grade', 'chapter_code', 'section', 'main_knowledge_point_code']) {
    await upload.locator(`#${field}`).click()
    await upload.locator(`#${field}`).press('ArrowDown')
    await upload.locator(`#${field}`).press('Enter')
  }
  await expect(upload.locator('input[value="运算能力"]')).toBeVisible()
  await expect(upload.getByText('共享考点（默认）')).toBeVisible()
  await upload.getByRole('button', { name: /^取\s*消$/ }).click()

  await page.goto('/questions/shared-question')
  await page.getByRole('button', { name: '编辑题目内容' }).click()
  const editor = page.getByRole('dialog', { name: '编辑题目内容' })
  for (const label of ['年级', '章', '节', '知识点', '核心素养（由知识点自动确定）', '易错分析', '预估得分率']) {
    await expect(editor.getByText(label, { exact: true })).toBeVisible()
  }
  await expect(editor.locator('#grade')).toHaveAttribute('role', 'combobox')
  await expect(editor.locator('#chapter_code')).toHaveAttribute('role', 'combobox')
  await expect(editor.locator('#section')).toHaveAttribute('role', 'combobox')
  await expect(editor.locator('#main_knowledge_point_code')).toHaveAttribute('role', 'combobox')
  await expect(editor.locator('input[value="运算能力"]')).toBeVisible()
  expect(state.writes).toEqual([])
  expect(state.unexpected).toEqual([])
})
