<script setup lang="ts">
withDefaults(
  defineProps<{
    size?: "sm" | "md" | "lg";
  }>(),
  { size: "md" },
);
</script>

<template>
  <img
    src="/tenon.svg"
    alt=""
    width="32"
    height="32"
    class="shrink-0"
    :class="size === 'lg' ? 'size-11' : size === 'sm' ? 'size-7' : 'size-8'"
  />
</template>
