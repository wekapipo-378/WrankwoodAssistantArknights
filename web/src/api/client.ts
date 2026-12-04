import type {
  AxisDocument,
  AxisFileItem,
  AxisMutationResponse,
  ClockMode,
  FullStateResponse,
  HealthResponse,
  MapPayload,
  RecordToggleResponse,
  SelfTestResponse,
} from '../types/waa'

export class ApiError extends Error {
  status: number
  issues: string[]
  rawDetail: unknown

  constructor(message: string, status: number, issues: string[] = [], rawDetail?: unknown) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.issues = issues
    this.rawDetail = rawDetail
  }
}

async function parseErrorResponse(res: Response): Promise<ApiError> {
  const status = res.status
  try {
    const body = await res.json()
    const detail = body?.detail
    if (detail && typeof detail === 'object') {
      const msg = typeof detail.message === 'string' ? detail.message : `请求失败 (${status})`
      const issues = Array.isArray(detail.issues)
        ? detail.issues.map((item: unknown) => String(item))
        : []
      return new ApiError(msg, status, issues, detail)
    }
    if (typeof detail === 'string') {
      return new ApiError(detail, status, [detail], detail)
    }
    if (Array.isArray(detail)) {
      const issues = detail.map((d: Record<string, unknown>) => {
        const loc = Array.isArray(d.loc) ? d.loc.join('.') : ''
        const msg = String(d.msg ?? '')
        return loc ? `${loc}: ${msg}` : msg
      })
      return new ApiError(issues[0] || `请求校验失败 (${status})`, status, issues, detail)
    }
    if (typeof body?.message === 'string') {
      return new ApiError(body.message, status, [body.message], body)
    }
  } catch {
    // ignore JSON parse failure
  }
  return new ApiError(`HTTP ${status} ${res.statusText || ''}`.trim(), status)
}

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const headers: Record<string, string> = {
    Accept: 'application/json',
    ...((init?.headers as Record<string, string>) || {}),
  }
  if (init?.body && !(init.body instanceof FormData) && !headers['Content-Type']) {
    headers['Content-Type'] = 'application/json'
  }
  const res = await fetch(url, { ...init, headers })
  if (!res.ok) {
    throw await parseErrorResponse(res)
  }
  if (res.status === 204) {
    return {} as T
  }
  return (await res.json()) as T
}

export interface NavConfig {
  auto_restart: boolean
  practice: boolean
  leak_limit: number
}

export const api = {
  getNavConfig(): Promise<NavConfig> {
    return requestJson<NavConfig>('/api/nav/config')
  },

  putNavConfig(cfg: NavConfig): Promise<NavConfig> {
    return requestJson<NavConfig>('/api/nav/config', {
      method: 'PUT',
      body: JSON.stringify(cfg),
    })
  },

  health(): Promise<HealthResponse> {
    return requestJson<HealthResponse>('/healthz')
  },

  getState(): Promise<FullStateResponse> {
    return requestJson<FullStateResponse>('/api/state')
  },

  listAxes(): Promise<{ files: AxisFileItem[] }> {
    return requestJson<{ files: AxisFileItem[] }>('/api/axes')
  },

  loadAxis(path: string): Promise<AxisMutationResponse> {
    return requestJson<AxisMutationResponse>('/api/axes/load', {
      method: 'POST',
      body: JSON.stringify({ path }),
    })
  },

  newAxis(name: string, stage_code: string): Promise<AxisMutationResponse> {
    return requestJson<AxisMutationResponse>('/api/axes/new', {
      method: 'POST',
      body: JSON.stringify({ name, stage_code }),
    })
  },

  updateCurrentAxis(axis: AxisDocument): Promise<AxisMutationResponse> {
    return requestJson<AxisMutationResponse>('/api/axes/current', {
      method: 'PUT',
      body: JSON.stringify(axis),
    })
  },

  saveAxis(payload: { path?: string; axis?: AxisDocument }): Promise<{ path: string }> {
    return requestJson<{ path: string }>('/api/axes/save', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
  },

  importJson(raw: string): Promise<AxisMutationResponse> {
    return requestJson<AxisMutationResponse>('/api/axes/import-json', {
      method: 'POST',
      body: JSON.stringify({ raw }),
    })
  },

  importXlsxFile(file: File): Promise<AxisMutationResponse> {
    const fd = new FormData()
    fd.append('file', file)
    return requestJson<AxisMutationResponse>('/api/axes/import-xlsx', {
      method: 'POST',
      body: fd,
    })
  },

  importXlsxPath(path: string): Promise<AxisMutationResponse> {
    return requestJson<AxisMutationResponse>('/api/axes/import-xlsx', {
      method: 'POST',
      body: JSON.stringify({ path }),
    })
  },

  exportReport(path?: string): Promise<{ path: string }> {
    return requestJson<{ path: string }>('/api/axes/export-report', {
      method: 'POST',
      body: JSON.stringify(path ? { path } : {}),
    })
  },

  getAiPrompt(): Promise<{ prompt: string }> {
    return requestJson<{ prompt: string }>('/api/axes/ai-prompt')
  },

  getMap(stageCode: string): Promise<MapPayload> {
    return requestJson<MapPayload>(`/api/map/${encodeURIComponent(stageCode)}`)
  },

  runStart(payload?: { start_frame?: number; clock_mode?: ClockMode }): Promise<unknown> {
    return requestJson('/api/run/start', {
      method: 'POST',
      body: JSON.stringify(payload ?? {}),
    })
  },

  runStop(): Promise<unknown> {
    return requestJson('/api/run/stop', { method: 'POST' })
  },

  runPause(): Promise<unknown> {
    return requestJson('/api/run/pause', { method: 'POST' })
  },

  runResume(): Promise<unknown> {
    return requestJson('/api/run/resume', { method: 'POST' })
  },

  runTogglePause(): Promise<unknown> {
    return requestJson('/api/run/toggle-pause', { method: 'POST' })
  },

  runMark(): Promise<unknown> {
    return requestJson('/api/run/mark', { method: 'POST' })
  },

  startRecording(): Promise<RecordToggleResponse> {
    return requestJson<RecordToggleResponse>('/api/record/start', { method: 'POST' })
  },

  stopRecording(): Promise<RecordToggleResponse> {
    return requestJson<RecordToggleResponse>('/api/record/stop', { method: 'POST' })
  },

  calibrateClock(payload: {
    frame?: number | null
    offset?: number | null
    mode?: ClockMode | null
  }): Promise<unknown> {
    return requestJson('/api/clock/calibrate', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
  },

  cardPreviewUrl(): string {
    return `/api/cards/preview?t=${Date.now()}`
  },

  bindCard(payload: { unit: string; x: number; y: number; w: number; h: number }): Promise<unknown> {
    return requestJson('/api/cards/bind', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
  },

  unbindCard(unit: string): Promise<unknown> {
    return requestJson(`/api/cards/bind/${encodeURIComponent(unit)}`, {
      method: 'DELETE',
    })
  },

  updateResources(
    payload?: boolean | { force?: boolean; mirror?: string | null; async_run?: boolean },
  ): Promise<Record<string, unknown>> {
    const body =
      typeof payload === 'boolean'
        ? { force: payload }
        : {
            force: payload?.force ?? true,
            ...(payload?.mirror !== undefined ? { mirror: payload.mirror } : {}),
            ...(payload?.async_run !== undefined ? { async_run: payload.async_run } : {}),
          }
    return requestJson<Record<string, unknown>>('/api/resources/update', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  },

  selftest(): Promise<SelfTestResponse> {
    return requestJson<SelfTestResponse>('/api/selftest')
  },
}
