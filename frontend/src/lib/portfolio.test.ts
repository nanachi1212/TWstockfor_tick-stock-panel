import { describe, expect, it, vi } from 'vitest'
import {
  buildPortfolioPositions,
  createPortfolioTransaction,
  isSupportedPortfolioInstrument,
  isTaiwanPortfolioSymbol,
  parsePortfolioImport,
  registeredHoldingsSummary,
  type PortfolioTransaction,
  pendingShareChanges,
  shareChangeCoverageNote,
  shareChangeNote,
} from './portfolio'

function transaction(side: 'buy' | 'sell', shares: number, price: number, fee = 0, date = '2026-09-24', tax = 0, tradeTime = side === 'buy' ? '09:00' : '10:00'): PortfolioTransaction {
  return { id: `${side}-${shares}-${price}-${fee}-${tax}-${date}-${tradeTime}`, symbol: '2330.TWSE', name: '台積電', side, shares, price, fee, tax, date, tradeTime, createdAt: `${date}T00:00:00.000Z` }
}

describe('portfolio accounting', () => {
  it('summarizes only positive holdings and reports complete quote weights', () => {
    const positions = [
      { symbol: '2330.TWSE', name: '台積電', shares: 10, costBasis: 1000, averageCost: 100, realizedPnl: 0 },
      { symbol: '0050.TWSE', name: '元大台灣50', shares: 5, costBasis: 500, averageCost: 100, realizedPnl: 0 },
      { symbol: '2317.TWSE', name: '鴻海', shares: 0, costBasis: 0, averageCost: 0, realizedPnl: 0 },
      { symbol: '2882.TWSE', name: '國泰金', shares: -1, costBasis: 0, averageCost: 0, realizedPnl: 0 },
    ]
    const summary = registeredHoldingsSummary(positions, [
      { symbol: '2330.TWSE', last_price: 120 },
      { symbol: '0050.TWSE', last_price: 80 },
    ], '2330.TWSE')
    expect(summary).toEqual({
      registered_positions_count: 2,
      quote_coverage: 'complete',
      weight_of_registered_pct: 75,
      registered_market_value: 1600,
    })
  })

  it('keeps count and partial coverage without inventing a weight', () => {
    const positions = [
      { symbol: '2330.TWSE', name: '台積電', shares: 10, costBasis: 1000, averageCost: 100, realizedPnl: 0 },
      { symbol: '0050.TWSE', name: '元大台灣50', shares: 5, costBasis: 500, averageCost: 100, realizedPnl: 0 },
    ]
    const summary = registeredHoldingsSummary(positions, [{ symbol: '2330.TWSE', last_price: 120 }], '2330.TWSE')
    expect(summary.registered_positions_count).toBe(2)
    expect(summary.quote_coverage).toBe('partial')
    expect(summary.weight_of_registered_pct).toBeUndefined()
    expect(summary.registered_market_value).toBeUndefined()
  })

  it('reports zero market value for an empty registered ledger without a weight', () => {
    expect(registeredHoldingsSummary([], [])).toEqual({
      registered_positions_count: 0,
      quote_coverage: 'complete',
      registered_market_value: 0,
    })
  })
  it('allows quick trade only for supported canonical Taiwan stocks and ETFs', () => {
    expect(isSupportedPortfolioInstrument({ symbol: '2330.TWSE', instrument_type: 'stock', is_supported: true })).toBe(true)
    expect(isSupportedPortfolioInstrument({ symbol: '0050.TWSE', instrument_type: 'etf', is_supported: true })).toBe(true)
    expect(isSupportedPortfolioInstrument({ symbol: 'BABA.SZ', instrument_type: 'stock', is_supported: true })).toBe(false)
    expect(isSupportedPortfolioInstrument({ symbol: 'TAIEX.TWSE', instrument_type: 'index', is_supported: false })).toBe(false)
  })

  it('computes first and repeated buys with weighted average cost including fees', () => {
    const position = buildPortfolioPositions([
      transaction('buy', 10, 100, 10, '2026-09-22'),
      transaction('buy', 10, 120, 10, '2026-09-23'),
    ])[0]
    expect(position.shares).toBe(20)
    expect(position.costBasis).toBe(2220)
    expect(position.averageCost).toBe(111)
  })

  it('supports partial and complete sells and tracks realized profit by average cost', () => {
    const transactions = [
      transaction('buy', 10, 100),
      transaction('sell', 4, 130, 5, '2026-09-24', 10),
    ]
    const partial = buildPortfolioPositions(transactions)[0]
    expect(partial.shares).toBe(6)
    expect(partial.costBasis).toBe(600)
    expect(partial.realizedPnl).toBe(105)
    expect(buildPortfolioPositions([...transactions, transaction('sell', 6, 90, 0, '2026-09-24', 2)])).toEqual([
      expect.objectContaining({ shares: 0, costBasis: 0, realizedPnl: 43 }),
    ])
  })

  it('keeps realized profit unavailable for legacy sells with unknown tax', () => {
    const legacySell = { ...transaction('sell', 4, 130), tax: undefined }
    expect(buildPortfolioPositions([transaction('buy', 10, 100), legacySell])[0]).toEqual(expect.objectContaining({
      shares: 6, realizedPnl: null,
    }))
  })

  it('does not change buy accounting when sell tax is unknown', () => {
    expect(buildPortfolioPositions([transaction('buy', 10, 100)])[0]).toEqual(expect.objectContaining({
      shares: 10, costBasis: 1000, averageCost: 100, realizedPnl: 0,
    }))
  })

  it('uses execution time for same-day buy and sell accounting', () => {
    const opening = transaction('buy', 10, 100, 0, '2026-09-24', 0, '09:00')
    const sell = transaction('sell', 10, 110, 0, '2026-09-24', 0, '09:30')
    const laterBuy = transaction('buy', 10, 200, 0, '2026-09-24', 0, '10:00')

    expect(buildPortfolioPositions([opening, laterBuy, sell])[0]).toEqual(expect.objectContaining({
      shares: 10, averageCost: 200, realizedPnl: 100,
    }))
  })

  it('rejects ambiguous legacy same-day mixed trades without execution times', () => {
    const buy = { ...transaction('buy', 10, 100), tradeTime: undefined }
    const sell = { ...transaction('sell', 10, 110), tradeTime: undefined }
    expect(() => buildPortfolioPositions([buy, sell])).toThrow('同日買賣需填寫不同的成交時間')
  })

  it('rejects oversells, nonpositive prices, fractional shares, and invalid fees', () => {
    const buys = [transaction('buy', 2, 100)]
    expect(() => createPortfolioTransaction({ symbol: '2330.TWSE', side: 'sell', shares: 3, price: 101, date: '2026-09-24', tradeTime: '11:00' }, buys)).toThrow('最多可賣出 2 股')
    expect(() => createPortfolioTransaction({ symbol: '2330.TWSE', side: 'buy', shares: 1.5, price: 101, date: '2026-09-24', tradeTime: '11:00' }, buys)).toThrow('整數')
    expect(() => createPortfolioTransaction({ symbol: '2330.TWSE', side: 'buy', shares: 1, price: 0, date: '2026-09-24', tradeTime: '11:00' }, buys)).toThrow('成交價')
    expect(() => createPortfolioTransaction({ symbol: '2330.TWSE', side: 'buy', shares: 1, price: 101, fee: -1, date: '2026-09-24', tradeTime: '11:00' }, buys)).toThrow('手續費')
    expect(() => createPortfolioTransaction({ symbol: '2330.TWSE', side: 'sell', shares: 1, price: 101, date: '2026-09-23', tradeTime: '11:00' }, buys)).toThrow('當時持有股數')
    expect(() => createPortfolioTransaction({ symbol: '2330.TWSE', side: 'buy', shares: 1, price: 101, date: '2026-02-31', tradeTime: '11:00' }, buys)).toThrow('有效成交日期')
    expect(() => createPortfolioTransaction({ symbol: '2330.TWSE', side: 'buy', shares: 1, price: 101, date: '2099-01-01', tradeTime: '11:00' }, buys)).toThrow('晚於今日')
  })

  it('rejects an execution time later than now on today’s trades', () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-09-24T04:00:00.000Z')) // 12:00 Taipei
    try {
      expect(() => createPortfolioTransaction({
        symbol: '2330.TWSE', side: 'buy', shares: 1, price: 101,
        date: '2026-09-24', tradeTime: '12:01',
      }, [])).toThrow('成交時間不可晚於現在')
      expect(createPortfolioTransaction({
        symbol: '2330.TWSE', side: 'buy', shares: 1, price: 101,
        date: '2026-09-24', tradeTime: '12:00',
      }, [])).toEqual(expect.objectContaining({ date: '2026-09-24', tradeTime: '12:00' }))
    } finally {
      vi.useRealTimers()
    }
  })

  it('rejects execution times outside Taiwan market sessions', () => {
    const empty: PortfolioTransaction[] = []
    expect(() => createPortfolioTransaction({
      symbol: '2330.TWSE', side: 'buy', shares: 1, price: 101,
      date: '2026-09-24', tradeTime: '02:00',
    }, empty)).toThrow('台灣市場交易時段')
    expect(() => createPortfolioTransaction({
      symbol: '2330.TWSE', side: 'buy', shares: 1, price: 101,
      date: '2026-09-24', tradeTime: '14:31',
    }, empty)).toThrow('台灣市場交易時段')
    expect(createPortfolioTransaction({
      symbol: '2330.TWSE', side: 'buy', shares: 1, price: 101,
      date: '2026-09-24', tradeTime: '14:30',
    }, empty)).toEqual(expect.objectContaining({ tradeTime: '14:30' }))
  })
})

describe('parsePortfolioImport', () => {
  it('validates grouping in share counts and prices before importing', () => {
    const parse = (shares: string, price: string) =>
      parsePortfolioImport(`代號\t股數\t均價\n2330\t${shares}\t${price}`, '2026-09-24')
    for (const [shares, price] of [['1,00', '105'], ['100', '10,5'], ['1 00', '105']]) {
      const result = parse(shares, price)
      expect(result.errors).toEqual([expect.stringMatching(/第 2 列 2330/)])
      expect(result.rows).toEqual([])
    }
    for (const shares of ['1,000', '1 000', '1000']) {
      expect(parse(shares, '1,234.50').rows[0]).toMatchObject({ shares: 1000, price: 1234.5 })
    }
  })
  it('rejects malformed explicit costs before a holding or zero snapshot can be imported', () => {
    const header = '代號\t股數\t均價\t總成本\n'
    for (const shares of [0, 10]) {
      for (const cost of ['1O50', 'Infinity', '10,50']) {
        const result = parsePortfolioImport(header + ['2330', shares, 100, cost].join('\t'), '2026-11-18')
        expect(result.errors).toEqual([expect.stringMatching(/第 2 列 2330.*總成本/)])
        expect(result.rows).toEqual([])
        expect(result.emptySnapshot).toBe(false)
      }
    }
    for (const [cost, fee] of [['', 0], ['-1,050', 50]] as const) {
      const result = parsePortfolioImport(header + '2330\t10\t100\t' + cost, '2026-11-18')
      expect(result.errors).toEqual([])
      expect(result.rows[0].fee).toBe(fee)
    }
  })

  it('distinguishes an explicit zero snapshot from empty, partial and broken inputs', () => {
    const zero = '代號,名稱,股數,均價\n2330,台積電,0,0'
    expect(parsePortfolioImport(zero, '2026-10-09').emptySnapshot).toBe(true)
    for (const text of ['', '代號,名稱,股數,均價', `${zero}\n2317,鴻海,N/A,100`, `${zero}\n2317,鴻海,,100`,
      `${zero}\nBROKEN,股票,10,100`, `${zero}\nBROKEN,融資股票,10,100`, `${zero}\nBROKEN`, `${zero}\n2317,"鴻海,0,0`, `${zero}\n2317,鴻海,-1,100`, '2330,台積電," , , ",0']) {
      expect(parsePortfolioImport(text, '2026-10-09').emptySnapshot, text).toBe(false)
    }
  })
  it('keeps the broker total cost when a rounded average price would exceed it', () => {
    // 3,000 股 × 33.34 = 100,020，但實際投資成本是 100,010。
    const { rows } = parsePortfolioImport('代號\t股數\t均價\t總成本\n2330\t3000\t33.34\t100010', '2026-11-18')
    expect(rows[0].fee).toBe(0)
    expect(rows[0].shares * rows[0].price + rows[0].fee).toBeCloseTo(100010, 6)
  })

  it('parses broker-style rows, skips headers and closed positions, derives fee from total cost', () => {
    const text = [
      '代號,名稱,股數,均價,總成本,日期',
      '00981A,主動統一台股增長,"50,000",28.75,"1,439,556",2026-10-08',
      '8358\t金居\t0\t0\t0',
      '2308,台達電,200,2010',
    ].join('\n')
    const { rows, errors } = parsePortfolioImport(text, '2026-10-09')
    expect(errors).toEqual([])
    expect(rows).toEqual([
      { code: '00981A', name: '主動統一台股增長', shares: 50000, price: 28.75, fee: 2056, date: '2026-10-08' },
      { code: '2308', name: '台達電', shares: 200, price: 2010, fee: 0, date: '2026-10-09' },
    ])
  })

  it('maps broker/sheet headers, multi-line notes and skips summary rows', () => {
    const text = [
      '﻿帳戶分佈,證券代號,證券名稱,持有股數,成交均價,持有總成本,資料日期,備註',
      '嘉義帳戶,00919,群益台灣精選高息,"25,000",23.76,"594,846",2026/09/30,"第一行',
      '第二行，含逗號"',
      '年度績效,2024,含股息已實現獲利,N/A,N/A,-156026,,',
      '綜合資金池,CASH,現有銀行現金,1,587948,587948,,',
    ].join('\r\n')
    const { rows, errors } = parsePortfolioImport(text, '2026-10-09')
    expect(errors).toEqual([])
    expect(rows).toEqual([{ code: '00919', name: '群益台灣精選高息', shares: 25000, price: 23.76, fee: 846, date: '2026-09-30' }])
  })

  it('accepts explicit cash/reserve annotations without weakening incomplete-row protection', () => {
    const header = '帳戶分佈,證券代號,證券名稱,持有股數,成交均價,資料狀態'
    const holding = '測試帳戶,2330,台積電,10,900,verified'
    for (const note of [
      '資金池,N/A,戰略預備金,N/A,N/A,needs_manual_review',
      '資金池,,現金,,,needs_manual_review',
      '資金池,N/A,預備金,N/A,N/A,needs_manual_review',
    ]) {
      const result = parsePortfolioImport([header, holding, note].join('\n'), '2026-11-04')
      expect(result.rows).toHaveLength(1)
      expect(result.errors).toEqual([])
      expect(result.incomplete, note).toBe(false)
      expect(parsePortfolioImport([header, note].join('\n'), '2026-11-04').emptySnapshot).toBe(false)
    }
    for (const invalid of [
      '資金池,BROKEN,戰略預備金,N/A,N/A,needs_manual_review',
      '測試帳戶,N/A,未確認股票,N/A,N/A,needs_manual_review',
      '測試帳戶,2317,鴻海,N/A,100,needs_manual_review',
      '測試帳戶,2317,現金,N/A,100,needs_manual_review',
      '測試帳戶,N/A,戰略預備金,10,100,needs_manual_review',
    ]) {
      expect(parsePortfolioImport([header, holding, invalid].join('\n'), '2026-11-04').incomplete, invalid).toBe(true)
    }
  })

  it('detects TSV after leading blank lines', () => {
    const { rows, errors } = parsePortfolioImport('\n\t\n代號\t名稱\t股數\t均價\n2330\t台積電\t10\t900', '2026-10-09')
    expect(errors).toEqual([])
    expect(rows).toEqual([{ code: '2330', name: '台積電', shares: 10, price: 900, fee: 0, date: '2026-10-09' }])
  })

  it('parses a pasted broker P&L table: code inside the name, negative 投資成本, section and summary rows', () => {
    const head = '商品名稱\t類別\t成交價\t股數\t投資成本\t現價\t現值\t預估收入\t預估損益\t預估獲利率\t損益平衡價'
    const text = [
      '現股損益',
      head,
      '元大台灣 50 (0050)\t現股買進\t107.73\t1,084\t-116,934\t114.65\t124,280\t123,981\t7,047\t6.03%\t108.14',
      '主動統一台股增長 (00981A)\t現股買進\t28.75\t50,000\t-1,439,556\t32.06\t1,603,000\t1,599,115\t159,559\t11.08%\t28.87',
      '融資損益',
      head,
      '融券損益',
      head,
      '',
      '總成本\t3,454,875\t總市值\t3,604,930\t總庫存損益\t138,798\t總報酬率\t4.02%',
    ].join('\n')
    const { rows, errors } = parsePortfolioImport(text, '2026-10-09')
    expect(errors).toEqual([])
    expect(rows).toEqual([
      { code: '0050', name: '元大台灣 50', shares: 1084, price: 107.73, fee: 154.68, date: '2026-10-09' },
      { code: '00981A', name: '主動統一台股增長', shares: 50000, price: 28.75, fee: 2056, date: '2026-10-09' },
    ])
  })

  it('accepts lettered ETF symbols in the ledger', () => {
    expect(isTaiwanPortfolioSymbol('00981A.TWSE')).toBe(true)
    expect(isTaiwanPortfolioSymbol('2330')).toBe(false)
  })
})

it('preserves unpadded import dates and rejects an invalid explicit date', () => {
  const text = '代號,股數,均價,日期\n2330,10,100,2026/9/3\n0050,10,100,2026-02-30\n2317,1,10,'
  const result = parsePortfolioImport(text, '2026-11-18')
  expect(result.rows.map(row => [row.code, row.date])).toEqual([['2330', '2026-09-03'], ['2317', '2026-11-18']])
  expect(result.errors).toHaveLength(1)
  expect(result.errors[0]).toContain('0050')
})

describe('share changes the ledger has not recorded', () => {
  const buy = (date: string, createdAt = `${date}T02:00:00.000Z`) => ({
    id: date, symbol: '0050.TWSE', name: '元大台灣50', side: 'buy' as const, shares: 1000, price: 180, fee: 0, date, createdAt,
  })
  const split = { symbol: '0050.TWSE', date: '2025-06-18', kind: 'restated' as const, event_type: 'par_change', verified: true, bonus_ratio: null }

  it('flags only holdings bought before the official event', () => {
    expect(pendingShareChanges([buy('2025-05-02')], '0050.TWSE', [split])).toEqual([{ ...split, certain: true }])
    expect(pendingShareChanges([buy('2025-06-18')], '0050.TWSE', [split])).toEqual([])
    expect(pendingShareChanges([buy('2025-05-02')], '2330.TWSE', [split])).toEqual([])
  })

  it('ignores an event that a fully closed earlier holding went through', () => {
    const sold = { ...buy('2025-05-20'), id: 'sold', side: 'sell' as const, tax: 0 }
    expect(pendingShareChanges([buy('2025-05-02'), sold, buy('2025-07-01')], '0050.TWSE', [split])).toEqual([])
  })

  it('only asks for a check when the trade was entered after the event', () => {
    const [change] = pendingShareChanges([buy('2025-05-02', '2025-08-01T02:00:00.000Z')], '0050.TWSE', [split])
    expect(change.certain).toBe(false)
    expect(shareChangeNote('元大台灣50', change, 4000)).toContain('請確認登錄的股數')
  })

  it('never treats an unsettled official observation as a known split', () => {
    const [change] = pendingShareChanges([buy('2025-05-02')], '0050.TWSE', [{ ...split, verified: false }])
    expect(change.certain).toBe(false)
    expect(shareChangeNote('甲', change, 1000)).toContain('尚未確認')
  })

  it('says which part of the holding period was not checked', () => {
    const checked = { status: 'verified' as const, covered_from: '2025-07-01', as_of: '2025-08-01', events: [] }
    expect(shareChangeCoverageNote(checked, false, '2025-08-01')).toBeNull()
    expect(shareChangeCoverageNote(checked, false, '2025-08-04')).toContain('已檢查至 2025-08-01')
    expect(shareChangeCoverageNote({ ...checked, status: 'partial' }, false, '2025-08-01')).toContain('2025-07-01 至 2025-08-01')
    expect(shareChangeCoverageNote(undefined, true, '2025-08-01')).toContain('無法確認')
  })

  it('states the bonus shares the ledger leaves out', () => {
    const bonus = { symbol: '0050.TWSE', date: '2025-08-01', kind: 'bonus' as const, event_type: 'ex_right', verified: true, bonus_ratio: 0.05 }
    const [change] = pendingShareChanges([buy('2025-07-02')], '0050.TWSE', [bonus])
    expect(shareChangeNote('甲', change, 1000)).toContain('約 50 股')
  })
})
