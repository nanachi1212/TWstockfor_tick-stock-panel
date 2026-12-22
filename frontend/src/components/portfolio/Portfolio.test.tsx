import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { api } from '@/lib/api'
import { storage } from '@/lib/storage'
import { PortfolioPanel } from './Portfolio'

vi.mock('@/lib/api', () => ({ api: { taiwanQuotes: vi.fn(), taiwanPortfolioShareChanges: vi.fn(), taiwanTransactionTax: vi.fn(), taiwanPortfolioInstrument: vi.fn(), taiwanSearch: vi.fn(), watchlistList: vi.fn(), watchlistBatchAdd: vi.fn(), portfolioImportFiles: vi.fn(), alertsList: vi.fn(), portfolioAutoSyncSet: vi.fn(), portfolioAutoSyncGet: vi.fn(), portfolioImportRead: vi.fn() } }))
vi.mock('@/components/quant/TodaySelection', () => ({ useTodayQuantSelection: () => ({ signals: [], loading: false, error: false, validRun: null }) }))

function renderPortfolio(props: Parameters<typeof PortfolioPanel>[0] = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return { ...render(<QueryClientProvider client={client}><MemoryRouter><PortfolioPanel {...props} /></MemoryRouter></QueryClientProvider>), client }
}

async function fillTrade({ shares, price }: { shares: string; price: string }) {
  fireEvent.change(screen.getByLabelText('股票代碼'), { target: { value: '2330.TWSE' } })
  const nameInput = screen.queryByLabelText('股票名稱（選填）')
  if (nameInput) fireEvent.change(nameInput, { target: { value: '台積電' } })
  fireEvent.change(screen.getByLabelText('股數'), { target: { value: shares } })
  fireEvent.change(screen.getByLabelText('成交價'), { target: { value: price } })
  fireEvent.change(screen.getByLabelText('日期'), { target: { value: '2026-09-24' } })
  fireEvent.change(screen.getByLabelText('成交時間（台北）'), { target: { value: '10:00' } })
  await waitFor(() => expect(screen.getByRole('button', { name: '儲存成交' })).toBeEnabled())
  fireEvent.click(screen.getByRole('button', { name: '儲存成交' }))
}

beforeEach(() => {
  vi.mocked(api.taiwanQuotes).mockResolvedValue({ quotes: [], count: 0 })
  vi.mocked(api.taiwanPortfolioShareChanges).mockResolvedValue({ status: 'verified', covered_from: '2015-01-05', as_of: '2099-12-31', events: [] })
  vi.mocked(api.taiwanSearch).mockResolvedValue({ count: 1, results: [{ code: '2330', symbol: '2330.TWSE', name: '台積電', exchange: 'TWSE', instrument_type: 'stock', is_supported: true }] })
  vi.mocked(api.watchlistBatchAdd).mockResolvedValue({ symbols: [], added: 1 })
  vi.mocked(api.portfolioAutoSyncGet).mockResolvedValue({ path: null, name: null, modified: null })
  vi.mocked(api.watchlistList).mockResolvedValue({ symbols: [] } as any)
  vi.mocked(api.alertsList).mockResolvedValue({ alerts: [] } as any)
  Object.defineProperty(navigator, 'locks', {
    configurable: true,
    value: { request: async (_name: string, callback: (lock: Lock) => unknown) => callback({} as Lock) },
  })
  vi.mocked(api.taiwanPortfolioInstrument).mockResolvedValue({
    symbol: '2330.TWSE', instrument_type: 'stock', tax_class: 'ordinary_stock',
    trading_day_status: 'verified', is_supported: true,
  } as any)
})

afterEach(() => {
  localStorage.removeItem('portfolio_transactions')
  localStorage.removeItem('portfolio_import_previous')
  localStorage.removeItem('tf-portfolio-sync-mtime')
  Reflect.deleteProperty(navigator, 'locks')
  vi.clearAllMocks()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('Portfolio UI', () => {
  it('retries only the sync setting after an appended cloud import has committed', async () => {
    const file = { path: 'mock/holdings.csv', name: 'holdings.csv', folder: 'mock', modified: 123 }
    vi.mocked(api.portfolioImportFiles).mockResolvedValue({ roots: ['mock'], files: [file] })
    vi.mocked(api.portfolioImportRead).mockResolvedValue({ text: '代號,股數,均價,日期\n2330,10,100,2026-09-24' })
    vi.mocked(api.watchlistBatchAdd).mockResolvedValue({} as any)
    vi.mocked(api.portfolioAutoSyncSet).mockRejectedValueOnce(new Error('設定連線失敗')).mockResolvedValue(file)
    renderPortfolio({ openImportWhenEmpty: true })
    const dialog = within(await screen.findByRole('dialog', { name: '匯入持股' }))
    fireEvent.click(dialog.getByRole('tab', { name: 'OneDrive' }))
    fireEvent.click(await dialog.findByRole('button', { name: /holdings.csv/ }))
    fireEvent.click(await dialog.findByRole('button', { name: '匯入 1 檔持股' }))
    expect(await dialog.findByRole('alert')).toHaveTextContent('持股已匯入')
    expect(dialog.queryByRole('button', { name: '匯入 1 檔持股' })).not.toBeInTheDocument()
    fireEvent.click(dialog.getByRole('button', { name: '重試同步設定' }))
    await waitFor(() => expect(screen.queryByRole('dialog', { name: '匯入持股' })).not.toBeInTheDocument())
    expect(api.portfolioAutoSyncSet).toHaveBeenCalledTimes(2)
    expect(api.taiwanSearch).toHaveBeenCalledTimes(1)
    expect(storage.portfolioTransactions.get([])).toEqual([expect.objectContaining({ shares: 10 })])
  })

  it('applies the newest sync version when a previous read is still pending', async () => {
    const file = { path: 'holdings.csv', name: 'holdings.csv', modified: 100 }
    vi.mocked(api.portfolioAutoSyncGet).mockResolvedValue(file)
    const row = (shares: number) => `代號,股數,均價,日期\n2330,${shares},100,2026-09-24`
    let finish!: (result: { text: string; modified: number }) => void
    vi.mocked(api.portfolioImportRead)
      .mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
      .mockResolvedValue({ text: row(20), modified: 200 })
    vi.mocked(api.watchlistBatchAdd).mockResolvedValue({} as any)
    const { client } = renderPortfolio()
    await waitFor(() => expect(api.portfolioImportRead).toHaveBeenCalledTimes(1))
    act(() => { client.setQueryData(['portfolioAutoSync'], { ...file, modified: 200 }) })
    await waitFor(() => expect(api.portfolioImportRead).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(localStorage.getItem('tf-portfolio-sync-mtime')).toBe(JSON.stringify([file.path, 200])))
    await act(async () => { finish({ text: row(10), modified: 100 }) })
    expect(storage.portfolioTransactions.get([])).toEqual([expect.objectContaining({ shares: 20 })])
    expect(storage.portfolioImportPrevious.get(null)).toEqual([])
  })

  it('keeps a pasted snapshot when an earlier file read finishes late', async () => {
    const file = { path: 'mock/holdings.csv', name: 'holdings.csv', folder: 'mock', modified: 123 }
    vi.mocked(api.portfolioImportFiles).mockResolvedValue({ roots: ['mock'], files: [file] })
    let finish!: (value: Awaited<ReturnType<typeof api.portfolioImportRead>>) => void
    vi.mocked(api.portfolioImportRead).mockReturnValue(new Promise(resolve => { finish = resolve }))
    renderPortfolio({ openImportWhenEmpty: true })
    const dialog = within(await screen.findByRole('dialog', { name: '匯入持股' }))
    fireEvent.click(dialog.getByRole('tab', { name: 'OneDrive' }))
    fireEvent.click(await dialog.findByRole('button', { name: /holdings.csv/ }))
    const textarea = dialog.getByRole('textbox')
    const pasted = '代號,股數,均價\n2330,20,100'
    fireEvent.change(textarea, { target: { value: pasted } })
    await act(async () => { finish({ text: '代號,股數,均價\n2330,0,0', modified: 123 }) })
    expect(textarea).toHaveValue(pasted)
    expect(dialog.queryByRole('checkbox', { name: /自動同步/ })).not.toBeInTheDocument()
    expect(dialog.getByRole('button', { name: '匯入 1 檔持股' })).toBeEnabled()
  })

  it('syncs the newer file when it changes after the import preview', async () => {
    const file = { path: 'mock/holdings.csv', name: 'holdings.csv', folder: 'mock', modified: 123 }
    const newer = { ...file, modified: 456 }
    const snapshot = (shares: number, modified: number) => ({
      text: `代號,股數,均價,日期\n2330,${shares},100,2026-09-24`, modified,
    })
    vi.mocked(api.portfolioImportFiles).mockResolvedValue({ roots: ['mock'], files: [file] })
    vi.mocked(api.portfolioImportRead).mockResolvedValueOnce(snapshot(10, 123)).mockResolvedValue(snapshot(20, 456))
    vi.mocked(api.watchlistBatchAdd).mockResolvedValue({} as any)
    vi.mocked(api.portfolioAutoSyncSet).mockImplementation(async () => {
      vi.mocked(api.portfolioAutoSyncGet).mockResolvedValue(newer)
      return newer
    })
    renderPortfolio({ openImportWhenEmpty: true })
    const dialog = within(await screen.findByRole('dialog', { name: '匯入持股' }))
    fireEvent.click(dialog.getByRole('tab', { name: 'OneDrive' }))
    fireEvent.click(await dialog.findByRole('button', { name: /holdings.csv/ }))
    fireEvent.click(await dialog.findByRole('button', { name: '匯入 1 檔持股' }))
    await waitFor(() => expect(storage.portfolioTransactions.get([])).toEqual([expect.objectContaining({ shares: 20 })]))
    expect(localStorage.getItem('tf-portfolio-sync-mtime')).toBe(JSON.stringify([file.path, 456]))
  })

  it.each([
    ['6488.TWSE', 'wrong market', false],
    ['6488', 'ambiguous', false],
    ['6488.TPEX', 'unsupported', false],
    ['6488.TPEX', 'unsupported', true],
    ['6488.TWO', 'supported', false],
  ] as const)('validates the import identity before writing %s (%s, zero=%s)', async (input, kind, zero) => {
    const hit = { code: '6488', symbol: '6488.TPEX', name: 'fixture', exchange: 'TPEX',
      instrument_type: kind === 'unsupported' ? 'unsupported' : 'stock', is_supported: kind !== 'unsupported' }
    const results = kind === 'ambiguous' ? [hit, { ...hit, symbol: '6488.TWSE', exchange: 'TWSE' }] : [hit]
    vi.mocked(api.taiwanSearch).mockResolvedValue({ results, count: results.length })
    const before = [{ id: 'keep', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-24', createdAt: '2026-09-24T00:00:00.000Z' }]
    storage.portfolioTransactions.set(before)
    renderPortfolio()
    fireEvent.click(await screen.findByRole('button', { name: '匯入持股' }))
    const dialog = await screen.findByRole('dialog', { name: '匯入持股' })
    const csv = [input, 'fixture', zero ? 0 : 10, 20, 200, '2025-01-06'].join(',')
    fireEvent.change(within(dialog).getByLabelText('或直接貼上持股表格'), { target: { value: csv } })
    if (zero) fireEvent.click(within(dialog).getByRole('checkbox', { name: /匯入前清空/ }))
    fireEvent.click(within(dialog).getByRole('button', { name: zero ? '以零持股快照取代帳本' : '匯入 1 檔持股' }))
    if (kind === 'supported') {
      await waitFor(() => expect(api.watchlistBatchAdd).toHaveBeenCalledWith(['6488.TPEX']))
      expect(storage.portfolioTransactions.get([])).toContainEqual(expect.objectContaining({ symbol: '6488.TPEX' }))
    } else {
      expect(await within(dialog).findByRole('alert')).toHaveTextContent(kind === 'ambiguous' ? '有多個市場' : '找不到代號')
      expect(storage.portfolioTransactions.get([])).toEqual(before)
      expect(api.watchlistBatchAdd).not.toHaveBeenCalled()
    }
  })

  it.each(['', '代號,名稱,股數,均價', '代號,名稱,股數,均價\n2330,台積電,0,0\n2317,鴻海,N/A,100'])('does not clear the ledger or advance the sync marker for incomplete input %s', async text => {
    const before = [{ id: 'old', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-24', createdAt: '2026-09-24T00:00:00.000Z' }]
    storage.portfolioTransactions.set(before)
    vi.mocked(api.portfolioAutoSyncGet).mockResolvedValue({ path: 'holdings.csv', name: 'holdings.csv', modified: 123 })
    vi.mocked(api.portfolioImportRead).mockResolvedValue({ text } as any)
    renderPortfolio()
    expect(await screen.findByText(/自動同步持股失敗/)).toBeInTheDocument()
    expect(storage.portfolioTransactions.get([])).toEqual(before)
    expect(localStorage.getItem('tf-portfolio-sync-mtime')).toBeNull()
  })

  it.each([0, 10])('preserves the ledger on import of an unsupported warrant with %i shares', async shares => {
    const before = [{ id: 'old', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-24', createdAt: '2026-09-24T00:00:00.000Z' }]
    storage.portfolioTransactions.set(before)
    vi.mocked(api.taiwanSearch).mockResolvedValue({ results: [{
      symbol: '012345.TWSE', code: '012345', name: '測試權證', is_supported: false, instrument_type: 'warrant',
    }], count: 1 } as any)
    vi.mocked(api.portfolioAutoSyncGet).mockResolvedValue({ path: 'warrant.csv', name: 'warrant.csv', modified: 123 })
    vi.mocked(api.portfolioImportRead).mockResolvedValue({ text: `代號,股數,均價,日期\n012345,${shares},100,2026-09-24` })
    renderPortfolio()
    expect(await screen.findByText(/自動同步持股失敗.*012345/)).toBeInTheDocument()
    expect(storage.portfolioTransactions.get([])).toEqual(before)
    expect(storage.portfolioImportPrevious.get(null)).toBeNull()
    expect(localStorage.getItem('tf-portfolio-sync-mtime')).toBeNull()
  })

  it('auto-syncs a verified zero snapshot once and retains the previous ledger', async () => {
    const before = [{ id: 'old', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-24', createdAt: '2026-09-24T00:00:00.000Z' }]
    storage.portfolioTransactions.set(before)
    vi.mocked(api.portfolioAutoSyncGet).mockResolvedValue({ path: 'holdings.csv', name: 'holdings.csv', modified: 123 })
    vi.mocked(api.portfolioImportRead).mockResolvedValue({ text: '代號,名稱,股數,均價\n2330,台積電,0,0' } as any)
    const first = renderPortfolio()
    expect(await screen.findByText(/已從 holdings.csv 自動同步持股/)).toBeInTheDocument()
    expect(storage.portfolioTransactions.get([])).toEqual([])
    expect(storage.portfolioImportPrevious.get(null)).toEqual(before)
    first.unmount()
    renderPortfolio()
    await screen.findByText(/持股自動同步/)
    expect(api.portfolioImportRead).toHaveBeenCalledTimes(1)
    expect(storage.portfolioImportPrevious.get(null)).toEqual(before)
  })

  it('does not overwrite a newer import when an older sync request finishes late', async () => {
    const current = [{ id: 'newer', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-24', createdAt: '2026-09-24T00:00:00.000Z' }]
    storage.portfolioTransactions.set(current)
    vi.mocked(api.portfolioAutoSyncGet).mockResolvedValue({ path: 'old.csv', name: 'old.csv', modified: 123 })
    let finish!: (value: Awaited<ReturnType<typeof api.portfolioImportRead>>) => void
    vi.mocked(api.portfolioImportRead).mockReturnValue(new Promise(resolve => { finish = resolve }))
    renderPortfolio()
    await waitFor(() => expect(api.portfolioImportRead).toHaveBeenCalled())
    localStorage.setItem('tf-portfolio-sync-mtime', JSON.stringify(['new.csv', 456]))
    await act(async () => { finish({ text: '代號,名稱,股數,均價\n2330,台積電,0,0' } as any) })
    expect(storage.portfolioTransactions.get([])).toEqual(current)
    expect(storage.portfolioImportPrevious.get(null)).toBeNull()
  })
  it('imports an explicit zero snapshot and restores the prior ledger', async () => {
    const before = [{ id: 'old', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-24', createdAt: '2026-09-24T00:00:00.000Z' }]
    storage.portfolioTransactions.set(before)
    vi.mocked(api.taiwanQuotes).mockResolvedValue({ quotes: [], count: 0 })
    vi.mocked(api.portfolioAutoSyncGet).mockResolvedValue({ path: null, name: null, modified: null })
    vi.mocked(api.portfolioAutoSyncSet).mockResolvedValue({ path: null, name: null, modified: null })
    renderPortfolio({ openImportWhenEmpty: true })
    fireEvent.click(await screen.findByRole('button', { name: '匯入持股' }))  // has a ledger: opened from ⋯
    const dialog = await screen.findByRole('dialog', { name: '匯入持股' })
    fireEvent.change(within(dialog).getByLabelText('或直接貼上持股表格'), { target: { value: '代號,名稱,股數,均價\n2330,台積電,0,0' } })
    fireEvent.click(within(dialog).getByRole('checkbox', { name: /匯入前清空/ }))
    fireEvent.click(within(dialog).getByRole('button', { name: '以零持股快照取代帳本' }))
    await waitFor(() => expect(storage.portfolioTransactions.get([])).toEqual([]))
    expect(storage.portfolioImportPrevious.get(null)).toEqual(before)
    fireEvent.click(screen.getByRole('button', { name: /回復上次取代前帳本/ }))
    await waitFor(() => expect(storage.portfolioTransactions.get([])).toEqual(before))
    expect(api.portfolioAutoSyncSet).toHaveBeenCalledWith(null)
    expect(localStorage.getItem('tf-portfolio-sync-mtime')).toBe('paused')
  })

  it('keeps the ledger when the pre-import backup cannot be saved', async () => {
    const before = [{ id: 'old', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-24', createdAt: '2026-09-24T00:00:00.000Z' }]
    storage.portfolioTransactions.set(before)
    vi.spyOn(storage.portfolioImportPrevious, 'set').mockImplementation(() => { throw new Error('儲存空間不足') })
    renderPortfolio({ openImportWhenEmpty: true })
    fireEvent.click(await screen.findByRole('button', { name: '匯入持股' }))  // has a ledger: opened from ⋯
    const dialog = await screen.findByRole('dialog', { name: '匯入持股' })
    fireEvent.change(within(dialog).getByLabelText('或直接貼上持股表格'), { target: { value: '代號,名稱,股數,均價\n2330,台積電,0,0' } })
    fireEvent.click(within(dialog).getByRole('checkbox', { name: /匯入前清空/ }))
    fireEvent.click(within(dialog).getByRole('button', { name: '以零持股快照取代帳本' }))
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('儲存空間不足')
    expect(storage.portfolioTransactions.get([])).toEqual(before)
  })

  it('preserves both ledger versions if restoring the previous one fails', async () => {
    const previous = [{ id: 'old', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-24', createdAt: '2026-09-24T00:00:00.000Z' }]
    storage.portfolioTransactions.set([])
    storage.portfolioImportPrevious.set(previous)
    vi.mocked(api.portfolioAutoSyncSet).mockResolvedValue({ path: null, name: null, modified: null })
    vi.spyOn(storage.portfolioTransactions, 'set').mockImplementationOnce(() => { throw new Error('回復寫入失敗') })
    renderPortfolio()
    fireEvent.click(screen.getByRole('button', { name: /回復上次取代前帳本/ }))
    expect(await screen.findByRole('status')).toHaveTextContent('回復寫入失敗')
    expect(storage.portfolioTransactions.get([])).toEqual([])
    expect(storage.portfolioImportPrevious.get(null)).toEqual(previous)
  })

  it('shows same-date allocation weights and clears them when allocation is incomplete', async () => {
    storage.portfolioTransactions.set([{
      id: 'weight', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-24', createdAt: '2026-09-24T00:00:00.000Z',
    }])
    vi.mocked(api.taiwanQuotes).mockResolvedValue({ quotes: [], count: 0 })
    const allocation = {
      status: 'available' as const, as_of: '2026-10-14', total_market_value: 1000,
      positions: [{ symbol: '2330.TWSE', market_value: 600, weight: 0.6 }],
      sectors: [], concentration: null, unpriced_symbols: [], stale_symbols: [],
    }
    const first = renderPortfolio({ allocation })
    expect(await screen.findByRole('columnheader', { name: '收盤權重' })).toBeInTheDocument()
    expect(await screen.findByRole('cell', { name: '60.0%' })).toBeInTheDocument()
    first.unmount()
    renderPortfolio({ allocation: { ...allocation, status: 'partial', positions: [] } })
    expect(screen.queryByRole('cell', { name: '60.0%' })).not.toBeInTheDocument()
  })

  it('hides the closing-weight column when allocation weights are unavailable', async () => {
    storage.portfolioTransactions.set([{
      id: 'home', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-24', createdAt: '2026-09-24T00:00:00.000Z',
    }])
    vi.mocked(api.taiwanQuotes).mockResolvedValue({ quotes: [], count: 0 })
    renderPortfolio()
    expect(await screen.findByRole('row', { name: /台積電/ })).toBeInTheDocument()
    expect(screen.queryByRole('columnheader', { name: '收盤權重' })).not.toBeInTheDocument()
  })

  it('does not open the import dialog by itself once the ledger has transactions', async () => {
    storage.portfolioTransactions.set([{ id: 'old', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-24', createdAt: '2026-09-24T00:00:00.000Z' }])
    renderPortfolio({ openImportWhenEmpty: true })
    expect(await screen.findByRole('row', { name: /台積電/ })).toBeInTheDocument()
    expect(screen.queryByRole('dialog', { name: '匯入持股' })).not.toBeInTheDocument()
  })

  it('opens the import dialog right away on an empty 我的持股 page, with file and paste options', async () => {
    renderPortfolio({ openImportWhenEmpty: true })
    const dialog = await screen.findByRole('dialog', { name: '匯入持股' })
    expect(within(dialog).getByLabelText('選擇持股檔案')).toBeInTheDocument()
    expect(within(dialog).getByLabelText('或直接貼上持股表格')).toBeInTheDocument()
  })

  it('shows Quant holdings as unavailable when there is no validated live run', async () => {
    storage.portfolioTransactions.set([{
      id: 'seed', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-24', createdAt: '2026-09-24T00:00:00.000Z',
    }])
    vi.mocked(api.taiwanQuotes).mockResolvedValue({ quotes: [], count: 0 })
    renderPortfolio()

    const quantSummary = await screen.findByText('Quant Top 10 持股')
    expect(quantSummary.parentElement).toHaveTextContent('無法取得')
  })

  it('counts complete closing snapshots in the daily up/down summary', async () => {
    storage.portfolioTransactions.set([
      { id: 'up', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 1, price: 100, fee: 0, date: '2026-09-24', createdAt: '2026-09-24T00:00:00.000Z' },
      { id: 'down', symbol: '2317.TWSE', name: '鴻海', side: 'buy', shares: 1, price: 100, fee: 0, date: '2026-09-24', createdAt: '2026-09-24T00:01:00.000Z' },
    ])
    const closingQuotes = { quotes: [
      { symbol: '2330.TWSE', name: '台積電', last_price: 110, prev_close: 108, change: 2, change_pct: 1.85, source_meta: { freshness_class: 'eod_snapshot', is_stale: false } },
      { symbol: '2317.TWSE', name: '鴻海', last_price: 99, prev_close: 100, change: -1, change_pct: -1, source_meta: { freshness_class: 'eod_snapshot', is_stale: false } },
    ] as any, count: 2 }
    let resolveQuotes!: (response: typeof closingQuotes) => void
    vi.mocked(api.taiwanQuotes).mockReturnValueOnce(new Promise(resolve => { resolveQuotes = resolve }) as any)
    renderPortfolio()

    const summaryLabel = await screen.findByText('今日上漲 / 下跌')
    expect(summaryLabel.parentElement).toHaveTextContent('—')
    await act(async () => resolveQuotes(closingQuotes))
    await waitFor(() => expect(screen.getByText('今日上漲 / 下跌').parentElement).toHaveTextContent('1 / 1 檔'))
  })

  it('records a buy, displays quote-based portfolio totals, and restores the holding after remount', async () => {
    vi.mocked(api.taiwanQuotes).mockResolvedValue({ quotes: [{
      symbol: '2330.TWSE', name: '台積電', last_price: 110, prev_close: 108, change: 2,
      change_pct: 1.85, source_meta: { is_stale: false },
    } as any], count: 1 })
    const first = renderPortfolio()
    fireEvent.click(screen.getByRole('button', { name: '買入' }))
    await fillTrade({ shares: '10', price: '100' })

    expect(await screen.findByText('台積電')).toBeInTheDocument()
    expect((await screen.findAllByText('NT$1,100.00')).length).toBeGreaterThan(0)
    expect(screen.getAllByText('NT$100.00').length).toBeGreaterThan(0)
    first.unmount()

    renderPortfolio()
    expect(await screen.findByText('台積電')).toBeInTheDocument()
    expect(screen.getByText('10')).toBeInTheDocument()
  })

  it('withholds market value and P/L while a held stock still carries its pre-split share count', async () => {
    storage.portfolioTransactions.set([{
      id: 'split', symbol: '0050.TWSE', name: '元大台灣50', side: 'buy', shares: 1000,
      price: 180, fee: 0, date: '2025-05-02', createdAt: '2025-05-02T02:00:00.000Z',
    }])
    vi.mocked(api.taiwanQuotes).mockResolvedValue({ quotes: [{
      symbol: '0050.TWSE', name: '元大台灣50', last_price: 50, prev_close: 49, change: 1,
      change_pct: 2.04, source_meta: { is_stale: false },
    } as any], count: 1 })
    vi.mocked(api.taiwanPortfolioShareChanges).mockResolvedValue({ status: 'verified', covered_from: '2015-01-05', as_of: '2026-10-14', events: [{
      symbol: '0050.TWSE', date: '2025-06-18', kind: 'restated', event_type: 'par_change', verified: true, bonus_ratio: null,
    }] })
    renderPortfolio()

    expect(await screen.findByText(/2025-06-18 分割或面額變更後，成交紀錄仍是舊股數/)).toBeInTheDocument()
    expect(api.taiwanPortfolioShareChanges).toHaveBeenCalledWith(['0050.TWSE'], '2025-05-02')
    expect(screen.getAllByText('股數待更新').length).toBeGreaterThan(0)
    expect(screen.queryByText('NT$50,000.00')).not.toBeInTheDocument()
    expect(screen.queryByText(/130,000/)).not.toBeInTheDocument()
  })

  it('prefills a reminder from the quote shown on the stock detail page', async () => {
    storage.portfolioTransactions.set([{
      id: 'seed', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-24', createdAt: '2026-09-24T00:00:00.000Z',
    }])
    renderPortfolio({ symbol: '2330.TWSE', name: '台積電', quote: 110 })

    fireEvent.click(await screen.findByRole('button', { name: '設定 2330.TWSE 提醒' }))

    expect(await screen.findByDisplayValue('台積電 提醒')).toBeInTheDocument()
    expect(screen.getByDisplayValue('112.2')).toBeInTheDocument()
    expect(api.taiwanQuotes).not.toHaveBeenCalled()
  })

  it('saves through the IndexedDB lock when Web Locks are unavailable', async () => {
    Reflect.deleteProperty(navigator, 'locks')
    const database: any = {
      createObjectStore: vi.fn(),
      close: vi.fn(),
      transaction: vi.fn(() => {
        const transaction: any = {
          objectStore: () => store,
          abort: () => queueMicrotask(() => transaction.onabort?.()),
        }
        const store: any = {
          get: () => {
            const request: any = {}
            queueMicrotask(() => request.onsuccess?.())
            return request
          },
          put: () => queueMicrotask(() => transaction.oncomplete?.()),
        }
        return transaction
      }),
    }
    vi.stubGlobal('indexedDB', {
      open: () => {
        const request: any = { result: database }
        queueMicrotask(() => {
          request.onupgradeneeded?.()
          request.onsuccess?.()
        })
        return request
      },
    })
    vi.mocked(api.taiwanQuotes).mockResolvedValue({ quotes: [], count: 0 })
    renderPortfolio()
    fireEvent.click(screen.getByRole('button', { name: '買入' }))
    await fillTrade({ shares: '1', price: '100' })

    expect(await screen.findByText('台積電')).toBeInTheDocument()
    expect(storage.portfolioTransactions.get([])).toHaveLength(1)
  })

  it('rejects an oversell with a clear message and keeps the holding unchanged', async () => {
    vi.mocked(api.taiwanTransactionTax).mockResolvedValue({ symbol: '2330.TWSE', tax_class: 'ordinary_stock', tax_rate: 0.003, tax_amount: 19.8 })
    storage.portfolioTransactions.set([{
      id: 'seed', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-24', createdAt: '2026-09-24T00:00:00.000Z',
    }])
    vi.mocked(api.taiwanQuotes).mockResolvedValue({ quotes: [], count: 0 })
    renderPortfolio()
    fireEvent.click(await screen.findByRole('button', { name: '賣出 2330.TWSE' }))
    fireEvent.change(screen.getByLabelText('股票代碼'), { target: { value: '2330.TWSE' } })
    fireEvent.change(screen.getByLabelText('股數'), { target: { value: '6' } })
    fireEvent.change(screen.getByLabelText('成交價'), { target: { value: '110' } })
    expect(await screen.findByText(/預估證交稅/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '儲存成交' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('最多可賣出 5 股')
    expect(screen.getByText('5')).toBeInTheDocument()
  })

  it('shows an explicit unavailable quote state and an empty state without inventing values', async () => {
    vi.mocked(api.taiwanQuotes).mockResolvedValue({ quotes: [], count: 0 })
    const empty = renderPortfolio()
    expect(screen.getByText(/目前沒有持股/)).toBeInTheDocument()
    empty.unmount()

    storage.portfolioTransactions.set([{
      id: 'seed', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-24', createdAt: '2026-09-24T00:00:00.000Z',
    }])
    renderPortfolio()
    expect(await screen.findAllByText('目前無法取得報價')).toHaveLength(1)
    expect(screen.getAllByText('報價不完整').length).toBeGreaterThan(0)
    await waitFor(() => expect(screen.queryByText('NT$0.00')).not.toBeInTheDocument())
  })

  it('marks daily change unavailable when a quote has no daily change value', async () => {
    storage.portfolioTransactions.set([{
      id: 'seed', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-22', createdAt: '2026-09-22T00:00:00.000Z',
    }])
    vi.mocked(api.taiwanQuotes).mockResolvedValue({ quotes: [{
      symbol: '2330.TWSE', name: '台積電', last_price: 110, prev_close: null, change: null,
      change_pct: null, source_meta: { is_stale: false },
    } as any], count: 1 })
    renderPortfolio()

    expect(await screen.findByText('報價不完整')).toBeInTheDocument()
    expect(screen.queryByText('NT$0.00')).not.toBeInTheDocument()
  })

  it('fails closed on a malformed persisted ledger without offering writes', () => {
    localStorage.setItem('portfolio_transactions', JSON.stringify([{
      id: 'bad', symbol: '2330.TWSE', side: 'sell', shares: 100, price: 100,
    }]))
    vi.mocked(api.taiwanQuotes).mockResolvedValue({ quotes: [], count: 0 })
    renderPortfolio()

    expect(screen.getByRole('alert')).toHaveTextContent('成交紀錄格式錯誤')
    expect(screen.queryByRole('button', { name: '買入' })).not.toBeInTheDocument()
  })

  it('keeps realized profit visible after closing the position', () => {
    storage.portfolioTransactions.set([
      { id: 'buy', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 10, price: 100, fee: 0, date: '2026-09-22', createdAt: '2026-09-22T00:00:00.000Z' },
      { id: 'sell', symbol: '2330.TWSE', name: '台積電', side: 'sell', shares: 10, price: 110, fee: 0, tax: 0, date: '2026-09-23', createdAt: '2026-09-23T00:00:00.000Z' },
    ])
    renderPortfolio()

    expect(screen.getByText('目前沒有持股，從觀察清單或個股頁記錄第一筆買入。')).toBeInTheDocument()
    expect(screen.getByText('已實現損益（平均成本法）：NT$100.00')).toBeInTheDocument()
  })

  it('migrates legacy sell tax through market rules and persists the same P/L after reload', async () => {
    storage.portfolioTransactions.set([
      { id: 'buy', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 10, price: 100, fee: 0, date: '2026-09-22', createdAt: '2026-09-22T00:00:00.000Z' },
      { id: 'legacy-sell', symbol: '2330.TWSE', name: '台積電', side: 'sell', shares: 10, price: 110, fee: 0, date: '2026-09-23', createdAt: '2026-09-23T00:00:00.000Z' },
    ])
    vi.mocked(api.taiwanTransactionTax).mockResolvedValue({
      symbol: '2330.TWSE', tax_class: 'ordinary_stock', tax_rate: 0.003, tax_amount: 3.3,
    })
    const first = renderPortfolio()
    expect(await screen.findByText('已實現損益（平均成本法）：NT$96.70')).toBeInTheDocument()
    await waitFor(() => expect(storage.portfolioTransactions.get([])).toEqual(expect.arrayContaining([
      expect.objectContaining({ id: 'legacy-sell', tax: 3.3 }),
    ])))
    first.unmount()

    vi.mocked(api.taiwanTransactionTax).mockClear()
    renderPortfolio()
    expect(screen.getByText('已實現損益（平均成本法）：NT$96.70')).toBeInTheDocument()
    expect(api.taiwanTransactionTax).not.toHaveBeenCalled()
  })

  it('shows legacy realized P/L as incomplete when market rules cannot resolve tax', async () => {
    storage.portfolioTransactions.set([
      { id: 'buy', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 10, price: 100, fee: 0, date: '2026-09-22', createdAt: '2026-09-22T00:00:00.000Z' },
      { id: 'legacy-sell', symbol: '2330.TWSE', name: '台積電', side: 'sell', shares: 10, price: 110, fee: 0, date: '2026-09-23', createdAt: '2026-09-23T00:00:00.000Z' },
    ])
    vi.mocked(api.taiwanTransactionTax).mockRejectedValue(new Error('rule unavailable'))
    renderPortfolio()

    expect(screen.getByText('已實現損益（平均成本法）：不完整，部分舊賣出缺少可驗證的證交稅')).toBeInTheDocument()
    await waitFor(() => expect(api.taiwanTransactionTax).toHaveBeenCalled())
    const savedTransactions = storage.portfolioTransactions.get([]) as Array<Record<string, unknown>>
    expect(savedTransactions.find(transaction => transaction.id === 'legacy-sell')).not.toHaveProperty('tax')
  })

  it('marks delayed quotes and the resulting portfolio valuation as non-realtime', async () => {
    storage.portfolioTransactions.set([{
      id: 'seed', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-22', createdAt: '2026-09-22T00:00:00.000Z',
    }])
    vi.mocked(api.taiwanQuotes).mockResolvedValue({ quotes: [{
      symbol: '2330.TWSE', name: '台積電', last_price: 110, prev_close: 108, change: 2,
      change_pct: 1.85, source_meta: { is_stale: false, freshness_class: 'delayed_15m', source: 'yahoo:chart' },
    } as any], count: 1 })
    renderPortfolio()

    expect(await screen.findByText('延遲 15m')).toBeInTheDocument()
    expect(screen.getByText('總市值（含非即時報價）')).toBeInTheDocument()
  })

  it('marks retained quotes stale and hides aggregate valuations after a refresh fails', async () => {
    storage.portfolioTransactions.set([{
      id: 'seed', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-22', createdAt: '2026-09-22T00:00:00.000Z',
    }])
    vi.mocked(api.taiwanQuotes)
      .mockResolvedValueOnce({ quotes: [{
        symbol: '2330.TWSE', name: '台積電', last_price: 110, prev_close: 108, change: 2,
        change_pct: 1.85, source_meta: { is_stale: false, freshness_class: 'best_effort_near_realtime' },
      } as any], count: 1 })
      .mockRejectedValueOnce(new Error('offline'))
    const { client } = renderPortfolio()
    expect(await screen.findByText('總市值')).toBeInTheDocument()

    await act(async () => {
      await client.invalidateQueries({ queryKey: ['portfolio-quotes', '2330.TWSE'] })
    })

    expect(await screen.findByText(/報價載入失敗/)).toBeInTheDocument()
    expect(screen.getByText('總市值（含非即時報價）')).toBeInTheDocument()
    expect(screen.getAllByText('行情更新失敗')).toHaveLength(4)
    expect(screen.getByText('資料過期')).toBeInTheDocument()
    expect(screen.getByText('NT$550.00')).toBeInTheDocument()
  })

  it('marks retained detail-page quotes stale after a detail refresh fails', async () => {
    storage.portfolioTransactions.set([{
      id: 'seed', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-22', createdAt: '2026-09-22T00:00:00.000Z',
    }])
    renderPortfolio({
      symbol: '2330.TWSE', name: '台積電', quote: 110, quoteMeta: {
        is_stale: false, is_realtime: true, freshness_class: 'best_effort_near_realtime',
      }, quoteUnavailable: true,
    })

    expect(await screen.findByText('資料過期')).toBeInTheDocument()
    expect(screen.getByText('NT$550.00')).toBeInTheDocument()
  })

  it('preserves delayed quote freshness on the detail-page portfolio', async () => {
    storage.portfolioTransactions.set([{
      id: 'seed', symbol: '2330.TWSE', name: '台積電', side: 'buy', shares: 5,
      price: 100, fee: 0, date: '2026-09-22', createdAt: '2026-09-22T00:00:00.000Z',
    }])
    renderPortfolio({
      symbol: '2330.TWSE', name: '台積電', quote: 110, quoteMeta: {
        is_stale: false, is_realtime: false, source_type: 'third_party_aggregator',
        freshness_class: 'delayed_15m',
      },
    })

    expect(await screen.findByText('延遲 15m')).toBeInTheDocument()
  })

  it('keeps the trade dialog open and reports a persistence failure', async () => {
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('quota exceeded') })
    vi.mocked(api.taiwanQuotes).mockResolvedValue({ quotes: [], count: 0 })
    renderPortfolio()
    fireEvent.click(screen.getByRole('button', { name: '買入' }))
    await fillTrade({ shares: '1', price: '100' })

    expect(await screen.findByRole('alert')).toHaveTextContent('quota exceeded')
    expect(screen.getByRole('form', { name: 'Portfolio 成交紀錄' })).toBeInTheDocument()
  })
})
