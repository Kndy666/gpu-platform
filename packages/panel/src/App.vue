<script setup lang="ts">
import { watch, watchEffect } from "vue";
import { RouterView, useRoute } from "vue-router";
import { useI18n } from "vue-i18n";
import AppShell from "@/components/layout/AppShell.vue";
import ToastRegion from "@/components/layout/ToastRegion.vue";
import { useAuthStore } from "@/stores/auth";
import { useNotificationsStore } from "@/stores/notifications";

const route = useRoute();
const { t } = useI18n();
const auth = useAuthStore();
const notifications = useNotificationsStore();

watchEffect(() => {
  const appName = t("app.name");
  const titleKey = route.meta.titleKey;
  document.title = titleKey ? `${t(titleKey)} — ${appName}` : appName;
});

watch(
  [() => auth.isAuthenticated, () => auth.features.notifications],
  ([authenticated, enabled]) => {
    if (authenticated && enabled) {
      notifications.startPolling();
    } else {
      notifications.stopPolling();
    }
  },
  { immediate: true },
);
</script>

<template>
  <template v-if="route.meta.public">
    <RouterView />
    <ToastRegion />
  </template>
  <AppShell v-else>
    <RouterView />
  </AppShell>
</template>
