<script setup lang="ts">
import { computed, ref, watch } from 'vue'

export type AvatarSubjectType = 'user' | 'conversation' | 'identity'

const props = withDefaults(
  defineProps<{
    type: AvatarSubjectType
    id: number | string | null | undefined
    name?: string
    size?: number
    round?: boolean
  }>(),
  {
    name: '',
    size: 26,
    round: true,
  },
)

const PALETTE = ['#8875e8', '#73a4dc', '#65b8a0', '#d6ad6e', '#ce87b4', '#6ca8a6']

const numericId = computed(() => {
  const n = Number(props.id)
  return Number.isInteger(n) && n > 0 ? n : 0
})

const cacheKey = computed(() => `${props.type}:${numericId.value}`)
const failed = ref(false)
const loaded = ref(false)

watch(
  cacheKey,
  (key) => {
    loaded.value = false
    failed.value = !numericId.value || failedAvatars.has(key)
  },
  { immediate: true },
)

const src = computed(() =>
  numericId.value > 0 ? `/api/avatars/${props.type}/${numericId.value}` : '',
)

const initial = computed(() => {
  const trimmed = (props.name || '').trim()
  if (trimmed) {
    return Array.from(trimmed)[0]?.toUpperCase() || '?'
  }
  return numericId.value ? String(numericId.value).slice(-1) : '?'
})

const accentColor = computed(() => PALETTE[numericId.value % PALETTE.length])

const boxStyle = computed(() => ({
  width: `${props.size}px`,
  height: `${props.size}px`,
  fontSize: `${Math.max(10, Math.round(props.size * 0.44))}px`,
  borderRadius: props.round ? '50%' : '6px',
  backgroundColor: `${accentColor.value}22`,
  color: accentColor.value,
}))

function onError() {
  if (numericId.value > 0) {
    failedAvatars.add(cacheKey.value)
  }
  failed.value = true
}
</script>

<script lang="ts">
const failedAvatars = new Set<string>()

export function clearAvatarFailureCache() {
  failedAvatars.clear()
}
</script>

<template>
  <span class="subject-avatar" :style="boxStyle" :title="name || undefined">
    <span v-if="!loaded || failed" class="subject-avatar__fallback">{{ initial }}</span>
    <img
      v-if="!failed && src"
      :src="src"
      class="subject-avatar__img"
      :class="{ 'is-loaded': loaded }"
      loading="lazy"
      decoding="async"
      alt=""
      @load="loaded = true"
      @error="onError"
    >
  </span>
</template>

<style scoped>
.subject-avatar {
  position: relative;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  overflow: hidden;
  font-weight: 600;
  line-height: 1;
  user-select: none;
  vertical-align: middle;
}

.subject-avatar__fallback {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 100%;
  height: 100%;
}

.subject-avatar__img {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  opacity: 0;
  transition: opacity 0.15s ease;
}

.subject-avatar__img.is-loaded {
  opacity: 1;
}
</style>
