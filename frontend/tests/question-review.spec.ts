import { expect, test } from '@playwright/test'

const api = process.env.M2_API_URL ?? 'http://localhost:8000/api/v1'

test('pending question opens the current edit form without changing the question on cancel', async ({ page }) => {
  const response = await page.request.get(
    `${api}/questions?question_type=fill_blank&grading_readiness=raw_answer_only&page_size=1`,
  )
  const catalog = await response.json()
  const question = catalog.items[0]
  expect(question).toBeDefined()
  const before = await (await page.request.get(`${api}/questions/${question.id}`)).json()

  await page.goto(`/questions/${question.id}`)
  await page.getByRole('button', { name: '编辑题目内容', exact: true }).click()
  const editor = page.getByRole('dialog', { name: '编辑题目内容', exact: true })
  await expect(editor).toBeVisible()
  await expect(editor.getByText('参考答案（可留空）', { exact: true })).toBeVisible()
  await expect(editor.getByRole('button', { name: '保存题目与答案设置', exact: true })).toBeVisible()
  await editor.getByRole('button', { name: '取消', exact: true }).click()

  const after = await (await page.request.get(`${api}/questions/${question.id}`)).json()
  expect(after.review_revision).toBe(before.review_revision)
  expect(after.grading_readiness).toBe('raw_answer_only')
})

test('ready question exposes independent withdraw and edit actions without changing it on cancel', async ({ page }) => {
  const response = await page.request.get(
    `${api}/questions?question_type=fill_blank&grading_readiness=machine_ready&page_size=1`,
  )
  const catalog = await response.json()
  const question = catalog.items[0]
  expect(question).toBeDefined()
  const before = await (await page.request.get(`${api}/questions/${question.id}`)).json()

  await page.goto(`/questions/${question.id}`)
  await expect(page.getByRole('button', { name: '编辑题目内容', exact: true })).toBeVisible()
  await page.getByRole('button', { name: '撤回', exact: true }).click()
  const confirmation = page.locator('.ant-popconfirm')
  await expect(confirmation.getByText('确认撤回这道题？', { exact: true })).toBeVisible()
  await confirmation.getByRole('button', { name: '取消', exact: true }).click()

  const after = await (await page.request.get(`${api}/questions/${question.id}`)).json()
  expect(after.review_revision).toBe(before.review_revision)
  expect(after.grading_readiness).toBe('machine_ready')
})
