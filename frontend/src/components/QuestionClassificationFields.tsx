import { Col, Form, Input, Row, Select, message } from 'antd'
import { useEffect, useState } from 'react'
import { apiGet } from '../api/client'
import type { KnowledgePoint } from '../types/profile'

interface ExamPointOption { id: string; name: string; is_default: boolean }
interface TreeKnowledgePoint { key: string; name: string }
interface TreeSection { name: string; knowledge_points: TreeKnowledgePoint[] }
interface TreeChapter { code: string; name: string; sections: TreeSection[] }
interface TreeGrade { name: string; chapters: TreeChapter[] }
interface ExamPointTree { grades: TreeGrade[] }

interface ClassificationValues {
  grade: string
  chapter_code: string
  section: string
  main_knowledge_point_code: string
  exam_point_id: string
}

/** The create and edit forms share the same catalog path and dependent field resets. */
export function QuestionClassificationFields() {
  const form = Form.useFormInstance<ClassificationValues>()
  const [tree, setTree] = useState<ExamPointTree | null>(null)
  const [knowledgePoints, setKnowledgePoints] = useState<KnowledgePoint[]>([])
  const [examPoints, setExamPoints] = useState<ExamPointOption[]>([])
  const gradeName = Form.useWatch('grade', form)
  const chapterCode = Form.useWatch('chapter_code', form)
  const sectionName = Form.useWatch('section', form)
  const knowledgeCode = Form.useWatch('main_knowledge_point_code', form)
  const grade = tree?.grades.find((item) => item.name === gradeName)
  const chapter = grade?.chapters.find((item) => item.code === chapterCode)
  const section = chapter?.sections.find((item) => item.name === sectionName)
  const selectedKp = knowledgePoints.find((item) => item.code === knowledgeCode)

  useEffect(() => {
    const controller = new AbortController()
    apiGet<ExamPointTree>('/exam-points/tree', controller.signal)
      .then(setTree)
      .catch((reason: Error) => { if (reason.name !== 'AbortError') message.error(reason.message) })
    return () => controller.abort()
  }, [])

  useEffect(() => {
    if (!chapterCode) { setKnowledgePoints([]); return }
    const controller = new AbortController()
    setKnowledgePoints([])
    apiGet<KnowledgePoint[]>(`/knowledge-points?chapter_code=${encodeURIComponent(chapterCode)}`, controller.signal)
      .then(setKnowledgePoints)
      .catch((reason: Error) => { if (reason.name !== 'AbortError') message.error(reason.message) })
    return () => controller.abort()
  }, [chapterCode])

  useEffect(() => {
    if (!knowledgeCode) { setExamPoints([]); return }
    const controller = new AbortController()
    setExamPoints([])
    apiGet<ExamPointOption[]>(`/exam-points/knowledge/${encodeURIComponent(knowledgeCode)}`, controller.signal)
      .then((points) => {
        setExamPoints(points)
        if (!form.getFieldValue('exam_point_id')) {
          form.setFieldValue('exam_point_id', points.find((point) => point.is_default)?.id)
        }
      })
      .catch((reason: Error) => { if (reason.name !== 'AbortError') message.error(reason.message) })
    return () => controller.abort()
  }, [knowledgeCode, form])

  return <>
    <Row gutter={16}>
      <Col xs={24} md={12}><Form.Item name="grade" label="年级" rules={[{ required: true, message: '请选择年级' }]}>
        <Select showSearch optionFilterProp="label" placeholder="先选择年级"
          options={tree?.grades.map((item) => ({ value: item.name, label: item.name })) || []}
          onChange={() => form.setFieldsValue({ chapter_code: undefined, section: undefined, main_knowledge_point_code: undefined, exam_point_id: undefined })} />
      </Form.Item></Col>
      <Col xs={24} md={12}><Form.Item name="chapter_code" label="章" rules={[{ required: true, message: '请选择章' }]}>
        <Select showSearch optionFilterProp="label" disabled={!gradeName} placeholder="先选择年级"
          options={grade?.chapters.map((item) => ({ value: item.code, label: item.name })) || []}
          onChange={() => form.setFieldsValue({ section: undefined, main_knowledge_point_code: undefined, exam_point_id: undefined })} />
      </Form.Item></Col>
      <Col xs={24} md={12}><Form.Item name="section" label="节" rules={[{ required: true, message: '请选择节' }]}>
        <Select showSearch optionFilterProp="label" disabled={!chapterCode} placeholder="先选择章"
          options={chapter?.sections.map((item) => ({ value: item.name, label: item.name })) || []}
          onChange={() => form.setFieldsValue({ main_knowledge_point_code: undefined, exam_point_id: undefined })} />
      </Form.Item></Col>
      <Col xs={24} md={12}><Form.Item name="main_knowledge_point_code" label="知识点" rules={[{ required: true, message: '请选择知识点' }]}>
        <Select showSearch optionFilterProp="label" disabled={!sectionName} placeholder="先选择节"
          options={section?.knowledge_points.map((item) => ({ value: item.key, label: item.name })) || []}
          onChange={() => form.setFieldValue('exam_point_id', undefined)} />
      </Form.Item></Col>
    </Row>
    <Row gutter={16}>
      <Col xs={24} md={16}><Form.Item label="核心素养（由知识点自动确定）">
        <Input value={knowledgeCode ? selectedKp?.core_competencies.join('、') || '加载中' : '请先选择知识点'} disabled />
      </Form.Item></Col>
      <Col xs={24} md={8}><Form.Item name="is_required" label="是否为必做题" rules={[{ required: true }]}>
        <Select options={[{ value: true, label: '是' }, { value: false, label: '否' }]} />
      </Form.Item></Col>
    </Row>
    <Form.Item name="exam_point_id" label="主属考点" rules={[{ required: true, message: '请选择主属考点' }]}>
      <Select showSearch optionFilterProp="label" disabled={!knowledgeCode} placeholder="先选择知识点"
        options={examPoints.map((point) => ({ value: point.id, label: `${point.name}${point.is_default ? '（默认）' : ''}` }))} />
    </Form.Item>
  </>
}
