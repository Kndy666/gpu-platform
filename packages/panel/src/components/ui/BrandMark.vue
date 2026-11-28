<script setup lang="ts">
withDefaults(
  defineProps<{
    size?: "sm" | "md" | "lg";
  }>(),
  { size: "md" },
);
</script>

<template>
  <svg
    viewBox="0 0 32 32"
    fill="none"
    aria-hidden="true"
    focusable="false"
    class="shrink-0"
    :class="size === 'lg' ? 'size-12' : size === 'sm' ? 'size-7' : 'size-8'"
  >
    <path
      d="M7 4.5H25A3 3 0 0 1 25 10.5H21Q19 10.5 19 12.5V17A2.5 2.5 0 0 1 16.5 19.5H15.5A2.5 2.5 0 0 1 13 17V12.5Q13 10.5 11 10.5H7A3 3 0 0 1 7 4.5Z"
      fill="var(--accent)"
    />
    <path
      d="M4 16.5A3 3 0 0 1 10 16.5V20.5Q10 22.5 12 22.5H20Q22 22.5 22 20.5V16.5A3 3 0 0 1 28 16.5V23.5A4 4 0 0 1 24 27.5H8A4 4 0 0 1 4 23.5Z"
      fill="var(--ink-primary)"
    />
  </svg>
</template>
