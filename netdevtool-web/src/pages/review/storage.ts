/** 审核页本地存储：源/目标命令草稿按 item_hash 暂存于 localStorage。 */

const DRAFTS_LS_KEY = 'review:commandDrafts'
const MAX_DRAFTS = 50

/** 开发环境不跨刷新恢复草稿，同一次页面生命周期内切换路由不丢 */
const RESTORE_PERSISTED_STATE = !import.meta.env.DEV

export interface CommandDraft {
  source: string
  target: string
  savedAt: number
}

// 开发环境的内存副本，刷新即清空，与翻译页会话恢复约定保持一致
let draftsMemo: Record<string, CommandDraft> | null = null

function readAll(): Record<string, CommandDraft> {
  if (!RESTORE_PERSISTED_STATE) return draftsMemo ?? {}
  try {
    const raw = localStorage.getItem(DRAFTS_LS_KEY)
    return raw ? (JSON.parse(raw) as Record<string, CommandDraft>) : {}
  } catch {
    return {}
  }
}

function writeAll(all: Record<string, CommandDraft>) {
  if (!RESTORE_PERSISTED_STATE) {
    draftsMemo = all
    return
  }
  try {
    localStorage.setItem(DRAFTS_LS_KEY, JSON.stringify(all))
  } catch {
    // 隐私模式 / 配额满等场景下静默跳过
  }
}

/** 读取某条目的命令草稿；无草稿返回 null */
export function readCommandDraft(itemHash: string): CommandDraft | null {
  return readAll()[itemHash] ?? null
}

/** 保存某条目的命令草稿（源/目标一起存），并修剪最旧的条目 */
export function writeCommandDraft(itemHash: string, source: string, target: string) {
  const all = readAll()
  all[itemHash] = { source, target, savedAt: Date.now() }
  const entries = Object.entries(all)
  if (entries.length > MAX_DRAFTS) {
    entries.sort((a, b) => a[1].savedAt - b[1].savedAt)
    for (const [hash] of entries.slice(0, entries.length - MAX_DRAFTS)) {
      delete all[hash]
    }
  }
  writeAll(all)
}

/** 删除某条目的命令草稿（条目被处置移出列表后调用） */
export function removeCommandDraft(itemHash: string) {
  const all = readAll()
  if (!(itemHash in all)) return
  delete all[itemHash]
  writeAll(all)
}
