<script setup lang="ts">
import { nextTick, ref, watch } from 'vue'
import { clearEvents, useWaaStore } from '../stores/waaStore'
import {
  actionKindLabel,
  baseFilename,
  directionArrow,
  formatTimestamp,
  stripAxisExtension,
} from '../utils/format'
import type { AxisAction, RuntimeEventItem } from '../types/waa'

const { events, axis } = useWaaStore()
const listRef = ref<HTMLDivElement | null>(null)

interface FormattedLog {
  tag: string
  tagCls: string
  text: string
}

function directionCompact(dir: unknown): string {
  const s = typeof dir === 'string' ? dir.trim() : ''
  if (!s) return ''
  const arrow = directionArrow(s)
  switch (s.toLowerCase()) {
    case 'up':
    case '上':
      return `${arrow}上`
    case 'down':
    case '下':
      return `${arrow}下`
    case 'left':
    case '左':
      return `${arrow}左`
    case 'right':
    case '右':
      return `${arrow}右`
    default:
      return ''
  }
}

function findAction(actionId: unknown): AxisAction | undefined {
  if (typeof actionId !== 'string' || !actionId) return undefined
  return axis.value.actions.find((a) => a.id === actionId)
}

function describeActionBrief(raw: Partial<AxisAction> | null | undefined): string {
  if (!raw) return ''
  const parts: string[] = []
  if (raw.frame != null && Number.isFinite(Number(raw.frame))) {
    parts.push(`第 ${Math.trunc(Number(raw.frame))} 帧`)
  }
  if (raw.kind) {
    parts.push(actionKindLabel(raw.kind))
  }
  if (raw.kind === 'rate') {
    if (raw.rate_mode === 'manual' && raw.rate_percent != null) {
      parts.push(`手动 ${raw.rate_percent}%`)
    } else {
      parts.push('自动回费')
    }
  } else {
    if (raw.unit) parts.push(String(raw.unit))
    if (raw.pos) parts.push(String(raw.pos).toUpperCase())
    if (raw.kind === 'deploy') {
      const dir = directionCompact(raw.dir)
      if (dir) parts.push(dir)
    }
  }
  return parts.join(' ')
}

function sanitizeValue(val: unknown): string {
  if (val == null) return ''
  if (typeof val === 'string') {
    // Never leak full Windows/POSIX paths into user-facing logs
    if (/^[A-Za-z]:[\\/]/.test(val) || val.startsWith('/')) {
      return baseFilename(val)
    }
    return val
  }
  if (typeof val === 'object') {
    return ''
  }
  return String(val)
}

function formatEvent(ev: RuntimeEventItem): FormattedLog {
  const kind = (ev.kind || '').toLowerCase()
  const d = ev.data || {}

  switch (kind) {
    case 'axis_loaded': {
      const name =
        (typeof d.name === 'string' && d.name.trim()) ||
        stripAxisExtension(typeof d.path === 'string' ? d.path : '') ||
        '未命名轴'
      const count = typeof d.action_count === 'number' ? d.action_count : axis.value.actions.length
      const stage = typeof d.stage_code === 'string' && d.stage_code.trim() ? ` · ${d.stage_code.trim()}` : ''
      return {
        tag: '[加载]',
        tagCls: 'text-[#2e8f7e]',
        text: `已加载轴「${name}」${stage}（${count} 条动作）`,
      }
    }

    case 'axis_saved': {
      const file = baseFilename(typeof d.path === 'string' ? d.path : '') || '轴文件.json'
      return {
        tag: '[保存]',
        tagCls: 'text-[#2e8f7e]',
        text: `已保存轴文件：${file}`,
      }
    }

    case 'axis_created': {
      const name = (typeof d.name === 'string' && d.name.trim()) || '未命名轴'
      return {
        tag: '[新建]',
        tagCls: 'text-[#2e8f7e]',
        text: `已新建轴「${name}」`,
      }
    }

    case 'axis_updated': {
      const name = typeof d.name === 'string' && d.name.trim() ? `「${d.name.trim()}」` : ''
      return {
        tag: '[同步]',
        tagCls: 'text-[#8ba09b]',
        text: `轴${name}修改已同步`,
      }
    }

    case 'axis_hot_updated': {
      const n = typeof d.pending_count === 'number' ? d.pending_count : null
      return {
        tag: '[热改]',
        tagCls: 'text-[#5b83a8]',
        text: n != null ? `热修改已生效（剩余 ${n} 条待执行）` : '热修改已生效',
      }
    }

    case 'record_start':
      return {
        tag: '[录轴]',
        tagCls: 'text-[#c96f6f]',
        text: '开始录制操作，可直接切回游戏正常游玩',
      }

    case 'record_stop': {
      const count = typeof d.recorded_count === 'number' ? d.recorded_count : 0
      return {
        tag: '[录轴]',
        tagCls: 'text-[#8ba09b]',
        text: `录轴已停止（共录得 ${count} 步）`,
      }
    }

    case 'record_op': {
      const rawAct =
        d.action && typeof d.action === 'object' ? (d.action as Partial<AxisAction>) : null
      const brief = describeActionBrief(rawAct)
      return {
        tag: '[录轴]',
        tagCls: 'text-[#5b83a8]',
        text: brief ? `已录：${brief}` : '已录制一条新操作',
      }
    }

    case 'mark_frame':
    case 'frame_marked':
    case 'mark': {
      const f = d.frame != null ? Math.trunc(Number(d.frame)) : null
      return {
        tag: '[记帧]',
        tagCls: 'text-[#5b83a8]',
        text: f != null && Number.isFinite(f) ? `已记入第 ${f} 帧` : '已记入当前帧',
      }
    }

    case 'action_start': {
      const act = findAction(d.action_id)
      const frame =
        d.target_frame != null && Number.isFinite(Number(d.target_frame))
          ? Math.trunc(Number(d.target_frame))
          : act?.frame
      const kindStr = actionKindLabel(
        typeof d.action_kind === 'string' ? d.action_kind : act?.kind,
      )
      const unitStr = act?.unit ? ` ${act.unit}` : ''
      const posStr = act?.pos ? ` ${act.pos.toUpperCase()}` : ''
      const framePrefix = frame != null ? `第 ${frame} 帧 ` : ''
      return {
        tag: '[执行]',
        tagCls: 'text-[#5b83a8]',
        text: `${framePrefix}${kindStr}${unitStr}${posStr} — 开始执行`,
      }
    }

    case 'action_done': {
      const act = findAction(d.action_id)
      const statusRaw = typeof d.status === 'string' ? d.status.toLowerCase() : ''
      const actual =
        d.actual_frame != null && Number.isFinite(Number(d.actual_frame))
          ? Math.trunc(Number(d.actual_frame))
          : act?.frame
      const kindStr = act ? actionKindLabel(act.kind) : '动作'
      const unitStr = act?.unit ? ` ${act.unit}` : ''
      const framePrefix = actual != null ? `第 ${actual} 帧 ` : ''
      const noteStr = typeof d.note === 'string' && d.note.trim() ? `（${d.note.trim()}）` : ''

      if (statusRaw === 'ok') {
        return {
          tag: '[执行]',
          tagCls: 'text-[#2e8f7e]',
          text: `${framePrefix}${kindStr}${unitStr} — 成功${noteStr}`,
        }
      }
      if (statusRaw === 'failed') {
        return {
          tag: '[执行]',
          tagCls: 'text-[#c96f6f]',
          text: `${framePrefix}${kindStr}${unitStr} — 失败${noteStr}`,
        }
      }
      if (statusRaw === 'skipped') {
        return {
          tag: '[执行]',
          tagCls: 'text-[#8ba09b]',
          text: `${framePrefix}${kindStr}${unitStr} — 已跳过${noteStr}`,
        }
      }
      return {
        tag: '[执行]',
        tagCls: 'text-[#5b83a8]',
        text: `${framePrefix}${kindStr}${unitStr}${noteStr}`,
      }
    }

    case 'clock_calibrated': {
      const parts: string[] = ['帧号已校准']
      if (d.frame != null && Number.isFinite(Number(d.frame))) {
        parts.push(`当前第 ${Math.trunc(Number(d.frame))} 帧`)
      }
      if (d.offset != null && Number.isFinite(Number(d.offset)) && Number(d.offset) !== 0) {
        const off = Math.trunc(Number(d.offset))
        parts.push(`偏移 ${off > 0 ? '+' : ''}${off}`)
      }
      return {
        tag: '[校准]',
        tagCls: 'text-[#c28b27]',
        text: parts.join(' · '),
      }
    }

    case 'run_start':
    case 'run_started': {
      const f = d.start_frame != null && Number.isFinite(Number(d.start_frame))
        ? Math.trunc(Number(d.start_frame))
        : null
      return {
        tag: '[运行]',
        tagCls: 'text-[#2e8f7e]',
        text: f != null && f > 0 ? `开始执行轴（从第 ${f} 帧起跑）` : '开始执行当前轴',
      }
    }

    case 'run_stop':
    case 'run_stopped': {
      const f = d.frame != null && Number.isFinite(Number(d.frame)) ? Math.trunc(Number(d.frame)) : null
      return {
        tag: '[运行]',
        tagCls: 'text-[#8ba09b]',
        text: f != null ? `已停止运行（停在第 ${f} 帧）` : '已停止运行',
      }
    }

    case 'run_complete':
    case 'run_finished': {
      const f = d.frame != null && Number.isFinite(Number(d.frame)) ? Math.trunc(Number(d.frame)) : null
      return {
        tag: '[运行]',
        tagCls: 'text-[#2e8f7e]',
        text: f != null ? `轴执行完毕（第 ${f} 帧），保持会话等待 F5/F6` : '轴执行完毕',
      }
    }

    case 'stop_requested':
      return {
        tag: '[运行]',
        tagCls: 'text-[#8ba09b]',
        text: '正在停止运行…',
      }

    case 'auto_stop':
      return {
        tag: '[停轴]',
        tagCls: 'text-[#c28b27]',
        text: '检测到离开战斗画面，已自动停止运行',
      }

    case 'rollback_stop': {
      const maxF = d.max_frame_seen != null ? Math.trunc(Number(d.max_frame_seen)) : null
      const curF = d.current_frame != null ? Math.trunc(Number(d.current_frame)) : null
      return {
        tag: '[停轴]',
        tagCls: 'text-[#c96f6f]',
        text:
          maxF != null && curF != null
            ? `检测到帧号大幅回退（${maxF} → ${curF}），已自动停轴保护`
            : '检测到帧号异常回退，已自动停轴保护',
      }
    }

    case 'manual_pause_requested':
    case 'manual_pause': {
      const f = d.frame != null && Number.isFinite(Number(d.frame)) ? Math.trunc(Number(d.frame)) : null
      return {
        tag: '[暂停]',
        tagCls: 'text-[#c28b27]',
        text: f != null ? `已暂停（第 ${f} 帧）` : '已暂停运行',
      }
    }

    case 'manual_resume_requested':
    case 'manual_resume': {
      const f = d.frame != null && Number.isFinite(Number(d.frame)) ? Math.trunc(Number(d.frame)) : null
      return {
        tag: '[继续]',
        tagCls: 'text-[#2e8f7e]',
        text: f != null ? `已恢复运行（第 ${f} 帧）` : '已恢复运行',
      }
    }

    case 'pause_action_waiting': {
      const f = d.frame != null && Number.isFinite(Number(d.frame)) ? Math.trunc(Number(d.frame)) : null
      return {
        tag: '[暂停]',
        tagCls: 'text-[#c28b27]',
        text: f != null ? `到达暂停节点（第 ${f} 帧），等待手动恢复` : '到达暂停节点，等待手动恢复',
      }
    }

    case 'entry_pause_done':
      return {
        tag: '[开局]',
        tagCls: 'text-[#2e8f7e]',
        text: d.paused ? '开局抢暂停已触发' : '开局检测完成',
      }

    case 'window_attached':
      return {
        tag: '[窗口]',
        tagCls: 'text-[#2e8f7e]',
        text: '已连接到明日方舟游戏窗口',
      }

    case 'window_lost':
      return {
        tag: '[窗口]',
        tagCls: 'text-[#c28b27]',
        text: '游戏窗口连接已断开',
      }

    case 'card_bound':
      return {
        tag: '[绑卡]',
        tagCls: 'text-[#2e8f7e]',
        text: `已绑定临时头像：${String(d.unit ?? '')}`,
      }

    case 'card_unbound':
      return {
        tag: '[绑卡]',
        tagCls: 'text-[#8ba09b]',
        text: `已解除临时头像绑定：${String(d.unit ?? '')}`,
      }

    case 'report_exported': {
      const file = baseFilename(typeof d.path === 'string' ? d.path : '') || '战报.xlsx'
      return {
        tag: '[战报]',
        tagCls: 'text-[#2e8f7e]',
        text: `已导出运行战报：${file}`,
      }
    }

    case 'resources_updated':
      return {
        tag: '[资源]',
        tagCls: 'text-[#2e8f7e]',
        text: typeof d.message === 'string' && d.message.trim() ? d.message.trim() : '游戏资源已更新',
      }

    case 'error':
      return {
        tag: '[异常]',
        tagCls: 'text-[#c96f6f]',
        text: sanitizeValue(d.message ?? d.error) || '发生运行异常',
      }

    case 'warn':
    case 'warning':
      return {
        tag: '[提示]',
        tagCls: 'text-[#c28b27]',
        text: sanitizeValue(d.message ?? d.warn) || '运行提醒',
      }

    default: {
      if (typeof d.message === 'string' && d.message.trim()) {
        return {
          tag: '[事件]',
          tagCls: 'text-[#8ba09b]',
          text: sanitizeValue(d.message),
        }
      }
      const pieces = Object.values(d)
        .map((v) => sanitizeValue(v))
        .filter((s) => s.length > 0)
      return {
        tag: '[事件]',
        tagCls: 'text-[#8ba09b]',
        text: pieces.length > 0 ? pieces.join(' · ') : kind,
      }
    }
  }
}

watch(
  () => events.value.length,
  async () => {
    await nextTick()
    if (listRef.value) {
      listRef.value.scrollTop = listRef.value.scrollHeight
    }
  },
)
</script>

<template>
  <section v-if="events.length > 0" class="paper-card px-5 py-3.5 min-w-0">
    <div class="flex items-center justify-between mb-2">
      <span class="text-[13px] font-semibold text-[#33424a]">运行日志</span>
      <button
        type="button"
        class="text-[12px] text-[#8ba09b] hover:text-[#33424a] transition-colors cursor-pointer bg-transparent border-0"
        @click="clearEvents"
      >
        清空
      </button>
    </div>

    <div
      ref="listRef"
      class="max-h-[172px] overflow-y-auto overflow-x-hidden space-y-1 text-[12.5px] leading-[1.6]"
    >
      <div
        v-for="ev in events"
        :key="ev.id"
        class="flex items-baseline gap-2 min-w-0"
      >
        <span class="shrink-0 font-mono text-[11.5px] text-[#9cb0aa] tabular">
          {{ formatTimestamp(ev.ts) }}
        </span>
        <span
          class="shrink-0 font-medium text-[12px]"
          :class="formatEvent(ev).tagCls"
        >
          {{ formatEvent(ev).tag }}
        </span>
        <span class="min-w-0 flex-1 text-[#33424a] break-words whitespace-normal">
          {{ formatEvent(ev).text }}
        </span>
      </div>
    </div>
  </section>
</template>
