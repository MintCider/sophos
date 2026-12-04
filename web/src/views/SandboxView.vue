<script setup lang="ts">
import {
  NButton,
  NCard,
  NEmpty,
  NInput,
  NInputNumber,
  NPopconfirm,
  NSelect,
  NSpace,
  NSwitch,
  NTabPane,
  NTabs,
  NTag,
  NText,
  useMessage,
} from 'naive-ui'
import {
  ChevronDown,
  ChevronRight,
  ExternalLink,
  Pin,
  RefreshCw,
  RotateCcw,
  Save,
  Square,
  Terminal,
  Wifi,
  WifiOff,
  XCircle,
} from 'lucide-vue-next'
import { computed, onMounted, reactive, ref, watch } from 'vue'
import api from '@/api'
import SubjectAvatar from '@/components/SubjectAvatar.vue'

interface SandboxOverview {
  runner: { status: string; image?: string; egress_network?: string; error?: string }
  scheduler: {
    active_task_id: string | null
    active_conversation_id: number | null
    active_is_master: boolean
    queued_task_ids: string[]
    queue_length: number
  }
  executor_slot: { alias: string; model: string; api_type: string }
  default_slot: { alias: string; model: string; api_type: string }
  settings: Record<string, number>
}

interface WorkspaceItem {
  id: number
  conversation_id: number
  conversation_name: string
  conversation_kind: string
  status: string
  container_id: string | null
  network_mode: 'egress' | 'none'
  pinned: boolean
  size_bytes: number
  last_used_at: string | null
}

interface TaskArtifact {
  file_id: number
  path: string
  filename: string
  kind: string
  summary?: string
}

interface TaskExecEntry {
  round: number
  tool: string
  summary: string
  ok: boolean
  duration_ms: number
  exit_code?: number | null
}

interface SandboxTaskItem {
  id: number
  task_id: string
  conversation_id: number
  conversation_name: string
  requested_by_user_id: number | null
  requester_name: string
  is_master: boolean
  status: string
  goal: string
  instructions: string
  input_file_ids: number[]
  brief: string | null
  artifacts: TaskArtifact[]
  workspace_changes: string[]
  exec_log: TaskExecEntry[]
  error: string | null
  rounds_used: number
  started_at: string | null
  completed_at: string | null
  created_at: string | null
}

interface ProviderOptionItem {
  alias: string
  base_urls: Record<string, string>
  models?: string[]
}

const message = useMessage()
const activeTab = ref<'tasks' | 'workspaces' | 'quotas'>('tasks')
const loading = ref(false)

const overview = ref<SandboxOverview | null>(null)
const workspaces = ref<WorkspaceItem[]>([])
const tasks = ref<SandboxTaskItem[]>([])
const taskStatusFilter = ref('')
const expandedTask = ref('')

// Executor model slot editor
const providers = ref<ProviderOptionItem[]>([])
const slotForm = reactive({ alias: '', model: '', api_type: 'openai' })
const slotSaving = ref(false)

// Quota settings form
const quotaForm = reactive<Record<string, number>>({
  sandbox_user_cpu: 1.0,
  sandbox_user_memory_mb: 512,
  sandbox_user_disk_mb: 512,
  sandbox_user_cooldown_seconds: 60,
  sandbox_user_max_rounds: 12,
  sandbox_user_exec_timeout: 60,
  sandbox_master_cpu: 1.5,
  sandbox_master_memory_mb: 1536,
  sandbox_master_disk_mb: 2048,
  sandbox_master_max_rounds: 25,
  sandbox_master_exec_timeout: 300,
  sandbox_max_queue_size: 3,
})
const quotaSaving = ref(false)

const taskStatusOptions = [
  { label: '全部状态', value: '' },
  { label: '运行中', value: 'running' },
  { label: '排队中', value: 'queued' },
  { label: '已完成', value: 'completed' },
  { label: '失败', value: 'failed' },
  { label: '被抢占', value: 'preempted' },
  { label: '已取消', value: 'cancelled' },
]

const apiTypeOptions = [
  { label: 'OpenAI', value: 'openai' },
  { label: 'Gemini', value: 'gemini' },
  { label: 'Anthropic', value: 'anthropic' },
]

const providerOptions = computed(() =>
  providers.value.map((p) => ({ label: p.alias, value: p.alias })),
)

function errorText(err: any, fallback: string) {
  return err?.response?.data?.error ?? err?.response?.data?.reason ?? fallback
}

function formatBytes(bytes: number | null | undefined) {
  if (!bytes) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB']
  let v = bytes
  let i = 0
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024
    i += 1
  }
  return `${v >= 10 || i === 0 ? v.toFixed(0) : v.toFixed(1)} ${units[i]}`
}

function formatTime(iso: string | null) {
  if (!iso) return '-'
  return new Date(iso).toLocaleString('zh-CN', { hour12: false })
}

function statusTagType(status: string): 'success' | 'warning' | 'error' | 'info' | 'default' {
  if (status === 'completed' || status === 'running' || status === 'ok') return 'success'
  if (status === 'queued' || status === 'preempted') return 'warning'
  if (status === 'failed' || status === 'offline' || status === 'interrupted') return 'error'
  return 'default'
}

async function loadOverview() {
  const { data } = await api.get<SandboxOverview>('/sandbox/overview')
  overview.value = data
  Object.assign(quotaForm, data.settings)
  slotForm.alias = data.executor_slot.alias || ''
  slotForm.model = data.executor_slot.model || ''
  slotForm.api_type = data.executor_slot.api_type || 'openai'
}

async function loadWorkspaces() {
  const { data } = await api.get('/sandbox/workspaces')
  workspaces.value = data.items ?? []
}

async function loadTasks() {
  const params: Record<string, string | number> = { limit: 40 }
  if (taskStatusFilter.value) params.status = taskStatusFilter.value
  const { data } = await api.get('/sandbox/tasks', { params })
  tasks.value = data.items ?? []
}

async function loadProviders() {
  try {
    const { data } = await api.get('/providers')
    providers.value = data.providers ?? []
  } catch { /* ignore */ }
}

async function refreshAll() {
  loading.value = true
  try {
    await Promise.all([loadOverview(), loadWorkspaces(), loadTasks()])
  } catch (err) {
    message.error(errorText(err, '加载沙箱状态失败'))
  } finally {
    loading.value = false
  }
}

async function saveExecutorSlot() {
  if (!slotForm.alias || !slotForm.model.trim()) {
    message.warning('请选择服务商并填写模型名')
    return
  }
  slotSaving.value = true
  try {
    const { data } = await api.put('/workflows/slots/executor', {
      alias: slotForm.alias,
      model: slotForm.model.trim(),
      api_type: slotForm.api_type,
    })
    message.success(data.message || '已更新 Executor 模型槽')
    await loadOverview()
  } catch (err) {
    message.error(errorText(err, '更新 Executor 模型槽失败'))
  } finally {
    slotSaving.value = false
  }
}

async function saveQuotas() {
  quotaSaving.value = true
  try {
    await api.put('/sandbox/settings', { ...quotaForm })
    message.success('沙箱配额已保存')
    await loadOverview()
  } catch (err) {
    message.error(errorText(err, '保存配额失败'))
  } finally {
    quotaSaving.value = false
  }
}

async function toggleNetwork(ws: WorkspaceItem, enabled: boolean) {
  const next = enabled ? 'egress' : 'none'
  try {
    await api.patch(`/sandbox/workspaces/${ws.conversation_id}`, { network_mode: next })
    ws.network_mode = next
    message.success(enabled ? '已开启公网访问（隔离内网）' : '已切换为完全断网')
    await loadWorkspaces()
  } catch (err) {
    message.error(errorText(err, '切换网络失败'))
  }
}

async function togglePinned(ws: WorkspaceItem, pinned: boolean) {
  try {
    await api.patch(`/sandbox/workspaces/${ws.conversation_id}`, { pinned })
    ws.pinned = pinned
  } catch (err) {
    message.error(errorText(err, '更新固定状态失败'))
  }
}

async function stopWorkspace(convId: number) {
  try {
    await api.post(`/sandbox/workspaces/${convId}/stop`)
    message.success(`已停止会话 #${convId} 容器`)
    await loadWorkspaces()
  } catch (err) {
    message.error(errorText(err, '停止容器失败'))
  }
}

async function resetWorkspace(convId: number) {
  try {
    await api.post(`/sandbox/workspaces/${convId}/reset`)
    message.success(`已重置会话 #${convId} 工作区`)
    await loadWorkspaces()
  } catch (err) {
    message.error(errorText(err, '重置工作区失败'))
  }
}

async function cancelTask(taskId: string) {
  try {
    await api.post(`/sandbox/tasks/${taskId}/cancel`)
    message.success(`已取消任务 ${taskId}`)
    await Promise.all([loadOverview(), loadTasks()])
  } catch (err) {
    message.error(errorText(err, '取消任务失败'))
  }
}

watch(taskStatusFilter, () => void loadTasks())
onMounted(() => {
  void loadProviders()
  void refreshAll()
})
</script>

<template>
  <div class="sandbox-page">
    <div class="page-header">
      <h1>沙箱</h1>
      <NButton size="small" :loading="loading" @click="refreshAll">
        <template #icon><RefreshCw :size="14" /></template>
        刷新
      </NButton>
    </div>

    <!-- 运行状态 & Executor 模型槽 -->
    <div v-if="overview" class="top-grid">
      <NCard size="small" class="panel-card">
        <div class="card-label">运行状态</div>
        <div class="status-row">
          <NTag :type="statusTagType(overview.runner.status)" size="small" :bordered="false">
            Runner: {{ overview.runner.status }}
          </NTag>
          <NTag v-if="overview.scheduler.active_task_id" type="info" size="small" :bordered="false">
            执行中 {{ overview.scheduler.active_task_id }}
          </NTag>
          <NTag v-else size="small" :bordered="false">空闲</NTag>
          <NText depth="3" class="meta">排队 {{ overview.scheduler.queue_length }}</NText>
        </div>
        <div v-if="overview.runner.image" class="meta" style="margin-top: 8px">
          镜像：<code>{{ overview.runner.image }}</code> · 网络：<code>{{ overview.runner.egress_network }}</code>
        </div>
      </NCard>

      <NCard size="small" class="panel-card">
        <div class="card-label">
          Executor 模型槽
          <NText depth="3" style="font-weight: 400; margin-left: 6px">
            （未单独配置时自动回退主模型 {{ overview.default_slot.alias }} / {{ overview.default_slot.model }}）
          </NText>
        </div>
        <div class="slot-row">
          <NSelect
            v-model:value="slotForm.alias"
            :options="providerOptions"
            size="small"
            placeholder="服务商"
            style="width: 140px"
          />
          <NInput
            v-model:value="slotForm.model"
            size="small"
            placeholder="模型名"
            style="flex: 1; min-width: 150px"
          />
          <NSelect
            v-model:value="slotForm.api_type"
            :options="apiTypeOptions"
            size="small"
            style="width: 110px"
          />
          <NButton size="small" type="primary" :loading="slotSaving" @click="saveExecutorSlot">
            <template #icon><Save :size="14" /></template>
            保存
          </NButton>
        </div>
      </NCard>
    </div>

    <!-- 主内容 Tabs -->
    <NCard size="small" class="panel-card">
      <NTabs v-model:value="activeTab" type="line" animated>
        <!-- 任务记录 -->
        <NTabPane name="tasks" :tab="`任务记录 (${tasks.length})`">
          <div class="toolbar">
            <NSelect
              v-model:value="taskStatusFilter"
              :options="taskStatusOptions"
              size="small"
              style="width: 150px"
            />
          </div>

          <NEmpty v-if="!tasks.length" description="暂无沙箱任务记录" style="padding: 36px 0" />

          <div v-else class="task-list">
            <div v-for="t in tasks" :key="t.task_id" class="task-card">
              <div class="task-head">
                <div class="task-meta">
                  <SubjectAvatar type="conversation" :id="t.conversation_id" :name="t.conversation_name" :size="22" />
                  <span class="conv-name">{{ t.conversation_name }}</span>
                  <NTag :type="statusTagType(t.status)" size="tiny" :bordered="false">{{ t.status }}</NTag>
                  <NTag v-if="t.is_master" type="warning" size="tiny" :bordered="false">Master</NTag>
                  <code class="meta">{{ t.task_id }}</code>
                  <NText depth="3" class="meta">{{ t.rounds_used }} 轮 · {{ formatTime(t.created_at) }}</NText>
                </div>
                <NSpace :size="4">
                  <NButton
                    v-if="t.status === 'queued' || t.status === 'running'"
                    size="tiny"
                    type="error"
                    quaternary
                    @click="cancelTask(t.task_id)"
                  >
                    <template #icon><XCircle :size="13" /></template>
                    取消
                  </NButton>
                  <NButton
                    v-if="t.exec_log.length"
                    size="tiny"
                    quaternary
                    @click="expandedTask = expandedTask === t.task_id ? '' : t.task_id"
                  >
                    <template #icon>
                      <component :is="expandedTask === t.task_id ? ChevronDown : ChevronRight" :size="14" />
                    </template>
                    步骤 ({{ t.exec_log.length }})
                  </NButton>
                </NSpace>
              </div>

              <div class="task-goal">{{ t.goal }}</div>
              <div v-if="t.brief" class="task-brief">{{ t.brief }}</div>
              <div v-if="t.error" class="task-error">{{ t.error }}</div>

              <div v-if="t.artifacts.length" class="artifact-row">
                <NButton
                  v-for="a in t.artifacts"
                  :key="`${a.file_id}:${a.path}`"
                  tag="a"
                  :href="`/api/files/${a.file_id}`"
                  target="_blank"
                  size="tiny"
                  secondary
                >
                  <template #icon><ExternalLink :size="12" /></template>
                  #f{{ a.file_id }} {{ a.filename || a.path }}
                </NButton>
              </div>

              <div v-if="expandedTask === t.task_id && t.exec_log.length" class="exec-log">
                <div v-for="(step, idx) in t.exec_log" :key="idx" class="exec-step">
                  <Terminal :size="12" />
                  <span class="step-round">R{{ step.round }}</span>
                  <code>{{ step.tool }}</code>
                  <span class="step-summary">{{ step.summary }}</span>
                  <NText depth="3" class="meta">{{ step.duration_ms }}ms</NText>
                </div>
              </div>
            </div>
          </div>
        </NTabPane>

        <!-- 工作区管理 -->
        <NTabPane name="workspaces" :tab="`工作区 (${workspaces.length})`">
          <NEmpty v-if="!workspaces.length" description="暂无已创建的工作区" style="padding: 36px 0" />

          <div v-else class="ws-list">
            <div v-for="ws in workspaces" :key="ws.conversation_id" class="ws-card">
              <div class="ws-info">
                <SubjectAvatar type="conversation" :id="ws.conversation_id" :name="ws.conversation_name" :size="28" />
                <div>
                  <div class="ws-title">
                    <span>{{ ws.conversation_name }}</span>
                    <NTag :type="ws.status === 'running' ? 'success' : 'default'" size="tiny" :bordered="false">
                      {{ ws.status }}
                    </NTag>
                  </div>
                  <div class="meta">
                    占用 {{ formatBytes(ws.size_bytes) }} · 最近使用 {{ formatTime(ws.last_used_at) }}
                  </div>
                </div>
              </div>

              <div class="ws-controls">
                <span class="ctrl-item">
                  <component :is="ws.network_mode === 'egress' ? Wifi : WifiOff" :size="14" />
                  <span>联网</span>
                  <NSwitch
                    :value="ws.network_mode === 'egress'"
                    size="small"
                    @update:value="(v: boolean) => toggleNetwork(ws, v)"
                  />
                </span>
                <span class="ctrl-item">
                  <Pin :size="14" />
                  <span>固定</span>
                  <NSwitch
                    :value="ws.pinned"
                    size="small"
                    @update:value="(v: boolean) => togglePinned(ws, v)"
                  />
                </span>
                <NButton
                  v-if="ws.status === 'running'"
                  size="tiny"
                  quaternary
                  @click="stopWorkspace(ws.conversation_id)"
                >
                  <template #icon><Square :size="12" /></template>
                  停止
                </NButton>
                <NPopconfirm @positive-click="resetWorkspace(ws.conversation_id)">
                  <template #trigger>
                    <NButton size="tiny" quaternary type="error">
                      <template #icon><RotateCcw :size="12" /></template>
                      重置
                    </NButton>
                  </template>
                  确认清空该会话工作区全部文件并重建容器？
                </NPopconfirm>
              </div>
            </div>
          </div>
        </NTabPane>

        <!-- 分级配额 -->
        <NTabPane name="quotas" tab="分级配额">
          <div class="quota-grid">
            <NCard size="small" title="授权普通用户（sandbox.exec）" embedded>
              <div class="quota-fields">
                <label><span>CPU 核心数</span><NInputNumber v-model:value="quotaForm.sandbox_user_cpu" :min="0.25" :max="4" :step="0.25" size="small" /></label>
                <label><span>内存上限 (MiB)</span><NInputNumber v-model:value="quotaForm.sandbox_user_memory_mb" :min="128" :max="4096" :step="128" size="small" /></label>
                <label><span>工作区配额 (MiB)</span><NInputNumber v-model:value="quotaForm.sandbox_user_disk_mb" :min="64" :max="10240" :step="64" size="small" /></label>
                <label><span>冷却时间 (秒)</span><NInputNumber v-model:value="quotaForm.sandbox_user_cooldown_seconds" :min="0" :max="3600" :step="10" size="small" /></label>
                <label><span>最大执行轮次</span><NInputNumber v-model:value="quotaForm.sandbox_user_max_rounds" :min="1" :max="50" size="small" /></label>
                <label><span>单命令超时 (秒)</span><NInputNumber v-model:value="quotaForm.sandbox_user_exec_timeout" :min="5" :max="600" :step="10" size="small" /></label>
                <label><span>最大排队数</span><NInputNumber v-model:value="quotaForm.sandbox_max_queue_size" :min="1" :max="20" size="small" /></label>
              </div>
            </NCard>

            <NCard size="small" title="Master（无冷却、可抢占）" embedded>
              <div class="quota-fields">
                <label><span>CPU 核心数</span><NInputNumber v-model:value="quotaForm.sandbox_master_cpu" :min="0.25" :max="8" :step="0.25" size="small" /></label>
                <label><span>内存上限 (MiB)</span><NInputNumber v-model:value="quotaForm.sandbox_master_memory_mb" :min="128" :max="8192" :step="128" size="small" /></label>
                <label><span>工作区配额 (MiB)</span><NInputNumber v-model:value="quotaForm.sandbox_master_disk_mb" :min="64" :max="20480" :step="128" size="small" /></label>
                <label><span>最大执行轮次</span><NInputNumber v-model:value="quotaForm.sandbox_master_max_rounds" :min="1" :max="100" size="small" /></label>
                <label><span>单命令超时 (秒)</span><NInputNumber v-model:value="quotaForm.sandbox_master_exec_timeout" :min="5" :max="600" :step="10" size="small" /></label>
              </div>
            </NCard>
          </div>
          <div style="margin-top: 14px; display: flex; justify-content: flex-end">
            <NButton type="primary" size="small" :loading="quotaSaving" @click="saveQuotas">
              <template #icon><Save :size="14" /></template>
              保存配额
            </NButton>
          </div>
        </NTabPane>
      </NTabs>
    </NCard>
  </div>
</template>

<style scoped>
.sandbox-page {
  display: flex;
  flex-direction: column;
  gap: 16px;
  max-width: 1180px;
  margin: 0 auto;
}

.page-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.page-header h1 {
  margin: 0;
  font-size: 1.4rem;
  font-weight: 700;
}

.top-grid {
  display: grid;
  grid-template-columns: 1fr 1.6fr;
  gap: 12px;
}

.panel-card {
  border-radius: 14px;
}

.card-label {
  font-size: 0.82rem;
  font-weight: 600;
  margin-bottom: 8px;
}

.status-row,
.slot-row,
.toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.toolbar {
  margin-bottom: 12px;
}

.meta {
  font-size: 0.78rem;
  opacity: 0.7;
}

.task-list,
.ws-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.task-card,
.ws-card {
  border: 1px solid rgba(128, 128, 128, 0.18);
  border-radius: 12px;
  padding: 12px 14px;
  background: rgba(128, 128, 128, 0.03);
}

.task-head,
.ws-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.task-meta,
.ws-info,
.ws-controls,
.ws-title,
.ctrl-item,
.artifact-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.conv-name {
  font-weight: 600;
  font-size: 0.9rem;
}

.task-goal {
  margin-top: 8px;
  font-weight: 500;
}

.task-brief {
  margin-top: 6px;
  font-size: 0.88rem;
  white-space: pre-wrap;
  opacity: 0.88;
}

.task-error {
  margin-top: 6px;
  font-size: 0.84rem;
  color: #e05252;
}

.artifact-row {
  margin-top: 8px;
}

.exec-log {
  margin-top: 10px;
  padding-top: 8px;
  border-top: 1px dashed rgba(128, 128, 128, 0.25);
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.exec-step {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 0.8rem;
}

.step-round {
  font-weight: 600;
  opacity: 0.7;
}

.step-summary {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.quota-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}

.quota-fields {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

.quota-fields label {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 0.82rem;
}

@media (max-width: 860px) {
  .top-grid,
  .quota-grid {
    grid-template-columns: 1fr;
  }
}
</style>
