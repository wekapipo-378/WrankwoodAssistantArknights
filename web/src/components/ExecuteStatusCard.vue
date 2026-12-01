<script setup lang="ts">
import { computed } from 'vue'
import { Map as MapIcon } from 'lucide-vue-next'
import {
  runMark,
  runStart,
  runStop,
  runTogglePause,
  setClockMode,
  toggleRecording,
  useWaaStore,
} from '../stores/waaStore'
import { CLOCK_MODE_OPTIONS, frameToTimecode } from '../utils/format'
import type { ClockMode } from '../types/waa'

defineProps<{
  showMap: boolean
}>()

const emit = defineEmits<{
  toggleMap: []
}>()

const { busy, runtime, axis } = useWaaStore()

const timecode = computed(() => frameToTimecode(runtime.clock.frame))

const phaseText = computed(() => {
  const p = runtime.clock.phase
  const c = runtime.clock.cycle_len
  if (p == null) return '--'
  return c != null ? `${p}/${c}` : String(p)
})

const speedLabel = computed(() => {
  if (runtime.hud.bullet || runtime.clock.bullet) return '子弹时间'
  const m = runtime.hud.speed_m || runtime.clock.speed_m || 1
  return m >= 1.5 ? '2X' : '1X'
})

const isBullet = computed(() => Boolean(runtime.hud.bullet || runtime.clock.bullet))

const runStatus = computed(() => {
  if (runtime.running && runtime.manual_paused) {
    return { text: '已暂停', dot: 'bg-[#d9a441]', textCls: 'text-[#b58325]' }
  }
  if (runtime.running) {
    const label =
      runtime.phase && runtime.phase !== 'idle' ? `运行中 · ${runtime.phase}` : '运行中'
    return { text: label, dot: 'bg-[#4fb3a0] animate-pulse', textCls: 'text-[#2e8f7e]' }
  }
  if (runtime.recording) {
    const label =
      runtime.recorded_count > 0 ? `录轴中 · ${runtime.recorded_count} 步` : '录轴中'
    return { text: label, dot: 'bg-[#c96f6f] animate-pulse', textCls: 'text-[#c96f6f]' }
  }
  if (runtime.clock.in_battle) {
    return { text: '战内观测', dot: 'bg-[#4fb3a0]', textCls: 'text-[#2e8f7e]' }
  }
  return { text: '待命', dot: 'bg-[#c2d0cc]', textCls: 'text-[#8ba09b]' }
})

const activeUnitName = computed(() => runtime.ocr.name || runtime.selected_unit || '')

const hasUnitStats = computed(() => {
  const o = runtime.ocr
  return (
    o.attack != null ||
    o.defense != null ||
    o.resist != null ||
    o.block != null
  )
})

const hpPercent = computed(() => {
  const cur = runtime.ocr.hp_cur
  const max = runtime.ocr.hp_max
  if (cur == null || max == null || max <= 0) return null
  return Math.max(0, Math.min(100, Math.round((cur / max) * 100)))
})

const hpBarColor = computed(() => {
  const p = hpPercent.value
  if (p == null) return 'bg-[#c2d0cc]'
  if (p <= 25) return 'bg-[#c96f6f]'
  if (p <= 55) return 'bg-[#d9a441]'
  return 'bg-[#4fb3a0]'
})

function onClockModeChange(ev: Event): void {
  const val = (ev.target as HTMLSelectElement).value as ClockMode
  void setClockMode(val)
}
</script>

<template>
  <section class="paper-card px-5 py-4 space-y-3">
    <!-- Top Row: Giant Frame Readout + Single-line Meta + Status & Clock Select -->
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="flex flex-wrap items-baseline gap-x-3 gap-y-1 min-w-0">
        <div class="flex items-baseline gap-1.5">
          <span
            class="font-mono text-[44px] leading-none font-bold tracking-tight tabular"
            :class="runtime.clock.in_battle || runtime.running ? 'text-[#2e8f7e]' : 'text-[#33424a]'"
          >
            {{ runtime.clock.frame }}
          </span>
          <span
            v-if="runtime.clock.uncertainty > 0"
            class="font-mono text-xs text-[#d9a441] tabular"
            title="帧不确定度"
          >
            ±{{ runtime.clock.uncertainty }}
          </span>
        </div>

        <div class="text-[13px] text-[#8ba09b] font-mono tabular flex flex-wrap items-center gap-x-1.5">
          <span class="font-sans">当前帧</span>
          <span>·</span>
          <span class="text-[#33424a]">{{ timecode }}</span>
          <span>·</span>
          <span>相位 {{ phaseText }}</span>
          <template v-if="runtime.clock.rate_percent != null">
            <span>·</span>
            <span>回费 {{ runtime.clock.rate_percent }}%</span>
          </template>
          <span>·</span>
          <span :class="isBullet ? 'text-[#b58325] font-semibold font-sans' : 'text-[#33424a]'">
            {{ speedLabel }}
          </span>
        </div>
      </div>

      <div class="flex items-center gap-4 shrink-0">
        <span class="inline-flex items-center gap-1.5 text-[13px] font-medium" :class="runStatus.textCls">
          <span class="w-1.5 h-1.5 rounded-full shrink-0" :class="runStatus.dot" />
          <span>{{ runStatus.text }}</span>
        </span>

        <select
          class="paper-select appearance-none py-1.5 pl-3 pr-7 text-[12.5px] min-w-[96px]"
          :value="axis.settings.clock_mode"
          title="切换帧时钟模式"
          @change="onClockModeChange"
        >
          <option v-for="opt in CLOCK_MODE_OPTIONS" :key="opt.value" :value="opt.value">
            {{ opt.label }}
          </option>
        </select>
      </div>
    </div>

    <!-- Middle Row: Minimal Single-line Battle Summary (+ optional 4px HP bar) -->
    <div class="space-y-1.5">
      <div class="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[13px] text-[#8ba09b] tabular">
        <span>
          费用 <b class="font-semibold text-[#33424a] font-mono">{{ runtime.ocr.cost ?? '--' }}</b>
          <span v-if="runtime.clock.neg_cost" class="ml-1 text-[#c96f6f] font-medium">负费</span>
        </span>
        <span>·</span>
        <span>
          可放置 <b class="font-semibold text-[#33424a] font-mono">{{ runtime.ocr.deploy_left ?? '--' }}</b>
        </span>

        <template v-if="activeUnitName">
          <span>·</span>
          <span>
            选中 <b class="font-semibold text-[#33424a]">{{ activeUnitName }}</b>
          </span>
        </template>

        <template v-if="runtime.ocr.hp_cur != null || runtime.ocr.hp_max != null">
          <span>·</span>
          <span>
            HP
            <b class="font-semibold text-[#33424a] font-mono">
              {{ runtime.ocr.hp_cur ?? '--' }}/{{ runtime.ocr.hp_max ?? '--' }}
            </b>
          </span>
        </template>

        <template v-if="hasUnitStats">
          <span>·</span>
          <span>
            攻 <b class="font-semibold text-[#33424a] font-mono">{{ runtime.ocr.attack ?? '--' }}</b>
            / 防 <b class="font-semibold text-[#33424a] font-mono">{{ runtime.ocr.defense ?? '--' }}</b>
            / 抗 <b class="font-semibold text-[#33424a] font-mono">{{ runtime.ocr.resist ?? '--' }}</b>
            / 阻 <b class="font-semibold text-[#33424a] font-mono">{{ runtime.ocr.block ?? '--' }}</b>
          </span>
        </template>
      </div>

      <!-- Thin 4px HP progress bar only when HP data is available -->
      <div
        v-if="hpPercent != null"
        class="h-1 w-full rounded-full bg-[#e2eae7] overflow-hidden"
        :title="`生命值 ${hpPercent}%`"
      >
        <div
          class="h-full transition-all duration-150 rounded-full"
          :class="hpBarColor"
          :style="{ width: `${hpPercent}%` }"
        />
      </div>

      <!-- Error / Warning notice -->
      <div
        v-if="runtime.error || runtime.clock.warn"
        class="text-[12.5px] text-[#c96f6f] bg-[#f9e9e9]/80 rounded-lg px-3 py-1.5 break-all"
      >
        {{ runtime.error || runtime.clock.warn }}
      </div>
    </div>

    <!-- Bottom Row: 4 Core Buttons + Map Toggle -->
    <div class="flex flex-wrap items-center justify-between gap-2 pt-1">
      <div class="flex flex-wrap items-center gap-2">
        <button
          type="button"
          class="btn-main"
          :disabled="busy || runtime.recording || (runtime.running && !runtime.manual_paused)"
          @click="runStart()"
        >
          开始运行
        </button>

        <button
          type="button"
          class="btn-amber"
          :disabled="busy"
          @click="runTogglePause()"
        >
          {{ runtime.manual_paused ? '继续 (F6)' : '暂停 (F6)' }}
        </button>

        <button
          type="button"
          class="btn-danger"
          :disabled="busy || !runtime.running"
          @click="runStop()"
        >
          停止
        </button>

        <button
          type="button"
          class="btn-blue"
          @click="runMark()"
        >
          记当前帧 (F5)
        </button>

        <button
          type="button"
          class="tabular"
          :class="runtime.recording ? 'btn-danger' : 'btn-blue'"
          :disabled="busy || (!runtime.recording && runtime.running)"
          :title="runtime.recording ? '停止自动录轴' : '开始自动录轴'"
          @click="toggleRecording()"
        >
          {{ runtime.recording ? `停止录轴 (${runtime.recorded_count})` : '开始录轴' }}
        </button>
      </div>

      <button
        type="button"
        class="btn-ghost"
        :class="showMap ? 'text-[#2e8f7e] bg-[#e3f4f0]/60' : ''"
        @click="emit('toggleMap')"
      >
        <MapIcon class="w-3.5 h-3.5" />
        <span>{{ showMap ? '收起地图' : '显示地图' }}</span>
      </button>
    </div>
  </section>
</template>
