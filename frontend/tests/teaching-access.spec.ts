import { expect, test, type Page } from '@playwright/test'

async function teaching(page: Page) {
  let teacher: { id: string; username: string; is_admin: boolean; auth_enabled: boolean } | null = null
  let logins = 0, registrations = 0, privateReads = 0
  await page.route('**/api/v1/**', async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname.replace('/api/v1', '')
    if (path === '/teaching-auth/me' || path === '/import-auth/me') return route.fulfill(teacher ? { json: teacher } : { status: 401, json: { message: '请先登录' } })
    if (path === '/teaching-auth/register' || path === '/import-auth/register') {
      registrations++
      const body = request.postDataJSON()
      if (body.username === 'existing_teacher') return route.fulfill({ status: 409, json: { message: '该账号已存在，请登录或使用其他账号' } })
      teacher = { id: body.username, username: body.username, is_admin: false, auth_enabled: true }
      return route.fulfill({ status: 201, json: teacher })
    }
    if (path === '/teaching-auth/login' || path === '/import-auth/login') {
      logins++
      const body = request.postDataJSON()
      if (body.password !== 'offline-test-password') return route.fulfill({ status: 401, json: { message: '账号或密码错误' } })
      teacher = { id: body.username, username: body.username, is_admin: false, auth_enabled: true }
      return route.fulfill({ json: teacher })
    }
    if (path === '/teaching-auth/logout' || path === '/import-auth/logout') { teacher = null; return route.fulfill({ status: 204 }) }
    if (path === '/questions/catalog' || path === '/questions/literacy-dimensions' || path === '/knowledge-points') return route.fulfill({ json: [] })
    privateReads++
    if (!teacher) return route.fulfill({ status: 401, json: { message: '登录已过期' } })
    if (path === '/question-imports/page') return route.fulfill({ json: { items: [], total: 0, page: 1, page_size: 10, imported_counts: {}, remaining_counts: {} } })
    if (path === '/question-imports/label-catalog') return route.fulfill({ json: [] })
    if (path === '/question-imports/s2-config') return route.fulfill({ json: { ready: false } })
    if (path === '/classes' || path === '/analytics/classes' || path === '/assignments/recent-completed') return route.fulfill({ json: [] })
    if (path === '/assignments' || path === '/students') return route.fulfill({ json: { items: [], total: 0, page: 1, page_size: 20 } })
    if (path === '/grading/queue') return route.fulfill({ json: { items: [], total: 0 } })
    return route.fulfill({ status: 404, json: { message: '未配置测试数据' } })
  })
  return { logins: () => logins, registrations: () => registrations, privateReads: () => privateReads, expire: () => { teacher = null } }
}

async function login(page: Page, username = 'teacher_a') {
  await page.getByRole('textbox', { name: '教师账号' }).fill(username)
  await page.getByLabel('密码', { exact: true }).fill('offline-test-password')
  await page.getByRole('button', { name: '登录教学模块', exact: true }).click()
  await expect(page.getByText(`当前教师：${username}`, { exact: true })).toBeVisible()
}

test('one login opens all teaching modules and survives a reload', async ({ page }, testInfo) => {
  const state = await teaching(page)
  await page.goto('/assignments/new')
  await expect(page.getByText('教学账号登录', { exact: true })).toBeVisible()
  await page.screenshot({ path: testInfo.outputPath('teaching-login.png'), fullPage: true })
  expect(state.privateReads()).toBe(0)
  await login(page)
  await expect(page.getByRole('heading', { name: '创建班级作业' })).toBeVisible()
  for (const [path, heading] of [['/analytics', '班级学情'], ['/students', '学生管理'], ['/grading', '作业批改'], ['/assignments', '个性化作业']]) {
    await page.goto(path)
    await expect(page.getByRole('heading', { name: heading, exact: true })).toBeVisible()
    await expect(page.getByRole('button', { name: '登录教学模块' })).toHaveCount(0)
  }
  await page.reload()
  await expect(page.getByRole('heading', { name: '个性化作业', exact: true })).toBeVisible()
  expect(state.logins()).toBe(1)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBeTruthy()
})

test('logout clears private pages and another teacher can sign in', async ({ page }) => {
  const state = await teaching(page)
  await page.goto('/students')
  await login(page)
  await page.getByRole('button', { name: '退出登录', exact: true }).click()
  await expect(page.getByText('教学账号登录', { exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: '学生管理' })).toHaveCount(0)
  await login(page, 'teacher_b')
  await expect(page.getByRole('heading', { name: '学生管理' })).toBeVisible()
  expect(state.logins()).toBe(2)
})

test('an expired session returns to login without replaying any write', async ({ page }) => {
  const state = await teaching(page)
  await page.goto('/assignments')
  await login(page)
  state.expire()
  await page.reload()
  await expect(page.getByText('教学账号登录', { exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: '个性化作业' })).toHaveCount(0)
  expect(state.logins()).toBe(1)
})

test('a failed login does not load private data and can be corrected', async ({ page }) => {
  const state = await teaching(page)
  await page.goto('/assignments/new')
  await page.getByRole('textbox', { name: '教师账号' }).fill('teacher_a')
  await page.getByLabel('密码', { exact: true }).fill('wrong')
  await page.getByRole('button', { name: '登录教学模块', exact: true }).click()
  await expect(page.getByText('账号或密码错误', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: '登录教学模块', exact: true })).toBeEnabled()
  expect(state.privateReads()).toBe(0)
  await login(page)
  await expect(page.getByRole('heading', { name: '创建班级作业' })).toBeVisible()
})

for (const entry of ['/assignments/new', '/question-imports']) {
  test(`registration from ${entry} shares the session across modules`, async ({ page }, testInfo) => {
    const state = await teaching(page)
    await page.goto(entry)
    await page.getByRole('button', { name: '注册教师账号', exact: true }).click()
    await page.screenshot({ path: testInfo.outputPath('teacher-registration.png'), fullPage: true })
    await page.getByRole('textbox', { name: '教师账号', exact: true }).fill('teacher_new')
    await page.getByLabel('密码', { exact: true }).fill('offline-test-password')
    await page.getByLabel('确认密码', { exact: true }).fill('offline-test-password')
    await page.getByRole('button', { name: '注册并登录', exact: true }).click()
    await expect(page.getByText(entry === '/question-imports' ? '导入账号：teacher_new' : '当前教师：teacher_new', { exact: true })).toBeVisible()
    for (const path of ['/students', '/grading', '/question-imports', '/assignments']) {
      await page.goto(path)
      await expect(page.getByText(path === '/question-imports' ? '导入账号：teacher_new' : '当前教师：teacher_new', { exact: true })).toBeVisible()
      await expect(page.getByRole('button', { name: '注册并登录', exact: true })).toHaveCount(0)
    }
    expect(state.registrations()).toBe(1)
    expect(state.logins()).toBe(0)
    await page.getByRole('button', { name: '退出登录', exact: true }).click()
    await expect(page.getByText('教学账号登录', { exact: true })).toBeVisible()
    await login(page, 'teacher_new')
  })

  test(`registration from ${entry} validates passwords and recovers from duplicate accounts`, async ({ page }) => {
    const state = await teaching(page)
    await page.goto(entry)
    await page.getByRole('button', { name: '注册教师账号', exact: true }).click()
    await page.getByRole('textbox', { name: '教师账号', exact: true }).fill('existing_teacher')
    await page.getByLabel('密码', { exact: true }).fill('short')
    await page.getByLabel('确认密码', { exact: true }).fill('short')
    await page.getByRole('button', { name: '注册并登录', exact: true }).click()
    await expect(page.getByText('密码长度须为 12–128 位', { exact: true })).toBeVisible()
    expect(state.registrations()).toBe(0)
    await page.getByLabel('密码', { exact: true }).fill('offline-test-password')
    await page.getByLabel('确认密码', { exact: true }).fill('different-test-password')
    await page.getByRole('button', { name: '注册并登录', exact: true }).click()
    await expect(page.getByText('两次输入的密码不一致', { exact: true })).toBeVisible()
    expect(state.registrations()).toBe(0)
    await page.getByLabel('确认密码', { exact: true }).fill('offline-test-password')
    await page.getByRole('button', { name: '注册并登录', exact: true }).click()
    await expect(page.getByText('该账号已存在，请登录或使用其他账号', { exact: true })).toBeVisible()
    expect(state.privateReads()).toBe(0)
    await page.getByRole('textbox', { name: '教师账号', exact: true }).fill('teacher_retry')
    await page.getByRole('button', { name: '注册并登录', exact: true }).click()
    await expect(page.getByText(entry === '/question-imports' ? '导入账号：teacher_retry' : '当前教师：teacher_retry', { exact: true })).toBeVisible()
    expect(state.registrations()).toBe(2)
  })
}
