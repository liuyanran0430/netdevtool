/**
 * 命令审核接口：条目查询/生成候选/处置/审核记录走真实后端。
 */

import { API_BASE, authHeaders, toRequestError } from './client'

export type ReviewSeverity = 'error' | 'warn' | 'info'
/** 审核处置状态：accepted 已采纳、rejected 已拒绝。 */
export type ReviewDecisionAction = 'accepted' | 'rejected'

export type ReviewItemType = 'unknown_source' | 'missing_target_impl' | 'unverified_impl'

/** 后端物化的待审条目：段信息 + 设备档案关联的厂商型号。 */
/** 候选依据中引用的证据块（与 [证据N] 编号对齐）。 */
export interface CandidateEvidenceDto {
  no: number
  file_name: string
  section: string
  score: number
  text: string
}

export interface ReviewItemDto {
  item_hash: string
  request_id: string
  type: ReviewItemType
  status: 'pending' | 'accepted' | 'rejected'
  source_text: string[]
  target_text: string[]
  original_tone: string
  messages: string[]
  entities_id: string[] | null
  candidate_status: 'pending' | 'processing' | 'successed' | 'failed' | null
  /** 最近一次 successed 候选的摘要（初始渲染展示依据等） */
  candidate: {
    pre_commands: string[]
    view_path: string[]
    reasoning: string
    evidences: CandidateEvidenceDto[]
  } | null
  source_vendor: string
  source_model: string
  target_vendor: string
  target_model: string
  created_at: string
}

/** 审核条目全局统计，不受筛选影响。 */
export interface ReviewStatsDto {
  pending: number
  accepted: number
  rejected: number
}

/** 目的型号筛选项。 */
export interface ReviewTargetOptionDto {
  vendor: string
  model: string
}

/** 审核条目分页结果，附带全局统计与筛选项。 */
export interface ReviewItemsPageDto {
  items: ReviewItemDto[]
  total: number
  page: number
  page_size: number
  stats: ReviewStatsDto
  target_options: ReviewTargetOptionDto[]
  type_options: ReviewItemType[]
}

export interface ReviewItemsQuery {
  page?: number
  pageSize?: number
  targetVendor?: string
  targetModel?: string
  type?: ReviewItemType
}

/* ---------------------------- 审核记录 ---------------------------- */

/** 审核记录条目：一条处置留痕（review_decisions）及关联条目的设备信息。 */
export interface ReviewHistoryItemDto {
  item_hash: string
  action: ReviewDecisionAction
  src_text: string[]
  dest_text: string[] | null
  candidate_id: number | null
  source_vendor: string
  source_model: string
  target_vendor: string
  target_model: string
  created_at: string
  updated_at: string
}

export interface ReviewHistoryPageDto {
  items: ReviewHistoryItemDto[]
  total: number
  page: number
  page_size: number
}

export interface ReviewHistoryQuery {
  page?: number
  pageSize?: number
  action?: ReviewDecisionAction | 'all'
  keyword?: string
}

/* ---------------------------- 真实接口 ---------------------------- */

/** 分页读取当前用户的待审核条目、全局统计与筛选项。 */
export async function listReviewItems(
  query: ReviewItemsQuery = {},
): Promise<ReviewItemsPageDto> {
  const params = new URLSearchParams()
  params.set('page', String(query.page ?? 1))
  params.set('page_size', String(query.pageSize ?? 10))
  if (query.targetVendor) params.set('target_vendor', query.targetVendor)
  if (query.targetModel) params.set('target_model', query.targetModel)
  if (query.type) params.set('item_type', query.type)
  const response = await fetch(`${API_BASE}/api/v1/review/items?${params.toString()}`, {
    headers: authHeaders(),
  })
  if (!response.ok) throw await toRequestError(response, '加载待审核条目')
  return (await response.json()) as ReviewItemsPageDto
}

/** 为审核条目生成目标厂商候选命令段（两步 LLM，可能较慢），返回回写后的条目。
 * sourceText 为页面最新修改的源命令，后端先落库再生成。 */
export async function generateCandidate(
  itemHash: string,
  sourceText?: string[],
): Promise<ReviewItemDto> {
  const hasBody = sourceText !== undefined
  const response = await fetch(
    `${API_BASE}/api/v1/review/items/${encodeURIComponent(itemHash)}/candidate`,
    {
      method: 'POST',
      headers: hasBody ? { ...authHeaders(), 'Content-Type': 'application/json' } : authHeaders(),
      body: hasBody ? JSON.stringify({ source_text: sourceText }) : undefined,
    },
  )
  if (!response.ok) throw await toRequestError(response, '生成候选失败')
  return (await response.json()) as ReviewItemDto
}

/** 读取单个审核条目（生成失败后刷新"候选失败"标签用）。 */
export async function fetchReviewItem(itemHash: string): Promise<ReviewItemDto> {
  const response = await fetch(
    `${API_BASE}/api/v1/review/items/${encodeURIComponent(itemHash)}`,
    { headers: authHeaders() },
  )
  if (!response.ok) throw await toRequestError(response, '加载审核条目失败')
  return (await response.json()) as ReviewItemDto
}

/** 处置审核条目（采纳/拒绝），返回处置后的条目与全局统计。
 * sourceText/targetText 为页面最新编辑，后端先落库再处置。 */
export async function decideItem(
  itemHash: string,
  body: {
    action: 'accepted' | 'rejected'
    source_text?: string[]
    target_text?: string[]
    candidate_id?: number
  },
): Promise<{ item: ReviewItemDto; stats: ReviewStatsDto }> {
  const response = await fetch(
    `${API_BASE}/api/v1/review/items/${encodeURIComponent(itemHash)}/decision`,
    {
      method: 'POST',
      headers: { ...authHeaders(), 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    },
  )
  if (!response.ok) throw await toRequestError(response, '审核处置失败')
  return (await response.json()) as { item: ReviewItemDto; stats: ReviewStatsDto }
}

/** 撤销审核处置：删除处置留痕、条目回到待审列表，并回滚知识库变更。返回回滚后的条目。 */
export async function revokeDecision(itemHash: string): Promise<ReviewItemDto> {
  const response = await fetch(
    `${API_BASE}/api/v1/review/items/${encodeURIComponent(itemHash)}/revoke`,
    { method: 'POST', headers: authHeaders() },
  )
  if (!response.ok) throw await toRequestError(response, '撤销审核失败')
  return (await response.json()) as ReviewItemDto
}

/** 检查点快照接口已下线，返回空列表。 */
export async function listReviewDecisionSnapshots(): Promise<
  { request_id: string; line_index: number; action: ReviewDecisionAction; decided_text: string | null; original_tone: string }[]
> {
  return []
}
/** 分页读取审核处置留痕（review_decisions 表），按处置时间倒序。 */
export async function listReviewHistory(
  query: ReviewHistoryQuery = {},
): Promise<ReviewHistoryPageDto> {
  const params = new URLSearchParams()
  params.set('page', String(query.page ?? 1))
  params.set('page_size', String(query.pageSize ?? 10))
  if (query.action && query.action !== 'all') params.set('action', query.action)
  if (query.keyword) params.set('keyword', query.keyword)
  const response = await fetch(`${API_BASE}/api/v1/review/decisions?${params.toString()}`, {
    headers: authHeaders(),
  })
  if (!response.ok) throw await toRequestError(response, '加载审核记录失败')
  return (await response.json()) as ReviewHistoryPageDto
}
