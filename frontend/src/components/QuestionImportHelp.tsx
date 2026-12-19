import { QuestionCircleOutlined } from '@ant-design/icons'
import { Button, Collapse, Drawer, Typography } from 'antd'
import { useState } from 'react'

export function QuestionImportHelp() {
  const [open, setOpen] = useState(false)

  return <>
    <Button size="small" icon={<QuestionCircleOutlined />} aria-label="操作说明与常见问题" onClick={() => setOpen(true)}>
      操作说明
    </Button>
    <Drawer title="批量导入操作说明与常见问题" open={open} onClose={() => setOpen(false)} width={720}>
      <Typography.Title level={5}>操作说明</Typography.Title>
      <Typography.Paragraph>三种上传场景均可使用“自动全流程”：填写口令和本批总估算费用阈值后点击一次，系统完成中间处理。同文件资料同时提取题答；分文件资料先提取题目并去重，再识别答案文件。自动关联后只为仍缺答案的题生成参考答案。最后在“统一确认入库”集中核对相似题、答案及标签，也可认领待关联资料答案或选择已有答案版本；遇到技术故障或额度不足可继续原流程，已完成结果保留。</Typography.Paragraph>
      <ol style={{ paddingLeft: 22, lineHeight: 1.8 }}>
        <li>选择“只有题目”“题答同文件”或“题答分文件”，上传 PDF 或 DOCX。分文件时分别选择题目文件和答案文件。</li>
        <li>填写页面上方的模型任务操作口令和单批估算费用停机阈值，再点击“开始题目识别”。系统按页段识别、整批去重，并在有答案资料时提取和关联答案。出现“继续”或“重试”按钮时，按页面提示操作。</li>
        <li>打开“查看候选与页段”，对照原文件核对题目、题图和答案。无答案题可手填答案，也可在资料答案关联完成后生成参考答案；模型生成的内容须由教师核对。按需生成标签建议。</li>
        <li>检查题库重复项，处理未关联的答案或题图，再逐题或整批确认审核意向。通过正式提交预检后，点击“正式提交已审核题”入库。</li>
        <li>所有应入库题目提交且其余处理条件满足后，任务自动变为“已完成”。若只入库了一部分，决定不再继续时点击“结束（部分入库）”。</li>
      </ol>

      <Typography.Title level={5}>常见问题</Typography.Title>
      <Collapse items={[
        {
          key: 'limit', label: '提示已达到 100 批保留文件上限，怎么办？',
          children: <>
            <Typography.Paragraph>上限统计的是仍保留临时文件的批次数，不是历史任务总数。题目和答案分两个文件上传也只算一批。上传新批次时，系统会先尝试清理可清理任务的临时文件；如果仍提示达到上限，请按下面的情况处理：</Typography.Paragraph>
            <ol style={{ paddingLeft: 22, lineHeight: 1.8 }}>
              <li>不再需要、且尚无题目正式入库：点击该任务的“取消”，再重新上传。新上传会清理一个可清理批次的临时文件。</li>
              <li>已有部分题目正式入库，不打算继续：点击“结束（部分入库）”，清理该任务的临时文件后再上传。</li>
              <li>所有任务都需要继续：等待旧任务的临时文件到期清理。到期的未完成任务无法继续使用原文件，届时需要重新上传。</li>
            </ol>
          </>,
        },
        {
          key: 'cancel', label: '为什么有些任务没有“取消”按钮？',
          children: <Typography.Paragraph>已完成、已结束和已取消的任务不能再取消。已有题目正式入库时，请继续处理剩余题目，或点击“结束（部分入库）”；正式入库的题目会保留。</Typography.Paragraph>,
        },
        {
          key: 'files', label: '取消或结束任务后，上传的文件会怎样？',
          children: <Typography.Paragraph>已完成和已结束任务会清理临时文件。取消不会立即删除文件；默认上传满 14 天后会自动清理，也可能在新上传触及保留文件上限时提前清理。清理临时文件不会删除已正式入库的题目。</Typography.Paragraph>,
        },
        {
          key: 'answers', label: '有资料答案的文件，还能为无答案题生成答案吗？',
          children: <Typography.Paragraph>可以。自动全流程会先提取并关联资料答案，再为仍无答案的题生成参考答案；未确定的关联和生成结果在最终工作台统一核对。使用逐步操作时，建议先核对尚未关联的资料答案，避免重复生成。</Typography.Paragraph>,
        },
        {
          key: 'duplicate-upload', label: '上传后没有新任务，而是跳回原任务？',
          children: <Typography.Paragraph>如果文件场景和内容与一个仍有效的批次相同，系统会直接定位原批次，避免重复识别。上传成功提示中会写明“未重复创建”。</Typography.Paragraph>,
        },
        {
          key: 'retry', label: '识别、配对、答案生成或标签建议失败了怎么办？',
          children: <Typography.Paragraph>在对应任务行点击“重试”或“继续”，无需查询模型费用账单。已经完成的页段或分组通常会保留；如果页面提示内容过大，请按提示缩小页段或拆分文件。临时文件到期后无法继续使用原任务，须重新上传。</Typography.Paragraph>,
        },
        {
          key: 'budget', label: '提示预算不足，应该怎么继续？',
          children: <Typography.Paragraph>在页面上方提高“单批估算费用停机阈值”，再点击当前步骤的“继续”或“增加预算”按钮。已经完成的处理结果会保留；继续调用模型仍可能产生费用。</Typography.Paragraph>,
        },
        {
          key: 'unassigned', label: '有待认领答案或未匹配题图，怎么处理？',
          children: <Typography.Paragraph>在“查看候选与页段”中打开“问题处理清单”，对照原页将答案认领给对应题目，并记录其他问题的处理决定。未匹配的题图可在“无法匹配到题目的图片”中关联到题目；确认无须保留后可删除剩余临时图片。</Typography.Paragraph>,
        },
        {
          key: 'catalog', label: '题库查重发现相同题，或提示查重结果已失效？',
          children: <Typography.Paragraph>查到完全相同的正式题时，本批候选题会自动按“题库已有此题”跳过，无需手动决定，也不能改判为不同题。若候选题识别有误，请先修改题目内容，再重新查重。相似题仍需核对题目、答案与题图，再决定“题库已有此题，不再入库”或“不是重复题，继续审核”。修改候选题、题图或题库内容变化后，旧查重决定可能失效，请重新点击“检查题库重复”。</Typography.Paragraph>,
        },
        {
          key: 'route', label: '“仅题目入库”和“题目与答案直接入池”有什么区别？',
          children: <Typography.Paragraph>“仅题目入库”先把题目加入正式题库，答案可以后续再审核；“题目与答案直接入池”还要求教师逐项核对可用于判分的答案。两种路径都须先通过预检，再点击“正式提交已审核题”；直接入池的题目在正式提交后才进入自动组卷池。</Typography.Paragraph>,
        },
        {
          key: 'completion', label: '已经正式提交题目，为什么任务还未显示“已完成”？',
          children: <Typography.Paragraph>正式提交可以分批进行。若还有待审题、已审核但未提交的题，或问题清单和题图尚待处理，任务会继续保留。全部处理完成且满足条件后会自动显示“已完成”；若只入库一部分且决定停止，请点击“结束（部分入库）”。</Typography.Paragraph>,
        },
      ]} />
    </Drawer>
  </>
}
