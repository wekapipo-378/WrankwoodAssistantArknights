<script setup lang="ts">
import { computed, ref } from 'vue'
import { api } from '../api/client'
import {
  pushToast,
  refreshFullState,
  runStart,
  useWaaStore,
} from '../stores/waaStore'
import { clockModeLabel, frameToMmSsDec } from '../utils/format'

const emit = defineEmits<{
  started: []
}>()

const { runtime, axis, referencedUnits } = useWaaStore()

// ---- Calibration (Bidirectional Frame <-> Seconds, 30 fps = 1s) ----
const FPS = 30
const targetFrame = ref('')
const targetSeconds = ref('')
const frameOffset = ref('')
const startFromFrame = ref('')
const startFromSeconds = ref('')
const calibrating = ref(false)

function onTargetFrameInput(ev: Event): void {
  const raw = (ev.target as HTMLInputElement).value
  targetFrame.value = raw
  const trimmed = raw.trim()
  if (!trimmed) {
    targetSeconds.value = ''
    return
  }
  const f = Number(trimmed)
  if (Number.isFinite(f)) {
    targetSeconds.value = (f / FPS).toFixed(1)
  }
}

function onTargetSecondsInput(ev: Event): void {
  const raw = (ev.target as HTMLInputElement).value
  targetSeconds.value = raw
  const trimmed = raw.trim()
  if (!trimmed) {
    targetFrame.value = ''
    return
  }
  const s = Number(trimmed)
  if (Number.isFinite(s)) {
    targetFrame.value = String(Math.round(s * FPS))
  }
}

function onStartFrameInput(ev: Event): void {
  const raw = (ev.target as HTMLInputElement).value
  startFromFrame.value = raw
  const trimmed = raw.trim()
  if (!trimmed) {
    startFromSeconds.value = ''
    return
  }
  const f = Number(trimmed)
  if (Number.isFinite(f)) {
    startFromSeconds.value = (f / FPS).toFixed(1)
  }
}

function onStartSecondsInput(ev: Event): void {
  const raw = (ev.target as HTMLInputElement).value
  startFromSeconds.value = raw
  const trimmed = raw.trim()
  if (!trimmed) {
    startFromFrame.value = ''
    return
  }
  const s = Number(trimmed)
  if (Number.isFinite(s)) {
    startFromFrame.value = String(Math.max(0, Math.round(s * FPS)))
  }
}

const targetFrameHint = computed(() => {
  const trimmed = targetFrame.value.trim()
  if (!trimmed) return ''
  const f = Number(trimmed)
  return Number.isFinite(f) ? `≈ ${frameToMmSsDec(f, FPS)}` : ''
})

const offsetHint = computed(() => {
  const trimmed = frameOffset.value.trim()
  if (!trimmed) return ''
  const o = Number(trimmed)
  if (!Number.isFinite(o) || o === 0) return ''
  const sec = o / FPS
  return `≈ ${sec > 0 ? '+' : ''}${sec.toFixed(2)}s`
})

const startFrameHint = computed(() => {
  const trimmed = startFromFrame.value.trim()
  if (!trimmed) return ''
  const f = Number(trimmed)
  return Number.isFinite(f) ? `≈ ${frameToMmSsDec(f, FPS)}` : ''
})

async function onApplyCalibrate(): Promise<void> {
  const payload: { frame?: number; offset?: number } = {}
  if (targetFrame.value.trim() !== '') {
    const f = Number(targetFrame.value)
    if (Number.isFinite(f)) payload.frame = Math.trunc(f)
  }
  if (frameOffset.value.trim() !== '') {
    const o = Number(frameOffset.value)
    if (Number.isFinite(o)) payload.offset = Math.trunc(o)
  }
  if (payload.frame == null && payload.offset == null) {
    pushToast('warn', '请输入目标帧号/秒数，或相对偏移')
    return
  }
  calibrating.value = true
  try {
    await api.calibrateClock(payload)
    pushToast('success', '帧号校准已应用')
    frameOffset.value = ''
  } catch (err) {
    pushToast('error', `校准失败: ${err instanceof Error ? err.message : ''}`)
  } finally {
    calibrating.value = false
  }
}

async function onStartFromFrame(): Promise<void> {
  const raw = startFromFrame.value.trim()
  const f = raw ? Number(raw) : undefined
  await runStart(Number.isFinite(f) ? Math.trunc(f!) : undefined)
  emit('started')
}

// ---- Temporary Card Bind ----
const previewLoaded = ref(false)
const previewError = ref(false)
const previewUrl = ref('')
const naturalW = ref(0)
const naturalH = ref(0)
const imgRef = ref<HTMLImageElement | null>(null)
const unitName = ref(referencedUnits.value[0] || '')
const bindingBusy = ref(false)

const dragging = ref(false)
const startPt = ref<{ x: number; y: number } | null>(null)
const curPt = ref<{ x: number; y: number } | null>(null)

const bindingList = computed(() => Object.keys(runtime.custom_bindings))

const selectionPx = computed(() => {
  if (!startPt.value || !curPt.value || !imgRef.value || naturalW.value === 0) return null
  const rect = imgRef.value.getBoundingClientRect()
  if (rect.width <= 0 || rect.height <= 0) return null

  const x1 = Math.max(0, Math.min(rect.width, Math.min(startPt.value.x, curPt.value.x)))
  const y1 = Math.max(0, Math.min(rect.height, Math.min(startPt.value.y, curPt.value.y)))
  const x2 = Math.max(0, Math.min(rect.width, Math.max(startPt.value.x, curPt.value.x)))
  const y2 = Math.max(0, Math.min(rect.height, Math.max(startPt.value.y, curPt.value.y)))

  const scaleX = naturalW.value / rect.width
  const scaleY = naturalH.value / rect.height

  return {
    displayLeft: x1,
    displayTop: y1,
    displayWidth: x2 - x1,
    displayHeight: y2 - y1,
    x: Math.round(x1 * scaleX),
    y: Math.round(y1 * scaleY),
    w: Math.round((x2 - x1) * scaleX),
    h: Math.round((y2 - y1) * scaleY),
  }
})

function refreshPreview(): void {
  previewLoaded.value = false
  previewError.value = false
  startPt.value = null
  curPt.value = null
  previewUrl.value = api.cardPreviewUrl()
}

function onImgLoad(): void {
  if (!imgRef.value) return
  naturalW.value = imgRef.value.naturalWidth
  naturalH.value = imgRef.value.naturalHeight
  previewLoaded.value = true
  previewError.value = false
}

function onImgError(): void {
  previewLoaded.value = false
  previewError.value = true
}

function getLocalPoint(ev: MouseEvent): { x: number; y: number } | null {
  if (!imgRef.value) return null
  const rect = imgRef.value.getBoundingClientRect()
  return {
    x: Math.max(0, Math.min(rect.width, ev.clientX - rect.left)),
    y: Math.max(0, Math.min(rect.height, ev.clientY - rect.top)),
  }
}

function onMouseDown(ev: MouseEvent): void {
  if (!previewLoaded.value) return
  const pt = getLocalPoint(ev)
  if (!pt) return
  dragging.value = true
  startPt.value = pt
  curPt.value = pt
}

function onMouseMove(ev: MouseEvent): void {
  if (!dragging.value) return
  const pt = getLocalPoint(ev)
  if (pt) curPt.value = pt
}

function onMouseUp(): void {
  dragging.value = false
}

async function onBind(): Promise<void> {
  const unit = unitName.value.trim()
  const sel = selectionPx.value
  if (!unit) {
    pushToast('warn', '请填写或选择要绑定的单位名称')
    return
  }
  if (!sel || sel.w < 8 || sel.h < 8) {
    pushToast('warn', '请先在游戏截图上拖拽框选卡片头像（至少 8×8 像素）')
    return
  }
  bindingBusy.value = true
  try {
    await api.bindCard({
      unit,
      x: sel.x,
      y: sel.y,
      w: sel.w,
      h: sel.h,
    })
    pushToast('success', `已绑定临时模板: ${unit} (${sel.w}×${sel.h})`)
    await refreshFullState(true)
  } catch (err) {
    pushToast('error', `绑卡失败: ${err instanceof Error ? err.message : ''}`)
  } finally {
    bindingBusy.value = false
  }
}

async function onUnbind(unit: string): Promise<void> {
  bindingBusy.value = true
  try {
    await api.unbindCard(unit)
    pushToast('info', `已解除绑定: ${unit}`)
    await refreshFullState(true)
  } catch (err) {
    pushToast('error', `解绑失败: ${err instanceof Error ? err.message : ''}`)
  } finally {
    bindingBusy.value = false
  }
}
</script>

<template>
  <section class="paper-card px-5 py-4 space-y-5" @mouseup="onMouseUp">
    <!-- Part 1: Frame Calibration & Mid-run Start -->
    <div class="space-y-3">
      <div class="flex flex-wrap items-baseline justify-between gap-2">
        <div>
          <h3 class="text-[15px] font-semibold text-[#33424a]">帧号校准 & 中途起跑</h3>
          <p class="text-[12px] text-[#8ba09b] mt-0.5">
            支持秒与帧双向换算（30 帧 = 1 秒），可校准当前帧或从指定时间点起跑
          </p>
        </div>
        <span class="text-[12.5px] text-[#8ba09b] font-mono tabular">
          当前帧 <b class="text-[#2e8f7e]">{{ runtime.clock.frame }}</b>
          <span class="ml-1 text-[#9cb0aa]">(≈ {{ frameToMmSsDec(runtime.clock.frame) }})</span>
          · <span class="font-sans">{{ clockModeLabel(axis.settings.clock_mode) }}</span>
        </span>
      </div>

      <div class="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <!-- Absolute Frame <-> Seconds + Offset Calibration -->
        <div class="space-y-1.5">
          <div class="flex items-center justify-between text-[12px] text-[#8ba09b]">
            <span>帧号校准</span>
            <span class="font-mono text-[11.5px] text-[#2e8f7e] tabular">
              <template v-if="targetFrameHint">{{ targetFrameHint }}</template>
              <template v-if="targetFrameHint && offsetHint"> · </template>
              <template v-if="offsetHint">偏移 {{ offsetHint }}</template>
            </span>
          </div>
          <div class="flex flex-wrap sm:flex-nowrap items-center gap-2">
            <div class="flex items-center gap-1.5 flex-1 min-w-[110px]">
              <input
                :value="targetFrame"
                type="number"
                class="paper-input w-full font-mono text-right tabular"
                placeholder="目标帧"
                @input="onTargetFrameInput"
                @keyup.enter="onApplyCalibrate"
              />
              <span class="text-[12px] text-[#8ba09b] shrink-0">帧</span>
            </div>
            <div class="flex items-center gap-1.5 w-[104px] shrink-0">
              <input
                :value="targetSeconds"
                type="number"
                step="0.1"
                class="paper-input w-full font-mono text-right tabular"
                placeholder="秒数"
                @input="onTargetSecondsInput"
                @keyup.enter="onApplyCalibrate"
              />
              <span class="text-[12px] text-[#8ba09b] shrink-0">秒</span>
            </div>
            <input
              v-model="frameOffset"
              type="number"
              class="paper-input w-[88px] shrink-0 font-mono text-right tabular"
              placeholder="±偏移"
              title="相对帧号偏移（例如 +15 或 -10）"
              @keyup.enter="onApplyCalibrate"
            />
            <button
              type="button"
              class="btn-soft shrink-0"
              :disabled="calibrating"
              @click="onApplyCalibrate"
            >
              校准
            </button>
          </div>
        </div>

        <!-- Mid-run Start (Frame <-> Seconds) -->
        <div class="space-y-1.5">
          <div class="flex items-center justify-between text-[12px] text-[#8ba09b]">
            <span>中途起跑（留空从当前帧起跑）</span>
            <span v-if="startFrameHint" class="font-mono text-[11.5px] text-[#2e8f7e] tabular">
              {{ startFrameHint }}
            </span>
          </div>
          <div class="flex flex-wrap sm:flex-nowrap items-center gap-2">
            <div class="flex items-center gap-1.5 flex-1 min-w-[110px]">
              <input
                :value="startFromFrame"
                type="number"
                min="0"
                class="paper-input w-full font-mono text-right tabular"
                placeholder="起始帧"
                @input="onStartFrameInput"
                @keyup.enter="onStartFromFrame"
              />
              <span class="text-[12px] text-[#8ba09b] shrink-0">帧</span>
            </div>
            <div class="flex items-center gap-1.5 w-[108px] shrink-0">
              <input
                :value="startFromSeconds"
                type="number"
                min="0"
                step="0.1"
                class="paper-input w-full font-mono text-right tabular"
                placeholder="起始秒"
                @input="onStartSecondsInput"
                @keyup.enter="onStartFromFrame"
              />
              <span class="text-[12px] text-[#8ba09b] shrink-0">秒</span>
            </div>
            <button type="button" class="btn-main shrink-0" @click="onStartFromFrame">
              中途起跑
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- Part 2: Temporary Card Binding -->
    <div class="space-y-3 pt-4 border-t border-[#e2eae7]">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 class="text-[15px] font-semibold text-[#33424a]">临时截图绑卡</h3>
          <p class="text-[12px] text-[#8ba09b] mt-0.5">
            针对新皮肤 / 召唤物 / 特殊装置，从实时画面拖拽框选底部待部署头像进行临时绑定
          </p>
        </div>
        <button type="button" class="btn-soft" @click="refreshPreview">
          抓取游戏最新画面
        </button>
      </div>

      <div class="grid grid-cols-1 lg:grid-cols-3 gap-4 items-start">
        <!-- Preview Area -->
        <div class="lg:col-span-2 space-y-1.5">
          <div class="flex items-center justify-between text-[12px] text-[#8ba09b]">
            <span>在预览画面上按住左键拖拽框选目标头像</span>
            <span v-if="selectionPx" class="font-mono text-[#2e8f7e] tabular">
              ({{ selectionPx.x }}, {{ selectionPx.y }}) {{ selectionPx.w }}×{{ selectionPx.h }}
            </span>
          </div>

          <div
            class="rounded-xl bg-[#f4f7f6] min-h-[200px] flex items-center justify-center overflow-hidden select-none p-2"
          >
            <div
              v-if="previewUrl && !previewError"
              class="relative inline-block max-w-full cursor-crosshair"
              @mousedown.prevent="onMouseDown"
              @mousemove="onMouseMove"
            >
              <img
                ref="imgRef"
                :src="previewUrl"
                alt="游戏画面预览"
                draggable="false"
                class="block max-w-full max-h-[340px] object-contain rounded"
                @load="onImgLoad"
                @error="onImgError"
              />
              <div
                v-if="selectionPx && selectionPx.displayWidth > 1 && selectionPx.displayHeight > 1"
                class="absolute border-2 border-[#4fb3a0] bg-[#4fb3a0]/20 pointer-events-none"
                :style="{
                  left: `${selectionPx.displayLeft}px`,
                  top: `${selectionPx.displayTop}px`,
                  width: `${selectionPx.displayWidth}px`,
                  height: `${selectionPx.displayHeight}px`,
                }"
              />
            </div>

            <div v-else-if="previewError" class="py-10 px-4 text-center text-[12.5px] text-[#c96f6f]">
              无法获取游戏画面截图，请确认游戏窗口已打开后再点击「抓取游戏最新画面」
            </div>

            <div v-else class="py-10 px-4 text-center text-[12.5px] text-[#8ba09b]">
              点击右上角「抓取游戏最新画面」开始框选绑卡
            </div>
          </div>
        </div>

        <!-- Bind Controls + Bound List -->
        <div class="space-y-3">
          <div class="space-y-2">
            <label class="flex flex-col gap-1">
              <span class="text-[12px] text-[#8ba09b]">目标单位名称</span>
              <input
                v-model="unitName"
                list="axis-units-datalist"
                type="text"
                class="paper-input"
                placeholder="如: 桃金娘 / 缪尔赛思流形"
              />
              <datalist id="axis-units-datalist">
                <option v-for="u in referencedUnits" :key="u" :value="u" />
              </datalist>
            </label>

            <div v-if="referencedUnits.length > 0" class="flex flex-wrap gap-x-2.5 gap-y-1 text-[12px]">
              <button
                v-for="u in referencedUnits"
                :key="u"
                type="button"
                class="bg-transparent border-0 p-0 cursor-pointer transition-colors"
                :class="unitName === u ? 'text-[#2e8f7e] font-semibold' : 'text-[#8ba09b] hover:text-[#33424a]'"
                @click="unitName = u"
              >
                {{ u }}
              </button>
            </div>

            <button
              type="button"
              class="btn-main w-full"
              :disabled="bindingBusy || !selectionPx || selectionPx.w < 8"
              @click="onBind"
            >
              确认绑定选区
            </button>
          </div>

          <div class="pt-3 border-t border-[#e2eae7] space-y-1.5">
            <div class="text-[12px] text-[#8ba09b]">已绑定临时模板 ({{ bindingList.length }})</div>
            <div v-if="bindingList.length === 0" class="text-[12px] text-[#aabbb6]">暂无自定义绑定</div>
            <div v-else class="divide-y divide-[#e2eae7]">
              <div
                v-for="u in bindingList"
                :key="u"
                class="py-1.5 flex items-center justify-between text-[13px]"
              >
                <span class="text-[#33424a] truncate">{{ u }}</span>
                <button
                  type="button"
                  class="text-[12px] text-[#c96f6f] hover:underline bg-transparent border-0 cursor-pointer"
                  :disabled="bindingBusy"
                  @click="onUnbind(u)"
                >
                  解绑
                </button>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>
