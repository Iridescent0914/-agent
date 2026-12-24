import { PlusOutlined, UploadOutlined } from '@ant-design/icons'
import { Alert, Button, Checkbox, Col, Divider, Form, Input, Modal, Radio, Row, Select, Space, Typography, Upload, message } from 'antd'
import type { UploadFile } from 'antd/es/upload/interface'
import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { apiDelete, apiPost, apiPostForm } from '../api/client'
import type { AssetInfo, QuestionAnswerItemInput, QuestionDetail } from '../types'
import { MathTextEditor } from './MathTextEditor'
import { QuestionClassificationFields } from './QuestionClassificationFields'
import { QuestionAnswerItemsEditor, answerItemFromReference, choiceLabelsInStem, newAnswerItem, normalizedAnswerItems } from './QuestionAnswerItemsEditor'

interface CreateValues {
  original_qid?: string
  grade: string
  chapter_code: string
  section: string
  main_knowledge_point_code: string
  exam_point_id: string
  question_type: 'choice' | 'fill_blank' | 'calculation' | 'solution' | 'true_false'
  difficulty: number
  question_text?: string
  options?: string[]
  reference_answer_raw?: string
  solution?: string
  wrong_analysis?: string
  estimated_score_rate?: string
  is_required: boolean
}

const questionTypes = [
  { value: 'choice', label: '选择题' },
  { value: 'fill_blank', label: '填空题' },
  { value: 'true_false', label: '判断题' },
  { value: 'calculation', label: '计算题' },
  { value: 'solution', label: '解答题' },
]

export function SingleQuestionUpload() {
  const navigate = useNavigate()
  const [form] = Form.useForm<CreateValues>()
  const [open, setOpen] = useState(false)
  const [saving, setSaving] = useState(false)
  const [images, setImages] = useState<UploadFile[]>([])
  const [separateOptions, setSeparateOptions] = useState(false)
  const [configureScoring, setConfigureScoring] = useState(false)
  const [answerItems, setAnswerItems] = useState<QuestionAnswerItemInput[]>([newAnswerItem('fill_blank')])
  const questionType = Form.useWatch('question_type', form)
  const questionText = Form.useWatch('question_text', form)
  const referenceAnswer = Form.useWatch('reference_answer_raw', form)
  const options = Form.useWatch('options', form)

  const begin = () => {
    form.resetFields()
    form.setFieldsValue({ difficulty: 3, is_required: false })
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
    const hasScoring = configureScoring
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
        wrong_analysis: values.wrong_analysis?.trim() || undefined,
        estimated_score_rate: values.estimated_score_rate?.trim() || undefined,
        is_required: values.is_required,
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
              setSeparateOptions(value === 'choice')
              setConfigureScoring(false)
              setAnswerItems([newAnswerItem(value)])
              if (value === 'choice') form.setFieldValue('options', ['', '', '', ''])
            }} /></Form.Item></Col>
          <Col xs={12} md={6}><Form.Item name="difficulty" label="难度" rules={[{ required: true }]}>
            <Select options={[1, 2, 3, 4, 5].map(value => ({ value, label: `${value} 星` }))} />
          </Form.Item></Col>
        </Row>
        <QuestionClassificationFields />
        <Form.Item name="question_text" label="题干" extra="有题图时可留空；新上传的图片保存后会放在题干末尾。"><MathTextEditor rows={5} maxLength={10000} /></Form.Item>
        <Form.Item label="题目图片（JPG、PNG、WebP；单张不超过 8 MB）">
          <Upload accept="image/jpeg,image/png,image/webp" listType="picture-card" multiple maxCount={64}
            fileList={images} beforeUpload={file => {
              if (!['image/jpeg', 'image/png', 'image/webp'].includes(file.type)) {
                message.error('仅支持 JPG、PNG 或 WebP 图片'); return Upload.LIST_IGNORE
              }
              if (file.size > 8 * 1024 * 1024) {
                message.error('单张图片不能超过 8 MB'); return Upload.LIST_IGNORE
              }
              return false
            }} onChange={({ fileList }) => setImages(fileList)}>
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
        {questionType && <Checkbox checked={configureScoring} onChange={event => {
          setConfigureScoring(event.target.checked)
          if (event.target.checked && referenceAnswer?.trim() && answerItems.length === 1 && !answerItems[0].answer.trim()) {
            setAnswerItems([answerItemFromReference(questionType, referenceAnswer || '')])
          }
        }}>设置判分项（可选；确认入池前完成）</Checkbox>}
        {questionType && configureScoring && <>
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
        <Form.Item name="solution" label="解析"><MathTextEditor rows={3} maxLength={10000} /></Form.Item>
        <Form.Item name="wrong_analysis" label="易错分析"><Input.TextArea rows={2} maxLength={10000} /></Form.Item>
        <Form.Item name="estimated_score_rate" label="预估得分率"><Input maxLength={64} placeholder="例如 65% 或 0.65" /></Form.Item>
      </Form>
    </Modal>
  </>
}
