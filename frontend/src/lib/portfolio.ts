import type { TaiwanRealtimeQuote } from './api'
import { storage } from './storage'
import { nowTaipeiTime, todayTaipei } from './format'

/** Window event fired after the browser ledger is written (same tab); other tabs get storage. */
export const PORTFOLIO_CHANGED = 'portfolio-transactions-changed'

export type PortfolioSide = 'buy' | 'sell'

export interface PortfolioTransaction {
  id: string
  symbol: string
  name: string
  side: PortfolioSide
  shares: number
  price: number
  fee: number
  tax?: number | null
  date: string
  tradeTime?: string
  createdAt: string
}

export interface PortfolioPosition {
  symbol: string
  name: string
  shares: number
  costBasis: number
  averageCost: number
  realizedPnl: number | null
}

export interface PortfolioTransactionInput {
  symbol: string
  name?: string
  side: PortfolioSide
  shares: number
  price: number
  fee?: number
  tax?: number
  date: string
  tradeTime: string
}

export interface RegisteredHoldingsSummary {
  registered_positions_count: number
  quote_coverage: 'complete' | 'partial'
  weight_of_registered_pct?: number
  registered_market_value?: number
}

type RegisteredQuote = Pick<TaiwanRealtimeQuote, 'symbol' | 'last_price'> | { symbol?: string; last_price?: number | null }

/**
 * Build the small, privacy-preserving portfolio context sent to research.
 * A quote is usable only when its current price is a finite positive number;
 * missing prices remain partial rather than being coerced to zero.
 */
export function registeredHoldingsSummary(
  positions: readonly PortfolioPosition[],
  quotes: readonly RegisteredQuote[] | ReadonlyMap<string, RegisteredQuote> | Record<string, RegisteredQuote | undefined>,
  focusSymbol?: string,
): RegisteredHoldingsSummary {
  const registered = positions.filter(position => Number.isFinite(position.shares) && position.shares > 0)
  const getQuote = (symbol: string): RegisteredQuote | undefined => {
    if (Array.isArray(quotes)) return quotes.find(quote => quote.symbol === symbol)
    if (quotes instanceof Map) return quotes.get(symbol)
    return (quotes as Record<string, RegisteredQuote | undefined>)[symbol]
  }
  const marketValues = registered.map(position => {
    const price = getQuote(position.symbol)?.last_price
    const valid = typeof price === 'number' && Number.isFinite(price) && price > 0
    return { position, value: valid ? price * position.shares : null }
  })
  const complete = registered.every(item => marketValues.find(value => value.position === item)?.value != null)
  const total = marketValues.reduce<number>((sum, item) => sum + (item.value ?? 0), 0)
  const result: RegisteredHoldingsSummary = {
    registered_positions_count: registered.length,
    quote_coverage: complete ? 'complete' : 'partial',
  }
  if (complete) {
    const focus = focusSymbol == null
      ? total
      : marketValues.find(item => item.position.symbol === focusSymbol)?.value
    if (total > 0 && focus != null) result.weight_of_registered_pct = focus / total * 100
    result.registered_market_value = total
  }
  return result
}

export function isTaiwanPortfolioSymbol(symbol: string) {
  // 主動式/槓桿 ETF 代號帶英文尾碼，例如 00981A、00631L。
  return /^\d{2,6}[A-Z]?\.(TWSE|TPEX)$/i.test(symbol.trim())
}

export function isSupportedPortfolioInstrument(value: {
  symbol: string
  instrument_type?: string | null
  is_supported?: boolean
} | null | undefined) {
  return !!value && isTaiwanPortfolioSymbol(value.symbol)
    && value.is_supported === true
    && (value.instrument_type === 'stock' || value.instrument_type === 'etf')
}

export function isPortfolioTransaction(value: unknown): value is PortfolioTransaction {
  if (!value || typeof value !== 'object') return false
  const item = value as Partial<PortfolioTransaction>
  return typeof item.id === 'string'
    && typeof item.symbol === 'string'
    && typeof item.name === 'string'
    && (item.side === 'buy' || item.side === 'sell')
    && Number.isInteger(item.shares) && (item.shares ?? 0) > 0
    && typeof item.price === 'number' && Number.isFinite(item.price) && item.price > 0
    && typeof item.fee === 'number' && Number.isFinite(item.fee) && item.fee >= 0
    && (item.tax == null || (typeof item.tax === 'number' && Number.isFinite(item.tax) && item.tax >= 0))
    && typeof item.date === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(item.date)
    && (item.tradeTime == null || (typeof item.tradeTime === 'string' && /^([01]\d|2[0-3]):[0-5]\d$/.test(item.tradeTime)))
    && typeof item.createdAt === 'string'
}

export function buildPortfolioPositions(transactions: readonly PortfolioTransaction[]): PortfolioPosition[] {
  const bySymbolAndDate = new Map<string, PortfolioTransaction[]>()
  for (const transaction of transactions) {
    const key = `${transaction.symbol}\0${transaction.date}`
    const sameDay = bySymbolAndDate.get(key) ?? []
    sameDay.push(transaction)
    bySymbolAndDate.set(key, sameDay)
  }
  for (const sameDay of bySymbolAndDate.values()) {
    const mixedSides = new Set(sameDay.map(item => item.side)).size > 1
    const mixedSideAtSameTime = sameDay.some(item => item.tradeTime
      && sameDay.some(other => other.tradeTime === item.tradeTime && other.side !== item.side))
    if (mixedSides && (sameDay.some(item => !item.tradeTime) || mixedSideAtSameTime)) {
      throw new Error(`${sameDay[0].symbol} 同日買賣需填寫不同的成交時間`)
    }
  }
  const ordered = [...transactions].sort((a, b) => a.date.localeCompare(b.date)
    || (a.tradeTime ?? '').localeCompare(b.tradeTime ?? '')
    || a.createdAt.localeCompare(b.createdAt))
  const positions = new Map<string, PortfolioPosition>()

  for (const transaction of ordered) {
    const position = positions.get(transaction.symbol) ?? {
      symbol: transaction.symbol,
      name: transaction.name || transaction.symbol,
      shares: 0,
      costBasis: 0,
      averageCost: 0,
      realizedPnl: 0,
    }
    if (transaction.name) position.name = transaction.name

    if (transaction.side === 'buy') {
      position.shares += transaction.shares
      position.costBasis += transaction.shares * transaction.price + transaction.fee
      position.averageCost = position.costBasis / position.shares
    } else {
      if (transaction.shares > position.shares) {
        throw new Error(`${transaction.symbol} 賣出股數超過當時持有股數`)
      }
      if (transaction.tax == null) {
        position.realizedPnl = null
      } else if (position.realizedPnl != null) {
        position.realizedPnl += transaction.shares * (transaction.price - position.averageCost) - transaction.fee - transaction.tax
      }
      position.shares -= transaction.shares
      position.costBasis = position.shares * position.averageCost
    }
    positions.set(transaction.symbol, position)
  }

  return [...positions.values()]
}

export interface HoldingShareChange {
  symbol: string
  date: string
  kind: 'restated' | 'bonus'
  event_type: string
  /** false：官方來源尚未能確認這筆事件。 */
  verified: boolean
  bonus_ratio: number | null
}

export interface HoldingShareChanges {
  /** partial：公司行動資料的起點晚於買進日。 */
  status: 'verified' | 'partial' | 'unavailable'
  covered_from: string | null
  as_of: string | null
  events: HoldingShareChange[]
}

export interface PendingShareChange extends HoldingShareChange {
  /** 已確認的事件，而且成交紀錄在變動之前就已登錄：股數必定還是舊的。之後才補登的可能已是新股數。 */
  certain: boolean
}

/** 目前這筆持股的成交紀錄（中間曾全數賣出就重新起算）。 */
function openHoldingTransactions(transactions: readonly PortfolioTransaction[], symbol: string): PortfolioTransaction[] {
  let shares = 0
  let current: PortfolioTransaction[] = []
  const ordered = transactions.filter(item => item.symbol === symbol).sort((a, b) => a.date.localeCompare(b.date)
    || (a.tradeTime ?? '').localeCompare(b.tradeTime ?? '')
    || a.createdAt.localeCompare(b.createdAt))
  for (const item of ordered) {
    if (shares === 0) current = []
    current.push(item)
    shares += item.side === 'buy' ? item.shares : -item.shares
  }
  return shares > 0 ? current : []
}

export function holdingOpenedOn(transactions: readonly PortfolioTransaction[], symbol: string): string | null {
  return openHoldingTransactions(transactions, symbol)[0]?.date ?? null
}

/** 買進之後才發生、帳本還沒反映的股數變動；帳本只記成交，不會自己換算。 */
export function pendingShareChanges(
  transactions: readonly PortfolioTransaction[], symbol: string, changes: readonly HoldingShareChange[],
): PendingShareChange[] {
  const held = openHoldingTransactions(transactions, symbol)
  return changes.filter(change => change.symbol === symbol && held.some(item => item.date < change.date))
    .map(change => ({
      ...change,
      certain: change.verified && held.some(item => item.date < change.date && item.createdAt.slice(0, 10) < change.date),
    }))
}

export function shareChangeNote(name: string, change: PendingShareChange, heldShares: number): string {
  if (!change.verified) return `${name} ${change.date} 有一筆股數變動，官方資料尚未確認，請核對股數與均價。`
  if (change.kind === 'bonus') {
    const bonus = change.bonus_ratio == null ? 0 : Math.floor(heldShares * change.bonus_ratio)
    return `${name} ${change.date} 配股${bonus > 0 ? `約 ${bonus.toLocaleString()} 股` : ''}，成交紀錄未包含，實際市值會較高。`
  }
  const label = change.event_type === 'capital_reduction' ? '減資' : '分割或面額變更'
  return change.certain
    ? `${name} ${change.date} ${label}後，成交紀錄仍是舊股數，市值與損益暫不顯示。請重新匯入券商庫存，或改記換算後的股數與均價（成交日期填 ${change.date} 或之後）。`
    : `${name} ${change.date} 曾${label}，請確認登錄的股數與均價已是換算後的數字。`
}

/** 股數變動檢查沒有涵蓋到的部分；完整涵蓋到今天時為 null。 */
export function shareChangeCoverageNote(changes: HoldingShareChanges | undefined, failed: boolean, today: string): string | null {
  if (failed || changes?.status === 'unavailable') return '目前無法確認持有期間是否有分割、減資或配股。'
  if (!changes?.as_of) return null
  if (changes.status === 'partial') return `分割、減資與配股只檢查了 ${changes.covered_from} 至 ${changes.as_of}，更早的變動請自行核對。`
  return changes.as_of < today ? `分割、減資與配股已檢查至 ${changes.as_of}。` : null
}

function validIsoDate(value: string): boolean {
  const parts = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value)
  if (!parts) return false
  const parsed = new Date(Date.UTC(Number(parts[1]), Number(parts[2]) - 1, Number(parts[3])))
  return parsed.toISOString().slice(0, 10) === value
}

export function createPortfolioTransaction(
  input: PortfolioTransactionInput,
  transactions: readonly PortfolioTransaction[],
): PortfolioTransaction {
  const symbol = input.symbol.trim().toUpperCase()
  if (!symbol) throw new Error('請先選擇股票')
  if (!Number.isInteger(input.shares) || input.shares <= 0) throw new Error('股數必須是大於 0 的整數')
  if (!Number.isFinite(input.price) || input.price <= 0) throw new Error('成交價必須大於 0')
  const fee = input.fee ?? 0
  if (!Number.isFinite(fee) || fee < 0) throw new Error('手續費不可小於 0')
  const tax = input.tax ?? 0
  if (!Number.isFinite(tax) || tax < 0) throw new Error('證交稅不可小於 0')
  if (!validIsoDate(input.date)) {
    throw new Error('請輸入有效成交日期')
  }
  if (input.date > todayTaipei()) throw new Error('成交日期不可晚於今日')
  if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(input.tradeTime)) throw new Error('請輸入有效成交時間')
  if (input.tradeTime < '09:00' || input.tradeTime > '14:30') {
    throw new Error('成交時間必須落在台灣市場交易時段（09:00 至 14:30）')
  }
  if (input.date === todayTaipei() && input.tradeTime > nowTaipeiTime()) {
    throw new Error('成交時間不可晚於現在（台北時間）')
  }
  if (input.side === 'sell') {
    const current = buildPortfolioPositions(transactions).find(position => position.symbol === symbol)
    if (!current || input.shares > current.shares) throw new Error(`最多可賣出 ${current?.shares ?? 0} 股`)
  }

  const transaction: PortfolioTransaction = {
    id: globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`,
    symbol,
    name: input.name?.trim() || symbol,
    side: input.side,
    shares: input.shares,
    price: input.price,
    fee,
    tax,
    date: input.date,
    tradeTime: input.tradeTime,
    createdAt: new Date().toISOString(),
  }
  // Validate the dated sequence too, so a backdated sale cannot use shares
  // bought later in the ledger.
  buildPortfolioPositions([...transactions, transaction])
  return transaction
}

export interface PortfolioImportRow {
  code: string
  name: string
  shares: number
  price: number
  fee: number
  date: string
}

/** CSV/TSV 解析: 支援引號內逗號與換行 (券商/試算表備註常見)。 */
function parseDelimited(text: string): string[][] {
  // 券商匯出常在表頭前有「現股損益」這類單欄標題列，所以找第一個含分隔符的列來判斷。
  const firstDelimitedLine = text.split(/\r?\n/).find(line => line.includes('\t') || line.includes(',')) ?? ''
  const delimiter = firstDelimitedLine.includes('\t') ? '\t' : ','
  const rows: string[][] = []
  let row: string[] = []
  let cell = ''
  let quoted = false
  for (let i = 0; i < text.length; i++) {
    const ch = text[i]
    if (quoted) {
      if (ch !== '"') cell += ch
      else if (text[i + 1] === '"') { cell += '"'; i++ }
      else quoted = false
    } else if (ch === '"') quoted = true
    else if (ch === delimiter) { row.push(cell.trim()); cell = '' }
    else if (ch === '\n' || ch === '\r') {
      if (ch === '\r' && text[i + 1] === '\n') i++
      row.push(cell.trim()); rows.push(row); row = []; cell = ''
    } else cell += ch
  }
  if (cell || row.length) { row.push(cell.trim()); rows.push(row) }
  if (quoted) throw new Error('持股表格有未結束的引號，請重新匯出完整檔案')
  return rows
}

const importNumberFormat = /^[+-]?(?:(?:\d{1,3}(?:[,\s]\d{3})+|\d+)(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i
function importNumber(value: string | undefined): number {
  return value && importNumberFormat.test(value) ? Number(value.replace(/[,\s]/g, '')) : NaN
}

// 表頭關鍵字 → 欄位；沒有表頭時用預設順序 代號,名稱,股數,均價,總成本,日期。
const IMPORT_HEADERS = {
  code: /代號|代碼|^code$|^symbol$/i,
  name: /名稱|^name$/i,
  shares: /股數|^shares$/i,
  price: /均價|成交價|^price$/i,
  cost: /總成本|投資成本|^cost$/i,
  date: /日期|^date$/i,
} as const
type ImportColumn = keyof typeof IMPORT_HEADERS

/**
 * 解析持股表 (券商匯出、Google/Excel 試算表、手打皆可)。
 * 非代號列(小計/現金/表頭)與股數 0 或 N/A 的列略過。總成本 − 股數×均價 視為手續費。
 */
export function parsePortfolioImport(text: string, defaultDate: string): { rows: PortfolioImportRow[]; errors: string[]; zeroCodes: string[]; emptySnapshot: boolean; incomplete: boolean } {
  const rows: PortfolioImportRow[] = []
  const errors: string[] = []
  const zeroCodes: string[] = []
  let incomplete = false
  let cellsByRow: string[][]
  try { cellsByRow = parseDelimited(text.replace(/^\uFEFF/, '')) } catch (cause) {
    return { rows, zeroCodes, errors: [cause instanceof Error ? cause.message : '持股表格格式錯誤'], emptySnapshot: false, incomplete: true }
  }
  let columns: Record<ImportColumn, number> = { code: 0, name: 1, shares: 2, price: 3, cost: 4, date: 5 }
  cellsByRow.forEach((cells, index) => {
    if (cells[0] === '年度績效') return
    const header = Object.fromEntries(
      (Object.keys(IMPORT_HEADERS) as ImportColumn[]).map(key => [key, cells.findIndex(cell => IMPORT_HEADERS[key].test(cell))]),
    ) as Record<ImportColumn, number>
    // 沒有代號欄時 (券商把代號寫在「元大台灣 50 (0050)」名稱裡)，有名稱欄＋股數欄也視為表頭。
    if ((header.code >= 0 || header.name >= 0) && header.shares >= 0) { columns = header; return }
    const at = (key: ImportColumn) => (columns[key] >= 0 ? cells[columns[key]] : undefined)
    const nameCell = at('name') ?? ''
    const nameCode = columns.code < 0 ? nameCell.match(/[(（]\s*(\d{2,6}[A-Z]?(?:\.(?:TWSE|TPEX|TW|TWO))?)\s*[)）]\s*$/i) : null
    const code = (nameCode?.[1] ?? at('code') ?? '').toUpperCase().replace(/\.TW$/, '.TWSE').replace(/\.TWO$/, '.TPEX')
    if (!/^\d{2,6}[A-Z]?(?:\.(?:TWSE|TPEX))?$/.test(code)) {
      if (/^[0-9][^\s]*$/.test(code)) errors.push(`第 ${index + 1} 列 ${code}：台股代號或市場格式錯誤`)
      // Explicit non-security annotations do not invalidate the holdings snapshot.
      // Unknown codes or a claimed share quantity still require review.
      const cashNote = /^(?:N\/?A)?$/i.test(code)
        && /^(現金|銀行現金|現有銀行現金|預備金|戰略預備金)$/.test(nameCell)
        && /^(?:N\/?A)?$/i.test(at('shares') ?? '')
      const summary = cashNote || code === 'CASH' || /^(現金|CASH|小計|合計|總計|總成本|現股損益|融資損益|融券損益)(\s|$)/i.test(cells[0] ?? '')
      if (cells.some(Boolean) && !summary) incomplete = true
      return
    }
    const sharesText = (at('shares') ?? '').trim()
    if (!sharesText || /^n\/?a$/i.test(sharesText)) { incomplete = true; return }
    const shares = importNumber(sharesText)
    const price = importNumber(at('price'))
    const rawDate = at('date') || defaultDate
    const date = rawDate.replace(/^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$/, (_, y, m, d) =>
      [y, m.padStart(2, '0'), d.padStart(2, '0')].join('-'))
    if (!validIsoDate(date)) {
      errors.push(`第 ${index + 1} 列 ${code}：日期無效`)
      return
    }
    const costText = at('cost') ?? ''
    const cost = Math.abs(importNumber(costText)) // 券商的投資成本可用負數表示支出
    if (costText && !Number.isFinite(cost)) {
      errors.push(`第 ${index + 1} 列 ${code}：總成本不是有效數字`)
      return
    }
    if (shares === 0) {
      if (/^0+(?:\.0+)?$/.test(sharesText)) zeroCodes.push(code)
      else errors.push(`第 ${index + 1} 列 ${code}：零股數格式不明確`)
      return
    }
    if (!Number.isInteger(shares) || shares < 0 || !Number.isFinite(price) || price <= 0) {
      errors.push(`第 ${index + 1} 列 ${code}：股數或均價不是有效數字`)
      return
    }
    const gap = costText ? Math.round((cost - shares * price) * 100) / 100 : 0
    // 均價四捨五入後乘回股數可能高於總成本；總成本才是實際支出，改由它回推均價，不當成 0 手續費。
    const exactPrice = gap < 0 && cost > 0 ? cost / shares : price
    rows.push({ code, name: nameCode ? nameCell.slice(0, nameCode.index).trim() : nameCell, shares, price: exactPrice, fee: Math.max(0, gap), date })
  })
  return { rows, errors, zeroCodes, incomplete, emptySnapshot: zeroCodes.length > 0 && !rows.length && !errors.length && !incomplete }
}

/** Read and validate the whole browser ledger; any invalid entry rejects the ledger instead of dropping rows. */
export function readPortfolioLedger(): { transactions: PortfolioTransaction[]; error: string | null } {
  try {
    const saved = storage.portfolioTransactions.get([])
    if (!Array.isArray(saved) || !saved.every(isPortfolioTransaction)) {
      return { transactions: [], error: '成交紀錄格式錯誤，已停止計算持倉。請先保留瀏覽器資料並修復紀錄。' }
    }
    buildPortfolioPositions(saved)
    return { transactions: saved, error: null }
  } catch {
    return { transactions: [], error: '無法讀取或驗證成交紀錄，已停止計算持倉。原始資料仍保留在瀏覽器中。' }
  }
}
