<script setup lang="ts">
withDefaults(
  defineProps<{
    size?: number
  }>(),
  { size: 26 },
)
</script>

<template>
  <svg
    class="brand-mark"
    :width="size"
    :height="Math.round((size * 26) / 30)"
    viewBox="0 0 30 26"
    fill="none"
    role="img"
    aria-label="一架书"
  >
    <rect x="2" y="3" width="5.6" height="21" rx="1.2" fill="#171B19" />
    <rect x="9.8" y="6.8" width="5.6" height="17.2" rx="1.2" fill="#171B19" />
    <rect
      x="17.4"
      y="4.6"
      width="5.6"
      height="19.4"
      rx="1.2"
      fill="#09734F"
      transform="rotate(9 20.2 24)"
    />
  </svg>
</template>
