<script setup lang="ts">
import { dismissToast, toasts } from '../toast'
import Icon from './Icon.vue'
</script>

<template>
  <div class="toast-host" aria-live="polite" aria-atomic="false">
    <TransitionGroup name="toast">
      <div
        v-for="item in toasts"
        :key="item.id"
        class="toast"
        :class="`toast--${item.kind}`"
        :role="item.kind === 'error' ? 'alert' : 'status'"
      >
        <Icon
          v-if="item.kind === 'error'"
          name="alert"
          :size="16"
          class="toast__icon"
        />
        <Icon
          v-else-if="item.kind === 'success'"
          name="checkCircle"
          :size="16"
          class="toast__icon"
        />
        <span class="toast__text">{{ item.message }}</span>
        <button
          type="button"
          class="toast__close"
          aria-label="关闭提示"
          @click="dismissToast(item.id)"
        >
          <Icon name="close" :size="13" />
        </button>
      </div>
    </TransitionGroup>
  </div>
</template>
