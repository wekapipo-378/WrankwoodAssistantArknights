<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import ExecuteStatusCard from './components/ExecuteStatusCard.vue'
import AxisEditorPanel from './components/AxisEditorPanel.vue'
import TacticalMapCanvas from './components/TacticalMapCanvas.vue'
import EventLogStream from './components/EventLogStream.vue'
import AxisFilesCard from './components/AxisFilesCard.vue'
import AiImportCard from './components/AiImportCard.vue'
import AxisSettingsCard from './components/AxisSettingsCard.vue'
import AutoRestartCard from './components/AutoRestartCard.vue'
import CalibrateAndBindCard from './components/CalibrateAndBindCard.vue'
import SystemTabPanel from './components/SystemTabPanel.vue'
import {
  dismissToast,
  disposeWaaStore,
  initWaaStore,
  saveCurrentAxis,
  useWaaStore,
} from './stores/waaStore'

type TabId = 'execute' | 'axis' | 'settings'

const activeTab = ref<TabId>('execute')
const showMap = ref(false)

const { health, wsStatus, busy, dirty, syncPending, runtime, toasts } = useWaaStore()

const wsIndicator = computed(() => {
  if (wsStatus.value === 'open') {
    return { label: '服务在线', dot: 'bg-[#4fb3a0]', text: 'text-[#33424a]' }
  }
  if (wsStatus.value === 'connecting') {
    return { label: '连接中', dot: 'bg-[#d9a441]', text: 'text-[#8ba09b]' }
  }
  return { label: '已断开', dot: 'bg-[#c96f6f]', text: 'text-[#c96f6f]' }
})

function onKeyDown(ev: KeyboardEvent): void {
  if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 's') {
    ev.preventDefault()
    void saveCurrentAxis()
  }
}

function toastTextClass(level: 'info' | 'success' | 'warn' | 'error'): string {
  switch (level) {
    case 'success':
      return 'text-[#2e8f7e]'
    case 'warn':
      return 'text-[#b58325]'
    case 'error':
      return 'text-[#c96f6f]'
    default:
      return 'text-[#33424a]'
  }
}

function toastDotClass(level: 'info' | 'success' | 'warn' | 'error'): string {
  switch (level) {
    case 'success':
      return 'bg-[#4fb3a0]'
    case 'warn':
      return 'bg-[#d9a441]'
    case 'error':
      return 'bg-[#c96f6f]'
    default:
      return 'bg-[#6b93b8]'
  }
}

onMounted(() => {
  initWaaStore()
  window.addEventListener('keydown', onKeyDown)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeyDown)
  disposeWaaStore()
})
</script>

<template>
  <div class="min-h-screen bg-[#eef3f1] text-[#33424a] px-4 py-6 pb-16">
    <div class="max-w-[1080px] mx-auto space-y-3.5">
      <!-- Minimalist Header Card -->
      <header class="paper-card px-6 py-4 flex flex-wrap items-center justify-between gap-3">
        <div class="flex items-baseline gap-2.5">
          <h1 class="text-[21px] font-semibold tracking-[2px] text-[#33424a] leading-none">WAA</h1>
          <span class="text-[12.5px] text-[#8ba09b]">明日方舟帧级轴编辑器</span>
        </div>

        <div class="flex flex-wrap items-center gap-x-4 gap-y-1.5 text-[12.5px]">
          <!-- Pure text + 6px status dots (zero capsules, zero borders) -->
          <span class="inline-flex items-center gap-1.5" :class="wsIndicator.text">
            <span class="w-1.5 h-1.5 rounded-full shrink-0" :class="wsIndicator.dot" />
            <span>{{ wsIndicator.label }}</span>
          </span>

          <span
            class="inline-flex items-center gap-1.5"
            :class="runtime.game_window_found ? 'text-[#33424a]' : 'text-[#8ba09b]'"
          >
            <span
              class="w-1.5 h-1.5 rounded-full shrink-0"
              :class="runtime.game_window_found ? 'bg-[#4fb3a0]' : 'bg-[#c5d2ce]'"
            />
            <span>{{ runtime.game_window_found ? '游戏窗口已连' : '未见游戏窗口' }}</span>
          </span>

          <span
            v-if="health"
            class="inline-flex items-center gap-1.5"
            :class="health.admin ? 'text-[#33424a]' : 'text-[#b58325]'"
            :title="health.admin ? '后端已以管理员权限运行（支持触控注入）' : '当前为普通权限，触控注入可能被系统拦截'"
          >
            <span
              class="w-1.5 h-1.5 rounded-full shrink-0"
              :class="health.admin ? 'bg-[#4fb3a0]' : 'bg-[#d9a441]'"
            />
            <span>{{ health.admin ? '管理员' : '非管理员' }}</span>
          </span>

          <span class="text-[#d6e0dc] select-none">|</span>

          <!-- Quick light-text actions -->
          <button
            type="button"
            class="bg-transparent border-0 p-0 text-[13px] text-[#537a9e] hover:text-[#2e8f7e] transition-colors cursor-pointer"
            @click="activeTab = 'axis'"
          >
            打开轴
          </button>

          <button
            type="button"
            class="bg-transparent border-0 p-0 text-[13px] font-medium transition-colors cursor-pointer disabled:opacity-45 inline-flex items-center gap-1"
            :class="dirty ? 'text-[#2e8f7e]' : 'text-[#33424a] hover:text-[#2e8f7e]'"
            :disabled="busy"
            title="保存当前轴 (Ctrl+S)"
            @click="saveCurrentAxis()"
          >
            <span v-if="dirty" class="w-1.5 h-1.5 rounded-full bg-[#d9a441]" />
            <span>{{ syncPending ? '同步中' : '保存' }}</span>
          </button>
        </div>
      </header>

      <!-- 3 Main Tabs (jizhouben aesthetic) -->
      <nav class="flex gap-2">
        <button
          v-for="tab in [
            { id: 'execute' as TabId, label: '打轴执行' },
            { id: 'axis' as TabId, label: '轴与导入' },
            { id: 'settings' as TabId, label: '设置' },
          ]"
          :key="tab.id"
          type="button"
          class="flex-1 rounded-[10px] py-2.5 px-4 text-[14px] font-semibold transition-all cursor-pointer border-[1.5px] outline-none focus:outline-none focus-visible:ring-2 focus-visible:ring-[#4fb3a0]/35"
          :class="
            activeTab === tab.id
              ? 'bg-[#e3f4f0] text-[#2e8f7e] border-[#4fb3a0]'
              : 'bg-white text-[#8ba09b] border-[#e2eae7] hover:text-[#33424a]'
          "
          @click="activeTab = tab.id"
        >
          {{ tab.label }}
        </button>
      </nav>

      <!-- Tab 1: 打轴执行 -->
      <div v-if="activeTab === 'execute'" class="space-y-3.5">
        <ExecuteStatusCard :show-map="showMap" @toggle-map="showMap = !showMap" />

        <div
          v-if="showMap"
          class="grid grid-cols-1 lg:grid-cols-[1fr_360px] gap-3.5 items-start"
        >
          <AxisEditorPanel class="min-w-0 order-2 lg:order-1" />
          <TacticalMapCanvas class="order-1 lg:order-2 lg:sticky lg:top-4" />
        </div>
        <AxisEditorPanel v-else />

        <EventLogStream />
      </div>

      <!-- Tab 2: 轴与导入 (仅管轴文件、新建、保存与导入导出) -->
      <div v-else-if="activeTab === 'axis'" class="space-y-3.5">
        <AxisFilesCard @loaded="activeTab = 'execute'" />
        <AiImportCard @loaded="activeTab = 'execute'" />
      </div>

      <!-- Tab 3: 设置 (轴参数、校准绑卡、数据与环境维护) -->
      <div v-else class="space-y-3.5">
        <AxisSettingsCard />
        <AutoRestartCard />
        <CalibrateAndBindCard @started="activeTab = 'execute'" />
        <SystemTabPanel />
      </div>
    </div>

    <!-- Minimalist Floating Toasts -->
    <div class="fixed top-4 left-1/2 -translate-x-1/2 z-50 flex flex-col items-center gap-2 pointer-events-none">
      <div
        v-for="t in toasts"
        :key="t.id"
        class="pointer-events-auto bg-white rounded-[10px] shadow-popover px-4 py-2 text-[13px] flex items-center gap-2 max-w-md cursor-pointer"
        :class="toastTextClass(t.level)"
        @click="dismissToast(t.id)"
      >
        <span class="w-1.5 h-1.5 rounded-full shrink-0" :class="toastDotClass(t.level)" />
        <span class="leading-snug break-all">{{ t.message }}</span>
      </div>
    </div>
  </div>
</template>
