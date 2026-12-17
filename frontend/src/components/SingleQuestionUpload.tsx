import { PlusOutlined, UploadOutlined } from '@ant-design/icons'
import { Alert, Button, Checkbox, Col, Divider, Form, Input, Modal, Radio, Row, Select, Space, Typography, Upload, message } from 'antd'
import type { UploadFile } from 'antd/es/upload/interface'
import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { apiDelete, apiGet, apiPost, apiPostForm } from '../api/client'
import type { AssetInfo, QuestionAnswerItemInput, QuestionDetail } from '../types'
import { MathTextEditor } from './MathTextEditor'
import { QuestionAnswerItemsEditor, answerItemFromReference, choiceLabelsInStem, newAnswerItem, normalizedAnswerItems } from './QuestionAnswerItemsEditor'
import { useTeachingAccess } from './TeachingAccess'

interface ExamPoint { id: string; name: string; is_default: boolean }
interface KnowledgePoint { key: string; name: string; exam_points: ExamPoint[] }
interface Section { name: string; knowledge_points: KnowledgePoint[] }
interface Chapter { code: string; name: string; sections: Section[] }
interface Grade { name: string; chapters: Chapter[] }
interface ExamPointTree { grades: Grade[] }

interface CreateValues {
  original_qid?: string
  grade: string
  chapter_code: string
  section: string
  main_knowledge_point_code: string
  exam_point_id: string
  question_type: 'choice' | 'fill_blank' | 'calculation' | 'solution' | 'true_false' | 'unknown'
  difficulty: number
  question_text?: string
  options?: string[]
  reference_answer_raw?: string
  solution?: string
  is_required: boolean
}

const questionTypes = [
  { value: 'unknown', label: '待确认题型' },
  { value: 'choice', label: '选择题' },
  { value: 'fill_blank', label: '填空题' },
  { value: 'true_false', label: '判断题' },
  { value: 'calculation', label: '计算题' },
  { value: 'solution', label: '解答题' },
]

export function SingleQuestionUpload() {
  const { teacher } = useTeachingAccess()
  const navigate = useNavigate()
  const [form] = Form.useForm<CreateValues>()
  const [open, setOpen] = useState(false)
  const [saving, setSaving] = useState(false)
  const [tree, setTree] = useState<ExamPointTree | null>(null)
  const [images, setImages] = useState<UploadFile[]>([])
  const [separateOptions, setSeparateOptions] = useState(false)
  const [configureScoring, setConfigureScoring] = useState(false)
  const [answerItems, setAnswerItems] = useState<QuestionAnswerItemInput[]>([newAnswerItem('fill_blank')])
  const gradeName = Form.useWatch('grade', form)
  const chapterCode = Form.useWatch('chapter_code', form)
  const sectionName = Form.useWatch('section', form)
  const knowledgeCode = Form.useWatch('main_knowledge_point_code', form)
  const questionType = Form.useWatch('question_type', form)
  const questionText = Form.useWatch('question_text', form)
  const referenceAnswer = Form.useWatch('reference_answer_raw', form)
  const options = Form.useWatch('options', form)
  const grade = tree?.grades.find(item => item.name === gradeName)
  const chapter = grade?.chapters.find(item => item.code === chapterCode)
  const section = chapter?.sections.find(item => item.name === sectionName)
  const knowledge = section?.knowledge_points.find(item => item.key === knowledgeCode)

  useEffect(() => {
    if (!open || tree) return
    apiGet<ExamPointTree>('/exam-points/tree').then(setTree)
      .catch((reason: Error) => message.error(reason.message))
  }, [open, tree])

  const begin = () => {
    form.resetFields()
    form.setFieldsValue({ question_type: 'unknown', difficulty: 3, is_required: false })
    setSeparateOptions(false)
    setConfigureScoring(false)
    setAnswerItems([newAnswerItem('fill_blank')])
    setImages([])
    setOpen(true)
  }

  const save = async () => {
    let values: CreateValues
    try { values = await form.validateFields() } catch { return }
    if (!values.question_text?.trim() && images.length === 0) {
      message.error('请填写题干，或上传至少一张题图')
      return
    }
    const hasReference = Boolean(values.reference_answer_raw?.trim())
    const hasScoring = configureScoring && values.question_type !== 'unknown'
    const normalized = normalizedAnswerItems(answerItems)
    if (hasScoring && new Set(normalized.map(item => item.item_id)).size !== normalized.length) {
      message.error('同一小题的空号不能重复')
      return
    }
    const scoringComplete = hasScoring && hasReference && normalized.every(item => item.answer)
    setSaving(true)
    const uploaded: AssetInfo[] = []
    try {
      for (const image of images) {
        if (!image.originFileObj) throw new Error(`无法读取图片：${image.name}`)
        const body = new FormData()
        body.append('file', image.originFileObj)
        uploaded.push(await apiPostForm<AssetInfo>('/questions/assets', body))
      }
      const options = values.question_type === 'choice' && separateOptions
        ? (values.options || []).map(value => value.trim()) : null
      const created = await apiPost<QuestionDetail>('/questions', {
        original_qid: values.original_qid?.trim() || undefined,
        question_type: values.question_type,
        difficulty: values.difficulty,
        question_text: values.question_text?.trim() || '',
        options,
        reference_answer_raw: values.reference_answer_raw?.trim() || '',
        answer_items: scoringComplete ? normalized : undefined,
        answer_items_draft: hasScoring && !scoringComplete ? normalized : undefined,
        main_knowledge_point_code: values.main_knowledge_point_code,
        exam_point_id: values.exam_point_id,
        solution: values.solution?.trim() || undefined,
        is_required: values.is_required,
        operator_name: teacher?.username || '任课教师',
        assets: uploaded.map(asset => ({ path: asset.path })),
      })
      message.success(scoringComplete ? '单题和判分项已保存，当前仍待入库验证'
        : hasScoring ? '未完成的判分项已保存为草稿，当前仍待入库验证' : '单题已上传，当前处于待入库验证')
      setOpen(false)
      navigate(`/questions/${created.id}`)
    } catch (reason) {
      await Promise.allSettled(uploaded.map(asset => {
        const filename = asset.path.split('/').pop()
        return filename ? apiDelete(`/questions/assets/${filename}`) : Promise.resolve()
      }))
      message.error((reason as Error).message)
    } finally {
      setSaving(false)
    }
  }

  return <>
    <Button type="primary" icon={<UploadOutlined />} onClick={begin}>上传单题</Button>
    <Modal title="上传单题" width={820} open={open} okText="保存到题库"
      cancelText="取消" confirmLoading={saving} cancelButtonProps={{ disabled: saving }}
      closable={!saving} maskClosable={!saving} keyboard={!saving}
      onOk={() => void save()} onCancel={() => { if (!saving) setOpen(false) }} destroyOnClose>
      <Alert showIcon type="info" style={{ marginBottom: 16 }}
        message="上传后先进入待入库验证"
        description="参考答案和判分项均可暂不填写。符合入池条件的题目，上传后仍需在题目详情中单独确认进入组卷池。" />
      <Form form={form} layout="vertical" disabled={saving}>
        <Row gutter={16}>
          <Col xs={24} md={12}><Form.Item name="original_qid" label="题目编号（可留空，系统自动生成）"><Input maxLength={180} /></Form.Item></Col>
          <Col xs={12} md={6}><Form.Item name="question_type" label="题型" rules={[{ required: true }]}>
            <Select options={questionTypes} onChange={(value: string) => {
              setSeparateOptions(false)
              setConfigureScoring(false)
              setAnswerItems([newAnswerItem(value)])
              if (value === 'choice') form.setFieldValue('options', ['', '', '', ''])
            }} /></Form.Item></Col>
          <Col xs={12} md={6}><Form.Item name="difficulty" label="难度" rules={[{ required: true }]}>
            <Select options={[1, 2, 3, 4, 5].map(value => ({ value, label: `${value} 星` }))} />
          </Form.Item></Col>
        </Row>
        <Row gutter={16}>
          <Col xs={12} md={6}><Form.Item name="grade" label="年级" rules={[{ required: true }]}>
            <Select showSearch optionFilterProp="label" options={(tree?.grades || []).map(item => ({ value: item.name, label: item.name }))}
              onChange={() => form.setFieldsValue({ chapter_code: undefined, section: undefined, main_knowledge_point_code: undefined, exam_point_id: undefined })} />
          </Form.Item></Col>
          <Col xs={12} md={6}><Form.Item name="chapter_code" label="章" rules={[{ required: true }]}>
            <Select showSearch optionFilterProp="label" disabled={!gradeName}
              options={(grade?.chapters || []).map(item => ({ value: item.code, label: item.name }))}
              onChange={() => form.setFieldsValue({ section: undefined, main_knowledge_point_code: undefined, exam_point_id: undefined })} />
          </Form.Item></Col>
          <Col xs={12} md={6}><Form.Item name="section" label="主属节" rules={[{ required: true }]}>
            <Select showSearch optionFilterProp="label" disabled={!chapterCode}
              options={(chapter?.sections || []).map(item => ({ value: item.name, label: item.name }))}
              onChange={() => form.setFieldsValue({ main_knowledge_point_code: undefined, exam_point_id: undefined })} />
          </Form.Item></Col>
          <Col xs={12} md={6}><Form.Item name="main_knowledge_point_code" label="主属知识点" rules={[{ required: true }]}>
            <Select showSearch optionFilterProp="label" disabled={!sectionName}
              options={(section?.knowledge_points || []).map(item => ({ value: item.key, label: item.name }))}
              onChange={(code: string) => {
                const point = section?.knowledge_points.find(item => item.key === code)
                form.setFieldValue('exam_point_id', point?.exam_points.find(item => item.is_default)?.id)
              }} />
          </Form.Item></Col>
        </Row>
        <Form.Item name="exam_point_id" label="主属考点" rules={[{ required: true }]}>
          <Select showSearch optionFilterProp="label" disabled={!knowledgeCode}
            options={(knowledge?.exam_points || []).map(item => ({ value: item.id, label: item.name }))} />
        </Form.Item>
        <Form.Item name="question_text" label="题干文字（有题图时可留空）"><MathTextEditor rows={5} maxLength={10000} /></Form.Item>
        <Form.Item label="题图（JPG、PNG、WebP；单张不超过 8 MB）">
          <Upload accept="image/jpeg,image/png,image/webp" listType="picture-card" multiple maxCount={8}
            fileList={images} beforeUpload={file => {
              if (!['image/jpeg', 'image/png', 'image/webp'].includes(file.type)) {
                message.error('仅支持 JPG、PNG 或 WebP 图片'); return Upload.LIST_IGNORE
              }
              if (file.size > 8 * 1024 * 1024) {
                message.error('单张图片不能超过 8 MB'); return Upload.LIST_IGNORE
              }
              return false
            }} onChange={({ fileList }) => setImages(fileList)}>
            {images.length < 8 && <div><PlusOutlined /><div>添加题图</div></div>}
          </Upload>
        </Form.Item>
        {questionType === 'choice' && <Form.Item label="选项位置">
          <Radio.Group value={separateOptions ? 'separate' : 'inline'} onChange={event => {
            const separate = event.target.value === 'separate'
            setSeparateOptions(separate)
            if (separate && !(form.getFieldValue('options') as string[] | undefined)?.length) {
              form.setFieldValue('options', ['', '', '', ''])
            }
          }}>
            <Radio value="inline">选项已写在题干或题图中</Radio>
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
                  <Input maxLength={2000} placeholder={`填写选项 ${String.fromCharCode(65 + index)} 的内容`} />
                </Form.Item>
                <Button danger type="link" disabled={saving || fields.length <= 2}
                  onClick={() => remove(field.name)}>删除</Button>
              </div>)}
              <Button disabled={saving || fields.length >= 8} onClick={() => add('')}>添加选项</Button>
            </Space>
          </Form.Item>}
        </Form.List>}
        <Form.Item name="reference_answer_raw" label="参考答案（可留空）"><MathTextEditor rows={3} maxLength={5000} /></Form.Item>
        {questionType !== 'unknown' && <Checkbox checked={configureScoring} onChange={event => {
          setConfigureScoring(event.target.checked)
          if (event.target.checked && referenceAnswer?.trim() && answerItems.length === 1 && !answerItems[0].answer.trim()) {
            setAnswerItems([answerItemFromReference(questionType, referenceAnswer || '')])
          }
        }}>设置判分项（可选；确认入池前完成）</Checkbox>}
        {questionType !== 'unknown' && configureScoring && <>
          <Divider orientation="left">判分项设置</Divider>
          <Typography.Paragraph type="secondary">填写参考答案后可预填标准答案；没有参考答案时可先设置小题号、空号和判分方式，保存为草稿。</Typography.Paragraph>
          {referenceAnswer?.trim() && answerItems.length === 1 && <Button style={{ marginBottom: 16 }} onClick={() => {
            const copied = answerItemFromReference(questionType, referenceAnswer || '')
            if (!copied.answer) {
              message.info('参考答案不是单个选项或判断结果，请在下方选择标准答案')
              return
            }
            setAnswerItems([{ ...answerItems[0], answer: copied.answer,
              answer_match_type: copied.answer_match_type, accepted_answers: [] }])
          }}>用当前参考答案更新标准答案</Button>}
          <QuestionAnswerItemsEditor questionType={questionType} items={answerItems} onChange={setAnswerItems}
            optionLabels={separateOptions && Array.isArray(options)
              ? 'ABCDEFGH'.slice(0, options.length).split('')
              : choiceLabelsInStem(questionText || '')} />
        </>}
        <Form.Item name="solution" label="解析（可留空）"><MathTextEditor rows={3} maxLength={10000} /></Form.Item>
        <Form.Item name="is_required" label="是否必做"><Select options={[{ value: false, label: '否' }, { value: true, label: '是' }]} /></Form.Item>
      </Form>
    </Modal>
  </>
}
