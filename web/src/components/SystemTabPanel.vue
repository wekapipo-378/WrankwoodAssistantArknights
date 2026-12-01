<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api } from '../api/client'
import {
  fetchHealth,
  pushToast,
  refreshFullState,
  setResourceProgress,
  useWaaStore,
} from '../stores/waaStore'
import type { ResourceMirrorPreset, SelfTestResponse } from '../types/waa'

const DEFAULT_MIRRORS: ResourceMirrorPreset[] = [
  { id: 'direct', label: 'GitHub 直连（默认）', prefix: '' },
  { id: 'ghfast', label: 'ghfast.top 镜像', prefix: 'https://ghfast.top/' },
  { id: 'ghproxy', label: 'gh-proxy.com 镜像', prefix: 'https://gh-proxy.com/' },
  { id: 'gitclone', label: 'gitclone.com 镜像', prefix: 'https://gitclone.com/github.com/' },
]

const CUSTOM_MIRROR_KEY = '__custom__'

const {
  health,
  runtime,
  wsStatus,
  resourceProgress,
  resourceDoneSeq,
  lastResourceMessage,
  lastResourceError,
} = useWaaStore()

const starting = ref(false)
const localMessage = ref('')
const localError = ref(false)
const testing = ref(false)
const result = ref<SelfTestResponse | null>(null)
const showChecks = ref(false)

const selectedMirror = ref<string>('direct')
const customMirror = ref<string>('')
const mirrorDirty = ref(false)

let pollTimer: number | null = null

const mirrorOptions = computed<ResourceMirrorPreset[]>(() => {
  const list = runtime.resources?.mirrors
  if (Array.isArray(list) && list.length > 0) {
    return list
  }
  return DEFAULT_MIRRORS
})

const resourcesPresent = computed(() => {
  const r = runtime.resources as Record<string, unknown> | undefined
  if (!r) return false
  if (typeof r.present === 'boolean') return r.present
  if (typeof r.ready === 'boolean') return r.ready
  return false
})

const isUpdating = computed(() => starting.value || resourceProgress.value.active)

const determinatePercent = computed<number | null>(() => {
  const p = resourceProgress.value.percent
  if (typeof p !== 'number' || Number.isNaN(p)) return null
  return Math.max(0, Math.min(100, Math.round(p)))
})

const progressMessage = computed(() => {
  const msg = resourceProgress.value.message?.trim()
  return msg || '正在连接远程仓库...'
})

const displayMessage = computed(() => localMessage.value || lastResourceMessage.value)
const displayError = computed(() =>
  localMessage.value ? localError.value : lastResourceError.value,
)

const failedCount = computed(() => {
  if (!result.value) return 0
  return result.value.checks.filter((c) => !c.ok).length
})

function syncMirrorFromServer(): void {
  if (mirrorDirty.value) return
  const raw = runtime.resources?.mirror
  if (typeof raw !== 'string' || !raw.trim()) return
  const val = raw.trim()
  const isPreset = mirrorOptions.value.some((m) => m.id === val)
  if (isPreset) {
    selectedMirror.value = val
  } else {
    selectedMirror.value = CUSTOM_MIRROR_KEY
    customMirror.value = val
  }
}

function stopFallbackPoll(): void {
  if (pollTimer !== null) {
    window.clearInterval(pollTimer)
    pollTimer = null
  }
}

function startFallbackPoll(): void {
  stopFallbackPoll()
  pollTimer = window.setInterval(() => {
    if (!resourceProgress.value.active) {
      stopFallbackPoll()
      return
    }
    if (wsStatus.value !== 'open') {
      void refreshFullState(true)
    }
  }, 1500)
}

function onMirrorUserChange(): void {
  mirrorDirty.value = true
}

function resolveSelectedMirror(): string | null {
  if (selectedMirror.value === CUSTOM_MIRROR_KEY) {
    const trimmed = customMirror.value.trim()
    if (!trimmed) return null
    return trimmed
  }
  return selectedMirror.value || 'direct'
}

async function runSelftest(autoExpandOnFail = false): Promise<void> {
  testing.value = true
  try {
    result.value = await api.selftest()
    if (autoExpandOnFail && result.value.checks.some((c) => !c.ok)) {
      showChecks.value = true
    }
  } catch (err) {
    pushToast('error', `自检请求失败: ${err instanceof Error ? err.message : ''}`)
  } finally {
    testing.value = false
  }
}

async function onUpdateResources(): Promise<void> {
  if (isUpdating.value) return

  const mirror = resolveSelectedMirror()
  if (selectedMirror.value === CUSTOM_MIRROR_KEY && !mirror) {
    pushToast('warn', '请先输入自定义镜像前缀地址（如 https://mirror.example.com/）')
    return
  }

  starting.value = true
  localMessage.value = ''
  localError.value = false
  try {
    const res = await api.updateResources({
      force: true,
      mirror,
      async_run: true,
    })

    if (res.started === true) {
      mirrorDirty.value = false
      if (!resourceProgress.value.active) {
        setResourceProgress({
          active: true,
          stage: 'preparing',
          percent: null,
          message: '正在连接镜像源并准备同步...',
        })
      }
      startFallbackPoll()
      return
    }

    if (res.started === false) {
      const msg = typeof res.message === 'string' && res.message ? res.message : '资源更新正在进行中'
      pushToast('info', msg)
      startFallbackPoll()
      return
    }

    // Fallback: synchronous response (e.g. immediate error or legacy backend)
    const msg = typeof res.message === 'string' ? res.message : '游戏资源更新完成'
    const isErr = res.status === 'error'
    localMessage.value = msg
    localError.value = isErr
    setResourceProgress({ active: false, stage: isErr ? 'error' : 'done', percent: null, message: msg })
    pushToast(isErr ? 'error' : 'success', msg)
    await refreshFullState(true)
    await runSelftest()
  } catch (err) {
    const msg = err instanceof Error ? err.message : '更新失败'
    localMessage.value = msg
    localError.value = true
    setResourceProgress({ active: false, stage: 'error', percent: null, message: msg })
    pushToast('error', `资源更新失败: ${msg}`)
  } finally {
    starting.value = false
  }
}

watch(
  () => runtime.resources?.mirror,
  () => {
    syncMirrorFromServer()
  },
  { immediate: true },
)

watch(resourceDoneSeq, (seq, prev) => {
  if (seq !== prev) {
    localMessage.value = ''
    stopFallbackPoll()
    void runSelftest(false)
  }
})

watch(
  () => resourceProgress.value.active,
  (active) => {
    if (!active) {
      stopFallbackPoll()
    }
  },
)

onMounted(() => {
  syncMirrorFromServer()
  void fetchHealth()
  void runSelftest(false)
  if (resourceProgress.value.active) {
    startFallbackPoll()
  }
})

onBeforeUnmount(() => {
  stopFallbackPoll()
})
</script>

<template>
  <section class="paper-card px-5 py-4 space-y-3">
    <div>
      <h3 class="text-[15px] font-semibold text-[#33424a]">数据与维护</h3>
      <p class="text-[12px] text-[#8ba09b] mt-0.5">
        地图与干员头像资源更新、运行环境诊断
      </p>
    </div>

    <div class="divide-y divide-[#e2eae7] border-t border-[#e2eae7]">
      <!-- Row 1: Game Resources + Mirror Selector + Progress Bar -->
      <div class="py-3 space-y-2.5">
        <div class="flex flex-wrap items-center justify-between gap-3">
          <div class="min-w-0">
            <div class="flex items-baseline gap-2.5 text-[13.5px]">
              <span class="font-medium text-[#33424a]">游戏地图与头像资源</span>
              <span
                class="text-[12px] font-medium"
                :class="resourcesPresent ? 'text-[#2e8f7e]' : 'text-[#c96f6f]'"
              >
                {{ resourcesPresent ? '已就绪' : '未下载' }}
              </span>
            </div>
            <div class="text-[12px] text-[#8ba09b] mt-0.5">
              首次使用或游戏更新新干员/新关卡后点此同步本地数据
            </div>
          </div>

          <button
            type="button"
            class="btn-soft shrink-0"
            :disabled="isUpdating"
            @click="onUpdateResources"
          >
            {{ isUpdating ? '同步中...' : resourcesPresent ? '检查更新' : '下载资源' }}
          </button>
        </div>

        <!-- Mirror source selector -->
        <div class="flex flex-wrap items-center gap-2.5">
          <label
            for="waa-resource-mirror"
            class="text-[12px] text-[#8ba09b] shrink-0"
          >
            镜像源
          </label>
          <select
            id="waa-resource-mirror"
            v-model="selectedMirror"
            class="paper-select text-[12.5px] py-1.5 min-w-[180px]"
            :disabled="isUpdating"
            @change="onMirrorUserChange"
          >
            <option
              v-for="m in mirrorOptions"
              :key="m.id"
              :value="m.id"
            >
              {{ m.label }}
            </option>
            <option :value="CUSTOM_MIRROR_KEY">自定义镜像...</option>
          </select>

          <input
            v-if="selectedMirror === CUSTOM_MIRROR_KEY"
            v-model="customMirror"
            type="text"
            class="paper-input text-[12.5px] py-1.5 flex-1 min-w-[210px]"
            placeholder="https://mirror.example.com/"
            :disabled="isUpdating"
            @input="mirrorDirty = true"
          />
        </div>

        <!-- Minimalist 6px teal progress bar while syncing -->
        <div v-if="isUpdating" class="pt-0.5 space-y-1.5">
          <div class="h-[6px] w-full rounded-full bg-[#e3ece9] overflow-hidden relative">
            <div
              v-if="determinatePercent !== null"
              class="h-full bg-[#4fb3a0] transition-all duration-200 ease-out"
              :style="{ width: `${determinatePercent}%` }"
            />
            <div
              v-else
              class="waa-progress-indeterminate h-full bg-[#4fb3a0]"
            />
          </div>
          <div class="flex items-baseline justify-between gap-3 text-[12px] text-[#6d8480]">
            <span class="break-words">{{ progressMessage }}</span>
            <span
              v-if="determinatePercent !== null"
              class="font-mono tabular shrink-0 text-[#2e8f7e]"
            >
              {{ determinatePercent }}%
            </span>
          </div>
        </div>

        <!-- Completion / Error line -->
        <div
          v-else-if="displayMessage"
          class="text-[12.5px] break-words"
          :class="displayError ? 'text-[#c96f6f]' : 'text-[#2e8f7e]'"
        >
          {{ displayMessage }}
        </div>
      </div>

      <!-- Row 2: Compact Environment Diagnostics (collapsed by default) -->
      <div class="pt-3 space-y-2.5">
        <div class="flex flex-wrap items-center justify-between gap-3">
          <div>
            <div class="flex items-baseline gap-2.5 text-[13.5px]">
              <span class="font-medium text-[#33424a]">运行环境</span>
              <span
                v-if="result"
                class="text-[12px] font-medium"
                :class="failedCount === 0 ? 'text-[#2e8f7e]' : 'text-[#b58325]'"
              >
                {{
                  failedCount === 0
                    ? '全部正常'
                    : `${failedCount} 项待处理`
                }}
              </span>
              <span v-else-if="testing" class="text-[12px] text-[#8ba09b]">检测中...</span>
            </div>
            <div class="text-[12px] text-[#8ba09b] mt-0.5 font-mono">
              WAA {{ health?.version || '--' }} · {{ health?.admin ? '管理员权限' : '普通权限' }}
            </div>
          </div>

          <div class="flex items-center gap-3 shrink-0">
            <button
              type="button"
              class="text-[12.5px] text-[#8ba09b] hover:text-[#33424a] transition-colors cursor-pointer bg-transparent border-0"
              @click="showChecks = !showChecks"
            >
              {{ showChecks ? '收起明细' : '查看明细' }}
            </button>
            <button
              type="button"
              class="btn-ghost text-[12.5px]"
              :disabled="testing"
              @click="runSelftest(true)"
            >
              {{ testing ? '自检中...' : '重新自检' }}
            </button>
          </div>
        </div>

        <div
          v-if="showChecks && result"
          class="divide-y divide-[#eef3f1] border-t border-[#e2eae7] pt-1"
        >
          <div
            v-for="chk in result.checks"
            :key="chk.name"
            class="py-1.5 flex items-baseline justify-between gap-4 text-[12.5px]"
          >
            <div class="flex items-baseline gap-2 min-w-0">
              <span
                class="font-semibold shrink-0"
                :class="chk.ok ? 'text-[#2e8f7e]' : 'text-[#c96f6f]'"
              >
                {{ chk.ok ? '✓' : '✕' }}
              </span>
              <span class="text-[#33424a] shrink-0">{{ chk.name }}</span>
              <span class="font-mono text-[11.5px] text-[#8ba09b] truncate">{{ chk.detail }}</span>
            </div>
            <span
              class="text-[11.5px] shrink-0"
              :class="chk.ok ? 'text-[#8ba09b]' : 'text-[#c96f6f] font-medium'"
            >
              {{ chk.ok ? '正常' : '未就绪' }}
            </span>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.waa-progress-indeterminate {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 38%;
  border-radius: 9999px;
  animation: waa-indeterminate-slide 1.35s ease-in-out infinite;
}

@keyframes waa-indeterminate-slide {
  0% {
    transform: translateX(-110%);
  }
  100% {
    transform: translateX(310%);
  }
}
</style>
