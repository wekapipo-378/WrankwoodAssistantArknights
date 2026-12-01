<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ApiError, api } from '../api/client'
import { applyLoadedAxis, pushToast } from '../stores/waaStore'

const emit = defineEmits<{
  loaded: []
}>()

const promptText = ref('')
const loadingPrompt = ref(false)
const showPromptPreview = ref(false)
const copied = ref(false)

const rawJson = ref('')
const importing = ref(false)
const errorIssues = ref<string[]>([])

async function fetchPrompt(): Promise<void> {
  loadingPrompt.value = true
  try {
    const res = await api.getAiPrompt()
    promptText.value = res.prompt || ''
  } catch (err) {
    pushToast('error', `获取 AI 提示词失败: ${err instanceof Error ? err.message : ''}`)
  } finally {
    loadingPrompt.value = false
  }
}

async function copyPrompt(): Promise<void> {
  if (!promptText.value) {
    await fetchPrompt()
  }
  if (!promptText.value) return
  try {
    await navigator.clipboard.writeText(promptText.value)
  } catch {
    const ta = document.createElement('textarea')
    ta.value = promptText.value
    document.body.appendChild(ta)
    ta.select()
    document.execCommand('copy')
    document.body.removeChild(ta)
  }
  copied.value = true
  pushToast('success', 'AI 转轴 Prompt 已复制到剪贴板')
  window.setTimeout(() => {
    copied.value = false
  }, 2000)
}

function stripMarkdownFence(text: string): string {
  const trimmed = text.trim()
  const match = trimmed.match(/^```(?:json)?\s*([\s\S]*?)\s*```$/i)
  return match ? match[1].trim() : trimmed
}

async function onImport(): Promise<void> {
  errorIssues.value = []
  const cleaned = stripMarkdownFence(rawJson.value)
  if (!cleaned) {
    errorIssues.value = ['请先粘贴 AI 生成的 JSON 内容']
    return
  }

  importing.value = true
  try {
    const res = await api.importJson(cleaned)
    applyLoadedAxis(res.axis, res.map, null, res.warnings)
    pushToast('success', `JSON 校验通过，已导入 ${res.axis.actions.length} 条动作`)
    rawJson.value = ''
    emit('loaded')
  } catch (err) {
    if (err instanceof ApiError) {
      errorIssues.value = err.issues.length > 0 ? err.issues : [err.message]
    } else {
      errorIssues.value = [err instanceof Error ? err.message : '导入失败']
    }
  } finally {
    importing.value = false
  }
}

onMounted(() => {
  void fetchPrompt()
})
</script>

<template>
  <section class="paper-card px-5 py-4 space-y-3">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div>
        <h3 class="text-[15px] font-semibold text-[#33424a]">AI 转轴助手（JSON 导入）</h3>
        <p class="text-[12px] text-[#8ba09b] mt-0.5">
          复制 Prompt 发给大模型生成标准 JSON，再粘贴到下方自动校验导入
        </p>
      </div>
      <div class="flex items-center gap-2">
        <button
          type="button"
          class="btn-ghost text-[12.5px]"
          @click="showPromptPreview = !showPromptPreview"
        >
          {{ showPromptPreview ? '收起 Prompt' : '查看 Prompt' }}
        </button>
        <button
          type="button"
          class="btn-soft"
          :disabled="loadingPrompt"
          @click="copyPrompt"
        >
          {{ copied ? '已复制 Prompt' : '一键复制 AI 转轴 Prompt' }}
        </button>
      </div>
    </div>

    <textarea
      v-if="showPromptPreview"
      :value="loadingPrompt ? '正在加载...' : promptText"
      readonly
      rows="6"
      class="paper-input w-full font-mono text-[11.5px] leading-relaxed text-[#6b7f7b] resize-y"
    />

    <textarea
      v-model="rawJson"
      rows="5"
      placeholder='在此粘贴 AI 生成的 JSON（支持自动去除 ```json 代码块标记）'
      class="paper-input w-full font-mono text-[12px] leading-relaxed resize-y"
    />

    <div class="flex items-center justify-end">
      <button type="button" class="btn-main" :disabled="importing" @click="onImport">
        {{ importing ? '校验中...' : '校验并导入 JSON' }}
      </button>
    </div>

    <!-- Clean 422 Validation Error List -->
    <div
      v-if="errorIssues.length > 0"
      class="rounded-xl bg-[#f9e9e9]/85 px-4 py-3 text-[12.5px] text-[#c96f6f] space-y-1"
    >
      <div class="font-semibold">校验未通过（{{ errorIssues.length }} 项）</div>
      <ul class="list-disc pl-5 space-y-0.5 font-mono text-[11.5px]">
        <li v-for="(issue, idx) in errorIssues" :key="idx">{{ issue }}</li>
      </ul>
    </div>
  </section>
</template>
