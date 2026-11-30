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
      <ol style={{ paddingLeft: 22, lineHeight: 1.8 }}>
        <li>选择“只有题目”“题答同文件”或“题答分文件”，上传 PDF 或 DOCX。分文件时分别选择题目文件和答案文件。</li>
        <li>点击“开始题目识别”。系统按页段识别、整批去重，并在有答案资料时提取和关联答案。出现“继续”或“重试”按钮时，按页面提示操作。</li>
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
          children: <Typography.Paragraph>已完成和已结束任务会清理临时文件。取消不会立即删除文件；默认上传满 7 天后会自动清理，也可能在新上传触及保留文件上限时提前清理。清理临时文件不会删除已正式入库的题目。</Typography.Paragraph>,
        },
        {
          key: 'answers', label: '有资料答案的文件，还能为无答案题生成答案吗？',
          children: <Typography.Paragraph>可以。题答同文件和题答分文件在资料答案提取、关联完成后，也能为仍无答案的题目生成参考答案。请先核对尚未关联的资料答案，避免重复生成；生成结果仍须教师核对。</Typography.Paragraph>,
        },
      ]} />
    </Drawer>
  </>
}
