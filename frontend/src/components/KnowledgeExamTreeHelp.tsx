import { QuestionCircleOutlined } from '@ant-design/icons'
import { Button, Collapse, Drawer, Typography } from 'antd'
import { useState } from 'react'

export function KnowledgeExamTreeHelp() {
  const [open, setOpen] = useState(false)

  return <>
    <Button size="small" icon={<QuestionCircleOutlined />} aria-label="知识点考点树操作说明" onClick={() => setOpen(true)}>
      操作说明
    </Button>
    <Drawer title="知识点—考点树操作说明" open={open} onClose={() => setOpen(false)} width={720}>
      <Typography.Title level={5}>操作步骤</Typography.Title>
      <ol style={{ paddingLeft: 22, lineHeight: 1.8 }}>
        <li>在“教材目录”中按年级、章、节和知识点查找考点，也可用搜索框定位。需要调整考点时，可新增或改名；删除考点前，先处理仍关联该考点的题目。</li>
        <li>需要为题库重新生成标签建议时，点击“全部重新打标签”，确认本任务的估算费用预算。AI 只生成考点建议，不会直接修改题目。</li>
        <li>任务结束后展开“逐题标签结果”，查看当前标签、AI 建议和题目原文。批量审核工作台会预填 AI 建议；可直接整批确认，也可逐题改选或保留题库当前标签。</li>
        <li>核对后点击“确认并应用标签”或“整批确认”。选择“暂缓审核”的题不会提交；已变化或删除的题会被跳过，其余有效题照常确认。</li>
        <li>题目在任务期间变化时，任务完成后可点击“仅重新识别已变化题”。已删除或归档的题不会重跑；新建议仍要由老师确认。</li>
        <li>点击“查看任务记录”可在分页列表中选择保留期内的旧任务，找回结果和自己的审核草稿。任务默认保留 7 天、最多保留最近 30 个，较早任务自动清理；最新和运行中的任务暂不清理。不同账号共用同一题库任务；前一任务还有待审核题时，建议继续审核。如确需新建任务，须明确确认替换。另一位教师开启新任务后，正在查看旧任务的教师会看到创建者和只读提示；旧任务不能再确认、续跑或重新识别。</li>
      </ol>

      <Typography.Title level={5}>常见问题</Typography.Title>
      <Collapse items={[
        {
          key: 'limit', label: '为什么显示“单题图片数或内容长度超过上限”？',
          children: <Typography.Paragraph>系统按每道题单独检查：一题超过 12 张题图，或题目快照超过 24,000 字符，就会在调用 AI 前停下。多道题合计超过 12 张图时，系统会自动分组，不算超限。逐题结果会写明实际数量。请先核对题图是否误关联、重复或损坏；整理题目后可仅重新识别已变化题，也可人工选择考点。原题未修改时直接重试，仍会触发同一上限。</Typography.Paragraph>,
        },
        {
          key: 'counts', label: '“处理时需人工核对”里的超限题如何计算？',
          children: <Typography.Paragraph>“处理时需人工核对”分为单题图片数或内容长度超限、题图无法读取、AI 无法确定考点三类。逐题结果可用“待人工核对”筛选当前尚待处理的题，包含有 AI 候选考点但题图未读全的题。具体原因可查看每道题的提示。概览数字是累计处理次数，同一题重跑后可能再次计数；老师已确认的题数单独统计。</Typography.Paragraph>,
        },
        {
          key: 'choices', label: '“保留题库当前标签”和“暂缓审核”有什么区别？',
          children: <Typography.Paragraph>保留当前标签仍需点击确认，系统会记录老师的审核决定；暂缓审核不会提交该题，原标签保持不变，之后仍可在最新任务中继续审核。</Typography.Paragraph>,
        },
        {
          key: 'cost', label: '重新识别和继续任务会产生费用吗？',
          children: <Typography.Paragraph>继续任务或仅重新识别已变化题，会对待处理题目再次调用模型。页面显示的是估算费用，实际费用以模型服务商账单为准；操作前可调整本任务的累计估算费用预算。</Typography.Paragraph>,
        },
      ]} />
    </Drawer>
  </>
}
