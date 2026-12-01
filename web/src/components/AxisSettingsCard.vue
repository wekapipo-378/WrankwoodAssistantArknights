<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { fetchMap, scheduleAxisSync, useWaaStore } from '../stores/waaStore'
import { CLOCK_MODE_OPTIONS } from '../utils/format'

const { axis, mapData, mapLoading } = useWaaStore()

const costRatesText = ref(axis.value.settings.cost_rates.join(', '))

const COST_RATE_PRESETS: Array<{ label: string; values: number[] }> = [
  { label: '100%', values: [100] },
  { label: '100, 50', values: [100, 50] },
  { label: '50%', values: [50] },
  { label: '75%', values: [75] },
]

watch(
  () => axis.value.settings.cost_rates,
  (rates) => {
    const joined = rates.join(', ')
    if (joined !== costRatesText.value) {
      costRatesText.value = joined
    }
  },
  { deep: true },
)

function commitCostRates(): void {
  const nums = costRatesText.value
    .split(/[,，\s]+/)
    .map((s) => Number(s.trim()))
    .filter((n) => Number.isFinite(n) && n > 0)
  if (nums.length > 0) {
    axis.value.settings.cost_rates = nums
    costRatesText.value = nums.join(', ')
    scheduleAxisSync()
  }
}

function applyCostRatePreset(values: number[]): void {
  axis.value.settings.cost_rates = [...values]
  costRatesText.value = values.join(', ')
  scheduleAxisSync()
}

function isActiveRatePreset(values: number[]): boolean {
  const cur = axis.value.settings.cost_rates
  if (cur.length !== values.length) return false
  return cur.every((v, i) => Math.abs(v - values[i]) < 1e-6)
}

function onSettingChange(): void {
  scheduleAxisSync()
}

function onStageCodeAutoLoad(): void {
  const code = axis.value.meta.stage_code.trim().toUpperCase()
  if (code !== axis.value.meta.stage_code) {
    axis.value.meta.stage_code = code
  }
  scheduleAxisSync(true)
  if (!code) {
    void fetchMap('', true)
    return
  }
  if (mapData.value?.code?.toUpperCase() !== code) {
    void fetchMap(code, true)
  }
}

function onLoadStageMap(): void {
  const code = axis.value.meta.stage_code.trim().toUpperCase()
  axis.value.meta.stage_code = code
  scheduleAxisSync(true)
  void fetchMap(code, false)
}

const entryDelayInput = computed({
  get: () =>
    axis.value.settings.entry_pause.delay_s == null
      ? ''
      : String(axis.value.settings.entry_pause.delay_s),
  set: (v: string) => {
    const trimmed = v.trim()
    if (!trimmed) {
      axis.value.settings.entry_pause.delay_s = null
    } else {
      const n = Number(trimmed)
      if (Number.isFinite(n)) axis.value.settings.entry_pause.delay_s = n
    }
    scheduleAxisSync()
  },
})

const entryFallbackCap = computed({
  get: () => axis.value.settings.entry_pause.fallback_cap ?? true,
  set: (v: boolean) => {
    axis.value.settings.entry_pause.fallback_cap = Boolean(v)
    scheduleAxisSync()
  },
})
</script>

<template>
  <section class="paper-card px-5 py-4 space-y-4">
    <div>
      <h3 class="text-[15px] font-semibold text-[#33424a]">当前轴设置</h3>
      <p class="text-[12px] text-[#8ba09b] mt-0.5">关卡地图、回费模型、提前量与自动化暂停策略</p>
    </div>

    <!-- Primary Fields -->
    <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3.5">
      <label class="flex flex-col gap-1">
        <span class="text-[12px] text-[#8ba09b]">轴名称</span>
        <input
          v-model="axis.meta.name"
          type="text"
          class="paper-input"
          placeholder="例如: 1-7_稳定刷土"
          @input="onSettingChange"
        />
      </label>

      <label class="flex flex-col gap-1">
        <span class="text-[12px] text-[#8ba09b]">关卡代号</span>
        <div class="flex gap-1.5">
          <input
            v-model="axis.meta.stage_code"
            type="text"
            class="paper-input flex-1 min-w-0 font-mono uppercase"
            placeholder="如 1-7 / H12-4（失焦自动加载）"
            @blur="onStageCodeAutoLoad"
            @keyup.enter="onStageCodeAutoLoad"
          />
          <button
            type="button"
            class="btn-soft px-3 py-1.5 text-[12.5px] shrink-0"
            :disabled="mapLoading"
            @click="onLoadStageMap"
          >
            {{ mapLoading ? '加载中' : '加载地图' }}
          </button>
        </div>
      </label>

      <div class="flex flex-col gap-1">
        <span class="text-[12px] text-[#8ba09b]">回费档位 %（逗号分隔）</span>
        <input
          v-model="costRatesText"
          type="text"
          class="paper-input font-mono"
          placeholder="100, 50"
          @blur="commitCostRates"
          @keyup.enter="commitCostRates"
        />
        <div class="flex flex-wrap items-center gap-x-2.5 gap-y-0.5 text-[11.5px] pl-0.5">
          <span class="text-[#a3b3ae]">快捷：</span>
          <button
            v-for="p in COST_RATE_PRESETS"
            :key="p.label"
            type="button"
            class="bg-transparent border-0 p-0 cursor-pointer font-mono transition-colors"
            :class="
              isActiveRatePreset(p.values)
                ? 'text-[#2e8f7e] font-semibold'
                : 'text-[#8ba09b] hover:text-[#2e8f7e]'
            "
            @click="applyCostRatePreset(p.values)"
          >
            {{ p.label }}
          </button>
        </div>
      </div>

      <label class="flex flex-col gap-1">
        <span class="text-[12px] text-[#8ba09b]">负费模式</span>
        <select
          v-model="axis.settings.negative_cost"
          class="paper-select"
          @change="onSettingChange"
        >
          <option value="auto">自动检测</option>
          <option value="on">强制开启</option>
          <option value="off">关闭</option>
        </select>
      </label>

      <label class="flex flex-col gap-1">
        <span class="text-[12px] text-[#8ba09b]">默认时钟模式</span>
        <select
          v-model="axis.settings.clock_mode"
          class="paper-select"
          @change="onSettingChange"
        >
          <option v-for="opt in CLOCK_MODE_OPTIONS" :key="opt.value" :value="opt.value">
            {{ opt.label }} — {{ opt.desc }}
          </option>
        </select>
      </label>

      <div class="flex flex-col gap-1">
        <span class="text-[12px] text-[#8ba09b]">操作提前量 (ms)</span>
        <div class="grid grid-cols-2 gap-2">
          <div class="flex items-center gap-1.5">
            <span class="text-[12px] font-mono text-[#8ba09b]">1X</span>
            <input
              v-model.number="axis.settings.lead_ms['1x']"
              type="number"
              class="paper-input w-full font-mono text-right tabular"
              @input="onSettingChange"
            />
          </div>
          <div class="flex items-center gap-1.5">
            <span class="text-[12px] font-mono text-[#8ba09b]">2X</span>
            <input
              v-model.number="axis.settings.lead_ms['2x']"
              type="number"
              class="paper-input w-full font-mono text-right tabular"
              @input="onSettingChange"
            />
          </div>
        </div>
      </div>
    </div>

    <!-- Clean Sliding Switches -->
    <div class="divide-y divide-[#e2eae7] border-t border-[#e2eae7]">
      <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-x-8">
        <div class="flex items-center justify-between py-3">
          <div>
            <div class="text-[13.5px] font-medium text-[#33424a]">默认 2X 倍速</div>
            <div class="text-[11.5px] text-[#8ba09b]">未检测到倍速图标时默认按 2X 估算</div>
          </div>
          <label class="switch">
            <input v-model="axis.settings.default_2x" type="checkbox" @change="onSettingChange" />
            <span class="slider" />
          </label>
        </div>

        <div class="flex items-center justify-between py-3">
          <div>
            <div class="text-[13.5px] font-medium text-[#33424a]">开始前暂停</div>
            <div class="text-[11.5px] text-[#8ba09b]">启动轴时先暂停游戏等待确认</div>
          </div>
          <label class="switch">
            <input v-model="axis.settings.start_pause" type="checkbox" @change="onSettingChange" />
            <span class="slider" />
          </label>
        </div>

        <div class="flex items-center justify-between py-3">
          <div>
            <div class="text-[13.5px] font-medium text-[#33424a]">结束后暂停</div>
            <div class="text-[11.5px] text-[#8ba09b]">跑完最后一条动作后自动暂停游戏</div>
          </div>
          <label class="switch">
            <input v-model="axis.settings.end_pause" type="checkbox" @change="onSettingChange" />
            <span class="slider" />
          </label>
        </div>

        <div class="flex items-center justify-between py-3">
          <div>
            <div class="text-[13.5px] font-medium text-[#33424a]">打轴时暂停 (F5)</div>
            <div class="text-[11.5px] text-[#8ba09b]">按 F5 记帧的同时自动暂停游戏</div>
          </div>
          <label class="switch">
            <input v-model="axis.settings.pause_on_mark" type="checkbox" @change="onSettingChange" />
            <span class="slider" />
          </label>
        </div>

        <div class="flex items-center justify-between py-3">
          <div>
            <div class="text-[13.5px] font-medium text-[#33424a]">盲步进模式</div>
            <div class="text-[11.5px] text-[#8ba09b]">费用条短暂失明时允许继续推演帧号</div>
          </div>
          <label class="switch">
            <input v-model="axis.settings.blind_step" type="checkbox" @change="onSettingChange" />
            <span class="slider" />
          </label>
        </div>
      </div>

      <!-- Entry Pause Row -->
      <div class="pt-3 flex flex-wrap items-center justify-between gap-3">
        <div>
          <div class="text-[13.5px] font-medium text-[#33424a]">开局抢暂停</div>
          <div class="text-[11.5px] text-[#8ba09b]">进关开战瞬间自动抢下第 0 帧暂停</div>
        </div>

        <div class="flex flex-wrap items-center gap-3">
          <template v-if="axis.settings.entry_pause.enabled">
            <select
              v-model="axis.settings.entry_pause.trigger"
              class="paper-select py-1.5 text-[12.5px]"
              @change="onSettingChange"
            >
              <option value="bar">费用条触发 (bar)</option>
              <option value="cap">条帽触发 (cap · 推荐)</option>
              <option value="predict">预测触发 (predict)</option>
            </select>
            <input
              v-model="entryDelayInput"
              type="number"
              step="0.01"
              class="paper-input w-24 py-1.5 font-mono text-[12.5px]"
              placeholder="延迟(秒)"
              title="可选额外延迟秒数"
            />
            <label
              v-if="axis.settings.entry_pause.trigger === 'predict'"
              class="inline-flex items-center gap-1.5 text-[12.5px] text-[#33424a] cursor-pointer select-none"
              title="预测未命中时自动回退到条帽触发 (fallback_cap)"
            >
              <input
                v-model="entryFallbackCap"
                type="checkbox"
                class="h-3.5 w-3.5 accent-[#2e8f7e] cursor-pointer"
              />
              <span>条帽兜底</span>
            </label>
          </template>

          <label class="switch">
            <input
              v-model="axis.settings.entry_pause.enabled"
              type="checkbox"
              @change="onSettingChange"
            />
            <span class="slider" />
          </label>
        </div>
      </div>
    </div>
  </section>
</template>
