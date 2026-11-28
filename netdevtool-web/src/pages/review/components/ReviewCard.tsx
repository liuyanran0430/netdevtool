import { useEffect, useRef, useState } from 'react'
import { Checkbox, Modal, Popover, message } from 'antd'
import {
  EditOutlined,
  CloseOutlined,
  ThunderboltOutlined,
  FileTextOutlined,
} from '@ant-design/icons'
import { StatusTag } from '../../../components/StatusTag'
import { MarkdownContent } from '../../../components/Markdown'
import { openDeviceManual } from '../../../api/devices'
import {
  fetchReviewItem,
  generateCandidate,
  type CandidateEvidenceDto,
  type ReviewItemDto,
} from '../../../api/review'
import type { ReviewItem } from '../deriveItems'
import { WARNING_LABELS } from '../deriveItems'
import { readCommandDraft, writeCommandDraft } from '../storage'

/** 依据中引用的证据标签：标签名用章节名，点击弹出 Markdown 渲染的证据全文 */
function EvidenceTag({ evidence }: { evidence: CandidateEvidenceDto }) {
  const title = evidence.section || evidence.file_name || '未知文档'
  return (
    <Popover
      trigger="click"
      placement="top"
      content={
        <div className="-m-3 w-[480px] max-w-[80vw] overflow-hidden rounded-lg bg-white">
          <div className="flex items-center gap-2 border-b border-line bg-brand-soft/50 px-3 py-2">
            <FileTextOutlined className="shrink-0 text-[12px] text-brand-strong" />
            <span className="min-w-0 flex-1 truncate text-[12px] font-bold text-ink-900">
              {evidence.section || evidence.file_name || '未知文档'}
            </span>
            <span className="shrink-0 rounded-full bg-white px-2 py-0.5 text-[10px] text-ink-400">
              相关度 {Math.round((evidence.score ?? 0) * 100)}%
            </span>
          </div>
          <div className="thin-scrollbar max-h-[420px] overflow-y-auto px-3 py-2.5 text-[12px] leading-[1.75] text-ink-700">
            {evidence.text ? (
              <MarkdownContent content={evidence.text} variant="answer" />
            ) : (
              '暂无片段内容'
            )}
          </div>
        </div>
      }
    >
      <button
        type="button"
        aria-label={`查看证据${evidence.no}`}
        style={{ fontSize: 11, lineHeight: '18px' }}
        className="inline-flex h-[18px] cursor-pointer items-center rounded bg-brand-soft px-1.5 text-brand-strong transition-colors hover:bg-brand-line/40"
      >
        {title}
      </button>
    </Popover>
  )
}

/** 把依据文本按 证据N 引用切分为文本与可点击标签 */
function renderReasoning(reasoning: string, evidences: CandidateEvidenceDto[]) {
  const byNo = new Map(evidences.map((evidence) => [evidence.no, evidence]))
  const parts = reasoning.split(/(\[?证据\s*\d+\]?)/g)
  return parts.map((part, index) => {
    const match = part.match(/证据\s*(\d+)/)
    if (!match) return <span key={index}>{part}</span>
    const evidence = byNo.get(Number(match[1]))
    if (!evidence) return <span key={index}>{part}</span>
    return <EvidenceTag key={`${index}-${evidence.no}`} evidence={evidence} />
  })
}

interface ReviewCardProps {
  item: ReviewItem
  checked: boolean
  onCheck: (checked: boolean) => void
  onAccept: () => Promise<void>
  onEditAccept: (text: string) => Promise<void>
  onSkip: () => Promise<void>
  /** 生成候选成功后单条更新列表（结果由后端写回 review_items，按 item_hash 读取） */
  onItemUpdated: (item: ReviewItemDto) => void
}

export function ReviewCard({
  item,
  checked,
  onCheck,
  onAccept,
  onEditAccept,
  onSkip,
  onItemUpdated,
}: ReviewCardProps) {
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState('')
  const [manualLoading, setManualLoading] = useState(false)
  // 命令区允许就地编辑；优先恢复本地草稿，其次条目内容
  const savedDraft = readCommandDraft(item.key)
  const [sourceDraft, setSourceDraft] = useState(savedDraft?.source ?? item.sourceText)
  const [targetDraft, setTargetDraft] = useState(savedDraft?.target ?? item.targetText)
  const [generating, setGenerating] = useState(false)

  // 换条目时恢复该条目的本地草稿
  useEffect(() => {
    const saved = readCommandDraft(item.key)
    setSourceDraft(saved?.source ?? item.sourceText)
    setTargetDraft(saved?.target ?? item.targetText)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [item.key])

  // 编辑时草稿实时保存到 localStorage（按 item_hash）
  useEffect(() => {
    writeCommandDraft(item.key, sourceDraft, targetDraft)
  }, [item.key, sourceDraft, targetDraft])

  // 条目内容更新（生成候选后后端回写）时以 DB 内容为准，覆盖本地草稿
  const prevTextRef = useRef<{ key: string; source: string; target: string } | null>(null)
  useEffect(() => {
    const prev = prevTextRef.current
    prevTextRef.current = { key: item.key, source: item.sourceText, target: item.targetText }
    // 首次挂载/换条目：草稿已按 key 初始化，跳过，避免本地未回写的草稿被 DB 旧值覆盖
    if (!prev || prev.key !== item.key) return
    if (prev.source === item.sourceText && prev.target === item.targetText) return
    setSourceDraft(item.sourceText)
    setTargetDraft(item.targetText)
    writeCommandDraft(item.key, item.sourceText, item.targetText)
  }, [item.key, item.sourceText, item.targetText])

  const handleGenerate = async () => {
    setGenerating(true)
    try {
      // 后端生成并回写后直接返回条目最新数据（与列表/单条查询同一来源）
      const updated = await generateCandidate(item.key)
      onItemUpdated(updated)
      message.success('候选已生成，请核对目标命令')
    } catch (error) {
      // 生成失败时候选记录已按 failed 落库，刷新本条目让"候选失败"标签出现
      try {
        const refreshed = await fetchReviewItem(item.key)
        onItemUpdated(refreshed)
      } catch {
        // 刷新失败不影响错误提示
      }
      message.error(error instanceof Error ? error.message : '生成候选失败')
    } finally {
      setGenerating(false)
    }
  }

  const borderClass = checked ? 'border-brand-line' : 'border-line'

  const startEdit = () => {
    setDraft(item.sourceText)
    setEditing(true)
  }

  const confirmEdit = () => {
    const text = draft.trim()
    if (!text) return
    Modal.confirm({
      title: '确认修改后采纳？',
      content: (
        <div className="flex flex-col gap-2 pt-1 text-xs text-ink-700">
          <span className="break-all rounded bg-soft px-2 py-1.5 font-mono text-[13px] text-ink-900">
            {text}
          </span>
        </div>
      ),
      okText: '确认采纳',
      cancelText: '取消',
      onOk: () => {
        setEditing(false)
        return onEditAccept(text)
      },
    })
  }

  const handleAccept = () => {
    Modal.confirm({
      title: '确认采纳该命令？',
      content: '采纳结果将写入数据库，该条目移入审核记录。',
      okText: '确认采纳',
      cancelText: '取消',
      onOk: () => onAccept(),
    })
  }

  const handleOpenManual = async () => {
    setManualLoading(true)
    try {
      await openDeviceManual(item.targetVendor, item.targetModel)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '打开手册失败')
    } finally {
      setManualLoading(false)
    }
  }

  return (
    <article className={`rounded-lg border bg-white p-4 md:px-5 md:py-3.5 ${borderClass}`}>
      <div className="flex flex-wrap items-start justify-between gap-x-4 gap-y-2">
        <div className="flex min-w-0 flex-1 items-start gap-3">
          <Checkbox
            className="mt-0.5 shrink-0"
            checked={checked}
            onChange={(event) => onCheck(event.target.checked)}
          />
          <div className="flex min-w-0 flex-1 flex-col gap-2">
            <div className="flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-1.5">
              <span className="text-[15px] font-medium leading-[23px] text-ink-700">
                {item.sourceVendor} {item.sourceModel.split('/')[0]} → {item.targetVendor} {item.targetModel.split('/')[0]}
              </span>
              {item.codes.map((code) => (
                <StatusTag key={code} tone={item.severity === 'error' ? 'red' : item.severity === 'warn' ? 'warn' : 'gray'}>
                  {WARNING_LABELS[code] ?? code}
                </StatusTag>
              ))}
              {item.candidateStatus === 'successed' ? (
                <StatusTag tone="green">已生成候选</StatusTag>
              ) : item.candidateStatus === 'failed' ? (
                <StatusTag tone="red">候选失败</StatusTag>
              ) : null}
            </div>
          </div>
        </div>
      </div>

      <div className="mt-2.5 rounded bg-nav px-4 py-2.5">
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
          <div className="flex min-w-0 flex-col gap-1">
            <span className="shrink-0 text-xs text-ink-400">源命令</span>
            <textarea
              className="w-full resize-y rounded border border-transparent bg-white px-2 py-1.5 font-mono text-[13px] leading-[22px] text-ink-900 outline-none focus:border-brand-line disabled:cursor-not-allowed disabled:bg-soft disabled:text-ink-400"
              rows={Math.max(2, sourceDraft.split('\n').length)}
              value={sourceDraft}
              disabled={generating}
              onChange={(event) => setSourceDraft(event.target.value)}
            />
          </div>
          <div className="flex min-w-0 flex-col gap-1">
            <span className="shrink-0 text-xs text-ink-400">目标命令</span>
            <textarea
              className="w-full resize-y rounded border border-transparent bg-white px-2 py-1.5 font-mono text-[13px] leading-[22px] text-ink-900 outline-none focus:border-brand-line disabled:cursor-not-allowed disabled:bg-soft disabled:text-ink-400"
              rows={Math.max(2, targetDraft.split('\n').length)}
              value={targetDraft}
              disabled={generating}
              onChange={(event) => setTargetDraft(event.target.value)}
            />
          </div>
        </div>
      </div>

      {item.candidateInfo &&
      (item.candidateInfo.preCommands.length || item.candidateInfo.reasoning) ? (
        <div className="mt-2.5 rounded bg-brand-soft px-4 py-2 text-xs leading-[20px] text-ink-700">
          {item.candidateInfo.preCommands.length ? (
            <div>前置命令：{item.candidateInfo.preCommands.join('；')}</div>
          ) : null}
          {item.candidateInfo.reasoning ? (
            <div className="text-ink-500">
              依据：
              {renderReasoning(item.candidateInfo.reasoning, item.candidateInfo.evidences ?? [])}
            </div>
          ) : null}
        </div>
      ) : null}

      <p className="mt-2.5 text-xs text-ink-500">说明：{item.message}</p>

      {editing ? (
        <div className="mt-3 flex flex-col gap-2">
          <textarea
            className="w-full rounded-md border border-line px-3 py-2 font-mono text-[13px] leading-[22px] text-ink-900 outline-none focus:border-brand-line"
            rows={2}
            autoFocus
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
          />
          <div className="flex items-center gap-2.5">
            <button
              type="button"
              disabled={!draft.trim()}
              onClick={confirmEdit}
              className="flex h-[30px] items-center rounded-md bg-brand px-4 text-xs font-medium text-white disabled:cursor-not-allowed disabled:opacity-40"
            >
              确认采纳
            </button>
            <button
              type="button"
              onClick={() => setEditing(false)}
              className="flex h-[30px] items-center rounded-md border border-line bg-white px-4 text-xs text-ink-700"
            >
              取消
            </button>
          </div>
        </div>
      ) : (
        <div className="mt-3 flex flex-wrap items-center gap-2.5">
          <button
            type="button"
            onClick={handleAccept}
            className="flex h-[30px] items-center rounded-md bg-brand px-4 text-xs font-medium text-white disabled:cursor-not-allowed disabled:opacity-50"
          >
            采纳
          </button>
          <button
            type="button"
            onClick={startEdit}
            className="flex h-[30px] items-center gap-1.5 rounded-md border border-line bg-white px-4 text-xs text-ink-700"
          >
            <EditOutlined className="text-[13px]" />
            修改后采纳
          </button>
          <button
            type="button"
            onClick={onSkip}
            className="flex h-[30px] items-center gap-1.5 rounded-md border border-danger-line bg-white px-4 text-xs text-danger"
          >
            <CloseOutlined className="text-[12px]" />
            拒绝
          </button>
          {item.codes.includes('unknown_source') || item.codes.includes('missing_target_impl') ? (
            <button
              type="button"
              disabled={generating}
              onClick={() => void handleGenerate()}
              className="flex h-[30px] items-center gap-1.5 rounded-md border border-brand-line bg-white px-4 text-xs text-brand disabled:cursor-not-allowed disabled:opacity-50"
            >
              <ThunderboltOutlined className="text-[13px]" />
              {generating
                ? '生成中…'
                : item.candidateStatus
                  ? '重新候选'
                  : '生成候选'}
            </button>
          ) : null}
          <button
            type="button"
            disabled={manualLoading}
            onClick={() => void handleOpenManual()}
            className="ml-auto flex items-center gap-1 text-[11px] text-brand-strong disabled:cursor-not-allowed disabled:text-ink-300"
          >
            {manualLoading ? '打开中…' : '查看设备手册'}
            <span className="text-[10px]">↗</span>
          </button>
        </div>
      )}
    </article>
  )
}
