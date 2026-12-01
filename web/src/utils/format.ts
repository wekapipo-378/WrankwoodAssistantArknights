import type { ActionKind, AxisDocument, AxisAction, ClockMode, Direction } from '../types/waa'

export function frameToTimecode(frame: number | null | undefined, fps = 30): string {
  if (frame == null || !Number.isFinite(frame)) return '00:00:00'
  const sign = frame < 0 ? '-' : ''
  const abs = Math.abs(Math.trunc(frame))
  const ff = abs % fps
  const totalSec = Math.floor(abs / fps)
  const ss = totalSec % 60
  const mm = Math.floor(totalSec / 60)
  return `${sign}${String(mm).padStart(2, '0')}:${String(ss).padStart(2, '0')}:${String(ff).padStart(2, '0')}`
}

export function frameToMmSsDec(frame: number | null | undefined, fps = 30): string {
  if (frame == null || !Number.isFinite(frame)) return '00:00.0'
  const sign = frame < 0 ? '-' : ''
  const totalSec = Math.abs(frame) / fps
  const mm = Math.floor(totalSec / 60)
  const ss = totalSec - mm * 60
  const ssStr = ss.toFixed(1).padStart(4, '0')
  return `${sign}${String(mm).padStart(2, '0')}:${ssStr}`
}

export function baseFilename(path: string | null | undefined): string {
  if (!path) return ''
  const normalized = String(path).trim().replace(/[\\/]+$/, '')
  const parts = normalized.split(/[\\/]/)
  return parts[parts.length - 1] || normalized
}

export function stripAxisExtension(pathOrName: string | null | undefined): string {
  const base = baseFilename(pathOrName)
  return base.replace(/\.(json|xlsx)$/i, '')
}

export function formatTimestamp(ts: number): string {
  if (!ts || !Number.isFinite(ts)) return '--:--:--'
  // Support both unix seconds and milliseconds
  const ms = ts > 1e12 ? ts : ts * 1000
  const d = new Date(ms)
  const hh = String(d.getHours()).padStart(2, '0')
  const mm = String(d.getMinutes()).padStart(2, '0')
  const ss = String(d.getSeconds()).padStart(2, '0')
  const mmm = String(d.getMilliseconds()).padStart(3, '0')
  return `${hh}:${mm}:${ss}.${mmm}`
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return '0 B'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

export function formatFileTime(mtime: number): string {
  if (!mtime) return '-'
  const ms = mtime > 1e12 ? mtime : mtime * 1000
  const d = new Date(ms)
  const mo = String(d.getMonth() + 1).padStart(2, '0')
  const da = String(d.getDate()).padStart(2, '0')
  const hh = String(d.getHours()).padStart(2, '0')
  const mm = String(d.getMinutes()).padStart(2, '0')
  return `${d.getFullYear()}-${mo}-${da} ${hh}:${mm}`
}

export const ACTION_KIND_OPTIONS: Array<{
  value: ActionKind
  label: string
  short: string
  desc: string
  color: string
}> = [
  { value: 'deploy', label: '部署', short: '部署', desc: '从手牌拖放干员并选朝向', color: 'text-[#5b83a8]' },
  { value: 'skill', label: '技能', short: '技能', desc: '选中场上干员开启技能', color: 'text-[#c28b27]' },
  { value: 'retreat', label: '撤退', short: '撤退', desc: '选中场上干员执行撤退', color: 'text-[#c96f6f]' },
  { value: 'pause', label: '暂停', short: '暂停', desc: '停在此帧等待手动恢复', color: 'text-[#8ba09b]' },
  { value: 'rate', label: '回费', short: '回费', desc: '切换自动或手动回费速度', color: 'text-[#2e8f7e]' },
  { value: 'noop', label: '无操作', short: '无操作', desc: '仅作时间点标记与占位', color: 'text-[#a3b3ae]' },
]

export function actionKindLabel(kind: string | null | undefined): string {
  return ACTION_KIND_OPTIONS.find((k) => k.value === kind)?.label ?? (kind || '操作')
}

export function clockModeLabel(mode: string | null | undefined): string {
  return CLOCK_MODE_OPTIONS.find((m) => m.value === mode)?.label ?? (mode || '费用条')
}

export const DIRECTION_OPTIONS: Array<{ value: Direction; label: string; arrow: string }> = [
  { value: 'up', label: '上', arrow: '↑' },
  { value: 'down', label: '下', arrow: '↓' },
  { value: 'left', label: '左', arrow: '←' },
  { value: 'right', label: '右', arrow: '→' },
]

export function directionDisplay(dir: string | null | undefined): string {
  switch (dir) {
    case 'up':
    case '上':
      return '↑ 上'
    case 'down':
    case '下':
      return '↓ 下'
    case 'left':
    case '左':
      return '← 左'
    case 'right':
    case '右':
      return '→ 右'
    default:
      return '无'
  }
}

export const CLOCK_MODE_OPTIONS: Array<{ value: ClockMode; label: string; desc: string }> = [
  { value: 'cost_bar', label: '费用条', desc: '高精度费用条视觉主表' },
  { value: 'logic_icon', label: '暂停秒表', desc: '暂停键+倍速键1X逻辑积分' },
  { value: 'hybrid', label: '混合主备', desc: '费用条主校准 + 秒表失明补盲' },
]

export const CONDITION_PRESETS: Array<{ label: string; expr: string; stage: 'pre' | 'unit' }> = [
  { label: '血量 < 100', expr: 'hp_cur < 100', stage: 'unit' },
  { label: '血量 < 50%', expr: 'hp_cur < hp_max * 0.5', stage: 'unit' },
  { label: '费用 >= 15', expr: 'cost >= 15', stage: 'pre' },
  { label: '费用 >= 20', expr: 'cost >= 20', stage: 'pre' },
  { label: '剩余放置 >= 1', expr: 'deploy_left >= 1', stage: 'pre' },
  { label: '上一步成功', expr: 'prev_ok', stage: 'pre' },
  { label: '上一步失败', expr: 'not prev_ok', stage: 'pre' },
  { label: '处于子弹时间', expr: 'bullet', stage: 'pre' },
  { label: '处于负费', expr: 'neg_cost', stage: 'pre' },
]

export function newActionId(): string {
  const rand = Math.random().toString(16).slice(2, 10)
  return `act_${rand}`
}

export function createEmptyAction(frame = 0): AxisAction {
  return {
    id: newActionId(),
    frame,
    frame_end: null,
    kind: 'deploy',
    unit: '',
    alias: null,
    pos: null,
    dir: 'right',
    enabled: true,
    when: null,
    rate_mode: null,
    rate_percent: null,
    note: '',
  }
}

export function createDefaultAxis(name = '未命名轴', stageCode = ''): AxisDocument {
  return {
    schema_version: 1,
    meta: {
      name,
      stage_code: stageCode,
      author: '',
      updated_at: '',
    },
    settings: {
      cost_rates: [100.0],
      negative_cost: 'auto',
      clock_mode: 'cost_bar',
      default_2x: false,
      start_pause: false,
      end_pause: true,
      pause_on_mark: true,
      blind_step: false,
      lead_ms: { '1x': 133, '2x': 83 },
      entry_pause: {
        enabled: false,
        trigger: 'cap',
        delay_s: null,
        fallback_cap: true,
      },
    },
    actions: [],
  }
}

export function normalizeAxisDocument(doc: AxisDocument): AxisDocument {
  const leadRaw = doc.settings?.lead_ms
  const x1 = leadRaw?.['1x'] ?? leadRaw?.x1 ?? 133
  const x2 = leadRaw?.['2x'] ?? leadRaw?.x2 ?? 83

  return {
    schema_version: 1,
    meta: {
      name: doc.meta?.name ?? '',
      stage_code: doc.meta?.stage_code ?? '',
      author: doc.meta?.author ?? '',
      updated_at: doc.meta?.updated_at ?? '',
    },
    settings: {
      cost_rates: Array.isArray(doc.settings?.cost_rates) && doc.settings.cost_rates.length > 0
        ? doc.settings.cost_rates.map((n) => Number(n))
        : [100.0],
      negative_cost: doc.settings?.negative_cost ?? 'auto',
      clock_mode: doc.settings?.clock_mode ?? 'cost_bar',
      default_2x: Boolean(doc.settings?.default_2x),
      start_pause: Boolean(doc.settings?.start_pause),
      end_pause: doc.settings?.end_pause ?? true,
      pause_on_mark: doc.settings?.pause_on_mark ?? true,
      blind_step: Boolean(doc.settings?.blind_step),
      lead_ms: {
        '1x': Number(x1),
        '2x': Number(x2),
      },
      entry_pause: {
        enabled: Boolean(doc.settings?.entry_pause?.enabled),
        trigger: doc.settings?.entry_pause?.trigger ?? 'cap',
        delay_s: doc.settings?.entry_pause?.delay_s ?? null,
        fallback_cap: doc.settings?.entry_pause?.fallback_cap ?? true,
      },
    },
    actions: Array.isArray(doc.actions)
      ? doc.actions.map((a) => ({
          id: a.id || newActionId(),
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
        }))
      : [],
  }
}

export function directionArrow(dir: string | null | undefined): string {
  switch (dir) {
    case 'up':
    case '上':
      return '↑'
    case 'down':
    case '下':
      return '↓'
    case 'left':
    case '左':
      return '←'
    case 'right':
    case '右':
      return '→'
    default:
      return ''
  }
}
