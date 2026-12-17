import { DeleteOutlined, PlusOutlined } from '@ant-design/icons'
import { Button, Form, Input, InputNumber, Radio, Select, Typography } from 'antd'
import type { QuestionAnswerItemInput, QuestionAnswerMatchType, QuestionDetail } from '../types'
import { MathAnswerInput } from './MathAnswerInput'

interface StoredItem {
  item_id?: unknown
  subquestion_no?: unknown
  blank_no?: unknown
  answer?: unknown
  accepted_answers?: unknown
  answer_match_type?: unknown
}

export function newAnswerItem(questionType: string, subquestionNo = 1, blankNo = 1, finalAnswerOnly = false): QuestionAnswerItemInput {
  return {
    item_id: `sub_${subquestionNo}.blank_${blankNo}`,
    subquestion_no: subquestionNo,
    blank_no: blankNo,
    answer: '',
    accepted_answers: [],
    answer_match_type: questionType === 'choice' ? 'choice'
      : questionType === 'true_false' ? 'exact'
      : questionType === 'calculation' && finalAnswerOnly ? 'numeric'
        : questionType === 'calculation' || questionType === 'solution' ? 'manual' : 'exact',
  }
}

export function answerItemFromReference(questionType: string, reference: string, finalAnswerOnly = false): QuestionAnswerItemInput {
  const item = newAnswerItem(questionType, 1, 1, finalAnswerOnly)
  const raw = reference.trim()
  const formula = raw.match(/^\\\(([\s\S]+)\\\)$/) || raw.match(/^\$([^$]+)\$$/)
  if (questionType === 'choice') {
    item.answer = /^[A-H]$/i.test(raw) ? raw.toUpperCase() : ''
  } else if (questionType === 'true_false') {
    item.answer = ['正确', '错误'].includes(raw) ? raw : ''
  } else if (formula) {
    item.answer = formula[1].trim()
    item.answer_match_type = questionType === 'fill_blank' ? 'latex_exact' : item.answer_match_type
  } else {
    item.answer = raw.length <= 2000 ? raw : ''
    if (questionType === 'fill_blank' && /^-?(?:\d+\.?\d*|\.\d+)$/.test(raw)) {
      item.answer_match_type = 'numeric'
    }
  }
  return item
}

export function choiceLabelsInStem(text: string): string[] {
  const labels = Array.from(text.normalize('NFKC').matchAll(
    /(?:^|[\s;。])\(?\s*([A-H])\s*(?:\)|[.、:])/gm,
  ), match => match[1])
  const unique = Array.from(new Set(labels)).sort()
  return unique.includes('A') && unique.includes('B') ? unique : 'ABCDEFGH'.split('')
}

export function initialAnswerItems(question: QuestionDetail): QuestionAnswerItemInput[] {
  const stored = question.correct_answer
  const rawItems = stored && typeof stored === 'object' && 'kind' in stored &&
    (stored as { kind?: string }).kind === 'group'
    ? ((stored as { items?: StoredItem[] }).items || []) : []
  if (!rawItems.length) return [newAnswerItem(question.question_type, 1, 1,
    question.answer_normalization_rule.final_answer_only === true)]
  return rawItems.map((item, index) => ({
    item_id: String(item.item_id || index + 1),
    subquestion_no: Number(item.subquestion_no) || index + 1,
    blank_no: Number(item.blank_no) || 1,
    answer: item.answer == null ? '' : String(item.answer),
    accepted_answers: Array.isArray(item.accepted_answers)
      ? item.accepted_answers.map(String).filter(value => value !== String(item.answer ?? '')) : [],
    answer_match_type: String(item.answer_match_type || newAnswerItem(question.question_type, 1, 1,
      question.answer_normalization_rule.final_answer_only === true).answer_match_type) as QuestionAnswerMatchType,
  }))
}

export function normalizedAnswerItems(items: QuestionAnswerItemInput[]): QuestionAnswerItemInput[] {
  return items.map(item => ({
    ...item,
    item_id: `sub_${item.subquestion_no ?? 1}.blank_${item.blank_no ?? 1}`,
    answer: item.answer.trim(),
    accepted_answers: item.accepted_answers.map(value => value.trim()).filter(Boolean),
  }))
}

export function QuestionAnswerItemsEditor({
  questionType, items, onChange, finalAnswerOnly = false, optionLabels = 'ABCDEFGH'.split(''),
}: {
  questionType: string
  items: QuestionAnswerItemInput[]
  onChange: (items: QuestionAnswerItemInput[]) => void
  finalAnswerOnly?: boolean
  optionLabels?: string[]
}) {
  const isChoice = questionType === 'choice'
  const isTrueFalse = questionType === 'true_false'
  const isManual = (questionType === 'calculation' || questionType === 'solution') && !finalAnswerOnly
  const update = (index: number, patch: Partial<QuestionAnswerItemInput>) =>
    onChange(items.map((item, position) => position === index ? { ...item, ...patch } : item))
  const add = () => {
    const subquestionNo = Math.max(1, ...items.map(item => item.subquestion_no ?? 1))
    const blankNo = Math.max(0, ...items.filter(item => (item.subquestion_no ?? 1) === subquestionNo)
      .map(item => item.blank_no ?? 1)) + 1
    onChange([...items, newAnswerItem(questionType, subquestionNo, blankNo, finalAnswerOnly)])
  }

  return <>
    {items.map((item, index) => <div className="answer-item-editor" key={index}>
      <div className="answer-item-heading">
        <Typography.Text strong>答案项 {index + 1}</Typography.Text>
        <Button danger type="text" icon={<DeleteOutlined />} disabled={items.length === 1}
          onClick={() => onChange(items.filter((_, position) => position !== index))}>删除</Button>
      </div>
      <div className="answer-item-grid">
        <Form.Item label="小题号" required><InputNumber min={1} max={99} value={item.subquestion_no}
          onChange={value => update(index, { subquestion_no: value ?? 1 })} /></Form.Item>
        <Form.Item label="空号 / 作答区号" required><InputNumber min={1} max={99} value={item.blank_no}
          onChange={value => update(index, { blank_no: value ?? 1 })} /></Form.Item>
        <Form.Item label="判分方式" required><Select value={item.answer_match_type} disabled={isChoice || isTrueFalse || isManual}
          options={isChoice ? [{ value: 'choice', label: '选项匹配' }]
            : isTrueFalse ? [{ value: 'exact', label: '判断匹配' }]
              : isManual ? [{ value: 'manual', label: '教师人工评分' }]
                : [{ value: 'numeric', label: '数值（整数/小数）' }, { value: 'exact', label: '精确文本' },
                  { value: 'latex_exact', label: '公式（LaTeX 精确匹配）' }]}
          onChange={(value: QuestionAnswerMatchType) => update(index, { answer_match_type: value })} /></Form.Item>
      </div>
      <Form.Item label="标准答案" extra="待入库验证时可留空；确认进入组卷池前需补齐。">
        {isChoice ? <Select value={item.answer || undefined} placeholder="选择正确选项"
          options={optionLabels.map(value => ({ value, label: value }))}
          onChange={answer => update(index, { answer })} />
          : isTrueFalse ? <Radio.Group value={item.answer || undefined}
            onChange={event => update(index, { answer: event.target.value })}>
            <Radio.Button value="正确">正确</Radio.Button><Radio.Button value="错误">错误</Radio.Button>
          </Radio.Group>
            : item.answer_match_type === 'latex_exact' ? <MathAnswerInput value={item.answer}
              onChange={answer => update(index, { answer })} />
              : <Input.TextArea value={item.answer} rows={isManual ? 4 : 1}
                placeholder={item.answer_match_type === 'numeric' ? '例如：-2.5' : '输入标准答案或参考解答'}
                onChange={event => update(index, { answer: event.target.value })} />}
      </Form.Item>
      {!isManual && <Form.Item label="其他可接受答案（可留空）" extra="每行一个；不会增加空格数量">
        <Input.TextArea rows={2} value={item.accepted_answers.join('\n')}
          onChange={event => update(index, { accepted_answers: event.target.value.split('\n') })} />
      </Form.Item>}
    </div>)}
    <Button icon={<PlusOutlined />} onClick={add}>添加小题/空</Button>
  </>
}
