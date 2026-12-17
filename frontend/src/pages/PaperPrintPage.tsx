import { ArrowLeftOutlined, PrinterOutlined } from '@ant-design/icons'
import { Alert, Button, Descriptions, Skeleton, Typography } from 'antd'
import { useEffect, useRef, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { apiGet } from '../api/client'
import { RichQuestionText } from '../components/RichQuestionText'
import { QuestionOptions } from '../components/QuestionOptions'
import { PrintableFrozenAnswerCard, type AnswerCardPrintHandle } from '../components/PrintableFrozenAnswerCard'
import type { PrintView } from '../types/recognition'
import { printFilename } from '../utils/printFilename'
import { preparePrint } from '../utils/preparePrint'

// Set only by the server's isolated PDF renderer, never read from URL parameters.
declare global {
  interface Window { __PAPER_EXPORT__?: { view: PrintView; answerPages: string[]; exportKind?: 'full' | 'required' | 'personalized' } }
}

export function PaperPrintPage() {
  const { paperInstanceId } = useParams()
  const [data, setData] = useState<PrintView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [printing, setPrinting] = useState(false)
  const [printError, setPrintError] = useState<string | null>(null)
  const answerCard = useRef<AnswerCardPrintHandle>(null)
  const paperScope = useRef(paperInstanceId)
  paperScope.current = paperInstanceId
  const exportData = window.__PAPER_EXPORT__?.view.paper_instance_id === paperInstanceId ? window.__PAPER_EXPORT__ : undefined
  const common = exportData?.exportKind === 'required'
  const personalized = exportData?.exportKind === 'personalized'
  useEffect(() => {
    if (!data) return
    const previous = document.title
    document.title = common ? `${data.assignment_title}-必做题` : printFilename(data.assignment_title, data.student_code)
    return () => { document.title = previous }
  }, [data, common])
  useEffect(() => {
    if (!paperInstanceId) return
    const controller = new AbortController()
    setData(null)
    setError(null)
    setPrintError(null)
    setPrinting(false)
    if (exportData) { setData(exportData.view); return () => controller.abort() }
    apiGet<PrintView>(`/paper-instances/${paperInstanceId}/print-view`, controller.signal)
      .then(value => { if (!controller.signal.aborted) setData(value) })
      .catch((reason: Error) => { if (!controller.signal.aborted) setError(reason.message) })
    return () => controller.abort()
  }, [paperInstanceId])
  useEffect(() => {
    if (!data || !exportData) return
    let cancelled = false
    preparePrint()
      .then(() => { if (!cancelled) document.documentElement.dataset.pdfReady = 'true' })
      .catch(() => { if (!cancelled) document.documentElement.dataset.pdfReady = 'error' })
    return () => { cancelled = true; delete document.documentElement.dataset.pdfReady }
  }, [data, exportData])
  async function printPaper() {
    const scope = paperScope.current
    setPrinting(true)
    setPrintError(null)
    try {
      await answerCard.current?.prepare()
      if (scope !== paperScope.current) return
      await preparePrint()
      if (scope !== paperScope.current) return
      window.print()
    } catch (reason) {
      if (scope === paperScope.current) setPrintError(reason instanceof Error ? reason.message : '打印准备失败，请刷新后重试')
    } finally {
      if (scope === paperScope.current) setPrinting(false)
    }
  }
  if (error) return <Alert type="error" showIcon message="打印视图加载失败" description={error} />
  if (!data) return <Skeleton active />
  return <div className="paper-print-page">
    <div className="print-toolbar"><Button type="link" icon={<ArrowLeftOutlined />}><Link to={`/paper-instances/${data.paper_instance_id}`}>返回试卷</Link></Button><Button type="primary" icon={<PrinterOutlined />} loading={printing} onClick={printPaper}>打印 / 保存 PDF</Button></div>
    {printError && <Alert className="print-error-alert" type="error" showIcon message={printError} />}
    {!data.is_active && <Alert className="print-history-alert" type="warning" showIcon message="这是历史版本，请按本页短码收取答案" />}
    <header className="print-header"><Typography.Title level={2}>{data.assignment_title}{common ? ' · 必做题' : personalized ? ' · 个性作业' : ''}</Typography.Title>
      {common ? <p>全班共用题册。请按原题号在各自的答题卡上作答。</p> : <Descriptions size="small" column={3}><Descriptions.Item label="学生编号">{data.student_code}</Descriptions.Item><Descriptions.Item label="版本">v{data.version_no}</Descriptions.Item><Descriptions.Item label="试卷短码">{data.instance_code}</Descriptions.Item></Descriptions>}
      {personalized && <p>必做题见全班共用题册；全部题目均按原题号填写在本人的完整答题卡上。</p>}
    </header>
    <main>{personalized && !data.items.length && <p>本次没有个性化或历史回顾题目，请完成共用题册并填写以下答题卡。</p>}
      {(personalized ? [
        { module: 'personalized', title: '个性化' }, { module: 'history', title: '历史回顾' }, { module: 'weekly_summary', title: '周总结' },
      ].map(group => ({ ...group, items: data.items.filter(item => data.answer_slots.some(slot => slot.order_no === item.order_no && slot.source_module === group.module)) }))
        .filter(group => group.items.length) : [{ module: 'all', title: '', items: data.items }]).map(group => <div key={group.module}>
        {group.title && <Typography.Title level={4}>{group.title}</Typography.Title>}
        {group.items.map((item) => <section className="print-question" key={item.id}><Typography.Title level={5}>第 {item.order_no} 题</Typography.Title><RichQuestionText text={String(item.question_snapshot.question_text ?? '')} assets={item.assets} />{item.options_snapshot != null && <QuestionOptions options={item.options_snapshot} assets={item.assets} />}</section>)}
      </div>)}
    </main>
    {!common && (exportData?.answerPages.length ? <section className="print-answer-zone print-frozen-answer-zone" aria-label="答题卡">
      {exportData.answerPages.map((url, index) => <div className="frozen-answer-page" key={index} data-answer-page-no={index + 1}>
        <img src={url} alt={`答题卡 · 答题区域 · 第${index + 1}/${exportData.answerPages.length}页`} />
      </div>)}
    </section> : <PrintableFrozenAnswerCard data={data} ref={answerCard} key={`${data.paper_instance_id}:${data.version_no}`} />)}
  </div>
}
