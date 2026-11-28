/** 后端待审核条目 → 页面展示模型；处置按钮仅展示，功能暂未实现。 */

import type {
  CandidateEvidenceDto,
  ReviewItemDto,
  ReviewItemType,
  ReviewSeverity,
} from '../../api/review'

export interface ReviewItem {
  /** 跨任务稳定段标识，与后端 review_items.item_hash 一致 */
  key: string
  codes: string[]
  severity: ReviewSeverity
  sourceVendor: string
  sourceModel: string
  targetVendor: string
  targetModel: string
  sourceText: string
  targetText: string
  message: string
  /** 最近一次生成候选的状态；无记录为 null */
  candidateStatus: 'successed' | 'failed' | null
  /** 最近一次 successed 候选摘要（初始渲染展示前置命令/依据） */
  candidateInfo: {
    preCommands: string[]
    reasoning: string
    evidences: CandidateEvidenceDto[]
  } | null
}

/** 条目类型 → 展示标签 */
export const TYPE_LABELS: Record<ReviewItemType, string> = {
  unknown_source: '未识别命令',
  missing_target_impl: '目标侧无实现',
  unverified_impl: '实现未验证',
}

/** 说明文案由后端 messages 下发，前端不再维护类型映射 */

/** 条目类型筛选下拉直接使用类型值 */
export const WARNING_LABELS: Record<string, string> = TYPE_LABELS

export function toReviewItems(items: ReviewItemDto[]): ReviewItem[] {
  return items.map((item) => ({
    key: item.item_hash,
    codes: [item.type],
    severity: (item.original_tone === 'error'
      ? 'error'
      : item.original_tone === 'warn'
        ? 'warn'
        : 'info') as ReviewSeverity,
    sourceVendor: item.source_vendor,
    sourceModel: item.source_model,
    targetVendor: item.target_vendor,
    targetModel: item.target_model,
    sourceText: item.source_text.join('\n'),
    targetText: item.target_text.join('\n'),
    message: (item.messages ?? []).join('；'),
    candidateStatus:
      item.candidate_status === 'successed' || item.candidate_status === 'failed'
        ? item.candidate_status
        : null,
    candidateInfo:
      item.candidate && item.candidate_status === 'successed'
        ? {
            preCommands: item.candidate.pre_commands,
            reasoning: item.candidate.reasoning,
            evidences: item.candidate.evidences ?? [],
          }
        : null,
  }))
}
