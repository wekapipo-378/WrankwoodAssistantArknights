export type ActionKind = 'deploy' | 'skill' | 'retreat' | 'pause' | 'rate' | 'noop'
export type Direction = 'up' | 'down' | 'left' | 'right'
export type ClockMode = 'cost_bar' | 'logic_icon' | 'hybrid'
export type NegativeCostMode = 'auto' | 'on' | 'off'
export type EntryPauseTrigger = 'bar' | 'cap' | 'predict'
export type RateMode = 'auto' | 'manual'
export type ActionRunStatus = 'pending' | 'running' | 'ok' | 'failed' | 'skipped'

export interface EntryPauseConfig {
  enabled: boolean
  trigger: EntryPauseTrigger
  delay_s: number | null
  fallback_cap?: boolean
}

export interface LeadMsConfig {
  '1x': number
  '2x': number
  x1?: number
  x2?: number
}

export interface AxisSettings {
  cost_rates: number[]
  negative_cost: NegativeCostMode
  clock_mode: ClockMode
  default_2x: boolean
  start_pause: boolean
  end_pause: boolean
  pause_on_mark: boolean
  blind_step: boolean
  lead_ms: LeadMsConfig
  entry_pause: EntryPauseConfig
}

export interface AxisMeta {
  name: string
  stage_code: string
  author: string
  updated_at: string
}

export interface AxisAction {
  id: string
  frame: number
  frame_end: number | null
  kind: ActionKind
  unit: string | null
  alias: string | null
  pos: string | null
  dir: Direction | null
  enabled: boolean
  when: string | null
  rate_mode: RateMode | null
  rate_percent: number | null
  note: string
}

export interface AxisDocument {
  schema_version: 1
  meta: AxisMeta
  settings: AxisSettings
  actions: AxisAction[]
}

export interface ClockSnapshot {
  pkt_seq: number
  sample_ts: number
  frame: number
  uncertainty: number
  in_battle: boolean
  out_of_battle_s: number
  armed: boolean
  running: boolean | null
  speed_m: number
  bullet: boolean
  neg_cost: boolean
  phase: number | null
  cycle_len: number | null
  rate_percent: number | null
  bar_width: number | null
  warn: string
  source: string
}

export interface HudSnapshot {
  pkt_seq: number
  sample_ts: number
  running: boolean | null
  pause_drawn: boolean
  speed_m: number
  bullet: boolean
  speed_drawn: boolean
  start_screen: boolean
}

export interface OcrSnapshot {
  seq: number
  ts: number
  name: string | null
  hp_cur: number | null
  hp_max: number | null
  attack: number | null
  defense: number | null
  resist: number | null
  block: number | null
  cost: number | null
  deploy_left: number | null
}

export interface DeployedUnit {
  unit: string
  alias: string | null
  pos: string | null
  tile_pos: [number, number] | null
  view_front: [number, number] | null
  view_side: [number, number] | null
  direction: Direction | string | null
}

export interface ActionRuntimeResult {
  action_id: string
  status: ActionRunStatus | string
  actual_frame: number | null
  note: string
}

export interface ResourceMirrorPreset {
  id: string
  label: string
  prefix: string
}

export interface ResourceProgress {
  active: boolean
  stage: string
  percent: number | null
  message: string
}

export interface ResourcesStatus {
  present?: boolean
  ready?: boolean
  repo?: string
  path?: string
  has_git?: boolean
  has_git_dir?: boolean
  last_check?: number | null
  last_head?: string | null
  last_error?: string
  levels_ok?: boolean
  avatars_count?: number
  updated_at?: string
  mirror?: string
  mirrors?: ResourceMirrorPreset[]
  progress?: ResourceProgress
  [key: string]: unknown
}

export interface RuntimeStatePayload {
  phase: string
  running: boolean
  manual_paused: boolean
  recording?: boolean
  recorded_count?: number
  clock: ClockSnapshot
  hud: HudSnapshot
  ocr: OcrSnapshot
  deployed: DeployedUnit[]
  selected_unit: string | null
  current_action_id: string | null
  results: Record<string, ActionRuntimeResult>
  error: string
  game_window_found: boolean
}

export type WsStatePayload = RuntimeStatePayload

export interface RecordToggleResponse {
  ok: boolean
  recording: boolean
  recorded_count: number
}

export interface FullStateResponse extends RuntimeStatePayload {
  axis_path: string | null
  axis: AxisDocument | null
  custom_bindings: Record<string, unknown> | string[]
  resources: ResourcesStatus | null
}

export interface HealthResponse {
  ok: boolean
  version: string
  admin: boolean
}

export interface AxisFileItem {
  path: string
  name: string
  ext?: string
  type?: string
  stem?: string
  size: number
  mtime: number
  updated_at?: string
}

export interface MapTile {
  pos: string
  row: number
  col: number
  tile_pos: [number, number]
  tile_key: string
  height_type: number
  buildable_type: number | string
  view_front: [number, number]
  view_side: [number, number]
}

export interface MapTileTypeMeta {
  height_type: number
  buildable_type: number | string
  count: number
}

export interface MapPayload {
  code: string
  name: string
  width: number
  height: number
  aspect: number
  tiles: MapTile[][]
  tile_types: Record<string, MapTileTypeMeta>
}

export interface AxisMutationResponse {
  axis: AxisDocument
  warnings?: string[]
  map?: MapPayload | null
}

export interface RuntimeEventItem {
  id: number
  kind: string
  ts: number
  data: Record<string, unknown>
}

export interface SelfTestCheck {
  name: string
  ok: boolean
  detail: string
}

export interface SelfTestResponse {
  ok: boolean
  checks: SelfTestCheck[]
}

export type WsConnectionStatus = 'connecting' | 'open' | 'closed'

export type WsServerMessage =
  | { type: 'state'; payload: WsStatePayload }
  | { type: 'event'; payload: { kind: string; ts: number; data: Record<string, unknown> } }

export interface ToastItem {
  id: number
  level: 'info' | 'success' | 'warn' | 'error'
  message: string
}
