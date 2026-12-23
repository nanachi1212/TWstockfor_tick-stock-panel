import { useEffect, useMemo } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { ArrowUpRight, Loader2, RefreshCw, Star, TrendingUp } from 'lucide-react'
import { api, type TaiwanLiveQuantHorizonSummary, type TaiwanLiveQuantRank, type TaiwanLiveQuantSignal } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { fmtPct } from '@/lib/format'

function finite(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function formatPct(value: number | null, digits = 1) {
  return fmtPct(value, digits, false)
}

function horizonLabel(summary: TaiwanLiveQuantHorizonSummary | undefined) {
  if (!summary || summary.evaluated_count === 0) {
    return `追蹤中 ${summary?.pending_count ?? 0}／不可評估 ${summary?.unavailable_count ?? 0}`
  }
  const rate = summary.hit_rate_pct == null ? '—' : `${summary.hit_rate_pct.toFixed(1)}%`
  const average = summary.average_return_pct == null ? '—' : `${summary.average_return_pct >= 0 ? '+' : ''}${summary.average_return_pct.toFixed(2)}%`
  return `命中率 ${rate}／${summary.evaluated_count}，平均 ${average}`
}

/** 每日模型的因子名稱，依顯示順序排列；歷史快照可能來自任一個模型。 */
const FACTORS: Array<[key: string, short: string, reason: string]> = [
  ['high_proximity_240d', '接近高點', '股價接近一年高點'],
  ['risk_adjusted_momentum_120d', '漲勢穩定', '半年漲勢穩定'],
  ['low_volatility_60d', '低波動', '近 60 日波動小'],
  ['revenue_high_12m', '營收新高', '月營收接近一年新高'],
  ['revenue_acceleration', '營收加速', '營收成長加速'],
  ['momentum_5d', '5D 動能', '短期動能排名前段'],
  ['momentum_20d', '20D 動能', '中期動能排名前段'],
  ['momentum_60d', '60D 動能', '長期動能排名前段'],
]

/** 每個模型自己的歷史測試結果，不能套用在別的模型上。 */
const MODEL_EVIDENCE: Record<string, string> = {
  'tw-eod-momentum': '歷史測試（2016 至 2026-08，扣除交易成本）：這個排序的前 10 名持有 20 個交易日，44% 賺錢，最差的一成虧損超過 21%；平均報酬靠少數大漲股拉高。',
  'tw-eod-trend-revenue': '歷史測試（2005 至 2015 年上市股票，扣除交易成本）：這個排序的前 10 名持有 20 個交易日，52% 賺錢，最差的一成虧損超過 8%；2026 年 8 至 12 月則是 41% 賺錢。將近一半仍會虧損，歷史統計不保證未來。',
}

function modelFactors(signal: Pick<TaiwanLiveQuantSignal, 'feature_percentiles'>) {
  return FACTORS.filter(([key]) => key in signal.feature_percentiles)
}

/** 波動、成交額與相對量；每個模型凍結的欄位不同，只列出快照裡有的。 */
function tradingFacts(features: Record<string, unknown> | undefined): string[] {
  const volatility20 = finite(features?.volatility_20d)
  const lowVolatility60 = finite(features?.low_volatility_60d)
  const adv20 = finite(features?.adv20_twd)
  const relativeVolume = finite(features?.relative_volume)
  return [
    volatility20 != null && `20D 波動 ${formatPct(volatility20)}`,
    lowVolatility60 != null && `60D 波動 ${formatPct(-lowVolatility60)}`,
    adv20 != null && `20D 日均成交額 ${(adv20 / 1_000_000).toFixed(0)} 百萬`,
    relativeVolume != null && `相對量 ${relativeVolume.toFixed(2)}`,
  ].filter((fact): fact is string => Boolean(fact))
}

export function selectionReasons(signal: Pick<TaiwanLiveQuantSignal, 'feature_percentiles'>): string[] {
  return modelFactors(signal)
    .filter(([key]) => (finite(signal.feature_percentiles[key]) ?? 0) >= 0.7)
    .map(([, , reason]) => reason)
}

export interface TodayQuantSelectionData {
  latest: { model_key: string; session: string; signal_count: number; recommendation_status?: string } | undefined
  expectedRun: boolean
  validRun: NonNullable<ReturnType<typeof useTodayQuantSelectionInternal>>['validRun']
  signals: TaiwanLiveQuantSignal[]
  ranking: TaiwanLiveQuantRank[]
  featureMap: Map<string, Record<string, unknown> & { symbol: string }>
  loading: boolean
  fetching: boolean
  error: boolean
  recommendationStatus: string
  recommendationReason: string | null
  liveReadiness: { status: string; source: string; reasons: string[] } | null
  refetch: () => void
}

function useTodayQuantSelectionInternal() {
  const models = useQuery({
    queryKey: QK.taiwanQuantLiveModels,
    queryFn: api.taiwanQuantLiveModels,
    staleTime: 60_000,
    refetchInterval: 60_000,
  })
  const runs = useQuery({
    queryKey: QK.taiwanQuantLiveRuns,
    queryFn: () => api.taiwanQuantLiveRuns(30),
    staleTime: 60_000,
    refetchInterval: 60_000,
  })
  const modelKey = models.data?.configured_model.model_key
  const latest = runs.data?.runs.find(run => run.model_key === modelKey)
  const expectedRun = Boolean(models.data?.current_run_valid && latest?.session === models.data.expected_session)
  const run = useQuery({
    queryKey: QK.taiwanQuantLiveRun(modelKey ?? '', latest?.session ?? ''),
    queryFn: () => api.taiwanQuantLiveRun(modelKey!, latest!.session),
    enabled: Boolean(modelKey && latest && expectedRun),
    staleTime: 60_000,
    refetchInterval: 60_000,
  })
  const runData = run.data
  const validRun = expectedRun && runData && runData.session === models.data?.expected_session && runData.audit_status === 'ok' ? runData : null
  // 帳本以內容正規化保存，陣列順序不代表名次。
  const signals = useMemo(() => [...(validRun?.snapshot.signals ?? [])].sort((a, b) => a.rank - b.rank), [validRun])
  const ranking = validRun?.snapshot.ranking ?? []
  const featureMap = useMemo(() => new Map((runData?.snapshot.features ?? []).map(item => [item.symbol, item])), [runData])
  const loading = models.isLoading || runs.isLoading || (!models.isError && !runs.isError && expectedRun && run.isLoading)
  const fetching = models.isFetching || runs.isFetching || run.isFetching
  const error = models.isError || runs.isError || run.isError

  return {
    latest,
    expectedRun,
    validRun,
    signals,
    ranking,
    featureMap,
    loading,
    fetching,
    error,
    recommendationStatus: models.data?.recommendation_status ?? (validRun ? 'formal_available' : 'unavailable'),
    recommendationReason: models.data?.recommendation_reason ?? models.data?.current_run_reason ?? null,
    liveReadiness: models.data?.live_readiness ?? null,
    refetch: () => { void models.refetch(); void runs.refetch(); if (modelKey && latest) void run.refetch() },
  }
}

export function useTodayQuantSelection(): TodayQuantSelectionData {
  return useTodayQuantSelectionInternal()
}

export function TodaySelection({ symbol, onResearchContext }: { symbol?: string; onResearchContext?: (context: { rank: number; score: number; session: string; feature_percentiles: Record<string, number> } | null) => void }) {
  const qc = useQueryClient()
  const selection = useTodayQuantSelection()
  const { latest, expectedRun, validRun, signals, ranking, featureMap, loading, error, recommendationStatus, recommendationReason, liveReadiness } = selection
  const symbols = signals.map(item => item.symbol)
  const quotes = useQuery({
    queryKey: QK.taiwanQuotes(symbols.join(',')),
    queryFn: () => api.taiwanQuotes(symbols),
    enabled: !symbol && symbols.length > 0,
    staleTime: 15_000,
    refetchInterval: 60_000,
  })
  const quoteMap = useMemo(() => new Map((quotes.data?.quotes ?? []).map(item => [item.symbol, item])), [quotes.data])
  const watchlist = useQuery({
    queryKey: QK.watchlist,
    queryFn: api.watchlistList,
    enabled: !symbol,
    staleTime: 60_000,
  })
  const watchlistSymbols = new Set((watchlist.data?.symbols ?? []).map(item => item.symbol))
  const add = useMutation({
    mutationFn: (target: string) => api.watchlistAdd(target),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: QK.watchlist })
      // 前綴比對: 實際 key 是 ['watchlist-enriched', ''] 或帶欄位參數, QK.watchlistEnriched()(= undefined) 對不上
      qc.invalidateQueries({ queryKey: ['watchlist-enriched'] })
    },
  })
  const selected = symbol ? signals.find(item => item.symbol === symbol) : null
  const ranked = symbol ? (selected ?? ranking.find(item => item.symbol === symbol)) : null

  useEffect(() => {
    if (!symbol || loading) return
    onResearchContext?.(ranked && validRun
      ? { rank: ranked.rank, score: ranked.score, session: validRun.session, feature_percentiles: ranked.feature_percentiles }
      : null)
  }, [symbol, loading, ranked, validRun, onResearchContext])

  if (symbol) {
    if (loading) return <div className="text-xs text-muted" role="status">正在載入 live Quant 排名…</div>
    if (error) return <div className="text-xs text-muted" role="alert">Live Quant 摘要目前無法讀取。</div>
    if (!expectedRun || !validRun) return <div className="text-xs text-muted" role="status">目前沒有可用的正式 Live Quant 推薦（{recommendationReason || '資料尚未就緒'}）。</div>
    if (!ranked) return <div className="text-xs text-muted" role="status">此標的未進入本次可計分 universe，沒有可用的 Live Quant 分數。</div>
    const features = featureMap.get(symbol)
    return (
      <section aria-label="Live Quant 摘要" className="rounded-xl border border-accent/20 bg-accent/5 p-3">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <strong className="text-sm">Live Quant 摘要</strong>
          <span className="rounded bg-accent/10 px-1.5 py-0.5 text-xs text-accent">{selected ? 'Top-N 入選' : '全市場排名，未入選 Top-N'}</span>
          <span className="ml-auto text-xs text-muted">最近完成排名 {validRun.snapshot.signal_session}</span>
        </div>
        <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs">
          <span>排名 #{ranked.rank}</span><span>分數 {formatPct(ranked.score, 1)}</span>
          <span className="text-muted">因子百分位</span>
          {modelFactors(ranked).map(([key, short]) => (
            <span key={key} className="text-secondary">{short} {formatPct(finite(ranked.feature_percentiles[key]))}</span>
          ))}
          {tradingFacts(features).map(fact => <span key={fact} className="text-secondary">{fact}</span>)}
        </div>
        <p className="mt-1.5 text-xs text-secondary">{selected ? (selectionReasons(selected).join('、') || '符合模型入選條件') : '此分數來自凍結的 full-universe ranking，未達 Top-N 入選結果'}。說明取自凍結快照因子百分位，未重新計分。</p>
      </section>
    )
  }

  return (
    <section aria-label="今日 Quant 選股" className="mb-1.5 rounded-card border border-border bg-surface/90 p-3 shadow-sm">
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <TrendingUp className="h-4 w-4 text-accent" />
        <h2 className="text-sm font-semibold">今日 Quant 選股</h2>
          <span className="rounded bg-accent/10 px-1.5 py-0.5 text-xs text-accent">{recommendationStatus === 'available_zero_candidates' ? '資料可用，0 檔候選' : recommendationStatus === 'tracking' ? '追蹤中' : validRun ? '正式可用' : '資料不可用'}</span>
          <span className="text-xs text-muted">實驗性初測，不構成投資建議</span>
        {validRun && <span className="ml-auto text-xs text-muted">推薦時間 {validRun.frozen_at}，資料日期 {validRun.snapshot.signal_session}</span>}
      </div>

      {validRun?.outcome_summary ? <div aria-label="每日推薦績效" className="mb-3 grid gap-2 text-xs sm:grid-cols-3">{(['1D', '5D', '20D'] as const).map(horizon => <div key={horizon} className="rounded border border-border/60 bg-surface/60 px-2 py-1.5"><span className="font-semibold">{horizon}</span><span className="ml-2 text-muted">{horizonLabel(validRun.outcome_summary?.[horizon])}</span></div>)}</div> : null}

      {validRun && signals.length > 0 && MODEL_EVIDENCE[validRun.snapshot.model.model_id ?? ''] ? <p className="mb-2 text-xs text-muted">{MODEL_EVIDENCE[validRun.snapshot.model.model_id ?? '']}</p> : null}
      {loading ? <div className="flex items-center gap-2 py-5 text-xs text-muted" role="status"><Loader2 className="h-4 w-4 animate-spin" />讀取最新已完成的 live 排名…</div> : null}
      {error ? <div className="flex items-center justify-between gap-2 py-2 text-xs text-muted" role="alert"><span>Live Quant 或行情資料目前無法完整讀取，請稍後重試。</span><button type="button" onClick={() => { selection.refetch(); if (symbols.length) void quotes.refetch() }} className="inline-flex items-center gap-1"><RefreshCw className="h-3 w-3" />重試</button></div> : null}
      {!loading && !error && !latest ? <p className="py-4 text-xs text-muted">目前尚無已完成的 live 排名；資料不足或非交易日不會以歷史 OOS 代替。<span className="ml-1">目前尚無正式推薦</span>{liveReadiness?.reasons?.length ? `（${liveReadiness.reasons.join('、')}）` : ''}</p> : null}
      {!loading && !error && latest && !expectedRun ? <p className="py-4 text-xs text-muted">目前沒有符合預期交易日且通過稽核的新鮮 Live 排名；不顯示舊快照或歷史 OOS。</p> : null}
      {!loading && !error && expectedRun && !validRun ? <p className="py-4 text-xs text-muted">目前 Live 快照未通過稽核檢查，不顯示排名。</p> : null}
      {!loading && !error && expectedRun && latest && validRun && signals.length === 0 ? <p className="py-4 text-xs text-muted">{latest.session} 已完成 live 排名，但沒有符合既有選取門檻的標的。</p> : null}
      {!loading && !error && validRun && signals.length > 0 ? (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[760px] text-left text-xs">
            <thead className="text-xs text-muted"><tr><th className="px-2 py-1">排名 / 標的</th><th className="px-2 py-1">現價 / 漲跌</th><th className="px-2 py-1">Quant 分數</th><th className="px-2 py-1">因子百分位</th><th className="px-2 py-1">波動與成交量</th><th className="px-2 py-1">入選原因</th><th className="px-2 py-1">自選</th><th className="px-2 py-1">研究</th></tr></thead>
            <tbody>{signals.slice(0, 10).map(item => {
              const quote = quoteMap.get(item.symbol)
              const features = featureMap.get(item.symbol)
              const current = quote?.last_price ?? item.reference_close
              const percent = quote?.last_price == null ? null : finite(quote.change_pct)
              const quoteLabel = quote == null ? quotes.isLoading ? '行情載入中，顯示最近收盤' : '最近收盤' : quote.last_price == null ?
                `無有效報價，顯示排名參考收盤 ${quote.trade_date}` : !quote.source_meta ?
                `行情狀態未知 ${quote.trade_date}` : quote.source_meta.is_stale ?
                  `行情偏舊 ${quote.trade_date}` : `${quote.source_meta.is_realtime ? '即時行情' : '收盤行情'} ${quote.trade_date}`
              const reason = selectionReasons(item)
              return <tr key={item.symbol} className="border-t border-border/60 hover:bg-elevated/40">
                <td className="px-2 py-2"><Link to={`/stocks/${encodeURIComponent(item.symbol)}`} className="font-medium text-foreground hover:text-accent"><span className="mr-1 text-muted">#{item.rank}</span>{item.name || quote?.name || item.symbol}<span className="ml-1 text-xs text-muted">{item.symbol}</span></Link></td>
                <td className="px-2 py-2 font-mono">快照 {item.reference_close.toFixed(2)}<span className="ml-1 text-xs font-sans text-muted">{validRun.snapshot.signal_session}</span><div className="text-xs font-sans text-muted">目前 <span>{current.toFixed(2)}</span><span className={`ml-1 ${percent == null || percent === 0 ? 'text-muted' : percent > 0 ? 'text-bull' : 'text-bear'}`}>{percent == null ? '' : `${percent.toFixed(2)}%`}</span>，<span>{quoteLabel}</span></div></td>
                <td className="px-2 py-2 font-mono">{formatPct(item.score)}</td>
                <td className="max-w-[220px] px-2 py-2">{modelFactors(item).map(([key, short]) => `${short} ${formatPct(finite(item.feature_percentiles[key]))}`).join('、')}</td>
                <td className="px-2 py-2 text-secondary">{tradingFacts(features).join('、') || '—'}</td>
                <td className="max-w-[220px] px-2 py-2 text-secondary">{item.reason_summary || reason.join('、') || '符合模型入選條件'}</td>
                <td className="px-2 py-2">{watchlistSymbols.has(item.symbol) ? <span className="text-xs text-muted">已加入</span> : <button type="button" aria-label={`將 ${item.symbol} 加入自選`} onClick={() => add.mutate(item.symbol)} disabled={add.isPending || watchlist.isError} className="inline-flex items-center gap-1 rounded border border-border px-1.5 py-1 text-xs hover:text-accent disabled:opacity-50"><Star className="h-3 w-3" />{watchlist.isError ? '自選不可用' : '加入'}</button>}</td>
                <td className="px-2 py-2"><Link to={`/stocks/${encodeURIComponent(item.symbol)}`} state={{ aiResearchRequested: true }} className="whitespace-nowrap rounded border border-accent/30 px-1.5 py-1 text-xs text-accent hover:bg-accent/10">AI 分析</Link></td>
              </tr>
            })}</tbody>
          </table>
          {quotes.isError ? <p className="mt-1 text-xs text-muted">即時行情讀取失敗，仍顯示排名快照參考收盤價；漲跌暫不可用。</p> : quotes.data && signals.some(item => finite(quoteMap.get(item.symbol)?.last_price) == null) ? <p className="mt-1 text-xs text-muted">部分標的報價不可用，對應列以凍結排名參考收盤價顯示。</p> : null}
          {watchlist.isError && <p role="alert" className="mt-1 text-xs text-muted">自選清單目前無法讀取，已暫停加入操作。</p>}
          {add.isError && <p role="alert" className="mt-1 text-xs text-rose-500">加入自選失敗，請重試。</p>}
          <Link to="/taiwan-screener" className="mt-2 inline-flex items-center gap-1 text-xs text-muted hover:text-accent">查看台股選股 <ArrowUpRight className="h-3 w-3" /></Link>
        </div>
      ) : null}
    </section>
  )
}
