import { expect, test, type Page } from '@playwright/test'

test.use({ actionTimeout: 10_000 })

async function setup(page: Page, account: 'admin' | 'teacher' | null = 'admin') {
  const state = { account, requests: [] as string[], unexpected: [] as string[], accountFailure: false, analyticsReads: 0 }
  await page.context().route('**/api/v1/**', async route => {
    const request = route.request(), url = new URL(request.url()), path = url.pathname.replace('/api/v1', '')
    if (path === '/auth/me') return route.fulfill(state.account
      ? { json: { id: state.account, username: state.account, is_admin: state.account === 'admin', auth_enabled: true } }
      : { status: 401, json: { message: '请登录' } })
    if (path === '/auth/login') {
      state.account = request.postDataJSON().username === 'admin' ? 'admin' : 'teacher'
      return route.fulfill({ json: { id: state.account, username: state.account, is_admin: state.account === 'admin', auth_enabled: true } })
    }
    if (path === '/analytics/classes') { state.analyticsReads++; return route.fulfill({ json: [] }) }
    if (path === '/questions/catalog') return route.fulfill({ json: [] })
    if (path === '/questions/stats') return route.fulfill({ json: { total: 0, ready_count: 0, pending_count: 0, type_counts: {} } })
    if (path === '/questions') return route.fulfill({ json: { items: [], total: 0, page: 1, page_size: 20 } })
    if (path.startsWith('/admin/overview/')) {
      state.requests.push(path + url.search)
      if (state.account !== 'admin') return route.fulfill({ status: 403, json: { message: '管理员权限' } })
      if (path.endsWith('/summary')) return route.fulfill({ json: {
        question_count: 42, readiness_counts: { machine_ready: 35 }, import_status_counts: { uploaded: 2, failed: 1 },
      } })
      let items: object[] = [], total = 1
      if (path.endsWith('/accounts')) {
        if (state.accountFailure) return route.fulfill({ status: 503, json: { message: '账号列表暂时不可用' } })
        const second = url.searchParams.get('page') === '2'
        items = [{ id: second ? 'teacher-two' : 'teacher-one', username: second ? 'teacher_b' : 'teacher_a',
          is_admin: false, is_active: true, active_sessions: 2, created_at: '2026-12-10T00:00:00Z', last_login_at: null }]
        total = 21
      } else if (path.endsWith('/classes')) {
        items = [{ id: 'class-one', name: '并发测试一班', grade: '七年级', school_year: '2026',
          teacher_username: url.searchParams.get('legacy_only') ? null : 'teacher_a', student_count: 10, assignment_count: 3 }]
      } else if (path.endsWith('/imports')) {
        items = [{ id: 'batch-one', teacher_username: 'teacher_a', status: 'failed', stage: 's2_failed',
          candidate_count: 6, question_count: 2, created_at: '2026-12-10T00:00:00Z', files_purged_at: null }]
      } else if (path.endsWith('/security-events')) {
        items = [{ id: 'event-one', username: null, action: 'login', outcome: 'invalid_credentials', occurred_at: '2026-12-10T00:00:00Z' }]
      } else state.unexpected.push(path)
      return route.fulfill({ json: { items, total, page: Number(url.searchParams.get('page') || 1), page_size: 20 } })
    }
    state.unexpected.push(request.method() + ' ' + path)
    return route.fulfill({ status: 500, json: { message: '未配置的离线测试请求' } })
  })
  return state
}

for (const account of ['admin', 'teacher'] as const) {
  test(`${account} opens its own home from default URLs and the brand link`, async ({ page }) => {
    const state = await setup(page, account)
    const destination = account === 'admin' ? /\/admin\/overview$/ : /\/analytics$/
    const heading = account === 'admin' ? '管理员看板' : '班级学情'
    for (const path of ['/', '/login', '/page-that-does-not-exist']) {
      await page.goto(path)
      await expect(page).toHaveURL(destination)
      await expect(page.getByRole('heading', { name: heading, exact: true })).toBeVisible()
    }
    await page.goto('/questions')
    await page.getByRole('link', { name: '返回首页', exact: true }).click()
    await expect(page).toHaveURL(destination)
    await expect(page.getByRole('heading', { name: heading, exact: true })).toBeVisible()
    await expect(page.getByText('有理数教学演示', { exact: true })).toHaveCount(0)
    if (account === 'admin') expect(state.analyticsReads).toBe(0)
    else expect(state.requests).toEqual([])
    expect(state.unexpected).toEqual([])
  })
}

test('admin signing in from the root or an invalid return target opens the overview immediately', async ({ page }) => {
  const state = await setup(page, null)
  for (const path of ['/', '/login', `/login?returnTo=${encodeURIComponent('//outside.invalid/')}`]) {
    state.account = null
    await page.goto(path)
    await page.getByRole('textbox', { name: '教师账号', exact: true }).fill('admin')
    await page.getByLabel('密码', { exact: true }).fill('offline-admin-password')
    await page.getByRole('button', { name: '登录', exact: true }).click()
    await expect(page).toHaveURL(/\/admin\/overview$/)
    await expect(page.getByRole('heading', { name: '管理员看板', exact: true })).toBeVisible()
  }
  expect(state.analyticsReads).toBe(0)
  expect(state.unexpected).toEqual([])
})

test('an admin can deliberately open teaching analytics and return home to management', async ({ page }) => {
  const state = await setup(page)
  await page.goto('/analytics')
  await expect(page.getByRole('heading', { name: '班级学情', exact: true })).toBeVisible()
  await expect.poll(() => state.analyticsReads).toBeGreaterThan(0)
  await page.getByRole('link', { name: '返回首页', exact: true }).click()
  await expect(page).toHaveURL(/\/admin\/overview$/)
  await expect(page.locator('.app-header .ant-menu-item-selected a[href="/admin/overview"]')).toHaveCount(1)
  expect(state.unexpected).toEqual([])
})

test('admin sees paginated accounts and inspects a teacher without losing global access', async ({ page }) => {
  const state = await setup(page)
  await page.goto('/admin/overview')
  await expect(page.getByRole('heading', { name: '管理员看板', exact: true })).toBeVisible()
  await expect(page.getByText('当前正式题库：42 题', { exact: true })).toBeVisible()
  await expect(page.getByRole('cell', { name: 'teacher_a', exact: true })).toBeVisible()
  await page.getByTitle('下一页', { exact: true }).click()
  await expect(page.getByRole('cell', { name: 'teacher_b', exact: true })).toBeVisible()
  await page.getByTitle('上一页', { exact: true }).click()
  await page.getByRole('button', { name: '查看 teacher_a 的班级', exact: true }).click()
  await expect(page.getByText('筛选教师：teacher_a', { exact: true })).toBeVisible()
  await expect(page.getByRole('cell', { name: '并发测试一班', exact: true })).toBeVisible()
  expect(state.requests.some(path => path.includes('/classes?') && path.includes('teacher_id=teacher-one'))).toBe(true)
  await page.getByRole('button', { name: '查看全部教师', exact: true }).click()
  await expect(page.getByRole('cell', { name: '并发测试一班', exact: true })).toBeVisible()
  expect(state.requests.at(-1)).not.toContain('teacher_id=')
  expect(state.unexpected).toEqual([])
})

test('admin filters imports and historical unowned classes with clear current counts', async ({ page }) => {
  const state = await setup(page)
  await page.goto('/admin/overview')
  await page.getByRole('tab', { name: '导入与题库', exact: true }).click()
  await expect(page.getByRole('cell', { name: 'batch-one', exact: true })).toBeVisible()
  await page.getByRole('combobox', { name: '筛选导入状态', exact: true }).press('ArrowDown')
  await page.getByRole('option', { name: '失败', exact: true }).click()
  await expect.poll(() => state.requests.at(-1)).toContain('status=failed')
  await expect(page.getByText('不是历史累计成功入库次数', { exact: false })).toBeVisible()
  await page.getByRole('tab', { name: '全部班级', exact: true }).click()
  await page.getByRole('combobox', { name: '资料归属', exact: true }).press('ArrowDown')
  await page.getByRole('option', { name: '历史未归属', exact: true }).click()
  await expect(page.getByRole('cell', { name: '历史未归属', exact: true })).toBeVisible()
  expect(state.requests.at(-1)).toContain('legacy_only=true')
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  expect(state.unexpected).toEqual([])
})

test('admin filters authentication logs by account, action, outcome and date', async ({ page }) => {
  const state = await setup(page)
  await page.goto('/admin/overview')
  await page.getByRole('button', { name: '查看 teacher_a 的日志', exact: true }).click()
  await expect(page.getByRole('cell', { name: '未建立身份', exact: true })).toBeVisible()
  await page.getByRole('combobox', { name: '日志事件', exact: true }).press('ArrowDown')
  await page.getByRole('option', { name: '登录', exact: true }).click()
  await page.getByRole('combobox', { name: '日志结果', exact: true }).press('ArrowDown')
  await page.getByRole('option', { name: '账号或密码错误', exact: true }).click()
  await page.getByLabel('日志开始日期', { exact: true }).fill('2026-12-01')
  await page.getByLabel('日志结束日期', { exact: true }).fill('2026-12-10')
  await expect.poll(() => state.requests.at(-1)).toContain('until=')
  const request = new URL('http://offline.test' + state.requests.at(-1))
  expect(request.searchParams.get('teacher_id')).toBe('teacher-one')
  expect(request.searchParams.get('action')).toBe('login')
  expect(request.searchParams.get('outcome')).toBe('invalid_credentials')
  expect(request.searchParams.get('since')).toMatch(/Z$/)
  expect(request.searchParams.get('until')).toMatch(/Z$/)
  expect(state.unexpected).toEqual([])
})

test('account reads can recover after a server error and search changes reset pagination', async ({ page }) => {
  const state = await setup(page)
  state.accountFailure = true
  await page.goto('/admin/overview')
  await expect(page.getByText('账号列表暂时不可用', { exact: true })).toBeVisible()
  state.accountFailure = false
  await page.getByRole('button', { name: '重新读取', exact: true }).click()
  await expect(page.getByRole('cell', { name: 'teacher_a', exact: true })).toBeVisible()
  await page.getByTitle('下一页', { exact: true }).click()
  await expect(page.getByRole('cell', { name: 'teacher_b', exact: true })).toBeVisible()
  await page.getByRole('searchbox', { name: '搜索教师账号', exact: true }).fill('teacher_a')
  await page.getByRole('searchbox', { name: '搜索教师账号', exact: true }).press('Enter')
  await expect.poll(() => state.requests.at(-1)).toContain('keyword=teacher_a')
  expect(state.requests.at(-1)).toContain('page=1&')
  expect(state.unexpected).toEqual([])
})

test('anonymous and ordinary accounts never request administrator overview data', async ({ page }) => {
  const state = await setup(page, null)
  await page.goto('/admin/overview')
  await expect(page).toHaveURL(/\/login\?returnTo=%2Fadmin%2Foverview$/)
  expect(state.requests).toEqual([])
  state.account = 'teacher'
  await page.goto('/admin/overview')
  await expect(page).toHaveURL(/\/questions$/)
  await expect(page.getByRole('heading', { name: '题库', exact: true })).toBeVisible()
  await expect(page.getByRole('link', { name: '管理员看板', exact: true })).toHaveCount(0)
  expect(state.requests).toEqual([])
  expect(state.unexpected).toEqual([])
})

test('switching to an ordinary account removes the overview and does not read it again', async ({ page }) => {
  const state = await setup(page)
  await page.goto('/admin/overview')
  await expect(page.getByRole('cell', { name: 'teacher_a', exact: true })).toBeVisible()
  const reads = state.requests.length
  state.account = 'teacher'
  await page.evaluate(() => window.dispatchEvent(new StorageEvent('storage', {
    key: 'math-agent:auth-event', newValue: JSON.stringify({ source: 'another-tab', id: 'switched-account' }),
  })))
  await expect(page).toHaveURL(/\/questions$/)
  await expect(page.getByRole('heading', { name: '管理员看板', exact: true })).toHaveCount(0)
  await expect(page.getByRole('cell', { name: 'teacher_a', exact: true })).toHaveCount(0)
  expect(state.requests.length).toBe(reads)
  expect(state.unexpected).toEqual([])
})
