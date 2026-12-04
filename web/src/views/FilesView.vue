<script setup lang="ts">
import {
  NButton,
  NCard,
  NEmpty,
  NImage,
  NInput,
  NModal,
  NPopconfirm,
  NProgress,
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
  BookmarkPlus,
  Copy,
  ExternalLink,
  Pencil,
  RefreshCw,
  Trash2,
  Upload,
} from 'lucide-vue-next'
import { computed, onMounted, reactive, ref, watch } from 'vue'
import api from '@/api'
import SubjectAvatar from '@/components/SubjectAvatar.vue'

type AssetKind = 'persona' | 'subject' | 'style' | 'mask' | 'other'

interface StorageStats {
  total_rows: number
  stored_count: number
  stored_bytes: number
  metadata_only_count: number
  cache: {
    count: number
    bytes: number
    max_bytes: number
  }
  pinned: Record<string, { count: number; bytes: number }>
  disk: {
    path: string
    total_bytes: number
    used_bytes: number
    free_bytes: number
    min_free_bytes: number
  }
}

interface ImageAssetItem {
  id: number
  slug: string
  kind: AssetKind
  title: string
  description: string
  file_id: number
  scope_type: 'global' | 'conversation'
  scope_id: number
  created_at: string | null
  updated_at: string | null
}

interface ImageGenItem {
  id: number
  task_id: string
  conversation_id: number | null
  message_id: number | null
  file_id: number | null
  status: 'pending' | 'completed' | 'failed'
  provider_alias: string
  model_name: string
  api_type: string
  prompt: string
  params: Record<string, any>
  reference_file_ids: number[]
  mask_file_id: number | null
  error: string | null
  created_at: string | null
  completed_at: string | null
}

interface FileRecord {
  id: number
  sha256: string
  md5: string
  size_bytes: number
  kind: 'image' | 'file'
  mime_type: string
  width: number | null
  height: number | null
  frame_count: number | null
  has_alpha: boolean | null
  stored: boolean
  pinned: boolean
  created_at: string | null
  last_used_at: string | null
}

const message = useMessage()

const activeTab = ref<'assets' | 'generations' | 'files'>('assets')
const stats = ref<StorageStats | null>(null)
const cleaning = ref(false)

// ── 参考素材 ──
const assets = ref<ImageAssetItem[]>([])
const assetsLoading = ref(false)
const assetKindFilter = ref<string>('')

// ── 绘图历史 ──
const generations = ref<ImageGenItem[]>([])
const gensLoading = ref(false)
const genQuery = ref('')
const genStatusFilter = ref('')

// ── 本地文件 ──
const files = ref<FileRecord[]>([])
const filesLoading = ref(false)
const fileKindFilter = ref('')
const fileStoredOnly = ref(true)

// ── 新建 / 编辑素材弹窗 ──
const assetModalOpen = ref(false)
const editingAssetId = ref<number | null>(null)
const assetSaving = ref(false)
const uploadInputRef = ref<HTMLInputElement | null>(null)
const selectedUploadFile = ref<File | null>(null)
const assetForm = reactive({
  slug: '',
  kind: 'persona' as AssetKind,
  title: '',
  description: '',
  file_id: '',
})

const kindOptions = [
  { label: '人设 (persona)', value: 'persona' },
  { label: '主体/角色 (subject)', value: 'subject' },
  { label: '画风 (style)', value: 'style' },
  { label: '蒙版 (mask)', value: 'mask' },
  { label: '其他 (other)', value: 'other' },
]

const kindFilterOptions = [{ label: '全部类别', value: '' }, ...kindOptions]

const kindLabels: Record<string, string> = {
  persona: '人设',
  subject: '主体',
  style: '画风',
  mask: '蒙版',
  other: '其他',
}

const genStatusOptions = [
  { label: '全部状态', value: '' },
  { label: '已完成', value: 'completed' },
  { label: '生成中', value: 'pending' },
  { label: '失败', value: 'failed' },
]

const fileKindOptions = [
  { label: '全部类型', value: '' },
  { label: '图片', value: 'image' },
  { label: '通用文件', value: 'file' },
]

const pinnedTotal = computed(() => {
  if (!stats.value) return { count: 0, bytes: 0 }
  return Object.values(stats.value.pinned).reduce(
    (acc, cur) => ({ count: acc.count + cur.count, bytes: acc.bytes + cur.bytes }),
    { count: 0, bytes: 0 },
  )
})

const cachePercent = computed(() => {
  if (!stats.value || !stats.value.cache.max_bytes) return 0
  return Math.min(100, Math.round((stats.value.cache.bytes / stats.value.cache.max_bytes) * 100))
})

function formatBytes(bytes: number | null | undefined): string {
  if (!bytes) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let val = bytes
  let idx = 0
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024
    idx += 1
  }
  return `${val >= 10 || idx === 0 ? val.toFixed(0) : val.toFixed(1)} ${units[idx]}`
}

function formatTime(iso: string | null): string {
  if (!iso) return '-'
  return new Date(iso).toLocaleString('zh-CN', { hour12: false })
}

function errorReason(error: any, fallback: string): string {
  return error?.response?.data?.error ?? error?.response?.data?.reason ?? fallback
}

async function loadStats() {
  try {
    const { data } = await api.get('/storage/stats')
    stats.value = data
  } catch (error) {
    message.error(errorReason(error, '加载存储统计失败'))
  }
}

async function triggerCleanup() {
  cleaning.value = true
  try {
    const { data } = await api.post('/storage/cleanup')
    stats.value = data.stats
    const r = data.result
    const freed = (r.cache?.freed_bytes ?? 0) + (r.orphans?.freed_bytes ?? 0) + (r.disk_sweep?.freed_bytes ?? 0)
    message.success(`清理完成，释放 ${formatBytes(freed)}`)
    await loadFiles()
  } catch (error) {
    message.error(errorReason(error, '清理失败'))
  } finally {
    cleaning.value = false
  }
}

async function loadAssets() {
  assetsLoading.value = true
  try {
    const params: Record<string, string> = {}
    if (assetKindFilter.value) params.kind = assetKindFilter.value
    const { data } = await api.get('/image-assets', { params })
    assets.value = data.items ?? []
  } catch (error) {
    message.error(errorReason(error, '加载素材库失败'))
  } finally {
    assetsLoading.value = false
  }
}

async function loadGenerations() {
  gensLoading.value = true
  try {
    const params: Record<string, string | number> = { limit: 60 }
    if (genQuery.value.trim()) params.q = genQuery.value.trim()
    if (genStatusFilter.value) params.status = genStatusFilter.value
    const { data } = await api.get('/image-generations', { params })
    generations.value = data.items ?? []
  } catch (error) {
    message.error(errorReason(error, '加载绘图历史失败'))
  } finally {
    gensLoading.value = false
  }
}

async function loadFiles() {
  filesLoading.value = true
  try {
    const params: Record<string, string | number> = {
      limit: 80,
      stored_only: fileStoredOnly.value ? 'true' : 'false',
    }
    if (fileKindFilter.value) params.kind = fileKindFilter.value
    const { data } = await api.get('/files', { params })
    files.value = data.items ?? []
  } catch (error) {
    message.error(errorReason(error, '加载文件列表失败'))
  } finally {
    filesLoading.value = false
  }
}

async function refreshAll() {
  await Promise.all([loadStats(), loadAssets(), loadGenerations(), loadFiles()])
}

function openCreateAsset(prefillFileId?: number | null) {
  editingAssetId.value = null
  selectedUploadFile.value = null
  assetForm.slug = ''
  assetForm.kind = 'persona'
  assetForm.title = ''
  assetForm.description = ''
  assetForm.file_id = prefillFileId ? String(prefillFileId) : ''
  assetModalOpen.value = true
}

function openEditAsset(item: ImageAssetItem) {
  editingAssetId.value = item.id
  selectedUploadFile.value = null
  assetForm.slug = item.slug
  assetForm.kind = item.kind
  assetForm.title = item.title
  assetForm.description = item.description
  assetForm.file_id = String(item.file_id)
  assetModalOpen.value = true
}

function onFileInputChange(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0] ?? null
  selectedUploadFile.value = file
  if (file && !assetForm.slug) {
    const stem = file.name.replace(/\.[^.]+$/, '').toLowerCase().replace(/[^a-z0-9_-]+/g, '_')
    assetForm.slug = stem.replace(/^[^a-z0-9]+/, '').slice(0, 48)
  }
}

async function submitAsset() {
  const slug = assetForm.slug.trim().toLowerCase()
  if (!slug) {
    message.warning('请填写 slug')
    return
  }
  assetSaving.value = true
  try {
    if (editingAssetId.value !== null) {
      await api.patch(`/image-assets/${editingAssetId.value}`, {
        slug,
        kind: assetForm.kind,
        title: assetForm.title.trim(),
        description: assetForm.description.trim(),
      })
      message.success('素材已更新')
    } else if (selectedUploadFile.value) {
      const form = new FormData()
      form.append('slug', slug)
      form.append('kind', assetForm.kind)
      form.append('title', assetForm.title.trim())
      form.append('description', assetForm.description.trim())
      form.append('file', selectedUploadFile.value)
      await api.post('/image-assets', form)
      message.success('素材已上传')
    } else if (assetForm.file_id.trim()) {
      await api.post('/image-assets', {
        slug,
        kind: assetForm.kind,
        title: assetForm.title.trim(),
        description: assetForm.description.trim(),
        file_id: Number(assetForm.file_id.trim()),
      })
      message.success('素材已保存')
    } else {
      message.warning('请选择图片文件或填写已有 file_id')
      return
    }
    assetModalOpen.value = false
    await Promise.all([loadStats(), loadAssets(), loadFiles()])
  } catch (error) {
    message.error(errorReason(error, '保存素材失败'))
  } finally {
    assetSaving.value = false
  }
}

async function deleteAsset(id: number) {
  try {
    await api.delete(`/image-assets/${id}`)
    message.success('已删除素材')
    await Promise.all([loadStats(), loadAssets(), loadFiles()])
  } catch (error) {
    message.error(errorReason(error, '删除失败'))
  }
}

async function copyText(text: string) {
  try {
    await navigator.clipboard.writeText(text)
    message.success('已复制')
  } catch {
    message.error('复制失败')
  }
}

watch(assetKindFilter, () => void loadAssets())
watch(genStatusFilter, () => void loadGenerations())
watch([fileKindFilter, fileStoredOnly], () => void loadFiles())

onMounted(() => void refreshAll())
</script>

<template>
  <div class="files-page">
    <div class="page-header">
      <h1>文件管理</h1>
      <NSpace :size="8">
        <NButton size="small" @click="refreshAll">
          <template #icon><RefreshCw :size="14" /></template>
          刷新
        </NButton>
        <NPopconfirm @positive-click="triggerCleanup">
          <template #trigger>
            <NButton size="small" :loading="cleaning">
              <template #icon><Trash2 :size="14" /></template>
              立即清理
            </NButton>
          </template>
          执行临时缓存淘汰、孤儿文件回收与磁盘对账？持久素材不受影响。
        </NPopconfirm>
      </NSpace>
    </div>

    <!-- 存储概览 -->
    <div v-if="stats" class="stats-grid">
      <NCard size="small" class="stat-card">
        <div class="stat-label">已落盘文件</div>
        <div class="stat-value">{{ formatBytes(stats.stored_bytes) }}</div>
        <div class="stat-meta">{{ stats.stored_count }} 个落盘 · {{ stats.metadata_only_count }} 个仅元数据</div>
      </NCard>

      <NCard size="small" class="stat-card">
        <div class="stat-label">临时缓存配额</div>
        <div class="stat-value">
          {{ formatBytes(stats.cache.bytes) }}
          <span class="stat-sub">/ {{ formatBytes(stats.cache.max_bytes) }}</span>
        </div>
        <NProgress
          type="line"
          :percentage="cachePercent"
          :show-indicator="false"
          :height="6"
          style="margin-top: 6px"
        />
      </NCard>

      <NCard size="small" class="stat-card">
        <div class="stat-label">受保护文件</div>
        <div class="stat-value">{{ formatBytes(pinnedTotal.bytes) }}</div>
        <div class="stat-meta">
          共 {{ pinnedTotal.count }} 个 · 素材 {{ stats.pinned.image_assets?.count ?? 0 }} · 头像 {{ stats.pinned.avatars?.count ?? 0 }}
        </div>
      </NCard>

      <NCard size="small" class="stat-card">
        <div class="stat-label">磁盘剩余空间</div>
        <div class="stat-value">{{ formatBytes(stats.disk.free_bytes) }}</div>
        <div class="stat-meta">
          共 {{ formatBytes(stats.disk.total_bytes) }} · 熔断线 {{ formatBytes(stats.disk.min_free_bytes) }}
        </div>
      </NCard>
    </div>

    <!-- 主内容 Tabs -->
    <NCard class="main-card" size="small">
      <NTabs v-model:value="activeTab" type="line" animated>
        <!-- 参考素材库 -->
        <NTabPane name="assets" tab="参考素材库">
          <div class="toolbar">
            <NSelect
              v-model:value="assetKindFilter"
              :options="kindFilterOptions"
              size="small"
              style="width: 160px"
            />
            <div class="spacer" />
            <NButton size="small" type="primary" @click="openCreateAsset()">
              <template #icon><Upload :size="14" /></template>
              上传素材
            </NButton>
          </div>

          <NEmpty v-if="!assetsLoading && !assets.length" description="暂无参考素材" style="padding: 40px 0" />

          <div v-else class="asset-grid">
            <div v-for="item in assets" :key="item.id" class="asset-card">
              <div class="asset-thumb">
                <NImage
                  :src="`/api/files/${item.file_id}`"
                  object-fit="cover"
                  width="100%"
                  height="168"
                />
              </div>
              <div class="asset-body">
                <div class="asset-top">
                  <code class="slug-code">{{ item.slug }}</code>
                  <NSpace :size="4">
                    <NTag size="tiny" :bordered="false" type="info">{{ kindLabels[item.kind] ?? item.kind }}</NTag>
                    <NTag size="tiny" :bordered="false">#f{{ item.file_id }}</NTag>
                  </NSpace>
                </div>
                <div v-if="item.title" class="asset-title">{{ item.title }}</div>
                <div v-if="item.description" class="asset-desc">{{ item.description }}</div>
                <div class="asset-actions">
                  <NButton size="tiny" quaternary @click="openEditAsset(item)">
                    <template #icon><Pencil :size="13" /></template>
                    编辑
                  </NButton>
                  <NPopconfirm @positive-click="deleteAsset(item.id)">
                    <template #trigger>
                      <NButton size="tiny" quaternary type="error">
                        <template #icon><Trash2 :size="13" /></template>
                        删除
                      </NButton>
                    </template>
                    确认删除素材 {{ item.slug }}？
                  </NPopconfirm>
                </div>
              </div>
            </div>
          </div>
        </NTabPane>

        <!-- 绘图历史 -->
        <NTabPane name="generations" tab="绘图历史">
          <div class="toolbar">
            <NInput
              v-model:value="genQuery"
              size="small"
              placeholder="按 prompt 关键词搜索..."
              clearable
              style="max-width: 280px"
              @keyup.enter="loadGenerations"
            />
            <NSelect
              v-model:value="genStatusFilter"
              :options="genStatusOptions"
              size="small"
              style="width: 130px"
            />
            <NButton size="small" @click="loadGenerations">搜索</NButton>
          </div>

          <NEmpty v-if="!gensLoading && !generations.length" description="暂无绘图记录" style="padding: 40px 0" />

          <div v-else class="gen-list">
            <div v-for="g in generations" :key="g.id" class="gen-row">
              <div class="gen-thumb">
                <NImage
                  v-if="g.file_id"
                  :src="`/api/files/${g.file_id}`"
                  object-fit="cover"
                  width="96"
                  height="96"
                />
                <div v-else class="thumb-placeholder">{{ g.status }}</div>
              </div>

              <div class="gen-info">
                <div class="gen-meta">
                  <NTag
                    size="tiny"
                    :bordered="false"
                    :type="g.status === 'completed' ? 'success' : g.status === 'failed' ? 'error' : 'warning'"
                  >
                    {{ g.status }}
                  </NTag>
                  <NTag v-if="g.params?.slot" size="tiny" :bordered="false" type="primary">{{ g.params.slot }}</NTag>
                  <NTag v-if="g.file_id" size="tiny" :bordered="false">#f{{ g.file_id }}</NTag>
                  <span v-if="g.conversation_id" class="conv-badge">
                    <SubjectAvatar type="conversation" :id="g.conversation_id" :size="16" />
                    <span>#{{ g.conversation_id }}</span>
                  </span>
                  <NText depth="3" class="meta-text">{{ g.provider_alias }} / {{ g.model_name }}</NText>
                  <NText depth="3" class="meta-text">{{ formatTime(g.created_at) }}</NText>
                </div>

                <div class="gen-prompt">{{ g.prompt }}</div>

                <div v-if="g.reference_file_ids.length || g.mask_file_id" class="gen-refs">
                  <span v-if="g.reference_file_ids.length">
                    参考图：{{ g.reference_file_ids.map((id) => `#f${id}`).join('、') }}
                  </span>
                  <span v-if="g.mask_file_id">蒙版：#f{{ g.mask_file_id }}</span>
                </div>
                <div v-if="g.error" class="gen-error">{{ g.error }}</div>

                <NSpace :size="6" style="margin-top: 6px">
                  <NButton size="tiny" quaternary @click="copyText(g.prompt)">
                    <template #icon><Copy :size="13" /></template>
                    复制 Prompt
                  </NButton>
                  <NButton
                    v-if="g.file_id"
                    size="tiny"
                    quaternary
                    @click="openCreateAsset(g.file_id)"
                  >
                    <template #icon><BookmarkPlus :size="13" /></template>
                    存为素材
                  </NButton>
                </NSpace>
              </div>
            </div>
          </div>
        </NTabPane>

        <!-- 本地文件 -->
        <NTabPane name="files" tab="本地文件">
          <div class="toolbar">
            <NSelect
              v-model:value="fileKindFilter"
              :options="fileKindOptions"
              size="small"
              style="width: 130px"
            />
            <NSpace align="center" :size="6">
              <NSwitch v-model:value="fileStoredOnly" size="small" />
              <NText depth="3" style="font-size: 0.85rem">仅显示已落盘</NText>
            </NSpace>
          </div>

          <NEmpty v-if="!filesLoading && !files.length" description="暂无文件记录" style="padding: 40px 0" />

          <div v-else class="file-table-wrap">
            <table class="file-table">
              <thead>
                <tr>
                  <th>预览</th>
                  <th>ID</th>
                  <th>类型 / 尺寸</th>
                  <th>大小</th>
                  <th>状态</th>
                  <th>最近使用</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="f in files" :key="f.id">
                  <td>
                    <NImage
                      v-if="f.kind === 'image' && f.stored"
                      :src="`/api/files/${f.id}`"
                      object-fit="cover"
                      width="44"
                      height="44"
                      style="border-radius: 6px"
                    />
                    <span v-else class="mini-badge">{{ f.kind }}</span>
                  </td>
                  <td><code>#f{{ f.id }}</code></td>
                  <td>
                    <div>{{ f.mime_type }}</div>
                    <NText v-if="f.width && f.height" depth="3" style="font-size: 0.78rem">
                      {{ f.width }}×{{ f.height }}
                      <template v-if="f.frame_count && f.frame_count > 1"> · {{ f.frame_count }} 帧</template>
                      <template v-if="f.has_alpha"> · Alpha</template>
                    </NText>
                  </td>
                  <td>{{ formatBytes(f.size_bytes) }}</td>
                  <td>
                    <NSpace :size="4">
                      <NTag size="tiny" :bordered="false" :type="f.stored ? 'success' : 'default'">
                        {{ f.stored ? '已落盘' : '仅元数据' }}
                      </NTag>
                      <NTag v-if="f.pinned" size="tiny" :bordered="false" type="warning">素材钉住</NTag>
                    </NSpace>
                  </td>
                  <td class="time-cell">{{ formatTime(f.last_used_at) }}</td>
                  <td>
                    <NSpace :size="4">
                      <NButton
                        tag="a"
                        :href="`/api/files/${f.id}`"
                        target="_blank"
                        size="tiny"
                        quaternary
                      >
                        <template #icon><ExternalLink :size="13" /></template>
                        打开
                      </NButton>
                      <NButton
                        v-if="f.kind === 'image'"
                        size="tiny"
                        quaternary
                        @click="openCreateAsset(f.id)"
                      >
                        <template #icon><BookmarkPlus :size="13" /></template>
                        存为素材
                      </NButton>
                    </NSpace>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </NTabPane>
      </NTabs>
    </NCard>

    <!-- 新建 / 编辑参考素材弹窗 -->
    <NModal
      v-model:show="assetModalOpen"
      preset="card"
      :title="editingAssetId !== null ? '编辑参考素材' : '添加参考素材'"
      style="width: min(520px, 94vw)"
    >
      <div class="modal-form">
        <template v-if="editingAssetId === null">
          <label class="field">
            <span>选择图片文件（与下方 file_id 二选一）</span>
            <input
              ref="uploadInputRef"
              type="file"
              accept="image/*"
              @change="onFileInputChange"
            />
          </label>
          <label class="field">
            <span>或绑定已有 file_id</span>
            <NInput v-model:value="assetForm.file_id" placeholder="例如 123" />
          </label>
        </template>

        <div class="field-row">
          <label class="field">
            <span>Slug（唯一标识）</span>
            <NInput v-model:value="assetForm.slug" placeholder="如 self_main / style_ink" />
          </label>
          <label class="field">
            <span>类别</span>
            <NSelect v-model:value="assetForm.kind" :options="kindOptions" />
          </label>
        </div>

        <label class="field">
          <span>标题</span>
          <NInput v-model:value="assetForm.title" placeholder="简短名称（可选）" />
        </label>

        <label class="field">
          <span>画面与用途说明（给模型看）</span>
          <NInput
            v-model:value="assetForm.description"
            type="textarea"
            :autosize="{ minRows: 2, maxRows: 5 }"
            placeholder="描述角色特征、画风要点或蒙版用途..."
          />
        </label>

        <div class="modal-actions">
          <NButton @click="assetModalOpen = false">取消</NButton>
          <NButton type="primary" :loading="assetSaving" @click="submitAsset">保存</NButton>
        </div>
      </div>
    </NModal>
  </div>
</template>

<style scoped>
.files-page {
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
  gap: 12px;
}

.page-header h1 {
  margin: 0;
  font-size: 1.4rem;
  font-weight: 700;
}

.stats-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}

.stat-card {
  border-radius: 14px;
}

.stat-label {
  font-size: 0.78rem;
  opacity: 0.65;
}

.stat-value {
  font-size: 1.3rem;
  font-weight: 700;
  margin-top: 4px;
}

.stat-sub {
  font-size: 0.85rem;
  font-weight: 400;
  opacity: 0.65;
}

.stat-meta {
  font-size: 0.76rem;
  opacity: 0.6;
  margin-top: 4px;
}

.main-card {
  border-radius: 14px;
}

.toolbar {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 14px;
}

.spacer {
  flex: 1;
}

.asset-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  gap: 14px;
}

.asset-card {
  border-radius: 12px;
  overflow: hidden;
  background: rgba(127, 127, 148, 0.07);
  display: flex;
  flex-direction: column;
}

.asset-thumb {
  height: 168px;
  background: rgba(127, 127, 148, 0.1);
  overflow: hidden;
}

.asset-thumb :deep(.n-image),
.asset-thumb :deep(img) {
  width: 100%;
  height: 168px;
  object-fit: cover;
  display: block;
}

.asset-body {
  padding: 10px 12px;
  display: flex;
  flex-direction: column;
  gap: 6px;
  flex: 1;
}

.asset-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

.slug-code {
  font-family: var(--font-mono);
  font-size: 0.82rem;
  font-weight: 600;
}

.asset-title {
  font-size: 0.88rem;
  font-weight: 600;
}

.asset-desc {
  font-size: 0.8rem;
  opacity: 0.72;
  line-height: 1.45;
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.asset-actions {
  margin-top: auto;
  padding-top: 6px;
  display: flex;
  justify-content: flex-end;
  gap: 4px;
}

.gen-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.gen-row {
  display: flex;
  gap: 14px;
  padding: 12px;
  border-radius: 12px;
  background: rgba(127, 127, 148, 0.06);
}

.gen-thumb {
  width: 96px;
  height: 96px;
  flex-shrink: 0;
  border-radius: 8px;
  overflow: hidden;
  background: rgba(127, 127, 148, 0.12);
}

.thumb-placeholder {
  width: 100%;
  height: 100%;
  display: grid;
  place-items: center;
  font-size: 0.78rem;
  opacity: 0.6;
}

.gen-info {
  flex: 1;
  min-width: 0;
}

.gen-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 6px;
}

.meta-text {
  font-size: 0.78rem;
}

.gen-prompt {
  font-size: 0.86rem;
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-word;
}

.gen-refs {
  margin-top: 4px;
  font-size: 0.78rem;
  opacity: 0.7;
  display: flex;
  gap: 12px;
}

.gen-error {
  margin-top: 4px;
  font-size: 0.8rem;
  color: #e05252;
}

.file-table-wrap {
  overflow-x: auto;
}

.file-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 0.86rem;
}

.file-table th,
.file-table td {
  padding: 8px 10px;
  text-align: left;
  border-bottom: 1px solid rgba(127, 127, 148, 0.14);
  vertical-align: middle;
}

.file-table th {
  font-size: 0.76rem;
  opacity: 0.65;
  font-weight: 600;
}

.mini-badge {
  display: inline-grid;
  place-items: center;
  width: 44px;
  height: 44px;
  border-radius: 6px;
  background: rgba(127, 127, 148, 0.14);
  font-size: 0.72rem;
}

.time-cell {
  font-size: 0.8rem;
  opacity: 0.72;
  white-space: nowrap;
}

.modal-form {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.field-row {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
}

.field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 0.86rem;
  font-weight: 500;
}

.conv-badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12px;
  opacity: 0.85;
}

.modal-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 6px;
}

@media (max-width: 900px) {
  .stats-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 600px) {
  .stats-grid {
    grid-template-columns: 1fr;
  }

  .field-row {
    grid-template-columns: 1fr;
  }
}
</style>
