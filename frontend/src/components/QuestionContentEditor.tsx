import { PlusOutlined } from '@ant-design/icons'
import { Alert, Button, Checkbox, Col, Divider, Form, Input, Modal, Radio, Row, Select, Space, Typography, Upload, message } from 'antd'
import type { UploadFile } from 'antd/es/upload/interface'
import { useEffect, useState } from 'react'
import { apiDelete, apiGet, apiPostForm, apiPut } from '../api/client'
import type { AssetInfo, QuestionAnswerItemInput, QuestionCatalogChapter, QuestionDetail, QuestionUpdateRequest } from '../types'
import type { KnowledgePoint } from '../types/profile'
import { MathTextEditor } from './MathTextEditor'
import { QuestionAnswerItemsEditor, initialAnswerItems, newAnswerItem, normalizedAnswerItems } from './QuestionAnswerItemsEditor'
import { useTeachingAccess } from './TeachingAccess'

interface EditValues extends Omit<QuestionUpdateRequest, 'expected_review_revision' | 'answer_items' | 'answer_items_draft'> {
  chapter_code: string
}

interface ExamPointOption { id: string; name: string; is_default: boolean }

const questionTypes = [
  { value: 'choice', label: '选择题' },
  { value: 'fill_blank', label: '填空题' },
  { value: 'calculation', label: '计算题' },
  { value: 'solution', label: '解答题' },
  { value: 'true_false', label: '判断题' },
]

function editableText(text: string, assets: AssetInfo[]) {
  const teacherPaths = assets.map(asset => asset.path).filter(path => path.startsWith('assets/teacher/'))
  return text.replace(/\[ASSET:(assets\/teacher\/[0-9a-f]{32}\.png)\]/g, (marker, path: string) => {
    const index = teacherPaths.indexOf(path)
    return index < 0 ? marker : `【题目图片${index + 1}】`
  }).trim()
}

function storedText(text: string, originalAssets: AssetInfo[], retainedPaths: string[]) {
  const teacherPaths = originalAssets.map(asset => asset.path).filter(path => path.startsWith('assets/teacher/'))
  const retained = new Set(retainedPaths)
  return text.replace(/【题目图片(\d+)】/g, (token, number: string) => {
    const path = teacherPaths[Number(number) - 1]
    return path && retained.has(path) ? `[ASSET:${path}]` : ''
  })
}

function editableOptions(options: unknown): string[] {
  if (Array.isArray(options)) {
    const ordered = options.every(item => item && typeof item === 'object' && typeof item.key === 'string')
      ? [...options].sort((a, b) => String(a.key).localeCompare(String(b.key))) : options
    return ordered.map((item) => {
      if (item && typeof item === 'object' && typeof item.text === 'string') return item.text
      return String(item).replace(/^\s*[A-H]\s*[.．、:：]\s*/i, '')
    })
  }
  if (options && typeof options === 'object') {
    return Object.entries(options as Record<string, unknown>)
      .sort(([left], [right]) => left.localeCompare(right)).map(([, value]) => {
      const record = value && typeof value === 'object' ? value as Record<string, unknown> : null
      return record && typeof record.text === 'string' ? record.text : String(value)
    })
  }
  return ['', '', '', '']
}

function hasSeparateOptions(options: unknown): boolean {
  if (Array.isArray(options)) return options.length > 0
  return Boolean(options && typeof options === 'object' && Object.keys(options).length > 0)
}

function choiceLabelsInStem(text: string): string[] {
  const labels = Array.from(text.normalize('NFKC').matchAll(
    /(?:^|[\s;。])\(?\s*([A-H])\s*(?:\)|[.、:])/gm,
  ), match => match[1])
  const unique = Array.from(new Set(labels)).sort()
  return unique.includes('A') && unique.includes('B') ? unique : 'ABCDEFGH'.split('')
}

function answerItemFromReference(questionType: string, reference: string, finalAnswerOnly = false): QuestionAnswerItemInput {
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

function existingFile(asset: AssetInfo): UploadFile {
  return {
    uid: `existing:${asset.path}`,
    name: asset.path.split('/').pop() || '题目图片',
    status: asset.web_url ? 'done' : 'error',
    url: asset.web_url || undefined,
  }
}

export function QuestionContentEditor({
  question,
  onUpdated,
}: {
  question: QuestionDetail
  onUpdated: (question: QuestionDetail) => void
}) {
  const { teacher } = useTeachingAccess()
  const [form] = Form.useForm<EditValues>()
  const [open, setOpen] = useState(false)
  const [saving, setSaving] = useState(false)
  const [images, setImages] = useState<UploadFile[]>([])
  const [knowledgePoints, setKnowledgePoints] = useState<KnowledgePoint[]>([])
  const [chapters, setChapters] = useState<QuestionCatalogChapter[]>([])
  const [examPoints, setExamPoints] = useState<ExamPointOption[]>([])
  const [answerItems, setAnswerItems] = useState<QuestionAnswerItemInput[]>([])
  const [configureScoring, setConfigureScoring] = useState(false)
  const [separateOptions, setSeparateOptions] = useState(false)
  const questionType = Form.useWatch('question_type', form)
  const questionText = Form.useWatch('question_text', form)
  const chapterCode = Form.useWatch('chapter_code', form)
  const selectedKpCode = Form.useWatch('main_knowledge_point_code', form)
  const referenceAnswer = Form.useWatch('reference_answer_raw', form)
  const options = Form.useWatch('options', form)
  const selectedKp = knowledgePoints.find((point) => point.code === selectedKpCode)

  useEffect(() => {
    apiGet<QuestionCatalogChapter[]>('/questions/catalog')
      .then(setChapters)
      .catch(() => undefined)
  }, [])

  useEffect(() => {
    if (!chapterCode) { setKnowledgePoints([]); return }
    const controller = new AbortController()
    setKnowledgePoints([])
    apiGet<KnowledgePoint[]>(`/knowledge-points?chapter_code=${encodeURIComponent(chapterCode)}`, controller.signal)
      .then(setKnowledgePoints)
      .catch(() => undefined)
    return () => controller.abort()
  }, [chapterCode])

  useEffect(() => {
    if (!selectedKpCode) { setExamPoints([]); return }
    const controller = new AbortController()
    apiGet<ExamPointOption[]>(`/exam-points/knowledge/${encodeURIComponent(selectedKpCode)}`, controller.signal)
      .then((points) => {
        setExamPoints(points)
        if (!form.getFieldValue('exam_point_id')) {
          form.setFieldValue('exam_point_id', points.find(point => point.is_default)?.id)
        }
      })
      .catch((reason: Error) => { if (reason.name !== 'AbortError') message.error(reason.message) })
    return () => controller.abort()
  }, [selectedKpCode, form])

  const begin = () => {
    form.setFieldsValue({
      original_qid: question.original_qid,
      chapter_code: question.chapter.code,
      question_type: question.question_type === 'unknown' ? 'fill_blank' : question.question_type,
      difficulty: question.difficulty,
      question_text: editableText(question.question_text, question.assets),
      options: editableOptions(question.options),
      reference_answer_raw: question.reference_answer_raw,
      main_knowledge_point_code: question.main_knowledge_point.code,
      exam_point_id: question.exam_point_id,
      solution: question.solution || undefined,
      wrong_analysis: question.wrong_analysis || undefined,
      estimated_score_rate: question.estimated_score_rate || undefined,
      is_required: question.is_required,
      operator_name: teacher?.username || '任课教师',
    })
    setImages(question.assets.map(existingFile))
    setSeparateOptions(question.question_type === 'choice' && hasSeparateOptions(question.options))
    const savedAnswerItems = initialAnswerItems(question)
    setAnswerItems(savedAnswerItems)
    setConfigureScoring(savedAnswerItems.some(item => item.answer.trim()))
    setOpen(true)
  }

  const save = async () => {
    let values: EditValues
    try {
      values = await form.validateFields()
    } catch {
      return
    }
    const { chapter_code, ...questionValues } = values
    void chapter_code
    const hasReference = Boolean(values.reference_answer_raw?.trim())
    const hasScoring = hasReference && configureScoring
    const normalized = normalizedAnswerItems(answerItems)
    if (hasScoring && new Set(normalized.map(item => item.item_id)).size !== normalized.length) {
      message.error('同一小题的空号不能重复')
      return
    }
    const scoringComplete = hasScoring && normalized.every(item => item.answer)
    setSaving(true)
    const newlyUploaded: AssetInfo[] = []
    try {
      const assetPaths: string[] = []
      for (const image of images) {
        if (image.uid.startsWith('existing:')) {
          assetPaths.push(image.uid.slice('existing:'.length))
          continue
        }
        if (!image.originFileObj) throw new Error(`无法读取图片：${image.name}`)
        const body = new FormData()
        body.append('file', image.originFileObj)
        const uploaded = await apiPostForm<AssetInfo>('/questions/assets', body)
        newlyUploaded.push(uploaded)
        assetPaths.push(uploaded.path)
      }
      const cleanedOptions = values.question_type === 'choice' && separateOptions
        ? (values.options || []).map(item => item?.trim()).filter(Boolean)
        : null
      const updated = await apiPut<QuestionDetail>(`/questions/${question.id}`, {
        ...questionValues,
        question_text: storedText(values.question_text, question.assets, assetPaths),
        options: cleanedOptions,
        answer_items: scoringComplete ? normalized : undefined,
        answer_items_draft: hasScoring && !scoringComplete ? normalized : undefined,
        reference_answer_raw: values.reference_answer_raw?.trim() || '',
        solution: values.solution?.trim() || undefined,
        wrong_analysis: values.wrong_analysis?.trim() || undefined,
        assets: assetPaths.map((path) => ({ path })),
        expected_review_revision: question.review_revision,
      })
      const retained = new Set(assetPaths)
      await Promise.allSettled(question.assets
        .filter((asset) => asset.path.startsWith('assets/teacher/') && !retained.has(asset.path))
        .map((asset) => {
          const filename = asset.path.split('/').pop()
          return filename ? apiDelete(`/questions/assets/${filename}`) : Promise.resolve()
        }))
      onUpdated(updated)
      setOpen(false)
      message.success(scoringComplete ? '题目与判分项已保存，确认后可进入组卷池'
        : hasScoring ? '未完成的判分项已保存为草稿，当前仍待入库验证' : '题目已保存，当前仍待入库验证')
    } catch (reason) {
      await Promise.allSettled(newlyUploaded.map((asset) => {
        const filename = asset.path.split('/').pop()
        return filename ? apiDelete(`/questions/assets/${filename}`) : Promise.resolve()
      }))
      message.error((reason as Error).message)
    } finally {
      setSaving(false)
    }
  }

  return <>
    <Button onClick={begin}>编辑题目内容</Button>
    <Modal
      title="编辑题目内容"
      width={820}
      open={open}
      okText="保存题目与答案设置"
      cancelText="取消"
      confirmLoading={saving}
      onOk={() => void save()}
      onCancel={() => setOpen(false)}
      destroyOnClose
    >
      <Alert
        type="warning"
        showIcon
        message="保存修改后，题目进入待入库验证"
        description="参考答案和判分项均可暂不填写。需要进入组卷池时，再设置判分项并单独确认；已有试卷继续使用原发布快照。"
      />
      <Form form={form} layout="vertical">
        <Row gutter={16}>
          <Col xs={24} md={12}><Form.Item name="original_qid" label="题目编号" rules={[{ required: true, whitespace: true }]}><Input maxLength={180} /></Form.Item></Col>
          <Col xs={12} md={6}><Form.Item name="question_type" label="题型" rules={[{ required: true }]}><Select options={questionTypes}
            onChange={(value: string) => {
              setAnswerItems([newAnswerItem(value, 1, 1,
                value === 'calculation' && question.answer_normalization_rule.final_answer_only === true)])
              setSeparateOptions(value === 'choice')
              if (value === 'choice' && !(form.getFieldValue('options') as string[] | undefined)?.length) {
                form.setFieldValue('options', ['', '', '', ''])
              }
            }} /></Form.Item></Col>
          <Col xs={12} md={6}><Form.Item name="difficulty" label="难度" rules={[{ required: true }]}><Select options={[1, 2, 3, 4, 5].map((value) => ({ value, label: `${value} 星` }))} /></Form.Item></Col>
        </Row>
        <Row gutter={16}>
          <Col xs={24} md={8}><Form.Item name="chapter_code" label="章节" rules={[{ required: true }]}><Select options={chapters.map((chapter) => ({ value: chapter.code, label: chapter.name }))} onChange={() => form.setFieldsValue({ main_knowledge_point_code: undefined, exam_point_id: undefined })} /></Form.Item></Col>
          <Col xs={24} md={8}><Form.Item name="main_knowledge_point_code" label="节内主属 KP" rules={[{ required: true }]}><Select showSearch optionFilterProp="label" disabled={!chapterCode} options={knowledgePoints.map((point) => ({ value: point.code, label: `${point.name} · ${point.code}` }))} onChange={() => form.setFieldValue('exam_point_id', undefined)} /></Form.Item></Col>
          <Col xs={24} md={8}><Form.Item label="主属节（由 KP 自动确定）"><Input value={selectedKp?.section || '请选择主属 KP'} disabled /></Form.Item></Col>
        </Row>
        <Row gutter={16}>
          <Col xs={24} md={8}><Form.Item label="年级（由 KP 自动确定）"><Input value={selectedKp?.grade || '请选择主属 KP'} disabled /></Form.Item></Col>
          <Col xs={24} md={10}><Form.Item label="核心素养（由 KP 自动确定）"><Input value={selectedKp?.core_competencies.join('、') || '请选择主属 KP'} disabled /></Form.Item></Col>
          <Col xs={24} md={6}><Form.Item name="is_required" label="是否为必做题" rules={[{ required: true }]}><Select options={[{ value: true, label: '是' }, { value: false, label: '否' }]} /></Form.Item></Col>
        </Row>
        <Form.Item name="exam_point_id" label="主属考点" rules={[{ required: true, message: '请选择主属考点' }]}>
          <Select showSearch optionFilterProp="label" disabled={!selectedKpCode} placeholder="先选择知识点"
            options={examPoints.map(point => ({ value: point.id, label: `${point.name}${point.is_default ? '（默认）' : ''}` }))} />
        </Form.Item>
        <Form.Item name="question_text" label="题干" extra="【题目图片1】等字样表示图片在题干中的位置，可移动位置；新上传的图片保存后会放在题干末尾。" rules={[{ required: true, whitespace: true }]}><MathTextEditor rows={5} maxLength={10000} /></Form.Item>
        <Form.Item label="题目图片">
          <Upload
            accept="image/jpeg,image/png,image/webp"
            listType="picture-card"
            multiple
            maxCount={64}
            fileList={images}
            beforeUpload={(file) => {
              if (!['image/jpeg', 'image/png', 'image/webp'].includes(file.type)) {
                message.error('仅支持 JPG、PNG 或 WebP 图片')
                return Upload.LIST_IGNORE
              }
              if (file.size > 8 * 1024 * 1024) {
                message.error('单张图片不能超过 8MB')
                return Upload.LIST_IGNORE
              }
              return false
            }}
            onChange={({ fileList }) => setImages(fileList)}
          >
            {images.length < 64 && <div><PlusOutlined /><div style={{ marginTop: 8 }}>添加图片</div></div>}
          </Upload>
        </Form.Item>
        {questionType === 'choice' && <Form.Item label="选项位置" extra="题干中已有 A、B、C、D 等选项时，选择“选项已写在题干中”，避免重复显示。">
          <Radio.Group value={separateOptions ? 'separate' : 'inline'} onChange={event => {
            const separate = event.target.value === 'separate'
            setSeparateOptions(separate)
            if (separate && !(form.getFieldValue('options') as string[] | undefined)?.length) {
              form.setFieldValue('options', ['', '', '', ''])
            }
          }}>
            <Radio value="inline">选项已写在题干中</Radio>
            <Radio value="separate">单独填写选项</Radio>
          </Radio.Group>
        </Form.Item>}
        {questionType === 'choice' && separateOptions && <Form.List name="options">
          {(fields, { add, remove }) => <Form.Item label="选择题选项" required>
            <Space direction="vertical" className="full-width">
              {fields.map((field, index) => <div key={field.key}
                style={{ display: 'flex', alignItems: 'flex-start', gap: 8, width: '100%' }}>
                <Typography.Text strong style={{ paddingTop: 5, width: 24 }}>{String.fromCharCode(65 + index)}.</Typography.Text>
                <Form.Item {...field} style={{ flex: 1, minWidth: 0, marginBottom: 8 }}
                  rules={[{ required: true, whitespace: true, message: '请填写选项内容' }]}>
                  <Input placeholder={`填写选项 ${String.fromCharCode(65 + index)} 的内容`} maxLength={2000} />
                </Form.Item>
                <Button danger type="link" disabled={fields.length <= 2} onClick={() => remove(field.name)}>删除</Button>
              </div>)}
              <Button disabled={fields.length >= 8} onClick={() => add('')}>添加选项</Button>
            </Space>
          </Form.Item>}
        </Form.List>}
        <Form.Item name="reference_answer_raw" label="参考答案（可留空）">
          <MathTextEditor rows={3} maxLength={5000} />
        </Form.Item>
        {referenceAnswer?.trim() && <Checkbox checked={configureScoring} onChange={event => {
          setConfigureScoring(event.target.checked)
          if (event.target.checked && answerItems.length === 1 && !answerItems[0].answer.trim()) {
            setAnswerItems([answerItemFromReference(questionType, referenceAnswer,
              question.answer_normalization_rule.final_answer_only === true)])
          }
        }}>设置判分项（可选；确认入池前完成）</Checkbox>}
        {referenceAnswer?.trim() && configureScoring && <>
          <Divider orientation="left">判分项设置</Divider>
          <Typography.Paragraph type="secondary">首次启用时会从参考答案预填单个标准答案；复合题可按小题、空位修改或添加答案项。保存后仍需单独确认入池。</Typography.Paragraph>
          {answerItems.length === 1 && <Button style={{ marginBottom: 16 }} onClick={() => {
            const copied = answerItemFromReference(questionType, referenceAnswer,
              question.answer_normalization_rule.final_answer_only === true)
            if (!copied.answer) {
              message.info('参考答案不是单个选项或判断结果，请在下方选择标准答案')
              return
            }
            setAnswerItems([{ ...answerItems[0], answer: copied.answer,
              answer_match_type: copied.answer_match_type, accepted_answers: [] }])
          }}>用当前参考答案更新标准答案</Button>}
          <QuestionAnswerItemsEditor questionType={questionType} items={answerItems} onChange={setAnswerItems}
            finalAnswerOnly={question.answer_normalization_rule.final_answer_only === true}
            optionLabels={separateOptions && Array.isArray(options)
              ? 'ABCDEFGH'.slice(0, options.length).split('')
              : choiceLabelsInStem(questionText || '')} />
        </>}
        <Form.Item name="solution" label="解析"><MathTextEditor rows={3} maxLength={10000} /></Form.Item>
        <Form.Item name="wrong_analysis" label="易错分析"><Input.TextArea rows={2} maxLength={10000} /></Form.Item>
        <Form.Item name="estimated_score_rate" label="预估得分率"><Input maxLength={64} placeholder="例如 65% 或 0.65" /></Form.Item>
        <Form.Item name="operator_name" label="操作教师" rules={[{ required: true, whitespace: true }]}><Input maxLength={80} /></Form.Item>
      </Form>
    </Modal>
  </>
}
