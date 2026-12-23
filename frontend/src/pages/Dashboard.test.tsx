// Phase 8C-D — Legacy Product Removal: 中國 A 股 legacy 大盤看板整段已隨產品
// 介面移除, show_ashare_legacy_features 開關本身也已移除, Dashboard 全站僅
// 剩台股內容, 不再有任何 legacy 開關/查詢殘留。
//
// Phase 8C-B — Dashboard Market Clarity 回歸測試
// 涵蓋：市場強弱摘要、產業強弱 top/bottom、自選股快覽 (empty/populated)、
// 市場或產業查詢失敗時 Dashboard 仍可渲染不白屏。
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { Dashboard } from './Dashboard'
import { api } from '@/lib/api'

function buildMarketIntelligence(overrides: Partial<Record<string, any>> = {}) {
  const data = {
    trade_date: '2026-09-05',
    generated_at: '2026-09-05T14:00:00Z',
    market_totals: {
      supported_count: 1000, snapshot_row_count: 950, traded_count: 950,
      advance_count: 600, decline_count: 300, flat_count: 50, uncompared_count: 0,
      upper_limit_count: 8, lower_limit_count: 2, turnover: 350_000_000_000,
    },
    by_exchange: { twse: {} as any, tpex: {} as any },
    by_instrument: { stock: {} as any, etf: {} as any },
    institutional: { trade_date: '2026-09-05', row_count: 900, foreign_net: 12_000_000, investment_trust_net: 1_000_000, dealer_net: -500_000, total_net: 12_500_000, status: 'current' },
    margin: { trade_date: '2026-09-05', row_count: 900, margin_balance: 0, margin_balance_change: 0, short_balance: 0, short_balance_change: 0, aggregate_short_margin_ratio: 5, status: 'current' },
    indexes: { taiex: null, tpex_index: null },
    data_quality: { target_trade_date: '2026-09-05', previous_trade_date: '2026-09-04', overall_status: 'complete', daily: { dataset: 'daily', as_of: '2026-09-05', status: 'current', source: 'taiwan_daily_store' }, indexes: { dataset: 'indexes', as_of: null, status: 'unavailable', source: 'taiwan_index_provider' }, universe_supported_symbols: 1000, daily_snapshot_symbols: 950, missing_symbols_count: 0 },
    ...overrides,
  }
  return { ...data, by_instrument: { ...data.by_instrument, stock: { ...data.market_totals, ...data.by_instrument.stock } } }
}

function buildIndustry(industry: string, avgChangePct: number) {
  return {
    industry, supported_symbol_count: 10, snapshot_symbol_count: 10, traded_symbol_count: 10,
    comparable_symbol_count: 10, turnover: 1_000_000, turnover_share: 0.05,
    advance_count: avgChangePct >= 0 ? 8 : 2, decline_count: avgChangePct >= 0 ? 2 : 8, flat_count: 0,
    uncompared_count: 0, advance_ratio: avgChangePct >= 0 ? 0.8 : 0.2, decline_ratio: avgChangePct >= 0 ? 0.2 : 0.8,
    average_change_pct: avgChangePct, median_change_pct: avgChangePct,
    foreign_net: null, investment_trust_net: null, dealer_net: null,
    margin_balance_change: null, short_balance_change: null,
    relative_strength_5d: null, relative_strength_20d: null,
    relative_strength_5d_comparable_count: 0, relative_strength_20d_comparable_count: 0,
    top_gainers: [], top_losers: [], top_turnover: [],
  }
}

function buildIndustryIntelligence(industries: ReturnType<typeof buildIndustry>[]) {
  return {
    trade_date: '2026-09-05',
    generated_at: '2026-09-05T14:00:00Z',
    market_reference: { trade_date: '2026-09-05', total_stock_turnover: 1, market_equal_weight_return_5d: null, market_equal_weight_return_20d: null, comparable_stocks_5d_count: 0, comparable_stocks_20d_count: 0 },
    industries,
    data_quality: {
      target_trade_date: '2026-09-05', previous_trade_date: '2026-09-04', base_date_5d: null, base_date_20d: null,
      supported_stock_count: industries.length, classified_stock_count: industries.length, unclassified_stock_count: 0,
      etfs_excluded_count: 0, industry_count: industries.length, classification_coverage_pct: 100,
      daily_status: 'current', institutional_status: 'current', margin_status: 'current', overall_status: 'complete',
    },
  }
}

function buildWatchlistEnriched(rows: any[]) {
  return { rows, as_of: '2026-09-05', elapsed_ms: 1 }
}

function buildDiagnostics(
  items: any[] = [],
  dailyStatus: 'current' | 'stale' | 'unavailable' = 'current',
  marketSnapshot: ReturnType<typeof buildMarketIntelligence> = buildMarketIntelligence(),
  industrySnapshot: ReturnType<typeof buildIndustryIntelligence> = buildIndustryIntelligence([]),
) {
  return {
    trade_date: '2026-09-05', generated_at: '2026-09-05T14:00:00+08:00', universe_count: 1000,
    diagnostic_count: items.length, items,
    data_quality: { target_trade_date: '2026-09-05', universe_supported_count: 1000, evaluated_symbol_count: 950, diagnostic_symbol_count: items.length, daily_status: dailyStatus, institutional_status: 'current', margin_status: 'current', overall_status: dailyStatus === 'current' ? 'complete' : 'partial' },
    provenance: [],
    market_snapshot: marketSnapshot,
    industry_snapshot: industrySnapshot,
  }
}

vi.mock('echarts-for-react/lib/core', () => ({ default: () => <div data-testid="flow-chart" /> }))

vi.mock('@/lib/api', () => ({
  api: {
    beginnerSelection: vi.fn().mockRejectedValue(new Error('not mocked')),
    taiwanDataStatus: vi.fn().mockResolvedValue({
      daily_as_of: null,
      institutional_as_of: null,
      margin_as_of: null,
      target_latest_trading_date: '2026-09-01',
      is_fully_current: false,
      daily_status: 'current',
      institutional_status: 'unavailable',
      margin_status: 'unavailable',
      daily_days_behind: 0,
      institutional_days_behind: 0,
      margin_days_behind: 0,
      scheduler_enabled: true,
      scheduled_update_time: '16:30',
      scheduled_timezone: 'Asia/Taipei',
    }),
    taiwanQuantEvaluation: vi.fn().mockResolvedValue({
      status: 'processing',
      generated_at: '2026-09-24T15:00:00+08:00',
      evaluation_status: 'waiting_for_data_health',
      evaluation_timestamp: null,
      evaluation_provenance: null,
      available_horizons: [5, 20],
      data_health: { status: 'blocked', primary_oos_ready: false, highest_level: 'ready_for_training', blocked_reasons: {} },
      a2b: { completed: 194, pending: 284, failed: 0, total: 478, worker_status: 'running' },
      evaluation: null,
      blocking_reasons: ['A2b classification is processing'],
      ranking_modes: { live_current: '/api/taiwan/quant/live/models', historical_oos: '/api/taiwan/quant/evaluation' },
    }),
    taiwanQuantA2bStatus: vi.fn().mockResolvedValue({ completed: 232, pending: 246, failed: 0, total: 478, worker_status: 'running' }),
    dataHealth: vi.fn().mockResolvedValue({ current_count: 12, total_count: 19, datasets: [], generated_at: '2026-09-30T10:00:00+08:00' }),
    taiwanQuantLiveModels: vi.fn().mockResolvedValue({ configured_model: { model_key: 'live-model', top_n: 10 }, latest_operation: null, expected_session: null, current_run_valid: false, current_run_audit_status: null, current_run_reason: 'session_unavailable' }),
    taiwanQuantLiveRuns: vi.fn().mockResolvedValue({ runs: [] }),
    taiwanQuantLiveRun: vi.fn(),
    taiwanQuantEvaluateAlerts: vi.fn().mockResolvedValue({ ok: true, status: 'available', alerts: [] }),
    taiwanQuotes: vi.fn().mockResolvedValue({ quotes: [], count: 0 }),
    watchlistList: vi.fn().mockResolvedValue({ symbols: [] }),
    watchlistAdd: vi.fn().mockResolvedValue({ ok: true }),
    watchlistRemove: vi.fn().mockResolvedValue({ symbols: [] }),
    alertsList: vi.fn().mockResolvedValue({ alerts: [] }),
    alertsMarkRead: vi.fn().mockResolvedValue({ ok: true }),
    alertsMarkAllRead: vi.fn().mockResolvedValue({ ok: true, updated: 1 }),
    alertDeleteById: vi.fn().mockResolvedValue({ ok: true }),
    taiwanInstitutionalFlowSeries: vi.fn().mockResolvedValue({ date: '2026-09-05', window: 20, unit: 'lots', days: [{ date: '2026-09-04', foreign: null, investment_trust: null, dealer: null }, { date: '2026-09-05', foreign: 12000, investment_trust: -500, dealer: 0 }] }),
    taiwanMarketIntelligence: vi.fn().mockResolvedValue(null),
    taiwanIndustryIntelligence: vi.fn().mockResolvedValue(null),
    taiwanAbnormalDiagnostics: vi.fn().mockResolvedValue(buildDiagnostics()),
    watchlistEnriched: vi.fn().mockResolvedValue({ rows: [], as_of: null, elapsed_ms: 0 }),
    taiwanSocialSentiment: vi.fn().mockResolvedValue({
      status: 'partial', as_of: '2026-09-29', generated_at: '2026-09-29T15:30:00+08:00', snapshot_slot: 'after_close',
      sources: { ptt: { status: 'available' }, dcard: { status: 'unavailable' } }, rankings: [],
    }),
  },
}))


function renderDashboard(qc = new QueryClient({ defaultOptions: { queries: { retry: false } } }), expand = true) {
  function CurrentPath() {
    return <output data-testid="current-path">{useLocation().pathname}</output>
  }
  const result = render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <><CurrentPath /><Dashboard /></>
      </MemoryRouter>
    </QueryClientProvider>,
  )
  if (expand) {
    const details = screen.getByText('延伸市場資訊').closest('details')!
    details.open = true
    fireEvent(details, new Event('toggle'))
  }
  return { qc, ...result }
}

afterEach(() => {
  vi.clearAllMocks()
})

describe('Dashboard — chart first', () => {
  it('loads the collapsed market details only when expanded and reuses fresh query data', async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 60_000 } } })
    renderDashboard(qc, false)
    await screen.findByTestId('flow-chart')
    expect(api.dataHealth).not.toHaveBeenCalled()
    expect(api.taiwanSocialSentiment).not.toHaveBeenCalled()
    expect(api.taiwanQuantA2bStatus).not.toHaveBeenCalled()
    expect(screen.queryByText('台股資料狀態')).not.toBeInTheDocument()

    const details = screen.getByText('延伸市場資訊').closest('details')!
    details.open = true
    fireEvent(details, new Event('toggle'))
    await screen.findByText('台股資料狀態')
    await waitFor(() => expect(api.dataHealth).toHaveBeenCalledTimes(1))
    expect(api.taiwanSocialSentiment).toHaveBeenCalledTimes(1)
    expect(api.taiwanQuantA2bStatus).toHaveBeenCalledTimes(1)

    details.open = false
    fireEvent(details, new Event('toggle'))
    await waitFor(() => expect(screen.queryByText('台股資料狀態')).not.toBeInTheDocument())
    details.open = true
    fireEvent(details, new Event('toggle'))
    await screen.findByText('台股資料狀態')
    expect(api.dataHealth).toHaveBeenCalledTimes(1)
    expect(api.taiwanSocialSentiment).toHaveBeenCalledTimes(1)
  })

  it('opens with the institutional flow chart and latest-day totals; gaps stay incomplete', async () => {
    renderDashboard()
    expect(await screen.findByTestId('flow-chart')).toBeInTheDocument()
    expect(screen.getByText('三大法人買賣超')).toBeInTheDocument()
    expect(screen.getByText('12,000 張')).toBeInTheDocument()
    expect(screen.getByText('-500 張')).toBeInTheDocument()
    expect(screen.getByText('延伸市場資訊')).toBeInTheDocument()
  })
})

describe('Dashboard — Legacy A-share removal (Phase 8C-D)', () => {
  it('renders Taiwan content only: no legacy A-share board, no legacy divider, no legacy API calls', async () => {
    renderDashboard()

    expect(await screen.findByText('台股資料狀態')).toBeInTheDocument()
    expect(screen.queryByText('市场看板')).not.toBeInTheDocument()
    expect(screen.queryByText('中國 A 股（選配）')).not.toBeInTheDocument()
    expect(screen.queryByText('上证指数')).not.toBeInTheDocument()
    // 提醒中心是市場中立功能, 不受 legacy 移除影響
    expect(screen.getByText('提醒')).toBeInTheDocument()
    // legacy A 股 API 不應存在於 api mock 上, 更不會被呼叫
    expect((api as any).overviewMarket).toBeUndefined()
  })

  it('keeps current-live unavailable visible instead of presenting an empty formal ranking', async () => {
    vi.mocked(api.taiwanQuantLiveModels).mockResolvedValue({
      configured_model: { model_key: 'live-model', top_n: 10 }, expected_session: '2026-09-05',
      current_run_valid: false, current_run_audit_status: null, current_run_reason: 'daily_refresh_not_ready',
      recommendation_status: 'unavailable', recommendation_reason: 'daily_refresh_not_ready',
      live_readiness: { status: 'unavailable', source: 'current_live_gate', reasons: ['daily_refresh_not_ready'] },
    } as any)
    vi.mocked(api.taiwanQuantLiveRuns).mockResolvedValue({ runs: [] } as any)
    renderDashboard()

    expect(await screen.findByText(/目前尚無正式推薦/)).toBeInTheDocument()
    expect(screen.getByText(/daily_refresh_not_ready/)).toBeInTheDocument()
  })
})

describe('Dashboard — Market Clarity (Phase 8C-B)', () => {
  it('shows a compact social Top 5 card while preserving unavailable AI sentiment', async () => {
    // Once：clearAllMocks 不會還原實作，用 mockResolvedValue 會把台積電排行漏到後面的測試
    vi.mocked(api.taiwanSocialSentiment).mockResolvedValueOnce({
      status: 'partial', as_of: '2026-09-29', generated_at: '2026-09-29T15:30:00+08:00', snapshot_slot: 'after_close',
      sources: { ptt: { status: 'available' }, dcard: { status: 'unavailable' } },
      rankings: [{ symbol: '2330.TWSE', code: '2330', company_name: '台積電', social_heat_score: 88, total_mentions: 42, sentiment_status: 'unavailable' }],
    } as any)
    renderDashboard()

    expect(await screen.findByText('社群熱門標的')).toBeInTheDocument()
    expect(await screen.findByText(/情緒不可用/)).toBeInTheDocument()
    expect(screen.getAllByRole('link', { name: /查看全部/ }).find(link => link.getAttribute('href') === '/social-sentiment')).toBeInTheDocument()
  })

  it('shows dependent market panels as loading until data status is ready', async () => {
    let resolveStatus!: (status: any) => void
    vi.mocked(api.taiwanDataStatus).mockReturnValueOnce(new Promise(resolve => { resolveStatus = resolve }) as any)
    renderDashboard()

    expect(screen.getByText('正在讀取市場強弱資料…')).toBeInTheDocument()
    expect(screen.getByText('正在讀取產業資料…')).toBeInTheDocument()
    expect(screen.getByText('正在讀取市場異常…')).toBeInTheDocument()
    await act(async () => resolveStatus({ daily_as_of: null }))
  })

  it('renders market strength summary with breadth counts and label', async () => {
    vi.mocked(api.taiwanAbnormalDiagnostics).mockResolvedValue(buildDiagnostics([], 'current', buildMarketIntelligence()) as any)
    renderDashboard()

    expect(await screen.findByText('市場概況')).toBeInTheDocument()
    // 600 / (600+300) = 66.7% >= 60% -> 偏強
    expect(await screen.findByText('偏強')).toBeInTheDocument()
    expect(screen.getByText('600')).toBeInTheDocument()
    expect(screen.getByText('300')).toBeInTheDocument()
    expect(screen.getByText('提醒')).toBeInTheDocument()
    expect(api.taiwanMarketIntelligence).not.toHaveBeenCalled()
    expect(api.taiwanIndustryIntelligence).not.toHaveBeenCalled()
  })

  it('renders industry top/bottom strongest and weakest', async () => {
    vi.mocked(api.taiwanAbnormalDiagnostics).mockResolvedValue(buildDiagnostics([], 'current', buildMarketIntelligence(), buildIndustryIntelligence([
      buildIndustry('半導體業', 0.05),
      buildIndustry('金融保險業', 0.03),
      buildIndustry('鋼鐵工業', -0.04),
      buildIndustry('航運業', -0.02),
    ])) as any)
    renderDashboard()

    expect(await screen.findByText(/類股熱度/)).toBeInTheDocument()
    expect(await screen.findByText('半導體業')).toBeInTheDocument()
    expect(screen.getByText('金融保險業')).toBeInTheDocument()
    expect(screen.getByText('鋼鐵工業')).toBeInTheDocument()
    expect(screen.getByText('航運業')).toBeInTheDocument()
  })

  it('labels an older industry trade date as recent when daily status is current', async () => {
    vi.mocked(api.taiwanAbnormalDiagnostics).mockResolvedValue(buildDiagnostics([], 'current', buildMarketIntelligence(), {
      ...buildIndustryIntelligence([buildIndustry('半導體業', 0.05)]), trade_date: '2000-01-03',
    }) as any)
    renderDashboard()

    expect(await screen.findByText('最近交易日類股熱度')).toBeInTheDocument()
    expect(await screen.findByText(/資料交易日 2000-01-03/)).toBeInTheDocument()
  })

  it('empty watchlist shows a compact empty state with CTA, not a large empty table', async () => {
    vi.mocked(api.watchlistEnriched).mockResolvedValue(buildWatchlistEnriched([]) as any)
    renderDashboard()

    expect(await screen.findByText('尚未加入任何自選股')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: '開啟自選股' })).toHaveAttribute('href', '/watchlist')
  })

  it('populated watchlist shows quick-glance rows sorted by absolute change', async () => {
    vi.mocked(api.watchlistEnriched).mockResolvedValue(buildWatchlistEnriched([
      { symbol: '2330.TWSE', name: '台積電', close: 900, change_pct: 0.01 },
      { symbol: '2317.TWSE', name: '鴻海', close: 100, change_pct: 0.08 },
    ]) as any)
    renderDashboard()

    const watchlist = within((await screen.findByText('我的觀察')).closest('section')!)
    const names = (await watchlist.findAllByRole('button', { name: /^查看 .+ 走勢$/ })).map(b => b.textContent)
    expect(names).toEqual(['鴻海2317.TWSE', '台積電2330.TWSE'])  // 漲跌幅絕對值大的在前
  })

  it('my observations keep unranked symbols visible and support detail/remove actions', async () => {
    vi.mocked(api.watchlistList).mockResolvedValue({ symbols: [
      { symbol: '2330.TWSE', name: '台積電', added_at: '2026-09-05T09:00:00Z' },
      { symbol: '2317.TWSE', name: '鴻海', added_at: '2026-09-05T09:01:00Z' },
    ] } as any)
    vi.mocked(api.watchlistEnriched).mockResolvedValue(buildWatchlistEnriched([
      { symbol: '2330.TWSE', name: '台積電', close: 900, change_pct: 0.01 },
      { symbol: '2317.TWSE', name: '鴻海', close: null, change_pct: null },
    ]) as any)
    vi.mocked(api.taiwanQuantLiveModels).mockResolvedValue({
      configured_model: { model_key: 'live-model', top_n: 10 },
      latest_operation: null,
      expected_session: '2026-09-05',
      current_run_valid: true,
      current_run_audit_status: 'ok',
      current_run_reason: 'current',
    } as any)
    vi.mocked(api.taiwanQuantLiveRuns).mockResolvedValue({ runs: [{
      model_key: 'live-model', session: '2026-09-05', snapshot_hash: 'hash',
      frozen_at: '2026-09-05T16:00:00Z', signal_count: 1,
    }] } as any)
    vi.mocked(api.taiwanQuantLiveRun).mockResolvedValue({
      model_key: 'live-model', session: '2026-09-05', snapshot_hash: 'hash',
      frozen_at: '2026-09-05T16:00:00Z', audit_status: 'ok',
      snapshot: {
        signal_session: '2026-09-05', usage_scope: 'live', validation_state: 'validated',
        model: { model_key: 'live-model', top_n: 10, validation_state: 'validated' },
        signals: [{ symbol: '2330.TWSE', score: 0.9, rank: 1, selected: true, reference_close: 900, feature_percentiles: { momentum_5d: 0.8 } }],
        features: [],
      },
    } as any)
    renderDashboard()

    expect(await screen.findByText('我的觀察')).toBeInTheDocument()
    expect(await screen.findByText(/#1，Quant \+90\.00%/)).toBeInTheDocument()
    expect(screen.getByText('今日未進入 Top 10')).toBeInTheDocument()
    expect(screen.getByLabelText('查看 2330.TWSE 詳情')).toHaveAttribute('href', '/stocks/2330.TWSE')

    fireEvent.click(screen.getByLabelText('移除 2317.TWSE 觀察'))
    await waitFor(() => expect(api.watchlistRemove).toHaveBeenCalledWith('2317.TWSE'))
  })

  it('market panels show unavailable when the shared dashboard snapshot fails', async () => {
    vi.mocked(api.taiwanAbnormalDiagnostics).mockRejectedValue(new Error('network error'))
    renderDashboard()

    expect(await screen.findByText('目前無法讀取市場強弱資料。')).toBeInTheDocument()
    expect(await screen.findByText('目前無法讀取產業強弱資料,不影響其他功能使用。')).toBeInTheDocument()
    // 其餘區塊仍正常渲染, 未白屏
    expect(screen.getByText('提醒')).toBeInTheDocument()
    expect(screen.getByText('台股資料狀態')).toBeInTheDocument()
  })

  it('loads market and industry cards independently when diagnostics fail', async () => {
    vi.mocked(api.taiwanAbnormalDiagnostics).mockRejectedValue(new Error('diagnostics unavailable'))
    vi.mocked(api.taiwanMarketIntelligence).mockResolvedValue(buildMarketIntelligence() as any)
    vi.mocked(api.taiwanIndustryIntelligence).mockResolvedValue(buildIndustryIntelligence([buildIndustry('半導體業', 0.05)]) as any)
    renderDashboard()

    expect(await screen.findByText('偏強')).toBeInTheDocument()
    expect(await screen.findByText('半導體業')).toBeInTheDocument()
    expect(api.taiwanMarketIntelligence).toHaveBeenCalled()
    expect(api.taiwanIndustryIntelligence).toHaveBeenCalled()
    expect(await screen.findByText('目前無法讀取市場異常資料。')).toBeInTheDocument()
  })
})

describe('Dashboard — stock reminders', () => {
  it('does not show zero watchlist counts while Quant, alerts, or diagnostics are unavailable', async () => {
    vi.mocked(api.watchlistList).mockResolvedValue({ symbols: [
      { symbol: '2330.TWSE', name: '台積電', added_at: '2026-09-05T09:00:00Z' },
    ] } as any)
    vi.mocked(api.watchlistEnriched).mockResolvedValue(buildWatchlistEnriched([
      { symbol: '2330.TWSE', name: '台積電', close: 900, change_pct: 0.01 },
    ]) as any)
    vi.mocked(api.taiwanQuantLiveModels).mockResolvedValue({
      configured_model: { model_key: 'live-model', top_n: 10 }, latest_operation: null,
      expected_session: null, current_run_valid: false, current_run_audit_status: null, current_run_reason: 'session_unavailable',
    } as any)
    vi.mocked(api.taiwanQuantLiveRuns).mockResolvedValue({ runs: [] } as any)
    vi.mocked(api.alertsList).mockRejectedValue(new Error('alerts unavailable'))
    vi.mocked(api.taiwanAbnormalDiagnostics).mockRejectedValue(new Error('diagnostics unavailable'))
    renderDashboard()

    expect(await screen.findByText(/今日 Top 10/)).toHaveTextContent('不可用')
    expect(await screen.findByText('新進 Top 10 不可用')).toBeInTheDocument()
    expect(await screen.findByText('異常 不可用')).toBeInTheDocument()
    expect(await screen.findByText('今日提醒 不可用')).toBeInTheDocument()
  })

  it('uses the full retained daily alert set under the existing invalidation prefix', async () => {
    const { qc } = renderDashboard()
    const alertCalls = () => vi.mocked(api.alertsList).mock.calls.filter(([args]) => args?.days === 1 && args.limit === 5000)

    await waitFor(() => expect(alertCalls()).toHaveLength(1))
    await act(async () => {
      await qc.invalidateQueries({ queryKey: ['alerts'] })
    })
    await waitFor(() => expect(alertCalls().length).toBeGreaterThan(1))
  })

  it('shows at most five Quant anomaly links and provides a link to Monitor', async () => {
    vi.mocked(api.alertsList).mockResolvedValue({ alerts: Array.from({ length: 12 }, (_, index) => ({
      ts: Date.now() - index, alert_id: `quant-${index}`, is_read: false, rule_id: `quant-rule-${index}`,
      source: 'quant', type: 'quant_top10_enter', symbol: `23${index}0.TWSE`, name: `測試股${index}`, message: 'Quant Top 10',
    })) } as any)
    renderDashboard()

    expect(await screen.findByText('新進 Quant Top 10，測試股0')).toBeInTheDocument()
    expect(screen.getByText('新進 Quant Top 10，測試股4')).toBeInTheDocument()
    expect(screen.queryByText('新進 Quant Top 10，測試股5')).not.toBeInTheDocument()
    expect(screen.getByRole('link', { name: '還有 7 則 Quant 提醒，查看監控中心' })).toHaveAttribute('href', '/monitor')
  })

  it('shows an unavailable state when the Quant reminder query fails', async () => {
    vi.mocked(api.alertsList).mockRejectedValue(new Error('alerts unavailable'))
    renderDashboard()

    expect(await screen.findByText('今日 Quant 提醒目前無法讀取。')).toBeInTheDocument()
  })

  it('counts distinct watchlist symbols for Quant Top 10 entries', async () => {
    vi.mocked(api.watchlistList).mockResolvedValue({ symbols: [
      { symbol: '2330.TWSE', name: '台積電', added_at: '2026-09-05T09:00:00Z' },
    ] } as any)
    vi.mocked(api.watchlistEnriched).mockResolvedValue(buildWatchlistEnriched([
      { symbol: '2330.TWSE', name: '台積電', close: 900, change_pct: 0.01 },
    ]) as any)
    vi.mocked(api.alertsList).mockResolvedValue({ alerts: [
      { ts: Date.now(), alert_id: 'quant-rule-a', is_read: false, rule_id: 'rule-a', source: 'quant', type: 'quant_top10_enter', symbol: '2330.TWSE', name: '台積電' },
      { ts: Date.now() - 1, alert_id: 'quant-rule-b', is_read: false, rule_id: 'rule-b', source: 'quant', type: 'quant_top10_enter', symbol: '2330.TWSE', name: '台積電' },
    ] } as any)
    renderDashboard()

    expect(await screen.findByText('新進 Top 10 1 檔')).toBeInTheDocument()
  })

  it('keys anomaly diagnostics by the latest available daily date', async () => {
    vi.mocked(api.taiwanDataStatus)
      .mockResolvedValueOnce({ daily_as_of: '2026-09-04' } as any)
      .mockResolvedValueOnce({ daily_as_of: '2026-09-05' } as any)
    const { qc } = renderDashboard()

    await waitFor(() => expect(api.taiwanAbnormalDiagnostics).toHaveBeenCalledWith({ date: '2026-09-04', include_context_snapshots: true }))
    await act(async () => {
      await qc.invalidateQueries({ queryKey: ['taiwan-data-status'] })
    })
    await waitFor(() => expect(api.taiwanAbnormalDiagnostics).toHaveBeenCalledWith({ date: '2026-09-05', include_context_snapshots: true }))
  })

  it('keeps mark-all-read available when older alerts are outside the latest page', async () => {
    vi.mocked(api.alertsList).mockResolvedValue({ alerts: Array.from({ length: 10 }, (_, index) => ({
      ts: Date.now() - index, alert_id: `read-${index}`, is_read: true,
      rule_id: `rule-${index}`, source: 'price', type: 'price_above',
      symbol: '2330.TWSE', name: '台積電', message: '已讀提醒',
    })), total: 11 } as any)
    renderDashboard()

    const markAll = await screen.findByRole('button', { name: '全部標記已讀' })
    expect(markAll).toBeEnabled()
    fireEvent.click(markAll)
    await waitFor(() => expect(api.alertsMarkAllRead).toHaveBeenCalled())
  })

  it('opens the stock detail route from an alert and supports read state', async () => {
    vi.mocked(api.alertsList).mockResolvedValue({ alerts: [{
      ts: Date.now(), alert_id: 'alert-1', is_read: false, rule_id: 'rule-1',
      source: 'price', type: 'price_above', symbol: '2330.TWSE', name: '台積電',
      message: '股價高於 1000 元', price: 1001, severity: 'info',
    }], total: 1 } as any)
    renderDashboard()

    fireEvent.click(await screen.findByTitle('查看 2330.TWSE 個股詳情'))
    expect(screen.getByTestId('current-path')).toHaveTextContent('/stocks/2330.TWSE')

    fireEvent.click(screen.getByRole('button', { name: '標記 2330.TWSE 已讀' }))
    await waitFor(() => expect(api.alertsMarkRead).toHaveBeenCalled())
    expect(vi.mocked(api.alertsMarkRead).mock.calls[0][0]).toBe('alert-1')
  })

  it('formats rule and anomaly alert change_pct with the same ratio unit', async () => {
    vi.mocked(api.alertsList).mockResolvedValue({ alerts: [
      { ts: Date.now(), alert_id: 'rule-pct', is_read: false, rule_id: 'rule-pct', source: 'twse:mis',
        type: 'change_pct_above', symbol: '2330.TWSE', name: '台積電', message: '漲幅超過門檻',
        change_pct: 0.0366, severity: 'info' },
      { ts: Date.now() - 1, alert_id: 'anomaly-pct', is_read: false, source: 'watchlist_anomaly',
        type: 'watchlist_anomaly', symbol: '2317.TWSE', name: '鴻海', message: '自選股大跌 -5.65%，現價 200',
        price: 200, change_pct: -0.0565, severity: 'warn' },
    ], total: 2 } as any)
    renderDashboard()

    expect(await screen.findByText('+3.66%')).toBeInTheDocument()
    expect(screen.getByText('-5.65%')).toBeInTheDocument()
    expect(screen.queryByText(/565\./)).not.toBeInTheDocument()
  })

  it('routes any alert symbol to the stock detail page', async () => {
    vi.mocked(api.alertsList).mockResolvedValue({ alerts: [
      { ts: Date.now(), alert_id: 'alert-cn', is_read: false, rule_id: 'rule-cn',
        source: 'price', type: 'price_above', symbol: '600519.SH', name: '貴州茅台',
        message: '價格突破', price: 1500, severity: 'info' },
    ], total: 1 } as any)
    renderDashboard()

    fireEvent.click(await screen.findByTitle('預覽 600519.SH 個股資料'))

    expect(screen.getByTestId('current-path')).toHaveTextContent('/stocks/600519.SH')
  })
})

// DAILY_USE_CORE_UX_FIXES (P1-1) — 「今日市場強弱」不可把 data_quality
// 不完整時的 0/0/0 當成正式市場結果呈現; 完整資料時(即使真的全 0)則照實顯示。
describe('Dashboard — Market data honesty (DAILY_USE_CORE_UX_FIXES P1-1)', () => {
  it('preserves stale daily status when all summaries are requested at the latest stored date', async () => {
    vi.mocked(api.taiwanDataStatus).mockResolvedValueOnce({
      daily_as_of: '2026-09-04', target_latest_trading_date: '2026-09-05', daily_status: 'stale', daily_days_behind: 1,
    } as any)
    vi.mocked(api.taiwanAbnormalDiagnostics).mockResolvedValue(buildDiagnostics([{
      symbol: '2330.TWSE', name: '台積電', signal_count: 1, change_pct: 0.06, signals: [{ type: 'PRICE_MOVE' }],
    }], 'stale', buildMarketIntelligence({ trade_date: '2026-09-04' }), buildIndustryIntelligence([buildIndustry('半導體業', 0.05)])) as any)
    vi.mocked(api.watchlistList).mockResolvedValue({ symbols: [
      { symbol: '2330.TWSE', name: '台積電', added_at: '2026-09-05T09:00:00Z' },
    ] } as any)
    vi.mocked(api.watchlistEnriched).mockResolvedValue(buildWatchlistEnriched([
      { symbol: '2330.TWSE', name: '台積電', close: 900, change_pct: 0.01 },
    ]) as any)
    renderDashboard()

    expect(await screen.findByText(/日行情尚未就緒；目前顯示 2026-09-04 的最近可用資料/)).toBeInTheDocument()
    expect(screen.queryByText('偏強')).not.toBeInTheDocument()
    expect(await screen.findByText('最近交易日類股熱度')).toBeInTheDocument()
    expect(await screen.findByText(/日行情狀態 資料較舊，資料交易日/)).toBeInTheDocument()
    expect(screen.getByText(/異常雷達資料狀態：資料較舊/)).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: /台積電.*單日大漲\/跌/ })).not.toBeInTheDocument()
    expect(await screen.findByText('異常 不可用')).toBeInTheDocument()
  })

  it('A. complete data renders normally, without the incomplete-data notice', async () => {
    vi.mocked(api.taiwanAbnormalDiagnostics).mockResolvedValue(buildDiagnostics([], 'current', buildMarketIntelligence()) as any)
    renderDashboard()

    expect(await screen.findByText('市場概況')).toBeInTheDocument()
    expect(await screen.findByText('600')).toBeInTheDocument()
    expect(screen.queryByText(/今日市場資料尚未完整/)).not.toBeInTheDocument()
  })

  it('B. partial data shows a clear incomplete-data notice', async () => {
    vi.mocked(api.taiwanAbnormalDiagnostics).mockResolvedValue(buildDiagnostics([], 'current', buildMarketIntelligence({
      trade_date: '2026-09-08',
      data_quality: { target_trade_date: '2026-09-09', previous_trade_date: '2026-09-05', overall_status: 'partial', universe_supported_symbols: 2375, daily_snapshot_symbols: 0, missing_symbols_count: 2375 },
    })) as any)
    renderDashboard()

    expect(await screen.findByText(/日行情尚未完整/)).toBeInTheDocument()
    // One source of truth: the target day and the data day, never the data day's previous session.
    expect(screen.getByText(/目標交易日 2026-09-09 尚未取得，以下為 2026-09-08 資料/)).toBeInTheDocument()
    expect(screen.queryByText(/前一交易日/)).not.toBeInTheDocument()
    expect(screen.queryByText(/已知最新資料|最新資料日期|非今日實際行情/)).not.toBeInTheDocument()
  })

  it('C. partial data with all-zero totals still shows the notice, not a bare 0/0/0 result', async () => {
    vi.mocked(api.taiwanAbnormalDiagnostics).mockResolvedValue(buildDiagnostics([], 'current', buildMarketIntelligence({
      market_totals: {
        supported_count: 2375, snapshot_row_count: 0, traded_count: 0,
        advance_count: 0, decline_count: 0, flat_count: 0, uncompared_count: 0,
        upper_limit_count: 0, lower_limit_count: 0, turnover: 0,
      },
      data_quality: { target_trade_date: '2026-09-09', previous_trade_date: '2026-09-03', overall_status: 'partial', universe_supported_symbols: 2375, daily_snapshot_symbols: 0, missing_symbols_count: 2375 },
    })) as any)
    renderDashboard()

    expect(await screen.findByText(/日行情尚未完整/)).toBeInTheDocument()
    // 0/0/0 本身仍可顯示(誠實反映 API 回傳值), 但必須伴隨明確提示, 而非唯一線索
    expect(screen.getAllByText('0').length).toBeGreaterThan(0)
  })

  it('judges market strength from companies, not from the ETFs beside them', async () => {
    const stats = { supported_count: 1000, snapshot_row_count: 950, traded_count: 950, flat_count: 0, uncompared_count: 0, upper_limit_count: 0, lower_limit_count: 0, turnover: 1 }
    vi.mocked(api.taiwanAbnormalDiagnostics).mockResolvedValue(buildDiagnostics([], 'current', buildMarketIntelligence({
      market_totals: { ...stats, advance_count: 500, decline_count: 450 },
      by_instrument: { stock: { ...stats, snapshot_row_count: 700, advance_count: 260, decline_count: 440 }, etf: {} },
    })) as any)
    renderDashboard()
    expect(await screen.findByText('下跌家數較多（260 漲、440 跌），市場廣度偏弱。')).toBeInTheDocument()
    expect(screen.getByText(/只計股票，不含 ETF。/)).toBeInTheDocument()
  })

  it('words market strength by the same rule as the stock picks on this page', async () => {
    // 2026-12-22: 836 / (836 + 918) = 47.7%, which the picks call 中性.
    const stats = { supported_count: 2001, snapshot_row_count: 2001, traded_count: 2001, advance_count: 836, decline_count: 918, flat_count: 190, uncompared_count: 57, upper_limit_count: 49, lower_limit_count: 5, turnover: 1 }
    vi.mocked(api.taiwanAbnormalDiagnostics).mockResolvedValue(buildDiagnostics([], 'current', buildMarketIntelligence({
      market_totals: stats, by_instrument: { stock: stats, etf: {} },
    })) as any)
    renderDashboard()
    expect(await screen.findByText('漲跌家數接近（836 漲、918 跌），市場廣度中性。')).toBeInTheDocument()
    expect(screen.queryByText('偏弱')).not.toBeInTheDocument()
  })

  it('D. strength label (偏強/偏弱/中性) is suppressed while data is incomplete, even if the ratio would otherwise qualify', async () => {
    // advance 600 / (600+300) ≈ 66.7% -> 若資料完整會判為偏強, 但這裡
    // overall_status = partial, 不應顯示任何 deterministic 強弱結論。
    vi.mocked(api.taiwanAbnormalDiagnostics).mockResolvedValue(buildDiagnostics([], 'current', buildMarketIntelligence({
      data_quality: { target_trade_date: '2026-09-09', previous_trade_date: '2026-09-03', overall_status: 'partial', universe_supported_symbols: 2375, daily_snapshot_symbols: 950, missing_symbols_count: 1425 },
    })) as any)
    renderDashboard()

    expect(await screen.findByText(/日行情尚未完整/)).toBeInTheDocument()
    expect(screen.queryByText('偏強')).not.toBeInTheDocument()
    expect(screen.queryByText('偏弱')).not.toBeInTheDocument()
    expect(screen.queryByText('中性')).not.toBeInTheDocument()
  })

  it('labels unavailable indexes clearly and links sectors to the existing filtered screener', async () => {
    vi.mocked(api.taiwanAbnormalDiagnostics).mockResolvedValue(buildDiagnostics([], 'current', buildMarketIntelligence(), buildIndustryIntelligence([buildIndustry('半導體業', 0.05)])) as any)
    renderDashboard()

    expect(await screen.findAllByText('目前無可靠指數資料')).toHaveLength(2)
    expect(screen.getByText(/目前使用最近可用交易日資料（2026-09-05）/)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: '查看半導體業類股股票' })).toHaveAttribute('href', '/taiwan-screener?industry=%E5%8D%8A%E5%B0%8E%E9%AB%94%E6%A5%AD')
  })

  it('uses the latest available daily date for market, sector and anomaly summaries', async () => {
    vi.mocked(api.taiwanDataStatus).mockResolvedValueOnce({ daily_as_of: '2026-09-04', daily_status: 'current' } as any)
    vi.mocked(api.taiwanAbnormalDiagnostics).mockResolvedValue(buildDiagnostics([], 'current', buildMarketIntelligence({ trade_date: '2026-09-04' }), buildIndustryIntelligence([])) as any)
    renderDashboard()

    expect(await screen.findByText(/資料交易日 2026-09-04/)).toBeInTheDocument()
    await waitFor(() => {
      expect(api.taiwanAbnormalDiagnostics).toHaveBeenCalledWith({ date: '2026-09-04', include_context_snapshots: true })
    })
  })

  it('summarizes current daily breadth when only institutional or margin datasets are partial', async () => {
    vi.mocked(api.taiwanAbnormalDiagnostics).mockResolvedValue(buildDiagnostics([], 'current', buildMarketIntelligence({
      data_quality: {
        target_trade_date: '2026-09-05', previous_trade_date: '2026-09-04', overall_status: 'partial',
        daily: { dataset: 'daily', as_of: '2026-09-05', status: 'current', source: 'taiwan_daily_store' },
        indexes: { dataset: 'indexes', as_of: null, status: 'unavailable', source: 'taiwan_index_provider' },
        universe_supported_symbols: 1000, daily_snapshot_symbols: 980, missing_symbols_count: 20,
      },
    })) as any)
    renderDashboard()

    expect(await screen.findByText('偏強')).toBeInTheDocument()
    expect(screen.getByText(/日行情覆蓋 950 \/ 1,000 檔/)).toBeInTheDocument()
    expect(screen.getByText(/另有 20 檔缺少行情/)).toBeInTheDocument()
  })

  it('shows only fresh deterministic anomalies and opens the existing stock detail route', async () => {
    vi.mocked(api.taiwanAbnormalDiagnostics).mockResolvedValue(buildDiagnostics([{
      symbol: '2330.TWSE', name: '台積電', signal_count: 2, change_pct: 0.06,
      signals: [{ type: 'PRICE_MOVE' }, { type: 'VOLUME_SPIKE' }],
    }]) as any)
    renderDashboard()

    fireEvent.click(await screen.findByRole('link', { name: /台積電.*單日大漲\/跌、爆量/ }))
    expect(screen.getByTestId('current-path')).toHaveTextContent('/stocks/2330.TWSE')
  })

  it('does not present stale abnormal data as today anomalies', async () => {
    vi.mocked(api.taiwanAbnormalDiagnostics).mockResolvedValue(buildDiagnostics([{
      symbol: '2330.TWSE', name: '台積電', signal_count: 1, change_pct: 0.06, signals: [{ type: 'PRICE_MOVE' }],
    }], 'stale') as any)
    renderDashboard()

    expect(await screen.findByText(/異常雷達資料狀態：資料較舊/)).toBeInTheDocument()
    expect(screen.queryByText('單日大漲/跌')).not.toBeInTheDocument()
  })

  it('does not claim no anomalies when some diagnostic datasets are unavailable', async () => {
    vi.mocked(api.watchlistList).mockResolvedValue({ symbols: [
      { symbol: '2330.TWSE', name: '台積電', added_at: '2026-09-05T09:00:00Z' },
    ] } as any)
    vi.mocked(api.watchlistEnriched).mockResolvedValue(buildWatchlistEnriched([
      { symbol: '2330.TWSE', name: '台積電', close: 900, change_pct: 0.01 },
    ]) as any)
    const diagnostics = buildDiagnostics([])
    diagnostics.data_quality.overall_status = 'partial'
    diagnostics.data_quality.institutional_status = 'unavailable'
    diagnostics.data_quality.margin_status = 'unavailable'
    vi.mocked(api.taiwanAbnormalDiagnostics).mockResolvedValue(diagnostics as any)
    renderDashboard()

    expect(await screen.findByText('診斷資料不完整，部分異常規則無法判定。')).toBeInTheDocument()
    expect(screen.queryByText('最近交易日沒有觸發異常規則。')).not.toBeInTheDocument()
    expect(screen.getByText('異常 資料不完整')).toBeInTheDocument()
    expect(screen.queryByText(/異常 \d+ 檔/)).not.toBeInTheDocument()
  })
})

describe('Dashboard — Beginner Stock Picker', () => {
  it('puts today picks first with at most ten cards', async () => {
    const { beginnerSelection } = await import('@/test/beginnerFixtures')
    vi.mocked(api.beginnerSelection).mockResolvedValue(beginnerSelection(12))
    renderDashboard()
    expect(await screen.findByText('今天市場怎麼看？')).toBeInTheDocument()
    const section = screen.getByRole('region', { name: '今日選股' })
    expect(within(section).getAllByRole('article')).toHaveLength(10)
    expect(within(section).getByRole('link', { name: '查看全部' })).toHaveAttribute('href', '/picks')
  })
})
