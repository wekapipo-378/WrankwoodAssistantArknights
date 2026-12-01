import { computed, reactive, ref } from 'vue'
import { ApiError, api } from '../api/client'
import { WaaWsClient } from '../api/ws'
import type {
  ActionRuntimeResult,
  AxisAction,
  AxisDocument,
  ClockMode,
  ClockSnapshot,
  DeployedUnit,
  HealthResponse,
  HudSnapshot,
  MapPayload,
  OcrSnapshot,
  ResourceProgress,
  ResourcesStatus,
  RuntimeEventItem,
  RuntimeStatePayload,
  ToastItem,
  WsConnectionStatus,
} from '../types/waa'
import {
  baseFilename,
  clockModeLabel,
  createDefaultAxis,
  createEmptyAction,
  newActionId,
  normalizeAxisDocument,
} from '../utils/format'

const MAX_EVENTS = 400

function defaultClock(): ClockSnapshot {
  return {
    pkt_seq: 0,
    sample_ts: 0,
    frame: 0,
    uncertainty: 0,
    in_battle: false,
    out_of_battle_s: 0,
    armed: false,
    running: null,
    speed_m: 1.0,
    bullet: false,
    neg_cost: false,
    phase: null,
    cycle_len: null,
    rate_percent: null,
    bar_width: null,
    warn: '',
    source: 'cost_bar',
  }
}

function defaultHud(): HudSnapshot {
  return {
    pkt_seq: 0,
    sample_ts: 0,
    running: null,
    pause_drawn: false,
    speed_m: 1.0,
    bullet: false,
    speed_drawn: false,
    start_screen: false,
  }
}

function defaultOcr(): OcrSnapshot {
  return {
    seq: 0,
    ts: 0,
    name: null,
    hp_cur: null,
    hp_max: null,
    attack: null,
    defense: null,
    resist: null,
    block: null,
    cost: null,
    deploy_left: null,
  }
}

const health = ref<HealthResponse | null>(null)
const wsStatus = ref<WsConnectionStatus>('connecting')
const busy = ref(false)
const syncPending = ref(false)
const dirty = ref(false)

const runtime = reactive({
  phase: 'idle',
  running: false,
  manual_paused: false,
  recording: false,
  recorded_count: 0,
  clock: defaultClock(),
  hud: defaultHud(),
  ocr: defaultOcr(),
  deployed: [] as DeployedUnit[],
  selected_unit: null as string | null,
  current_action_id: null as string | null,
  results: {} as Record<string, ActionRuntimeResult>,
  error: '',
  game_window_found: false,
  axis_path: null as string | null,
  custom_bindings: {} as Record<string, unknown>,
  resources: null as ResourcesStatus | null,
})

const axis = ref<AxisDocument>(createDefaultAxis())
const mapData = ref<MapPayload | null>(null)
const mapLoading = ref(false)
const mapError = ref('')

const selectedActionId = ref<string | null>(null)
const events = ref<RuntimeEventItem[]>([])
const toasts = ref<ToastItem[]>([])
const resourceProgress = ref<ResourceProgress>({
  active: false,
  stage: 'idle',
  percent: null,
  message: '',
})
const resourceDoneSeq = ref(0)
const lastResourceMessage = ref('')
const lastResourceError = ref(false)
let lastResourceEventTs = 0

export function setResourceProgress(next: Partial<ResourceProgress>): void {
  resourceProgress.value = {
    active: next.active ?? resourceProgress.value.active,
    stage: next.stage ?? resourceProgress.value.stage,
    percent: next.percent !== undefined ? next.percent : resourceProgress.value.percent,
    message: next.message ?? resourceProgress.value.message,
  }
}

let eventSeq = 1
let toastSeq = 1
let syncTimer: number | null = null
let wsClient: WaaWsClient | null = null

export function pushToast(level: ToastItem['level'], message: string, durationMs = 3600): void {
  const id = toastSeq++
  toasts.value.push({ id, level, message })
  if (toasts.value.length > 5) {
    toasts.value.shift()
  }
  window.setTimeout(() => {
    const idx = toasts.value.findIndex((t) => t.id === id)
    if (idx !== -1) toasts.value.splice(idx, 1)
  }, durationMs)
}

export function dismissToast(id: number): void {
  const idx = toasts.value.findIndex((t) => t.id === id)
  if (idx !== -1) toasts.value.splice(idx, 1)
}

function normalizeBindings(raw: Record<string, unknown> | string[] | null | undefined): Record<string, unknown> {
  if (!raw) return {}
  if (Array.isArray(raw)) {
    const out: Record<string, unknown> = {}
    for (const item of raw) {
      out[String(item)] = true
    }
    return out
  }
  return { ...raw }
}

function applyRuntimePayload(payload: RuntimeStatePayload): void {
  runtime.phase = payload.phase ?? 'idle'
  runtime.running = Boolean(payload.running)
  runtime.manual_paused = Boolean(payload.manual_paused)
  if (payload.recording !== undefined) {
    runtime.recording = Boolean(payload.recording)
  }
  if (typeof payload.recorded_count === 'number') {
    runtime.recorded_count = payload.recorded_count
  }
  if (payload.clock) runtime.clock = payload.clock
  if (payload.hud) runtime.hud = payload.hud
  if (payload.ocr) runtime.ocr = payload.ocr
  runtime.deployed = Array.isArray(payload.deployed) ? payload.deployed : []
  runtime.selected_unit = payload.selected_unit ?? null
  runtime.current_action_id = payload.current_action_id ?? null
  runtime.results = payload.results ? { ...payload.results } : {}
  runtime.error = payload.error ?? ''
  runtime.game_window_found = Boolean(payload.game_window_found)
}

function pushEvent(kind: string, ts: number, data: Record<string, unknown>): void {
  events.value.push({
    id: eventSeq++,
    kind,
    ts,
    data,
  })
  if (events.value.length > MAX_EVENTS) {
    events.value.splice(0, events.value.length - MAX_EVENTS)
  }
}

export function clearEvents(): void {
  events.value = []
}

export function clearResults(): void {
  runtime.results = {}
}

export async function fetchMap(stageCode: string, silent = false): Promise<void> {
  const code = stageCode.trim()
  if (!code) {
    mapData.value = null
    mapError.value = ''
    return
  }
  mapLoading.value = true
  mapError.value = ''
  try {
    mapData.value = await api.getMap(code)
  } catch (err) {
    mapData.value = null
    const msg = err instanceof Error ? err.message : '加载地图失败'
    mapError.value = msg
    if (!silent) pushToast('warn', `地图加载失败 (${code}): ${msg}`)
  } finally {
    mapLoading.value = false
  }
}

export async function refreshFullState(preserveLocalAxisIfDirty = false): Promise<void> {
  try {
    const st = await api.getState()
    applyRuntimePayload(st)
    runtime.axis_path = st.axis_path ?? null
    runtime.custom_bindings = normalizeBindings(st.custom_bindings)
    runtime.resources = st.resources ?? null
    const serverProg = st.resources?.progress
    if (serverProg && typeof serverProg === 'object') {
      const serverActive = Boolean(serverProg.active)
      const nowMs = Date.now()
      // Sync active server progress (e.g. after page reload) or clear stale active flag if WS missed done
      if (serverActive || (resourceProgress.value.active && nowMs - lastResourceEventTs > 1500)) {
        resourceProgress.value = {
          active: serverActive,
          stage: typeof serverProg.stage === 'string' ? serverProg.stage : 'idle',
          percent: typeof serverProg.percent === 'number' ? serverProg.percent : null,
          message: typeof serverProg.message === 'string' ? serverProg.message : '',
        }
        if (!serverActive && serverProg.message) {
          lastResourceMessage.value = String(serverProg.message)
          lastResourceError.value = serverProg.stage === 'error'
          resourceDoneSeq.value += 1
        }
      }
    }

    if (st.axis && (!preserveLocalAxisIfDirty || !dirty.value)) {
      axis.value = normalizeAxisDocument(st.axis)
      dirty.value = false
      if (
        selectedActionId.value &&
        !axis.value.actions.some((a) => a.id === selectedActionId.value)
      ) {
        selectedActionId.value = axis.value.actions[0]?.id ?? null
      } else if (!selectedActionId.value && axis.value.actions.length > 0) {
        selectedActionId.value = axis.value.actions[0].id
      }
      const code = axis.value.meta.stage_code
      if (code && mapData.value?.code !== code) {
        void fetchMap(code, true)
      }
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : '无法获取后端状态'
    pushToast('error', `状态同步失败: ${msg}`)
  }
}

export async function fetchHealth(): Promise<void> {
  try {
    health.value = await api.health()
  } catch {
    health.value = null
  }
}

export function scheduleAxisSync(immediate = false): void {
  dirty.value = true
  if (syncTimer !== null) {
    window.clearTimeout(syncTimer)
    syncTimer = null
  }
  if (immediate) {
    void syncAxisToBackend(true)
    return
  }
  syncTimer = window.setTimeout(() => {
    syncTimer = null
    void syncAxisToBackend(true)
  }, 450)
}

export async function syncAxisToBackend(silent = false): Promise<boolean> {
  if (syncTimer !== null) {
    window.clearTimeout(syncTimer)
    syncTimer = null
  }
  syncPending.value = true
  try {
    const res = await api.updateCurrentAxis(axis.value)
    if (res.map !== undefined) {
      mapData.value = res.map ?? null
      mapError.value = ''
    }
    if (!silent) pushToast('success', '轴修改已同步到运行引擎')
    return true
  } catch (err) {
    const msg =
      err instanceof ApiError && err.issues.length > 0
        ? err.issues[0]
        : err instanceof Error
          ? err.message
          : '同步轴失败'
    if (!silent) pushToast('error', `同步轴失败: ${msg}`)
    return false
  } finally {
    syncPending.value = false
  }
}

export function applyLoadedAxis(
  doc: AxisDocument,
  map?: MapPayload | null,
  axisPath?: string | null,
  warnings?: string[],
): void {
  axis.value = normalizeAxisDocument(doc)
  dirty.value = false
  if (axisPath !== undefined) {
    runtime.axis_path = axisPath
  }
  selectedActionId.value = axis.value.actions[0]?.id ?? null
  if (map !== undefined && map !== null) {
    mapData.value = map
    mapError.value = ''
  } else if (axis.value.meta.stage_code) {
    void fetchMap(axis.value.meta.stage_code, true)
  } else {
    mapData.value = null
  }
  if (warnings && warnings.length > 0) {
    pushToast('warn', `导入提示 (${warnings.length}条): ${warnings[0]}`, 5000)
  }
}

export async function saveCurrentAxis(customPath?: string): Promise<string | null> {
  busy.value = true
  try {
    const res = await api.saveAxis({
      path: customPath || runtime.axis_path || undefined,
      axis: axis.value,
    })
    runtime.axis_path = res.path
    dirty.value = false
    pushToast('success', `已保存轴文件：${baseFilename(res.path)}`)
    return res.path
  } catch (err) {
    const msg = err instanceof Error ? err.message : '保存失败'
    pushToast('error', `保存失败: ${msg}`)
    return null
  } finally {
    busy.value = false
  }
}

export function addAction(afterSelected = true): AxisAction {
  const actions = axis.value.actions
  const selIdx = selectedActionId.value
    ? actions.findIndex((a) => a.id === selectedActionId.value)
    : -1
  let defaultFrame: number
  if (afterSelected && selIdx >= 0) {
    defaultFrame = Math.max(0, actions[selIdx].frame + 30)
  } else if (actions.length > 0) {
    defaultFrame = Math.max(0, actions[actions.length - 1].frame + 30)
  } else if (runtime.clock.in_battle || runtime.clock.frame > 0) {
    defaultFrame = Math.max(0, runtime.clock.frame)
  } else {
    defaultFrame = 30
  }
  const item = createEmptyAction(defaultFrame)
  if (afterSelected && selIdx >= 0) {
    actions.splice(selIdx + 1, 0, item)
  } else {
    actions.push(item)
  }
  selectedActionId.value = item.id
  scheduleAxisSync()
  return item
}

export function duplicateAction(id: string): void {
  const idx = axis.value.actions.findIndex((a) => a.id === id)
  if (idx < 0) return
  const src = axis.value.actions[idx]
  const copy: AxisAction = {
    ...src,
    id: createEmptyAction(src.frame).id,
  }
  axis.value.actions.splice(idx + 1, 0, copy)
  selectedActionId.value = copy.id
  scheduleAxisSync()
}

export function removeAction(id: string): void {
  const idx = axis.value.actions.findIndex((a) => a.id === id)
  if (idx < 0) return
  axis.value.actions.splice(idx, 1)
  if (selectedActionId.value === id) {
    const next = axis.value.actions[Math.min(idx, axis.value.actions.length - 1)]
    selectedActionId.value = next?.id ?? null
  }
  scheduleAxisSync()
}

export function sortActionsByFrame(): void {
  axis.value.actions.sort((a, b) => a.frame - b.frame)
  scheduleAxisSync()
  pushToast('info', '已按起始帧号升序排列')
}

export function assignTileToSelectedAction(pos: string): boolean {
  if (!selectedActionId.value) {
    if (axis.value.actions.length === 0) {
      const created = addAction(false)
      created.pos = pos
      scheduleAxisSync()
      pushToast('info', `已新建动作并填入坐标 ${pos}`)
      return true
    }
    selectedActionId.value = axis.value.actions[0].id
  }
  const target = axis.value.actions.find((a) => a.id === selectedActionId.value)
  if (!target) return false
  target.pos = pos
  scheduleAxisSync()
  return true
}

export async function runStart(startFrame?: number): Promise<void> {
  busy.value = true
  try {
    if (dirty.value) {
      const ok = await syncAxisToBackend(true)
      if (!ok) return
    }
    await api.runStart({
      start_frame: startFrame,
      clock_mode: axis.value.settings.clock_mode,
    })
    pushToast('success', '已启动轴执行')
  } catch (err) {
    const msg = err instanceof Error ? err.message : '启动失败'
    pushToast('error', `启动失败: ${msg}`)
  } finally {
    busy.value = false
  }
}

export async function runStop(): Promise<void> {
  try {
    await api.runStop()
    pushToast('info', '已停止运行')
  } catch (err) {
    pushToast('error', `停止失败: ${err instanceof Error ? err.message : ''}`)
  }
}

export async function runTogglePause(): Promise<void> {
  try {
    if (dirty.value && runtime.manual_paused) {
      await syncAxisToBackend(true)
    }
    await api.runTogglePause()
  } catch (err) {
    pushToast('error', `暂停/继续失败: ${err instanceof Error ? err.message : ''}`)
  }
}

function normalizeRecordedAction(raw: Record<string, unknown>): AxisAction {
  const a = raw as Partial<AxisAction>
  return {
    id: typeof a.id === 'string' && a.id ? a.id : newActionId(),
    frame: Number(a.frame) || 0,
    frame_end: a.frame_end == null ? null : Number(a.frame_end),
    kind: a.kind || 'noop',
    unit: a.unit ?? null,
    alias: a.alias ?? null,
    pos: a.pos ?? null,
    dir: a.dir ?? null,
    enabled: a.enabled ?? true,
    when: a.when ?? null,
    rate_mode: a.rate_mode ?? null,
    rate_percent: a.rate_percent == null ? null : Number(a.rate_percent),
    note: a.note ?? '',
  }
}

function applyRecordedOp(data: Record<string, unknown>): void {
  if (typeof data.recorded_count === 'number') {
    runtime.recorded_count = data.recorded_count
  }
  const rawAction = data.action
  if (rawAction && typeof rawAction === 'object' && !Array.isArray(rawAction)) {
    const action = normalizeRecordedAction(rawAction as Record<string, unknown>)
    const idx = axis.value.actions.findIndex((item) => item.id === action.id)
    if (idx >= 0) {
      axis.value.actions.splice(idx, 1, action)
    } else {
      axis.value.actions.push(action)
    }
    selectedActionId.value = action.id
    return
  }
  void refreshFullState(false)
}

export async function runMark(): Promise<void> {
  try {
    await api.runMark()
    pushToast('success', `已记录当前帧 #${runtime.clock.frame}`)
    // Refresh axis to pull newly appended mark row if backend modifies axis
    window.setTimeout(() => {
      void refreshFullState(false)
    }, 180)
  } catch (err) {
    pushToast('error', `记帧失败: ${err instanceof Error ? err.message : ''}`)
  }
}

export async function toggleRecording(): Promise<void> {
  busy.value = true
  try {
    if (runtime.recording) {
      const res = await api.stopRecording()
      runtime.recording = Boolean(res.recording)
      if (typeof res.recorded_count === 'number') {
        runtime.recorded_count = res.recorded_count
      }
      pushToast('info', `已停止录轴（共记录 ${runtime.recorded_count} 条动作）`)
      void refreshFullState(false)
    } else {
      if (dirty.value) {
        const ok = await syncAxisToBackend(true)
        if (!ok) return
      }
      const res = await api.startRecording()
      runtime.recording = Boolean(res.recording ?? true)
      runtime.recorded_count = typeof res.recorded_count === 'number' ? res.recorded_count : 0
      pushToast('success', '已开始自动录轴，直接在游戏中操作即可实时生成轴')
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : '录轴切换失败'
    pushToast('error', `录轴失败: ${msg}`)
  } finally {
    busy.value = false
  }
}

export async function setClockMode(mode: ClockMode): Promise<void> {
  axis.value.settings.clock_mode = mode
  scheduleAxisSync(true)
  try {
    await api.calibrateClock({ mode })
    pushToast('info', `时钟模式已切换为：${clockModeLabel(mode)}`)
  } catch (err) {
    pushToast('error', `切换时钟模式失败: ${err instanceof Error ? err.message : ''}`)
  }
}

export function initWaaStore(): void {
  void fetchHealth()
  void refreshFullState(false)

  if (!wsClient) {
    wsClient = new WaaWsClient({
      onStatus(status) {
        const prev = wsStatus.value
        wsStatus.value = status
        if (status === 'open' && prev !== 'open') {
          void refreshFullState(true)
        }
      },
      onMessage(msg) {
        if (msg.type === 'state') {
          applyRuntimePayload(msg.payload)
        } else if (msg.type === 'event') {
          const kind = msg.payload.kind
          const data = msg.payload.data || {}
          if (kind === 'resource_progress') {
            lastResourceEventTs = Date.now()
            resourceProgress.value = {
              active: data.active !== undefined ? Boolean(data.active) : true,
              stage: typeof data.stage === 'string' ? data.stage : 'downloading',
              percent: typeof data.percent === 'number' ? data.percent : null,
              message: typeof data.message === 'string' ? data.message : '',
            }
            return
          }
          pushEvent(kind, msg.payload.ts, data)
          if (kind === 'resource_done') {
            lastResourceEventTs = Date.now()
            const status = typeof data.status === 'string' ? data.status : ''
            const msgText =
              typeof data.message === 'string' && data.message
                ? data.message
                : status === 'error'
                  ? '游戏资源更新失败'
                  : '游戏资源同步完成'
            const isErr = status === 'error'
            resourceProgress.value = {
              active: false,
              stage: isErr ? 'error' : 'done',
              percent: isErr ? null : 100,
              message: msgText,
            }
            lastResourceMessage.value = msgText
            lastResourceError.value = isErr
            pushToast(isErr ? 'error' : 'success', msgText)
            resourceDoneSeq.value += 1
            void refreshFullState(true)
          } else if (kind === 'resources_updated') {
            if (!resourceProgress.value.active) {
              void refreshFullState(true)
            }
          } else if (
            kind === 'mark' ||
            kind === 'frame_marked' ||
            kind === 'mark_frame' ||
            kind === 'axis_updated'
          ) {
            void refreshFullState(false)
          } else if (kind === 'record_op') {
            applyRecordedOp(data)
          } else if (kind === 'record_start') {
            runtime.recording = true
            if (typeof data.recorded_count === 'number') {
              runtime.recorded_count = data.recorded_count
            }
          } else if (kind === 'record_stop') {
            runtime.recording = false
            if (typeof data.recorded_count === 'number') {
              runtime.recorded_count = data.recorded_count
            }
            void refreshFullState(false)
          }
          if (kind === 'error' && data.message) {
            pushToast('error', String(data.message))
          }
        }
      },
    })
    wsClient.connect()
  }
}

export function disposeWaaStore(): void {
  wsClient?.disconnect()
  wsClient = null
}

const referencedUnits = computed(() => {
  const seen = new Set<string>()
  const list: string[] = []
  for (const a of axis.value.actions) {
    const u = (a.unit || '').trim()
    if (u && !seen.has(u)) {
      seen.add(u)
      list.push(u)
    }
  }
  return list
})

const selectedAction = computed(
  () => axis.value.actions.find((a) => a.id === selectedActionId.value) ?? null,
)

export function useWaaStore() {
  return {
    health,
    wsStatus,
    busy,
    syncPending,
    dirty,
    runtime,
    axis,
    mapData,
    mapLoading,
    mapError,
    selectedActionId,
    selectedAction,
    referencedUnits,
    events,
    toasts,
    resourceProgress,
    resourceDoneSeq,
    lastResourceMessage,
    lastResourceError,
  }
}
