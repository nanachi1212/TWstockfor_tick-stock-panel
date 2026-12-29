import { useState, useEffect, useRef } from 'react'
import { useMutation, useQueryClient, useQuery } from '@tanstack/react-query'
import {
  Save, Loader2, Check, Wifi, WifiOff, Eye, EyeOff, Shield,
  Shuffle, Plug, Zap, Settings2, ExternalLink, Trash2,
} from 'lucide-react'
import { useSettings } from '@/lib/useSharedQueries'
import { api, type SettingsState } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { AiKeyProfilesPanel } from './AiKeyProfiles'
import { Modal } from '@/components/Modal'

// 統一的輸入框樣式(與項目其他設定頁一致)
const INPUT_CLS =
  'w-full h-9 px-2.5 rounded-lg bg-base border-0 ring-1 ring-border/30 text-xs font-mono text-foreground placeholder:text-muted/30 focus:outline-none focus:ring-2 focus:ring-accent/30 transition-shadow'

// 空/非法輸入 → undefined (後端保持原值), 合法正整數 → int
const toPositiveInt = (v: string) => {
  const n = parseInt(v, 10)
  return Number.isInteger(n) && n > 0 ? n : undefined
}

const OPENAI_PROVIDER = 'openai'
const OPENAI_COMPAT_PROVIDER = 'openai_compat'
const LOCAL_LLM_BASE_URL = 'http://127.0.0.1:8080/v1'
const DEFAULT_OPENAI_MODEL = 'gpt-5.5'
const DEFAULT_REASONING_EFFORT = 'high'

type AiPreset = { label: string; provider?: string; url: string; model: string; website: string; websiteLabel: string; description: string; custom?: boolean }

const PRESETS: AiPreset[] = [
  { label: '自訂', url: '', model: '', website: '', websiteLabel: '', description: '不自動填入任何設定,完全手動填寫 API 位址、模型和金鑰。', custom: true },
  { label: 'OpenAI', provider: OPENAI_PROVIDER, url: 'https://api.openai.com/v1', model: DEFAULT_OPENAI_MODEL, website: 'https://platform.openai.com/', websiteLabel: 'platform.openai.com', description: 'OpenAI 官方介面,可個別設定模型支援的推理強度。' },
]

const findPreset = (provider: string) => PRESETS.find(p => p.provider === provider) ?? PRESETS[0]

export function SettingsAIPanel() {
  const qc = useQueryClient()
  const settings = useSettings()
  const s = settings.data

  const [provider, setProvider] = useState(OPENAI_COMPAT_PROVIDER)
  const [baseUrl, setBaseUrl] = useState('')
  const [apiKey, setApiKey] = useState('')
  const [model, setModel] = useState('')
  const [reasoningEffort, setReasoningEffort] = useState(DEFAULT_REASONING_EFFORT)
  const [customUa, setCustomUa] = useState(false)
  const [userAgent, setUserAgent] = useState('')
  const [maxOutputTokens, setMaxOutputTokens] = useState('')
  const [contextWindow, setContextWindow] = useState('')
  const [showKey, setShowKey] = useState(false)
  const [saved, setSaved] = useState(false)
  const [confirmClear, setConfirmClear] = useState(false)
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState<{ ok: boolean; msg: string } | null>(null)
  const [selectedPresetLabel, setSelectedPresetLabel] = useState(PRESETS[0].label)
  const directDrafts = useRef({
    custom: { baseUrl: LOCAL_LLM_BASE_URL, model: '' },
    openai: { baseUrl: 'https://api.openai.com/v1', model: DEFAULT_OPENAI_MODEL },
  })
  const draftsInitialized = useRef(false)

  const isOpenAIProvider = provider === OPENAI_PROVIDER
  const hasProfiles = (s?.ai_key_profiles_count ?? 0) > 0
  const configured = s?.ai_configured ?? s?.has_ai_key
  const selectedPreset = PRESETS.find(p => p.label === selectedPresetLabel) ?? PRESETS[0]
  const configTitle = hasProfiles ? '全域進階生成設定' : (isOpenAIProvider ? 'OpenAI 設定' : '自訂設定')
  const canSave = hasProfiles || (!!baseUrl.trim() && !!model.trim())

  useEffect(() => {
    if (!s) return
    // 未設定過 AI (無 api_key): Base URL 預設指向本機 llama-server, 模型留空, 預設選中"自定義"預設
    const unconfigured = !s.has_ai_key && !s.ai_configured
    // ponytail: legacy/unknown providers remain persisted, but the current UI only exposes generic custom or OpenAI.
    const savedProvider = s.ai_provider === OPENAI_PROVIDER ? OPENAI_PROVIDER : OPENAI_COMPAT_PROVIDER
    const savedBaseUrl = unconfigured ? LOCAL_LLM_BASE_URL : (s.ai_base_url ?? '')
    const savedOpenAIModel = unconfigured ? '' : (s.ai_openai_model ?? s.ai_model ?? '')
    const savedPreset = unconfigured ? PRESETS[0] : findPreset(savedProvider)
    if (!draftsInitialized.current) {
      if (savedProvider === OPENAI_PROVIDER) {
        directDrafts.current.openai = { baseUrl: savedBaseUrl, model: savedOpenAIModel }
      } else {
        directDrafts.current.custom = { baseUrl: savedBaseUrl, model: savedOpenAIModel }
      }
      draftsInitialized.current = true
    }
    setProvider(savedProvider)
    setSelectedPresetLabel(savedPreset.label)
    setBaseUrl(savedBaseUrl)
    setModel(savedOpenAIModel)
    setReasoningEffort(s.ai_reasoning_effort ?? DEFAULT_REASONING_EFFORT)
    const ua = s.ai_user_agent ?? ''
    setCustomUa(!!ua)
    setUserAgent(ua)
    setMaxOutputTokens(String(s?.ai_max_output_tokens ?? 8192))
    setContextWindow(String(s?.ai_context_window ?? 32768))
  }, [s])

  const payload = () => hasProfiles ? {
    user_agent: customUa ? userAgent : '',
    max_output_tokens: toPositiveInt(maxOutputTokens),
    context_window: toPositiveInt(contextWindow),
  } : {
    provider,
    base_url: baseUrl,
    api_key: apiKey || undefined,
    model,
    ...(isOpenAIProvider ? { reasoning_effort: reasoningEffort } : {}),
    user_agent: customUa ? userAgent : '',
    max_output_tokens: toPositiveInt(maxOutputTokens),
    context_window: toPositiveInt(contextWindow),
  }

  const save = useMutation({
    mutationFn: () => api.saveAiSettings(payload()),
    onSuccess: (result) => {
      setSaved(true)
      setApiKey('')
      qc.setQueryData<SettingsState>(QK.settings, prev => prev ? {
        ...prev,
        ...(!hasProfiles ? {
          ai_provider: result.ai_provider ?? provider,
          ai_base_url: baseUrl,
          ai_model: result.ai_model ?? model,
          ai_openai_model: result.ai_openai_model ?? model,
          ai_reasoning_effort: result.ai_reasoning_effort ?? reasoningEffort,
        } : {}),
        ai_configured: result.ai_configured ?? (apiKey ? true : prev.ai_configured),
        ai_max_output_tokens: result.ai_max_output_tokens ?? toPositiveInt(maxOutputTokens),
        ai_context_window: result.ai_context_window ?? toPositiveInt(contextWindow),
        ...(apiKey ? {
          has_ai_key: true,
          ai_api_key_masked: `${apiKey.slice(0, 4)}......${apiKey.slice(-4)}`,
        } : {}),
      } : prev)
      qc.invalidateQueries({ queryKey: QK.settings })
      setTimeout(() => setSaved(false), 2000)
    },
  })

  const clear = useMutation({
    mutationFn: () => api.clearAiSettings(),
    onSuccess: () => {
      setConfirmClear(false)
      setProvider(OPENAI_COMPAT_PROVIDER)
      setSelectedPresetLabel(PRESETS[0].label)
      setBaseUrl('')
      setApiKey('')
      setModel('')
      setReasoningEffort(DEFAULT_REASONING_EFFORT)
      directDrafts.current = {
        custom: { baseUrl: LOCAL_LLM_BASE_URL, model: '' },
        openai: { baseUrl: 'https://api.openai.com/v1', model: DEFAULT_OPENAI_MODEL },
      }
      setMaxOutputTokens('8192')
      setContextWindow('32768')
      setTestResult(null)
      qc.setQueryData<SettingsState>(QK.settings, prev => prev ? {
        ...prev,
        ai_provider: OPENAI_COMPAT_PROVIDER,
        ai_base_url: LOCAL_LLM_BASE_URL,
        ai_model: '',
        ai_openai_model: '',
        ai_reasoning_effort: DEFAULT_REASONING_EFFORT,
        ai_codex_model: '',
        ai_codex_command: '',
        ai_codex_reasoning_effort: '',
        ai_max_output_tokens: 8192,
        ai_context_window: 32768,
        has_ai_key: false,
        ai_configured: false,
        ai_api_key_masked: '',
      } : prev)
      qc.invalidateQueries({ queryKey: QK.settings })
    },
  })

  const genRandomUa = () => {
    const major = 128 + Math.floor(Math.random() * 8)
    const platforms = [
      'Windows NT 10.0; Win64; x64',
      'Macintosh; Intel Mac OS X 10_15_7',
      'X11; Linux x86_64',
    ]
    const pf = platforms[Math.floor(Math.random() * platforms.length)]
    setUserAgent(`Mozilla/5.0 (${pf}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${major}.0.0.0 Safari/537.36`)
  }

  const handlePreset = (p: AiPreset) => {
    setSelectedPresetLabel(p.label)
    if (p.custom) {
      setProvider(OPENAI_COMPAT_PROVIDER)
      setBaseUrl(directDrafts.current.custom.baseUrl)
      setModel(directDrafts.current.custom.model)
      return
    }
    const nextProvider = p.provider ?? OPENAI_COMPAT_PROVIDER
    setProvider(nextProvider)
    if (nextProvider === OPENAI_PROVIDER) {
      setBaseUrl(directDrafts.current.openai.baseUrl)
      setModel(directDrafts.current.openai.model)
    } else {
      setBaseUrl(p.url)
      setModel(p.model)
    }
  }

  const handleBaseUrlChange = (value: string) => {
    setBaseUrl(value)
    if (selectedPreset.custom) directDrafts.current.custom.baseUrl = value
    if (isOpenAIProvider) directDrafts.current.openai.baseUrl = value
  }

  const handleModelChange = (value: string) => {
    setModel(value)
    if (selectedPreset.custom) directDrafts.current.custom.model = value
    if (isOpenAIProvider) directDrafts.current.openai.model = value
  }

  // The backend can only test saved settings, so the key-field button saves first and says so.
  // The status-card button tests what is already saved and never writes.
  const handleTest = async (saveFirst: boolean) => {
    setTesting(true)
    setTestResult(null)
    try {
      if (saveFirst && canSave) await api.saveAiSettings(payload())
      const r = await api.strategyAiTest()
      setTestResult({ ok: r.ok, msg: r.ok ? `連線成功，${r.model ?? provider}` : (r.error ?? '未知錯誤') })
    } catch (e: any) {
      setTestResult({ ok: false, msg: String(e?.message ?? '測試失敗') })
    } finally {
      setTesting(false)
    }
  }

  return (
    <div className="space-y-5 max-w-2xl">
      <Card icon={Plug} title="連線狀態" right={
        configured && (
          <button onClick={() => handleTest(false)} disabled={testing}
            className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-btn bg-elevated hover:bg-elevated/80 text-xs text-secondary transition-colors duration-150 ease-smooth disabled:opacity-50">
            {testing ? <Loader2 className="h-3 w-3 animate-spin" /> : <Wifi className="h-3 w-3" />}
            {testing ? '測試中' : '測試'}
          </button>
        )
      }>
        <div className="flex items-center gap-3">
          <div className={`w-9 h-9 rounded-lg flex items-center justify-center shrink-0 ${configured ? 'bg-emerald-400/10 text-emerald-400' : 'bg-amber-400/10 text-amber-400'}`}>
            {configured ? <Wifi className="h-4.5 w-4.5" /> : <WifiOff className="h-4.5 w-4.5" />}
          </div>
          <div className="min-w-0">
            <div className="text-sm font-medium text-foreground">{settings.isError && !s ? 'AI 設定載入失敗' : configured ? 'AI 已連線' : 'AI 未設定'}</div>
            <div className="text-xs text-muted mt-0.5 truncate">
              {configured
                ? [s?.ai_model, s?.ai_api_key_masked].filter(Boolean).join('，') || '已儲存 AI 設定'
                : settings.isError && !s ? '請確認後端服務後重新整理。' : '設定 API Key 後即可使用 AI 功能。'}
            </div>
          </div>
        </div>
        {testResult && (
          <div className={`mt-3 rounded-btn border px-3 py-2 text-xs flex items-center gap-2 ${testResult.ok ? 'border-emerald-400/20 bg-emerald-400/[0.04] text-emerald-400' : 'border-danger/20 bg-danger/[0.04] text-danger'}`}>
            <div className={`w-1.5 h-1.5 rounded-full shrink-0 ${testResult.ok ? 'bg-emerald-400' : 'bg-danger'}`} />
            {testResult.msg}
          </div>
        )}
      </Card>

      <div className="rounded-card border border-border bg-surface p-5">
        <AiKeyProfilesPanel />
      </div>

      {!hasProfiles && <Card icon={Zap} title="快速預設">
        <div className="flex flex-wrap items-start gap-2">
          {PRESETS.map(p => (
            <button key={p.label} onClick={() => handlePreset(p)} aria-pressed={selectedPreset.label === p.label}
              className={`rounded-lg border px-3 py-2 text-left transition-all ${selectedPreset?.label === p.label ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border bg-base text-secondary hover:border-accent/30'}`}>
              <div className="flex items-center gap-1.5 text-xs font-medium">
                <span>{p.label}</span>
              </div>
            </button>
          ))}
        </div>
        {selectedPreset && (
          <div className="mt-3 rounded-btn border border-border/30 bg-base/30 px-3 py-2 text-xs leading-relaxed">
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span className="text-secondary">{selectedPreset.description}</span>
            </div>
            {selectedPreset.website && (
              <a href={selectedPreset.website} target="_blank" rel="noreferrer"
                className="mt-1 inline-flex items-center gap-1 text-muted hover:text-accent transition-colors">
                {selectedPreset.websiteLabel}
                <ExternalLink className="h-3 w-3" />
              </a>
            )}
          </div>
        )}
      </Card>}

      <Card
        icon={Settings2}
        title={configTitle}
        right={
          <span className="inline-flex items-center gap-1.5 text-xs text-muted/60" title="Use OpenAI-compatible Chat Completions API">
            <span className="rounded-full border border-border/40 bg-base/50 px-1.5 py-px font-mono">Chat Completions</span>
            介面
          </span>
        }
      >
        <div className="space-y-4">
          {hasProfiles && (
            <div className="rounded-lg border border-accent/20 bg-accent/[0.04] px-3 py-2 text-xs text-secondary">
              端點、模型與 API Key 請在上方 AI Key Profiles 編輯；此區只管理所有 Profile 共用的生成設定。
            </div>
          )}
          {!hasProfiles && <>
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <Field label="API 位址">
              <input type="text" value={baseUrl} onChange={e => handleBaseUrlChange(e.target.value)} placeholder="https://api.example.com/v1" className={INPUT_CLS} />
            </Field>
            <Field label="模型">
              <input type="text" value={model} onChange={e => handleModelChange(e.target.value)} placeholder="your-model-id" className={INPUT_CLS} />
            </Field>
          </div>

          {isOpenAIProvider && (
            <div className="rounded-lg border border-accent/15 bg-accent/[0.03] p-3">
              <div className="mb-2.5">
                <span className="rounded-full bg-accent/10 px-2 py-0.5 text-xs font-medium text-accent">OpenAI 專屬</span>
              </div>
              <div className="max-w-xs">
                <Field label="推理強度">
                  <input type="text" value={reasoningEffort} onChange={e => setReasoningEffort(e.target.value)} placeholder={DEFAULT_REASONING_EFFORT} className={INPUT_CLS} />
                </Field>
              </div>
            </div>
          )}

          <Field label="API Key">
            <div className="flex gap-2">
              <div className="flex-1 relative">
                <input type={showKey ? 'text' : 'password'} value={apiKey} onChange={e => setApiKey(e.target.value)} placeholder={configured ? `${s?.ai_api_key_masked}，留空不修改` : 'sk-...'} className={`${INPUT_CLS} pr-9`} />
                <button onClick={() => setShowKey(v => !v)} className="absolute right-2 top-1/2 -translate-y-1/2 text-muted/40 hover:text-muted" tabIndex={-1} aria-label={showKey ? '隱藏' : '顯示'}>
                  {showKey ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                </button>
              </div>
              <button onClick={() => handleTest(true)} disabled={testing || !apiKey} className="h-9 px-3 rounded-lg border border-border/50 text-xs text-secondary hover:text-accent hover:border-accent/30 disabled:opacity-40 transition-all flex items-center gap-1.5 shrink-0">
                {testing ? <Loader2 className="h-3 w-3 animate-spin" /> : <Wifi className="h-3 w-3" />}
                儲存並測試
              </button>
            </div>
          </Field>

          <div className="border-t border-border/20" />
          </>}

          <div className="space-y-2">
            <div className="flex items-center justify-between">
              <Field label="自訂 User-Agent" inline>
                <Toggle checked={customUa} onChange={() => setCustomUa(v => !v)} />
              </Field>
            </div>
            {customUa && (
              <div className="flex gap-2">
                <input type="text" value={userAgent} onChange={e => setUserAgent(e.target.value)} placeholder="貼上瀏覽器 User-Agent" className={`${INPUT_CLS} flex-1`} />
                <button type="button" onClick={genRandomUa} title="隨機產生瀏覽器 User-Agent" className="h-9 px-2.5 rounded-lg border border-border/50 text-xs text-secondary hover:text-accent hover:border-accent/30 transition-all flex items-center gap-1.5 shrink-0">
                  <Shuffle className="h-3 w-3" /> 隨機
                </button>
              </div>
            )}
          </div>

          <div className="border-t border-border/20 pt-4">
            <div className="grid grid-cols-2 gap-4">
              <Field label="輸出上限 max_tokens" hint="所有 AI 任務的輸出 token 上限,任務請求會被鉗制到此值;預設 8192">
                <input type="number" min={1} value={maxOutputTokens} onChange={e => setMaxOutputTokens(e.target.value)} placeholder="8192" className={INPUT_CLS} />
              </Field>
              <Field label="上下文視窗 (輸入上限)" hint="輸入估算超出此視窗時會報錯並提示調大;預設 32768">
                <input type="number" min={1} value={contextWindow} onChange={e => setContextWindow(e.target.value)} placeholder="32768" className={INPUT_CLS} />
              </Field>
            </div>
          </div>
        </div>
      </Card>

      <AiQuickEnableCard />
      <AutoAiExplainCard />
      <EventAiExplainCard />
      <AutoAdviceReflectionCard />
      <AiFeedbackSummaryCard />

      <div className="rounded-card border border-amber-400/20 bg-amber-400/[0.04] px-4 py-3 flex items-start gap-3">
        <Shield className="h-4 w-4 text-amber-400/70 mt-0.5 shrink-0" />
        <div className="text-xs text-amber-400/70 leading-relaxed">
          API Key 僅儲存在本機後端，前端只接收遮罩值，不會顯示原始憑證。
        </div>
      </div>

      <div className="flex gap-2">
        <button onClick={() => save.mutate()} disabled={save.isPending || !canSave} className="flex-1 h-10 rounded-xl bg-accent text-white text-sm font-semibold flex items-center justify-center gap-2 hover:bg-accent/90 disabled:opacity-40 transition-all">
          {save.isPending ? <Loader2 className="h-4 w-4 animate-spin" /> : saved ? <Check className="h-4 w-4" /> : <Save className="h-4 w-4" />}
          {save.isPending ? '儲存中…' : saved ? '已儲存' : (hasProfiles ? '儲存全域設定' : '儲存設定')}
        </button>
        {configured && !hasProfiles && (
          <button onClick={() => setConfirmClear(true)} disabled={clear.isPending} className="h-10 px-4 rounded-xl bg-elevated text-secondary hover:text-danger text-sm flex items-center justify-center gap-1.5 hover:bg-elevated/80 disabled:opacity-50 transition-all shrink-0" title="Clear AI provider configuration">
            <Trash2 className="h-4 w-4" />
            清空
          </button>
        )}
      </div>

      {confirmClear && (
        <Modal onClose={() => setConfirmClear(false)} ariaLabel="清空 AI 設定" overlayClassName="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm" panelClassName="w-[90vw] max-w-[380px] rounded-card border border-border bg-base shadow-2xl p-6">
            <h3 className="text-sm font-medium text-foreground mb-2">清空 AI 設定</h3>
            <p className="text-xs text-secondary mb-5 leading-relaxed">
              這會清空已儲存的 provider、API Key、API 位址、模型和相關 AI 設定。之後可以重新設定。
            </p>
            <div className="flex items-center justify-end gap-2">
              <button onClick={() => setConfirmClear(false)} className="px-3 py-1.5 rounded-btn bg-elevated text-secondary hover:bg-elevated/80 text-sm transition-colors">
                取消
              </button>
              <button onClick={() => clear.mutate()} disabled={clear.isPending} className="px-3 py-1.5 rounded-btn bg-danger/15 text-danger hover:bg-danger/25 text-sm font-medium transition-colors disabled:opacity-50">
                {clear.isPending ? '清空中…' : '確認'}
              </button>
            </div>
</Modal>
      )}
    </div>
  )
}

/** AI 剛設定好、兩個自動功能都還關著時，給一個一鍵全開的入口，不然大部分 AI 價值看不到。 */
function AiQuickEnableCard() {
  const qc = useQueryClient()
  const s = useSettings().data
  const configured = Boolean(s?.ai_configured ?? s?.has_ai_key)
  const bothOff = !s?.auto_ai_explain_enabled && !s?.event_ai_explain_enabled
  const enableAll = useMutation({
    mutationFn: async () => {
      await api.updateAutoAiExplain(true)
      try {
        await api.updateEventAiExplain(true)
      } catch (err) {
        // 第一步已成功: 讓設定頁重抓, 開關會如實顯示「盤後 AI 說明」已開、「提醒後 AI 解讀」未開
        throw new Error('「盤後自動 AI 說明」已開啟，但「提醒後 AI 解讀」開啟失敗：' + ((err as Error).message || '請稍後再試'), { cause: err })
      }
    },
    onSettled: () => qc.invalidateQueries({ queryKey: QK.settings }),
  })
  if (!configured || !bothOff) return null
  return (
    <div className="rounded-card border border-accent/40 bg-accent/5 px-4 py-3 flex flex-wrap items-center gap-3" aria-label="一鍵開啟 AI 自動功能">
      <div className="min-w-0 flex-1">
        <p className="text-sm font-medium text-foreground">AI 已可用，建議開啟兩個自動功能</p>
        <p className="text-xs text-muted">盤後自動為今日選股產生白話說明；提醒觸發後附上 AI 解讀。都只在背景補充說明，不影響規則與提醒本身。</p>
      </div>
      <button type="button" disabled={enableAll.isPending} onClick={() => enableAll.mutate()}
        className="inline-flex min-h-8 items-center rounded-btn bg-accent px-3 text-xs font-medium text-base disabled:opacity-50">
        {enableAll.isPending ? '開啟中…' : '一鍵開啟'}
      </button>
      {enableAll.isError && <p role="alert" className="text-xs text-danger">{enableAll.error?.message || '開啟失敗，請稍後再試。'}</p>}
    </div>
  )
}

/** 各模型「準／不準」統計：來自今日選股卡片上的一鍵回饋。 */
function AiFeedbackSummaryCard() {
  const summary = useQuery({ queryKey: ['taiwan-ai-feedback-summary'], queryFn: api.taiwanAiFeedbackSummary, staleTime: 60_000 })
  const data = summary.data
  return (
    <div className="rounded-card border border-border bg-surface/60 px-4 py-3 space-y-1.5" aria-label="AI 說明回饋統計">
      <p className="text-sm font-medium text-foreground">AI 說明準不準（你的回饋）</p>
      {summary.isError ? (
        <p role="alert" className="text-xs text-warning">回饋統計載入失敗，請稍後再試。</p>
      ) : !data || data.total === 0 ? (
        <p className="text-xs text-muted">還沒有回饋。到「今日選股」卡片展開 AI 白話說明，按「準」或「不準」就會累積到這裡。</p>
      ) : (
        <>
          <p className="text-xs text-muted">共 {data.total} 次回饋，{Math.round((data.helpful_ratio ?? 0) * 100)}% 覺得準。</p>
          <ul className="space-y-0.5 text-xs">
            {data.models.map(m => (
              <li key={m.model} className="flex items-center justify-between gap-2">
                <span className="truncate font-mono text-foreground">{m.model}</span>
                <span className="shrink-0 text-muted">準 {m.helpful}，不準 {m.not_helpful}{m.helpful_ratio != null && `，${Math.round(m.helpful_ratio * 100)}%`}</span>
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  )
}

function EventAiExplainCard() {
  const qc = useQueryClient()
  const enabled = Boolean(useSettings().data?.event_ai_explain_enabled)
  const toggle = useMutation({
    mutationFn: () => api.updateEventAiExplain(!enabled),
    onSuccess: () => qc.invalidateQueries({ queryKey: QK.settings }),
  })
  return (
    <div className="rounded-card border border-border bg-surface/60 px-4 py-3 space-y-1.5" aria-label="提醒後 AI 解讀">
      <div className="flex items-center justify-between gap-3">
        <div className="min-w-0">
          <p className="text-sm font-medium text-foreground">提醒觸發後附上 AI 解讀</p>
          <p className="text-xs text-muted">自動監控的承接／突破／失效提醒會先照原樣送出；開啟後，AI 另外補一則「發生什麼、為什麼重要、接下來看什麼」，只送 Telegram，把 LINE 每月有限的則數留給提醒本身。AI 不可用時只是不補，不影響原本提醒。</p>
        </div>
        <Toggle checked={enabled} onChange={() => !toggle.isPending && toggle.mutate()} />
      </div>
      {toggle.isError && <p role="alert" className="text-xs text-danger">儲存失敗，請稍後再試。</p>}
    </div>
  )
}

function AutoAdviceReflectionCard() {
  const qc = useQueryClient()
  const s = useSettings().data
  const enabled = Boolean(s?.auto_advice_reflection_enabled)
  const toggle = useMutation({
    mutationFn: () => api.updateAutoAdviceReflection(!enabled),
    onSuccess: () => qc.invalidateQueries({ queryKey: QK.settings }),
  })
  const last = s?.auto_advice_reflection_last_run
  const failed = Object.entries(last?.failed ?? {})
  return (
    <div className="rounded-card border border-border bg-surface/60 px-4 py-3 space-y-1.5" aria-label="盤後自動 AI 反省">
      <div className="flex items-center justify-between gap-3">
        <div className="min-w-0">
          <p className="text-sm font-medium text-foreground">盤後自動寫 AI 反省</p>
          <p className="text-xs text-muted">你產生過的「可依計畫進場」Advice，在交易計畫結束（停損、停利或到期）後，AI 會寫一段檢討和一條教訓；下次同一策略的 Advice 會讀到這些教訓。關閉時結算結果照常記錄，只是不寫檢討。</p>
        </div>
        <Toggle checked={enabled} onChange={() => !toggle.isPending && toggle.mutate()} />
      </div>
      <p role="note" className="text-xs text-warning">
        注意：開啟後 AI 會在盤後自動執行，不需要你按按鈕。每個結束的計畫呼叫 1 次、每天最多 10 次；雲端 AI 會計費或佔用訂閱額度。反省是事後解讀，不是績效保證，也不會改變策略規則與價位。
      </p>
      {toggle.isError && <p role="alert" className="text-xs text-danger">儲存失敗，請稍後再試。</p>}
      {last && (
        <p className="text-xs text-muted">
          {last.status === 'settled_only'
            ? `上次執行（${last.ran_at}）：${last.due ?? 0} 個計畫已結算，${last.reason === 'disabled' ? '開關關閉' : 'AI 未設定'}，未寫反省。`
            : `上次執行（${last.ran_at}）：待反省 ${last.due ?? 0} 個、寫成 ${last.reflected?.length ?? 0} 個、失敗 ${failed.length} 個（隔天自動重試）。`}
        </p>
      )}
    </div>
  )
}

function AutoAiExplainCard() {
  const qc = useQueryClient()
  const s = useSettings().data
  const enabled = Boolean(s?.auto_ai_explain_enabled)
  const toggle = useMutation({
    mutationFn: () => api.updateAutoAiExplain(!enabled),
    onSuccess: () => qc.invalidateQueries({ queryKey: QK.settings }),
  })
  const last = s?.auto_ai_explain_last_run
  const failed = Object.entries(last?.failed ?? {})
  return (
    <div className="rounded-card border border-border bg-surface/60 px-4 py-3 space-y-1.5" aria-label="盤後自動 AI 說明">
      <div className="flex items-center justify-between gap-3">
        <div className="min-w-0">
          <p className="text-sm font-medium text-foreground">盤後自動產生 AI 說明</p>
          <p className="text-xs text-muted">每日資料更新完成後，自動為今日選股前 5 檔產生 AI 白話說明並儲存；同一份資料不重複產生。需要本機或雲端 AI 已可用，後端沒開時不會執行。</p>
        </div>
        <Toggle checked={enabled} onChange={() => !toggle.isPending && toggle.mutate()} />
      </div>
      {toggle.isError && <p role="alert" className="text-xs text-danger">儲存失敗，請稍後再試。</p>}
      {enabled && (
        <p className="text-xs text-muted">
          {!last ? '尚未執行；下一次資料更新完成後會自動開始。'
            : last.status === 'no_candidates' ? `上次執行（${last.ran_at}）：今日沒有可用候選，未產生。`
            : last.status === 'ai_unavailable' ? `上次執行（${last.ran_at}）：AI 無法使用，未產生（${last.reason ?? '原因不明'}）。`
            : last.status === 'error' ? `上次執行（${last.ran_at}）失敗：${last.reason ?? '未知錯誤'}。`
            : `上次執行（${last.ran_at}）：新產生 ${last.generated?.length ?? 0} 檔、已有紀錄略過 ${last.skipped?.length ?? 0} 檔、失敗 ${failed.length} 檔。`}
        </p>
      )}
      {enabled && failed.length > 0 && (
        <p className="text-xs text-warning">失敗：{failed.map(([sym, why]) => `${sym}（${why}）`).join('、')}。可到今日選股卡片按「AI 白話說明」重試。</p>
      )}
    </div>
  )
}

// ===== 通用卡片(與 Keys 頁風格統一) =====

interface CardProps {
  icon: React.ComponentType<{ className?: string }>
  title: string
  right?: React.ReactNode
  children: React.ReactNode
}

function Card({ icon: Icon, title, right, children }: CardProps) {
  return (
    <section className="rounded-card border border-border bg-surface p-5">
      <div className="flex items-center justify-between mb-4">
        <div className="flex items-center gap-2.5">
          <Icon className="h-4 w-4 text-secondary" />
          <h2 className="text-sm font-medium text-foreground">{title}</h2>
        </div>
        {right}
      </div>
      {children}
    </section>
  )
}

// ===== 表單欄位(統一 label + 輸入框樣式) =====

function Field({ label, hint, inline, children }: {
  label: string
  hint?: string
  inline?: boolean
  children: React.ReactNode
}) {
  if (inline) {
    return (
      <div className="flex items-center justify-between gap-3">
        <div>
          <div className="text-xs text-muted/50 uppercase tracking-wider">{label}</div>
          {hint && <div className="text-xs text-muted mt-0.5">{hint}</div>}
        </div>
        {children}
      </div>
    )
  }
  return (
    <div className="space-y-1.5">
      <div className="text-xs text-muted/50 uppercase tracking-wider">{label}</div>
      {children}
      {hint && <div className="text-xs text-muted">{hint}</div>}
    </div>
  )
}

// ===== 開關 =====

function Toggle({ checked, onChange }: { checked: boolean; onChange: () => void }) {
  return (
    <button
      type="button"
      onClick={onChange}
      className={`relative inline-flex h-5 w-9 items-center rounded-full shrink-0 transition-colors duration-200 ${checked ? 'bg-accent' : 'bg-elevated'}`}
      aria-pressed={checked}
    >
      <span className={`inline-block h-3.5 w-3.5 rounded-full bg-white shadow-sm transition-transform duration-200 ${checked ? 'translate-x-[18px]' : 'translate-x-[3px]'}`} />
    </button>
  )
}
