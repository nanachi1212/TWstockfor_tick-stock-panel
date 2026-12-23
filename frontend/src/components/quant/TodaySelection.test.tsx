import { afterEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { api } from '@/lib/api'
import { TodaySelection } from './TodaySelection'

vi.mock('@/lib/api', () => ({ api: {
  taiwanQuantLiveModels: vi.fn(), taiwanQuantLiveRuns: vi.fn(), taiwanQuantLiveRun: vi.fn(),
  taiwanQuotes: vi.fn(), watchlistList: vi.fn(), watchlistAdd: vi.fn(),
} }))

const signals = Array.from({ length: 12 }, (_, index) => ({
  symbol: `${2330 + index}.TWSE`, score: 0.9 - index / 100, rank: index + 1,
  selected: true, reference_close: 100 + index,
  feature_percentiles: { momentum_5d: 0.9, momentum_20d: 0.8, momentum_60d: 0.7 },
}))

function setup() {
  vi.mocked(api.taiwanQuantLiveModels).mockResolvedValue({ configured_model: { model_key: 'live-model', top_n: 10 }, latest_operation: { status: 'noop', session: '2026-09-23' }, expected_session: '2026-09-23', current_run_valid: true, current_run_audit_status: 'ok', current_run_reason: 'current' } as any)
  vi.mocked(api.taiwanQuantLiveRuns).mockResolvedValue({ runs: [{ model_key: 'live-model', session: '2026-09-23', snapshot_hash: 'abc', frozen_at: '2026-09-23T16:00:00+08:00', signal_count: 12 }] } as any)
  vi.mocked(api.taiwanQuantLiveRun).mockResolvedValue({
    model_key: 'live-model', session: '2026-09-23', snapshot_hash: 'abc', frozen_at: '2026-09-23T16:00:00+08:00',
    audit_status: 'ok',
    snapshot: { signal_session: '2026-09-23', usage_scope: 'experimental_live', validation_state: 'unvalidated', model: { model_key: 'live-model', top_n: 10, validation_state: 'unvalidated' }, signals, features: signals.map(signal => ({ symbol: signal.symbol, momentum_5d: 0.1, momentum_20d: 0.2, momentum_60d: 0.3, volatility_20d: 0.02, adv20_twd: 20_000_000, relative_volume: 1.4 })) },
  } as any)
  vi.mocked(api.taiwanQuotes).mockResolvedValue({ quotes: [{ symbol: signals[0].symbol, name: '台積電', last_price: 105, change_pct: 2.5 } as any], count: 1 })
  vi.mocked(api.watchlistList).mockResolvedValue({ symbols: [] } as any)
  vi.mocked(api.watchlistAdd).mockResolvedValue({ ok: true } as any)
}

function Location() {
  const location = useLocation()
  return <><span data-testid="location">{location.pathname}</span><span data-testid="location-state">{JSON.stringify(location.state)}</span></>
}

function renderSelection(initialPath = '/') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[initialPath]}><Routes>
    <Route path="/" element={<><TodaySelection /><Location /></>} />
    <Route path="/stocks/:symbol" element={<><TodaySelection symbol="2330.TWSE" /><Location /></>} />
  </Routes></MemoryRouter></QueryClientProvider>)
}

afterEach(() => { vi.clearAllMocks() })

describe('TodaySelection', () => {
  it('uses the frozen live Top 10, preserves score and explains its factor percentiles', async () => {
    setup()
    renderSelection()
    expect(await screen.findByText('台積電')).toBeInTheDocument()
    expect(screen.getAllByText('105.00')).toHaveLength(2)
    expect(screen.getByText('90.0%')).toBeInTheDocument()
    expect(screen.getByText('2.50%')).toBeInTheDocument()
    expect(screen.queryByText('250.00%')).not.toBeInTheDocument()
    expect(screen.getAllByText('短期動能排名前段、中期動能排名前段、長期動能排名前段').length).toBeGreaterThan(0)
    expect(screen.getAllByRole('row')).toHaveLength(11)
    expect(screen.getAllByRole('link', { name: 'AI 分析' })[0]).toHaveAttribute('href', '/stocks/2330.TWSE')
    expect(api.taiwanQuantEvaluation).toBeUndefined()
    expect(screen.queryByText(/歷史測試/)).not.toBeInTheDocument()
  })

  it('names the factors and history of the model that built the snapshot', async () => {
    setup()
    const run = await vi.mocked(api.taiwanQuantLiveRun).getMockImplementation()!('live-model', '2026-09-23') as any
    vi.mocked(api.taiwanQuantLiveRun).mockResolvedValue({ ...run, snapshot: {
      ...run.snapshot, model: { ...run.snapshot.model, model_id: 'tw-eod-trend-revenue' },
      signals: [{ ...signals[0], feature_percentiles: {
        high_proximity_240d: 0.95, risk_adjusted_momentum_120d: 0.9, low_volatility_60d: 0.4, revenue_high_12m: 0.88, revenue_acceleration: 0.72,
      } }],
      features: [{ symbol: signals[0].symbol, low_volatility_60d: -0.0123, adv20_twd: 45_000_000 }],
    } })
    renderSelection()
    expect(await screen.findByText('股價接近一年高點、半年漲勢穩定、月營收接近一年新高、營收成長加速')).toBeInTheDocument()
    expect(screen.getByText(/接近高點 95\.0%、.*營收加速 72\.0%/)).toBeInTheDocument()
    expect(screen.getByText('60D 波動 1.2%、20D 日均成交額 45 百萬')).toBeInTheDocument()
    expect(screen.getByText(/52% 賺錢.*41% 賺錢/)).toBeInTheDocument()
    expect(screen.queryByText(/44% 賺錢/)).not.toBeInTheDocument()
  })

  it('navigates to detail and shows the same live score and factor breakdown there', async () => {
    setup()
    renderSelection()
    fireEvent.click(await screen.findByRole('link', { name: /台積電/ }))
    await waitFor(() => expect(screen.getByTestId('location')).toHaveTextContent('/stocks/2330.TWSE'))
    expect(await screen.findByRole('region', { name: 'Live Quant 摘要' })).toHaveTextContent('排名 #1')
    expect(screen.getByText(/分數 90.0%/)).toBeInTheDocument()
    expect(api.taiwanQuantLiveRun).toHaveBeenCalledTimes(1)
  })

  it('starts AI Research only through the visible Top 10 AI 分析 action', async () => {
    setup()
    renderSelection()
    fireEvent.click((await screen.findAllByRole('link', { name: 'AI 分析' }))[0])
    await waitFor(() => expect(screen.getByTestId('location')).toHaveTextContent('/stocks/2330.TWSE'))
    expect(screen.getByTestId('location-state')).toHaveTextContent('"aiResearchRequested":true')
  })

  it('does not poll market quotes from stock-detail mode', async () => {
    setup()
    renderSelection('/stocks/2330.TWSE')
    expect(await screen.findByRole('region', { name: 'Live Quant 摘要' })).toHaveTextContent('排名 #1')
    expect(api.taiwanQuotes).not.toHaveBeenCalled()
  })

  it('uses the frozen full-universe ranking when the symbol is outside Top-N', async () => {
    setup()
    vi.mocked(api.taiwanQuantLiveRun).mockResolvedValue({
      model_key: 'live-model', session: '2026-09-23', snapshot_hash: 'abc', frozen_at: '2026-09-23T16:00:00+08:00',
      audit_status: 'ok',
      snapshot: {
        signal_session: '2026-09-23', usage_scope: 'experimental_live', validation_state: 'unvalidated',
        model: { model_key: 'live-model', top_n: 10, validation_state: 'unvalidated' },
        signals: signals.filter(item => item.symbol !== '2330.TWSE'),
        ranking: [{ symbol: '2330.TWSE', score: 0.42, rank: 87, selected: false, momentum_20d: -0.03, feature_percentiles: { momentum_5d: 0.4, momentum_20d: 0.3, momentum_60d: 0.5 } }],
        features: [{ symbol: '2330.TWSE', volatility_20d: 0.02, adv20_twd: 20_000_000, relative_volume: 1.4 }],
      },
    } as any)

    renderSelection('/stocks/2330.TWSE')

    const summary = await screen.findByRole('region', { name: 'Live Quant 摘要' })
    expect(summary).toHaveTextContent('全市場排名，未入選 Top-N')
    expect(summary).toHaveTextContent('排名 #87')
    expect(summary).toHaveTextContent('分數 42.0%')
  })

  it('adds a ranked symbol through the existing watchlist API', async () => {
    setup()
    renderSelection()
    fireEvent.click(await screen.findByRole('button', { name: '將 2330.TWSE 加入自選' }))
    await waitFor(() => expect(api.watchlistAdd).toHaveBeenCalledWith('2330.TWSE'))
  })

  it('keeps the ranking visible and explains partial quote availability', async () => {
    setup()
    vi.mocked(api.taiwanQuotes).mockResolvedValue({ quotes: [], count: 0 })
    renderSelection()
    expect(await screen.findByText('部分標的報價不可用，對應列以凍結排名參考收盤價顯示。')).toBeInTheDocument()
    expect(screen.getByText('100.00')).toBeInTheDocument()
  })

  it('labels a null-priced quote as the frozen ranking reference close', async () => {
    setup()
    vi.mocked(api.taiwanQuotes).mockResolvedValue({ quotes: [{ symbol: signals[0].symbol, last_price: null, change_pct: null, trade_date: '2026-09-24', source_meta: { is_stale: false, is_realtime: true } } as any], count: 1 })
    renderSelection()
    expect(await screen.findByText('無有效報價，顯示排名參考收盤 2026-09-24')).toBeInTheDocument()
    expect(screen.getByText('100.00')).toBeInTheDocument()
    expect(screen.queryByText(/即時行情 2026-09-24/)).not.toBeInTheDocument()
  })

  it('shows a clear empty state when no live run exists', async () => {
    setup()
    vi.mocked(api.taiwanQuantLiveRuns).mockResolvedValue({ runs: [] })
    renderSelection()
    expect(await screen.findByText('目前尚無已完成的 live 排名；資料不足或非交易日不會以歷史 OOS 代替。')).toBeInTheDocument()
  })

  it('renders frozen candidate identity and deterministic reason separately from the quote', async () => {
    setup()
    vi.mocked(api.taiwanQuantLiveModels).mockResolvedValue({
      configured_model: { model_key: 'live-model', top_n: 10 }, expected_session: '2026-09-23',
      current_run_valid: true, current_run_audit_status: 'ok', recommendation_status: 'formal_available',
      recommendation_reason: 'current', current_run_reason: 'current',
    } as any)
    vi.mocked(api.taiwanQuantLiveRun).mockResolvedValue({
      model_key: 'live-model', session: '2026-09-23', snapshot_hash: 'abc', frozen_at: '2026-09-23T16:30:00+08:00', audit_status: 'ok',
      recommendation_status: 'formal_available', snapshot: {
        signal_session: '2026-09-23', usage_scope: 'experimental_live', validation_state: 'unvalidated',
        model: { model_key: 'live-model', top_n: 10, validation_state: 'unvalidated' },
        signals: [{ ...signals[0], name: '台積電', reason_codes: ['ranked_top_10'], reason_summary: '進入既有 Top 10。' }],
        features: [{ symbol: signals[0].symbol, momentum_5d: 0.1, momentum_20d: 0.2, momentum_60d: 0.3, volatility_20d: 0.02, adv20_twd: 20_000_000, relative_volume: 1.4 }],
      },
    } as any)
    renderSelection()
    expect(await screen.findByText('進入既有 Top 10。')).toBeInTheDocument()
    expect(screen.getByText(/快照 100\.00/)).toBeInTheDocument()
    await waitFor(() => expect(screen.getAllByRole('row')[1]).toHaveTextContent('105.00'))
  })

  it('separates a valid zero-candidate run from unavailable readiness', async () => {
    setup()
    vi.mocked(api.taiwanQuantLiveModels).mockResolvedValue({
      configured_model: { model_key: 'live-model', top_n: 10 }, expected_session: '2026-09-23',
      current_run_valid: true, current_run_audit_status: 'ok', recommendation_status: 'available_zero_candidates',
      recommendation_reason: 'current', current_run_reason: 'current',
    } as any)
    vi.mocked(api.taiwanQuantLiveRuns).mockResolvedValue({ runs: [{ model_key: 'live-model', session: '2026-09-23', snapshot_hash: 'abc', frozen_at: '2026-09-23T16:30:00+08:00', signal_count: 0, recommendation_status: 'available_zero_candidates' }] } as any)
    vi.mocked(api.taiwanQuantLiveRun).mockResolvedValue({
      model_key: 'live-model', session: '2026-09-23', snapshot_hash: 'abc', frozen_at: '2026-09-23T16:30:00+08:00', audit_status: 'ok', recommendation_status: 'available_zero_candidates',
      snapshot: { signal_session: '2026-09-23', usage_scope: 'experimental_live', validation_state: 'unvalidated', model: { model_key: 'live-model', top_n: 10, validation_state: 'unvalidated' }, signals: [], features: [] },
    } as any)
    renderSelection()
    expect(await screen.findByText(/已完成 live 排名，但沒有符合/)).toBeInTheDocument()

    vi.mocked(api.taiwanQuantLiveModels).mockResolvedValue({
      configured_model: { model_key: 'live-model', top_n: 10 }, expected_session: '2026-09-23',
      current_run_valid: false, current_run_audit_status: null, recommendation_status: 'unavailable', recommendation_reason: 'daily_refresh_not_ready', current_run_reason: 'daily_refresh_not_ready',
      live_readiness: { status: 'unavailable', source: 'current_live_gate', reasons: ['daily_refresh_not_ready'] },
    } as any)
    vi.mocked(api.taiwanQuantLiveRuns).mockResolvedValue({ runs: [] } as any)
    renderSelection()
    expect(await screen.findByText(/目前尚無正式推薦/)).toBeInTheDocument()
  })

  it('fails closed when the latest run is older than the expected trading session', async () => {
    setup()
    vi.mocked(api.taiwanQuantLiveModels).mockResolvedValue({ configured_model: { model_key: 'live-model', top_n: 10 }, latest_operation: { status: 'blocked', session: '2026-09-23' }, expected_session: '2026-09-24', current_run_valid: false, current_run_audit_status: null, current_run_reason: 'live_run_missing' } as any)
    renderSelection()
    expect(await screen.findByText(/沒有符合預期交易日且通過稽核/)).toBeInTheDocument()
    expect(screen.queryByText('台積電')).not.toBeInTheDocument()
    expect(api.taiwanQuantLiveRun).not.toHaveBeenCalled()
  })

  it('hides a run whose detailed ledger audit reports a conflict', async () => {
    setup()
    vi.mocked(api.taiwanQuantLiveRun).mockResolvedValue({
      model_key: 'live-model', session: '2026-09-23', audit_status: 'conflict', snapshot_hash: 'abc', frozen_at: '2026-09-23T16:00:00+08:00',
      snapshot: { signal_session: '2026-09-23', usage_scope: 'experimental_live', validation_state: 'unvalidated', model: { model_key: 'live-model', top_n: 10, validation_state: 'unvalidated' }, signals, features: [] },
    } as any)
    renderSelection()
    expect(await screen.findByText(/快照未通過稽核檢查/)).toBeInTheDocument()
    expect(screen.queryByText('台積電')).not.toBeInTheDocument()
  })

  it('shows a retryable API error instead of hiding the dashboard', async () => {
    setup()
    vi.mocked(api.taiwanQuantLiveModels).mockRejectedValue(new Error('offline'))
    renderSelection()
    expect(await screen.findByRole('alert')).toHaveTextContent('Live Quant 或行情資料目前無法完整讀取')
    expect(screen.getByRole('button', { name: '重試' })).toBeInTheDocument()
  })
})
