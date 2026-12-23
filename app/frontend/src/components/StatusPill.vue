<script setup lang="ts">
import type { PillTone } from '../constants'

withDefaults(
  defineProps<{
    label: string
    tone?: PillTone
    dot?: boolean
    pulse?: boolean
    spinner?: boolean
  }>(),
  {
    tone: 'muted',
    dot: false,
    pulse: false,
    spinner: false,
  },
)
</script>

<template>
  <span class="pill" :class="`pill--${tone}`">
    <span v-if="spinner" class="pill__spinner" aria-hidden="true" />
    <span v-else-if="dot" class="pill__dot" :class="{ 'pill__dot--pulse': pulse }" aria-hidden="true" />
    {{ label }}
  </span>
</template>
