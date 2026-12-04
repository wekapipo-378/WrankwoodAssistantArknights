<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { api, type NavConfig } from '../api/client'
import { pushToast } from '../stores/waaStore'

// 自动重进设置：存在 out/nav_dev.json，下次按「开始运行」才生效
const cfg = ref<NavConfig>({ auto_restart: false, practice: true, leak_limit: 1 })
const loading = ref(false)
const saving = ref(false)

async function load(): Promise<void> {
  loading.value = true
  try {
    cfg.value = await api.getNavConfig()
  } catch (err) {
    pushToast('error', `读不到自动重进设置：${err instanceof Error ? err.message : String(err)}`)
  } finally {
    loading.value = false
  }
}

async function save(): Promise<void> {
  saving.value = true
  try {
    cfg.value = await api.putNavConfig({ ...cfg.value, leak_limit: Number(cfg.value.leak_limit) })
    pushToast('success', '自动重进设置已保存，下次开始运行时生效')
  } catch (err) {
    pushToast('error', `保存失败：${err instanceof Error ? err.message : String(err)}`)
    await load()
  } finally {
    saving.value = false
  }
}

onMounted(load)
</script>

<template>
  <section class="paper-card px-5 py-4 space-y-4">
    <div>
      <h3 class="text-[15px] font-semibold text-[#33424a]">自动重进</h3>
      <p class="text-[12px] text-[#8ba09b] mt-0.5">
        没打成功就自己退出、重进这一关再打，直到成功；改完下次「开始运行」才生效
      </p>
    </div>

    <div class="grid grid-cols-1 sm:grid-cols-3 gap-3.5">
      <label class="flex items-center gap-2 cursor-pointer">
        <input
          v-model="cfg.auto_restart"
          type="checkbox"
          :disabled="loading || saving"
          @change="save"
        />
        <span class="text-[13px] text-[#33424a]">开启自动重进</span>
      </label>

      <div class="flex flex-col gap-1">
        <span class="text-[12px] text-[#8ba09b]">打法</span>
        <span class="text-[13px] text-[#33424a]">演习（不花理智；首版只支持演习）</span>
      </div>

      <label class="flex flex-col gap-1">
        <span class="text-[12px] text-[#8ba09b]">扣多少血就重开</span>
        <input
          v-model.number="cfg.leak_limit"
          type="number"
          min="1"
          step="1"
          class="paper-input font-mono"
          :disabled="loading || saving"
          @change="save"
        />
        <span class="text-[11.5px] text-[#a3b3ae]">
          默认 1：扣了血就放弃这一把重开（先做完手上的动作，再按 V 放弃）
        </span>
      </label>
    </div>
  </section>
</template>
