<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import { api } from '../api/client'
import {
  applyLoadedAxis,
  pushToast,
  saveCurrentAxis,
  useWaaStore,
} from '../stores/waaStore'
import {
  baseFilename,
  formatBytes,
  formatFileTime,
  stripAxisExtension,
} from '../utils/format'
import type { AxisFileItem } from '../types/waa'

const emit = defineEmits<{
  loaded: []
}>()

const { runtime, axis } = useWaaStore()

const files = ref<AxisFileItem[]>([])
const loading = ref(false)
const working = ref(false)
const openingPath = ref<string | null>(null)

const newName = ref('新战术轴')
const newStage = ref('')
const saveFilename = ref(stripAxisExtension(runtime.axis_path) || '')
const fileInputRef = ref<HTMLInputElement | null>(null)

watch(
  () => runtime.axis_path,
  (val) => {
    const clean = stripAxisExtension(val)
    if (clean) {
      saveFilename.value = clean
    }
  },
)

function fileExt(item: AxisFileItem): string {
  const e = item.ext || item.type || ''
  if (e) return e.replace(/^\./, '').toLowerCase()
  const lower = (item.name || item.path || '').toLowerCase()
  if (lower.endsWith('.xlsx')) return 'xlsx'
  if (lower.endsWith('.json')) return 'json'
  return ''
}

function fileFormatLabel(item: AxisFileItem): string {
  const ext = fileExt(item)
  if (ext === 'xlsx') return 'Excel 模板'
  if (ext === 'json') return 'JSON'
  return ext.toUpperCase() || '文件'
}

function isCurrentFile(item: AxisFileItem): boolean {
  if (!runtime.axis_path) return false
  return runtime.axis_path.toLowerCase() === item.path.toLowerCase()
}

async function refreshFiles(): Promise<void> {
  loading.value = true
  try {
    const res = await api.listAxes()
    files.value = res.files || []
  } catch (err) {
    pushToast('error', `获取轴列表失败: ${err instanceof Error ? err.message : ''}`)
  } finally {
    loading.value = false
  }
}

async function onOpenFile(item: AxisFileItem): Promise<void> {
  if (working.value) return
  working.value = true
  openingPath.value = item.path
  try {
    const ext = fileExt(item)
    const res =
      ext === 'xlsx' ? await api.importXlsxPath(item.path) : await api.loadAxis(item.path)
    applyLoadedAxis(res.axis, res.map, ext === 'json' ? item.path : null, res.warnings)
    pushToast('success', `已打开轴：${stripAxisExtension(item.name)}`)
    emit('loaded')
  } catch (err) {
    pushToast('error', `加载失败: ${err instanceof Error ? err.message : ''}`)
  } finally {
    working.value = false
    openingPath.value = null
  }
}

async function onCreateNew(): Promise<void> {
  working.value = true
  try {
    const res = await api.newAxis(newName.value.trim() || '未命名轴', newStage.value.trim())
    applyLoadedAxis(res.axis, res.map, null)
    saveFilename.value = res.axis.meta.name || ''
    pushToast('success', `已新建轴「${res.axis.meta.name}」`)
    emit('loaded')
  } catch (err) {
    pushToast('error', `新建轴失败: ${err instanceof Error ? err.message : ''}`)
  } finally {
    working.value = false
  }
}

async function onSaveAs(): Promise<void> {
  const raw = saveFilename.value.trim()
  // Pass only pure filename stem (backend joins into axes/<name>.json automatically)
  const cleanName = raw ? stripAxisExtension(raw) : ''
  const p = await saveCurrentAxis(cleanName || undefined)
  if (p) {
    saveFilename.value = stripAxisExtension(p)
    await refreshFiles()
  }
}

async function onXlsxUpload(ev: Event): Promise<void> {
  const input = ev.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  working.value = true
  try {
    const res = await api.importXlsxFile(file)
    applyLoadedAxis(res.axis, res.map, null, res.warnings)
    saveFilename.value = stripAxisExtension(file.name)
    pushToast('success', `已导入模板：${file.name}`)
    emit('loaded')
  } catch (err) {
    pushToast('error', `导入 .xlsx 失败: ${err instanceof Error ? err.message : ''}`)
  } finally {
    input.value = ''
    working.value = false
  }
}

async function onExportReport(): Promise<void> {
  working.value = true
  try {
    const res = await api.exportReport()
    pushToast('success', `已导出运行战报：${baseFilename(res.path)}`, 4500)
  } catch (err) {
    pushToast('error', `导出战报失败: ${err instanceof Error ? err.message : ''}`)
  } finally {
    working.value = false
  }
}

onMounted(() => {
  void refreshFiles()
})
</script>

<template>
  <section class="paper-card px-5 py-4 space-y-4">
    <div>
      <h3 class="text-[15px] font-semibold text-[#33424a]">轴文件与导入导出</h3>
      <p class="text-[12px] text-[#8ba09b] mt-0.5">
        点击列表直接打开本地轴，或新建空白轴、保存 JSON 与导入旧版 Excel 模板
      </p>
    </div>

    <!-- Clickable Local Axis File List (Zero 2-step select!) -->
    <div class="space-y-1.5">
      <div class="flex items-center justify-between text-[12px] text-[#8ba09b]">
        <span>本地轴文件（点击即打开）</span>
        <button
          type="button"
          class="btn-ghost py-0.5 px-1.5 text-[12px]"
          :disabled="loading"
          @click="refreshFiles"
        >
          {{ loading ? '扫描中...' : '刷新列表' }}
        </button>
      </div>

      <div
        v-if="files.length === 0"
        class="rounded-xl bg-[#f7faf9] py-6 px-4 text-center text-[12.5px] text-[#8ba09b]"
      >
        {{ loading ? '正在扫描 axes/ 目录...' : '暂无本地轴文件，可在下方新建或导入' }}
      </div>

      <div
        v-else
        class="rounded-xl border border-[#e2eae7] divide-y divide-[#e2eae7] max-h-[220px] overflow-y-auto"
      >
        <button
          v-for="item in files"
          :key="item.path"
          type="button"
          class="group w-full text-left px-3.5 py-2.5 flex items-center justify-between gap-3 transition-colors border-0 cursor-pointer disabled:opacity-50"
          :class="
            isCurrentFile(item)
              ? 'bg-[#e3f4f0]/55 hover:bg-[#e3f4f0]/80'
              : 'bg-white hover:bg-[#f4f8f7]'
          "
          :disabled="working"
          @click="onOpenFile(item)"
        >
          <div class="flex items-baseline gap-2.5 min-w-0">
            <span
              v-if="isCurrentFile(item)"
              class="w-1.5 h-1.5 rounded-full bg-[#4fb3a0] shrink-0 self-center"
              title="当前正在编辑"
            />
            <span class="text-[13.5px] font-medium text-[#33424a] truncate">
              {{ stripAxisExtension(item.name) }}
            </span>
            <span class="text-[11.5px] text-[#8ba09b] shrink-0">
              {{ fileFormatLabel(item) }}
            </span>
          </div>

          <div class="flex items-center gap-3 shrink-0 text-[12px] text-[#8ba09b] tabular">
            <span class="hidden sm:inline font-mono">
              {{ formatBytes(item.size) }} · {{ formatFileTime(item.mtime) }}
            </span>
            <span
              class="text-[12.5px] font-medium transition-colors"
              :class="
                openingPath === item.path
                  ? 'text-[#2e8f7e]'
                  : 'text-[#8ba09b] group-hover:text-[#2e8f7e]'
              "
            >
              {{ openingPath === item.path ? '打开中...' : '打开' }}
            </span>
          </div>
        </button>
      </div>
    </div>

    <!-- New Axis + Save JSON (Pure filename only!) -->
    <div class="grid grid-cols-1 md:grid-cols-2 gap-4 pt-3 border-t border-[#e2eae7]">
      <div class="space-y-1.5">
        <div class="text-[12px] text-[#8ba09b]">新建空白轴</div>
        <div class="flex items-center gap-2">
          <input
            v-model="newName"
            type="text"
            class="paper-input flex-1 min-w-0"
            placeholder="轴名称"
            @keyup.enter="onCreateNew"
          />
          <input
            v-model="newStage"
            type="text"
            class="paper-input w-24 font-mono uppercase"
            placeholder="关卡 1-7"
            @keyup.enter="onCreateNew"
          />
          <button type="button" class="btn-soft shrink-0" :disabled="working" @click="onCreateNew">
            新建
          </button>
        </div>
      </div>

      <div class="space-y-1.5">
        <div class="text-[12px] text-[#8ba09b]">保存当前轴（自动存入 axes/ 目录）</div>
        <div class="flex items-center gap-2">
          <div
            class="flex-1 min-w-0 flex items-center bg-[#fbfdfd] border-[1.5px] border-[#e2eae7] focus-within:border-[#4fb3a0] focus-within:bg-white rounded-[9px] px-2.5 transition-colors"
          >
            <input
              v-model="saveFilename"
              type="text"
              class="flex-1 min-w-0 bg-transparent border-0 outline-none py-[7px] text-[13px] text-[#33424a] placeholder:text-[#aabbb6]"
              :placeholder="axis.meta.name || '如：1-7_稳定刷土'"
              @keyup.enter="onSaveAs"
            />
            <span class="text-[12px] font-mono text-[#9cb0aa] select-none shrink-0">.json</span>
          </div>
          <button type="button" class="btn-soft shrink-0" :disabled="working" @click="onSaveAs">
            保存 JSON
          </button>
        </div>
      </div>
    </div>

    <!-- Legacy Excel Import & Report Export -->
    <div class="flex flex-wrap items-center justify-between gap-3 pt-3 border-t border-[#e2eae7]">
      <div class="text-[12.5px] text-[#8ba09b]">
        兼容旧版 WAA Excel 模板导入，及本次运行结果战报导出
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <input
          ref="fileInputRef"
          type="file"
          accept=".xlsx"
          class="hidden"
          @change="onXlsxUpload"
        />
        <button type="button" class="btn-blue" :disabled="working" @click="fileInputRef?.click()">
          上传 .xlsx 导入
        </button>
        <button type="button" class="btn-soft" :disabled="working" @click="onExportReport">
          导出运行战报
        </button>
      </div>
    </div>
  </section>
</template>
