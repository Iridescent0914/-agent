import { RollbackOutlined } from '@ant-design/icons'
import { Button, Popconfirm, message } from 'antd'
import { useState } from 'react'
import { apiPost } from '../api/client'
import type { QuestionDetail, QuestionWithdrawRequest } from '../types'
import { useTeachingAccess } from './TeachingAccess'

export function QuestionReviewEditor({ question, onUpdated }: {
  question: QuestionDetail
  onUpdated: (question: QuestionDetail) => void
}) {
  const { teacher } = useTeachingAccess()
  const [submitting, setSubmitting] = useState(false)
  const isReady = question.grading_readiness === 'machine_ready'
  const canEnterPool = ['choice', 'fill_blank', 'true_false'].includes(question.question_type)

  async function changePoolStatus() {
    const body: QuestionWithdrawRequest = {
      expected_review_revision: question.review_revision,
      reviewer_name: teacher?.username || '任课教师',
    }
    setSubmitting(true)
    try {
      const updated = await apiPost<QuestionDetail>(
        `/questions/${question.id}/${isReady ? 'withdraw' : 'confirm-pool'}`, body,
      )
      onUpdated(updated)
      message.success(isReady ? '题目已从自动组卷池撤回' : '题目已确认进入自动组卷池')
    } catch (reason) {
      message.error((reason as Error).message)
    } finally {
      setSubmitting(false)
    }
  }

  if (!isReady && !canEnterPool) return null
  return <Popconfirm
    title={isReady ? '确认撤回这道题？' : '确认进入自动组卷池？'}
    description={isReady
      ? '撤回后，新作业不再选到本题；已有试卷快照不受影响。'
      : '系统将校验“编辑题目内容”中已保存的答案及判分设置。'}
    okText={isReady ? '确认撤回' : '确认入池'} cancelText="取消"
    onConfirm={() => void changePoolStatus()}
  >
    <Button type={isReady ? 'default' : 'primary'} danger={isReady} size="large"
      icon={isReady ? <RollbackOutlined /> : undefined} className="question-review-cta" loading={submitting}>
      {isReady ? '撤回' : '确认进入组卷池'}
    </Button>
  </Popconfirm>
}
