<script setup lang="ts">
import { ref, computed, onMounted } from "vue";
import { RouterLink, useRouter } from "vue-router";
import { useI18n } from "vue-i18n";
import { RefreshCw, Trash2, RotateCcw, ArrowUpDown, ChevronDown, ChevronUp, HardDrive } from "lucide-vue-next";
import {
  api,
  type StoragePool,
  type VolumeItem,
  type VolumeUsage,
  type SystemVolumeItem,
  type ServerNode,
} from "@/api/endpoints";
import { ApiError } from "@/api/client";
import { formatBytes, formatDateTime, formatShortDateTime, compactNumber } from "@/lib/format";
import { useAuthStore } from "@/stores/auth";
import { useLocaleStore } from "@/stores/locale";
import { useNotificationsStore } from "@/stores/notifications";
import { useAutoRefresh } from "@/composables/useAutoRefresh";
import PageHeader from "@/components/layout/PageHeader.vue";
import StatusBadge from "@/components/ui/StatusBadge.vue";
import MetricBar from "@/components/ui/MetricBar.vue";
import PaginationBar from "@/components/ui/PaginationBar.vue";
import EmptyState from "@/components/ui/EmptyState.vue";
import ConfirmDialog from "@/components/ui/ConfirmDialog.vue";
import ModalDialog from "@/components/ui/ModalDialog.vue";

interface NodeVolumeState {
  open: boolean;
  loading: boolean;
  loaded: boolean;
  items: VolumeItem[];
  page: number;
  count: number;
  nextPage: number | null;
  systemItems: SystemVolumeItem[];
  systemPage: number;
  systemCount: number;
  systemNextPage: number | null;
}

const { t } = useI18n();
const router = useRouter();
const auth = useAuthStore();
const locale = useLocaleStore();
const notices = useNotificationsStore();

const nodes = ref<ServerNode[]>([]);
const filterNode = ref("");
const pools = ref<StoragePool[]>([]);
const loading = ref(true);

const nodeVolumes = ref<Record<number, NodeVolumeState>>({});
const deleteTarget = ref<VolumeItem | null>(null);
const deleting = ref(false);
const recoverTarget = ref<VolumeItem | null>(null);
const recoverHours = ref(4);
const recovering = ref(false);
const recoverDurationOptions = [1, 2, 4, 8, 12, 24];
const resizeTarget = ref<VolumeItem | null>(null);
const resizeSizeGib = ref(50);
const resizing = ref(false);
const resizeFormError = ref("");
const resizeUsage = ref<VolumeUsage | null>(null);
const resizeUsageLoading = ref(false);
let resizeUsageSeq = 0;

const resizeUsagePercent = computed(() => {
  if (!resizeTarget.value || !resizeUsage.value || resizeUsage.value.used_bytes == null) return 0;
  const totalBytes = resizeUsage.value.capacity_bytes || resizeTarget.value.size_gib * 1024 ** 3;
  if (!totalBytes) return 0;
  return Math.min(100, (resizeUsage.value.used_bytes / totalBytes) * 100);
});

const resizeBelowRecommended = computed(() => {
  if (!resizeTarget.value || !resizeUsage.value?.available || resizeUsage.value.recommended_min_gib == null) {
    return false;
  }
  const val = Number(resizeSizeGib.value);
  return Number.isInteger(val) && val >= 1 && val < resizeTarget.value.size_gib && val < resizeUsage.value.recommended_min_gib;
});

const canSubmitResize = computed(() => {
  if (!resizeTarget.value || resizing.value) return false;
  const val = Number(resizeSizeGib.value);
  return Number.isInteger(val) && val >= 1 && val !== resizeTarget.value.size_gib;
});

function isSystemDisk(pool: StoragePool): boolean {
  return pool.kind === "system";
}

function diskUsedGib(pool: StoragePool): number {
  if (pool.used_gib != null) return pool.used_gib;
  return Math.max(0, pool.capacity_gib - pool.free_gib);
}

const groupedNodes = computed(() => {
  const poolMap = new Map<number, StoragePool[]>();
  for (const pool of pools.value) {
    const list = poolMap.get(pool.node_id) ?? [];
    list.push(pool);
    poolMap.set(pool.node_id, list);
  }

  const orderedNodes: { id: number; name: string; state: string; state_label: string }[] = [];
  const seen = new Set<number>();

  for (const n of nodes.value) {
    if (filterNode.value && String(n.id) !== filterNode.value) continue;
    orderedNodes.push({ id: n.id, name: n.name, state: n.state, state_label: n.state_label });
    seen.add(n.id);
  }
  for (const [nodeId, list] of poolMap.entries()) {
    if (seen.has(nodeId)) continue;
    if (filterNode.value && String(nodeId) !== filterNode.value) continue;
    orderedNodes.push({ id: nodeId, name: list[0]?.node_name ?? `#${nodeId}`, state: "online", state_label: "" });
  }

  return orderedNodes.map((node) => {
    const allPools = poolMap.get(node.id) ?? [];
    const systemDisk = allPools.find(isSystemDisk) ?? null;
    const dataPools = allPools.filter((p) => !isSystemDisk(p));
    const totalAvailable = allPools.reduce((sum, p) => sum + (Number(p.available_gib ?? p.free_gib) || 0), 0);
    const totalCapacity = allPools.reduce((sum, p) => sum + (Number(p.capacity_gib) || 0), 0);
    return {
      ...node,
      systemDisk,
      dataPools,
      hasDisks: Boolean(systemDisk || dataPools.length),
      totalAvailable,
      totalCapacity,
    };
  });
});

function ensureNodeState(nodeId: number): NodeVolumeState {
  if (!nodeVolumes.value[nodeId]) {
    nodeVolumes.value = {
      ...nodeVolumes.value,
      [nodeId]: {
        open: false,
        loading: false,
        loaded: false,
        items: [],
        page: 1,
        count: 0,
        nextPage: null,
        systemItems: [],
        systemPage: 1,
        systemCount: 0,
        systemNextPage: null,
      },
    };
  }
  return nodeVolumes.value[nodeId];
}

function systemVolumeStatus(state: SystemVolumeItem["state"]): { status: string; label: string } {
  if (state === "running") return { status: "running", label: t("status.running") };
  if (state === "stopping") return { status: "stopping", label: t("status.stopping") };
  return { status: "reserved", label: t("status.reserved") };
}

function volumeStatusBadge(vol: VolumeItem): { status: string; label: string } {
  if (vol.state === "deleting") return { status: "deleting", label: t("status.deleting") };
  if (vol.state === "resizing") return { status: "resizing", label: t("status.resizing") };
  if (vol.busy) return { status: "running", label: t("admin.inUse") };
  return { status: "stopped", label: t("admin.idle") };
}

async function loadPools(silent = false) {
  if (!silent) loading.value = true;
  try {
    const [nodesRes, storageRes] = await Promise.all([
      api.listNodes(1, 100).catch(() => null),
      api.getStorage({ page: 1, system_page: 1, page_size: 1 }),
    ]);
    if (nodesRes) nodes.value = nodesRes.items;
    pools.value = storageRes.pools;
    const nodeIds = Array.from(
      new Set<number>([
        ...nodes.value.map((n) => n.id),
        ...pools.value.map((p) => p.node_id),
      ]),
    );
    await Promise.all(
      nodeIds.map((id) =>
        loadNodeVolumes(id, nodeVolumes.value[id]?.page ?? 1, nodeVolumes.value[id]?.systemPage ?? 1, true),
      ),
    );
  } catch (err) {
    if (!silent) {
      notices.pushToast({ level: "error", title: err instanceof Error ? err.message : t("app.loadError"), seconds: 6 });
    }
  } finally {
    if (!silent) loading.value = false;
  }
}

async function loadNodeVolumes(nodeId: number, targetPage = 1, targetSystemPage = 1, silent = false) {
  const st = ensureNodeState(nodeId);
  if (!silent) st.loading = true;
  try {
    const res = await api.getStorage({
      node: nodeId,
      page: targetPage,
      system_page: targetSystemPage,
      page_size: 15,
    });
    st.items = res.volumes.items;
    st.page = res.volumes.page;
    st.count = res.volumes.count;
    st.nextPage = res.volumes.next_page;
    const sys = res.system_volumes;
    st.systemItems = sys?.items ?? [];
    st.systemPage = sys?.page ?? 1;
    st.systemCount = sys?.count ?? 0;
    st.systemNextPage = sys?.next_page ?? null;
    st.loaded = true;
  } catch (err) {
    if (!silent) {
      notices.pushToast({ level: "error", title: err instanceof Error ? err.message : t("app.loadError"), seconds: 6 });
    }
  } finally {
    if (!silent) st.loading = false;
  }
}

function toggleNodeVolumes(nodeId: number) {
  const st = ensureNodeState(nodeId);
  st.open = !st.open;
  if (st.open && !st.loaded) {
    void loadNodeVolumes(nodeId, 1, 1);
  }
}

function openResizeDialog(vol: VolumeItem) {
  resizeTarget.value = vol;
  resizeSizeGib.value = vol.size_gib;
  resizeFormError.value = "";
  resizeUsage.value = null;
  resizeUsageLoading.value = true;
  const seq = ++resizeUsageSeq;
  void api
    .getVolumeUsage(vol.id)
    .then((usage) => {
      if (seq === resizeUsageSeq && resizeTarget.value?.id === vol.id) {
        resizeUsage.value = usage;
      }
    })
    .catch(() => {
      if (seq === resizeUsageSeq && resizeTarget.value?.id === vol.id) {
        resizeUsage.value = {
          used_bytes: null,
          capacity_bytes: null,
          available_bytes: null,
          recommended_min_gib: null,
          provisioned: false,
          mounted: false,
          available: false,
        };
      }
    })
    .finally(() => {
      if (seq === resizeUsageSeq) {
        resizeUsageLoading.value = false;
      }
    });
}

async function confirmResize() {
  if (!resizeTarget.value || !canSubmitResize.value) return;
  const target = resizeTarget.value;
  const nextSize = Number(resizeSizeGib.value);
  resizing.value = true;
  resizeFormError.value = "";
  try {
    const updated = await api.resizeVolume(target.id, nextSize);
    const st = nodeVolumes.value[target.node_id];
    if (st) {
      st.items = st.items.map((item) => (item.id === updated.id ? updated : item));
    }
    notices.pushToast({ level: "success", title: t("admin.volumeResizeScheduled"), seconds: 5 });
    resizeTarget.value = null;
    await loadPools(true);
  } catch (err) {
    resizeFormError.value = err instanceof ApiError ? err.message : t("app.loadError");
  } finally {
    resizing.value = false;
  }
}

function openRecoverDialog(vol: VolumeItem) {
  recoverTarget.value = vol;
  recoverHours.value = 4;
}

async function confirmRecover() {
  if (!recoverTarget.value) return;
  recovering.value = true;
  try {
    const task = await api.recoverVolume(recoverTarget.value.id, recoverHours.value);
    notices.pushToast({ level: "success", title: t("admin.volumeRecoverStarted"), seconds: 5 });
    recoverTarget.value = null;
    await router.push(`/tasks/${task.id}`);
  } catch (err) {
    notices.pushToast({ level: "error", title: err instanceof ApiError ? err.message : t("app.loadError"), seconds: 6 });
  } finally {
    recovering.value = false;
  }
}

async function confirmDelete() {
  if (!deleteTarget.value) return;
  const targetNodeId = deleteTarget.value.node_id;
  deleting.value = true;
  try {
    await api.deleteVolume(deleteTarget.value.id);
    notices.pushToast({ level: "success", title: t("admin.volumeDeleting"), seconds: 5 });
    deleteTarget.value = null;
    await loadPools();
    if (nodeVolumes.value[targetNodeId]?.open) {
      await loadNodeVolumes(
        targetNodeId,
        nodeVolumes.value[targetNodeId].page,
        nodeVolumes.value[targetNodeId].systemPage,
      );
    }
  } catch (err) {
    notices.pushToast({ level: "error", title: err instanceof ApiError ? err.message : t("app.loadError"), seconds: 6 });
  } finally {
    deleting.value = false;
  }
}

onMounted(() => {
  void loadPools(false);
});

useAutoRefresh(() => loadPools(true), 20000);
</script>

<template>
  <div class="space-y-6">
    <PageHeader :title="t('admin.storageTitle')" :subtitle="t('admin.storageSubtitle')">
      <template #actions>
        <select v-model="filterNode" class="field-input min-h-8 w-auto py-1 text-xs" :aria-label="t('tasks.server')">
          <option value="">{{ t("tasks.allServers") }}</option>
          <option v-for="n in nodes" :key="n.id" :value="String(n.id)">{{ n.name }}</option>
        </select>
        <button type="button" class="btn btn-ghost btn-sm" :disabled="loading" @click="loadPools(false)">
          <RefreshCw class="size-4" :class="{ 'animate-spin': loading }" aria-hidden="true" />
          {{ t("app.refresh") }}
        </button>
      </template>
    </PageHeader>

    <div v-if="loading && !groupedNodes.length" class="card p-10 text-center text-sm text-muted">
      {{ t("app.loading") }}
    </div>

    <EmptyState v-else-if="!groupedNodes.length" :icon="HardDrive" :title="t('admin.noNodes')" />

    <!-- Grouped by node -->
    <div v-else class="space-y-5">
      <section v-for="group in groupedNodes" :key="group.id" class="card space-y-4 p-5">
        <div class="flex flex-wrap items-center justify-between gap-3">
          <div class="flex items-center gap-2.5">
            <h2 class="text-base font-semibold text-ink">{{ group.name }}</h2>
            <StatusBadge :status="group.state" :label="group.state_label || undefined" />
          </div>
          <p v-if="group.hasDisks" class="text-xs text-muted tabular-nums">
            {{
              t("admin.poolFree", {
                free: `${compactNumber(group.totalAvailable)} GiB`,
                total: `${compactNumber(group.totalCapacity)} GiB`,
              })
            }}
          </p>
        </div>

        <!-- Node disks grid: system disk + data storage pools -->
        <div v-if="group.hasDisks" class="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
          <article
            v-if="group.systemDisk"
            :key="group.systemDisk.id"
            class="space-y-2.5 rounded-xl border border-border-subtle bg-canvas/60 p-4"
            data-testid="system-disk-card"
          >
            <div class="flex items-center justify-between gap-2">
              <div class="flex items-center gap-2">
                <strong class="text-sm font-semibold text-ink">
                  {{ group.systemDisk.name || group.systemDisk.mount_path || "/" }}
                </strong>
                <span class="rounded bg-subtle px-1.5 py-0.5 text-[11px] text-muted">
                  {{ t("admin.systemDiskLabel") }}
                </span>
              </div>
              <StatusBadge
                :status="group.systemDisk.healthy ? 'healthy' : 'error'"
                :label="group.systemDisk.healthy ? t('admin.poolReady') : t('admin.poolPending')"
              />
            </div>
            <div class="flex items-baseline justify-between gap-2 text-xs tabular-nums">
              <p class="font-medium text-body">
                {{
                  t("admin.poolFree", {
                    free: `${compactNumber(group.systemDisk.available_gib)} GiB`,
                    total: `${compactNumber(group.systemDisk.capacity_gib)} GiB`,
                  })
                }}
              </p>
              <span class="text-muted">{{ compactNumber(group.systemDisk.percent, 1) }}%</span>
            </div>
            <MetricBar
              :percent="group.systemDisk.percent"
              :tone="group.systemDisk.percent > 85 ? 'warn' : 'accent'"
            />
            <div class="flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted tabular-nums">
              <span>
                {{ t("admin.poolUsed", { value: `${compactNumber(diskUsedGib(group.systemDisk))} GiB` }) }} ·
                {{ t("admin.poolReserved", { value: `${compactNumber(group.systemDisk.reserved_gib)} GiB` }) }}
              </span>
              <time>
                {{
                  group.systemDisk.observed_at
                    ? formatShortDateTime(group.systemDisk.observed_at, locale.current, auth.timeZone)
                    : t("admin.poolPendingSync")
                }}
              </time>
            </div>
          </article>

          <article
            v-for="pool in group.dataPools"
            :key="pool.id"
            class="space-y-2.5 rounded-xl border border-border-subtle bg-canvas/60 p-4"
          >
            <div class="flex items-center justify-between gap-2">
              <div class="flex items-center gap-2">
                <strong class="text-sm font-semibold text-ink">{{ pool.name }}</strong>
                <span class="rounded bg-subtle px-1.5 py-0.5 text-[11px] text-muted">
                  {{ t("admin.dataDiskTag") }}
                </span>
              </div>
              <StatusBadge
                :status="pool.healthy ? 'healthy' : 'error'"
                :label="pool.healthy ? t('admin.poolReady') : t('admin.poolPending')"
              />
            </div>
            <div class="flex items-baseline justify-between gap-2 text-xs tabular-nums">
              <p class="font-medium text-body">
                {{
                  t("admin.poolFree", {
                    free: `${compactNumber(pool.available_gib ?? pool.free_gib)} GiB`,
                    total: `${compactNumber(pool.capacity_gib)} GiB`,
                  })
                }}
              </p>
              <span class="text-muted">{{ compactNumber(pool.percent, 1) }}%</span>
            </div>
            <MetricBar :percent="pool.percent" :tone="pool.percent > 85 ? 'warn' : 'accent'" />
            <div class="flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted tabular-nums">
              <span>
                <template v-if="pool.used_gib != null">
                  {{ t("admin.poolUsed", { value: `${compactNumber(pool.used_gib)} GiB` }) }} ·
                </template>
                {{ t("admin.poolReserved", { value: `${compactNumber(pool.reserved_gib)} GiB` }) }}
              </span>
              <time>
                {{
                  pool.observed_at
                    ? formatShortDateTime(pool.observed_at, locale.current, auth.timeZone)
                    : t("admin.poolPendingSync")
                }}
              </time>
            </div>
          </article>
        </div>
        <p v-else class="text-xs text-muted">{{ t("admin.poolWaitingReport") }}</p>

        <!-- Collapsible node volumes section -->
        <div class="border-t border-border-subtle pt-3">
          <button
            type="button"
            class="flex w-full items-center justify-between gap-2 rounded-lg px-2 py-1.5 text-sm font-medium text-ink transition-colors hover:bg-subtle/60"
            :aria-expanded="Boolean(nodeVolumes[group.id]?.open)"
            @click="toggleNodeVolumes(group.id)"
          >
            <span class="inline-flex items-center gap-2">
              <span>
                {{ nodeVolumes[group.id]?.open ? t("admin.collapseVolumes") : t("admin.expandVolumes") }}
              </span>
              <span
                v-if="nodeVolumes[group.id]?.loaded"
                class="rounded-full bg-subtle px-2 py-0.5 text-xs font-medium text-muted tabular-nums"
                data-testid="node-volume-count"
              >
                {{ nodeVolumes[group.id].count + nodeVolumes[group.id].systemCount }}
              </span>
            </span>
            <ChevronUp v-if="nodeVolumes[group.id]?.open" class="size-4 text-muted" aria-hidden="true" />
            <ChevronDown v-else class="size-4 text-muted" aria-hidden="true" />
          </button>

          <div v-if="nodeVolumes[group.id]?.open" class="mt-3">
            <div v-if="nodeVolumes[group.id]?.loading && !nodeVolumes[group.id]?.loaded" class="py-6 text-center text-xs text-muted">
              {{ t("app.loading") }}
            </div>

            <p
              v-else-if="!nodeVolumes[group.id]?.items.length && !nodeVolumes[group.id]?.systemItems.length"
              class="py-4 text-center text-xs text-muted"
            >
              {{ t("admin.noVolumes") }}
            </p>

            <template v-else>
              <div class="table-shell" data-testid="node-volumes-table">
                <table class="data-table">
                  <thead>
                    <tr>
                      <th>{{ t("admin.owner") }}</th>
                      <th>{{ t("admin.volumesHeading") }}</th>
                      <th>{{ t("admin.size") }}</th>
                      <th>{{ t("admin.diskColumn") }}</th>
                      <th>{{ t("taskDetail.workRetainUntil") }}</th>
                      <th>{{ t("tasks.status") }}</th>
                      <th class="text-end">{{ t("app.actions") }}</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="sysVol in nodeVolumes[group.id].systemItems" :key="`sys-${sysVol.id}`" data-testid="system-volume-row">
                      <td class="font-medium text-ink">{{ sysVol.username }}</td>
                      <td class="text-xs">
                        <span class="text-muted">{{ t("admin.volumeKindSystem") }} · </span>
                        <RouterLink
                          :to="`/tasks/${sysVol.request_id}`"
                          class="font-medium text-ink no-underline hover:text-accent"
                        >
                          {{ sysVol.request_name || sysVol.request_id }}
                        </RouterLink>
                      </td>
                      <td class="tabular-nums text-xs">
                        {{ sysVol.used_bytes != null ? `${formatBytes(sysVol.used_bytes)} / ` : "" }}{{ compactNumber(sysVol.size_gib) }} GiB
                      </td>
                      <td class="text-xs text-muted">
                        {{ sysVol.pool_name || group.systemDisk?.name || "/" }}
                      </td>
                      <td class="text-xs text-muted">—</td>
                      <td>
                        <StatusBadge
                          :status="systemVolumeStatus(sysVol.state).status"
                          :label="systemVolumeStatus(sysVol.state).label"
                        />
                      </td>
                      <td class="text-end text-xs text-muted">
                        {{ t("admin.managedByTask") }}
                      </td>
                    </tr>

                    <tr v-for="vol in nodeVolumes[group.id].items" :key="vol.id">
                      <td>
                        <p class="font-medium text-ink">{{ vol.username }}</p>
                        <p v-if="vol.resize_error?.message" class="text-xs text-danger">{{ vol.resize_error.message }}</p>
                        <p v-if="vol.deletion_error" class="text-xs text-danger">{{ vol.deletion_error }}</p>
                      </td>
                      <td class="text-xs">
                        {{ vol.kind === "home" ? t("admin.volumeKindHome") : (vol.request_name || t("admin.volumeKindWork")) }}
                      </td>
                      <td class="tabular-nums text-xs">
                        <template v-if="vol.state === 'resizing' && vol.resize_target_gib != null">
                          {{ compactNumber(vol.size_gib) }} → {{ compactNumber(vol.resize_target_gib) }} GiB
                        </template>
                        <template v-else>
                          {{ compactNumber(vol.size_gib) }} GiB
                        </template>
                      </td>
                      <td class="text-xs text-muted">{{ vol.pool_name }}</td>
                      <td class="tabular-nums text-xs text-muted">
                        {{ formatDateTime(vol.retain_until, locale.current, auth.timeZone) }}
                      </td>
                      <td>
                        <StatusBadge
                          :status="volumeStatusBadge(vol).status"
                          :label="volumeStatusBadge(vol).label"
                        />
                      </td>
                      <td class="text-end">
                        <div class="inline-flex flex-wrap items-center justify-end gap-1.5">
                          <button
                            v-if="vol.kind === 'home' && vol.can_resize"
                            type="button"
                            class="btn btn-secondary btn-sm"
                            data-testid="resize-volume-btn"
                            @click="openResizeDialog(vol)"
                          >
                            <ArrowUpDown class="size-3.5" aria-hidden="true" />
                            {{ t("admin.resizeVolume") }}
                          </button>
                          <button
                            v-if="vol.kind === 'work' && vol.can_recover"
                            type="button"
                            class="btn btn-secondary btn-sm"
                            @click="openRecoverDialog(vol)"
                          >
                            <RotateCcw class="size-3.5" aria-hidden="true" />
                            {{ t("admin.recoverVolume") }}
                          </button>
                          <button
                            type="button"
                            class="btn btn-danger btn-sm"
                            :disabled="vol.busy || vol.state === 'deleting' || vol.state === 'resizing'"
                            :title="
                              vol.state === 'resizing'
                                ? t('admin.volumeResizingHint')
                                : vol.busy
                                  ? t('admin.volumeBusyHint')
                                  : undefined
                            "
                            @click="deleteTarget = vol"
                          >
                            <Trash2 class="size-3.5" aria-hidden="true" />
                            {{ t("admin.deleteVolume") }}
                          </button>
                        </div>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>

              <div data-testid="volumes-pagination">
                <PaginationBar
                  :page="nodeVolumes[group.id].page"
                  :page-size="15"
                  :count="nodeVolumes[group.id].count"
                  :next-page="nodeVolumes[group.id].nextPage"
                  @change="loadNodeVolumes(group.id, $event, nodeVolumes[group.id].systemPage)"
                />
              </div>

              <div
                v-if="nodeVolumes[group.id].systemCount > 15"
                class="mt-3 border-t border-border-subtle pt-2"
                data-testid="system-volumes-pagination"
              >
                <p class="text-xs text-muted">{{ t("admin.volumeKindSystem") }}</p>
                <PaginationBar
                  :page="nodeVolumes[group.id].systemPage"
                  :page-size="15"
                  :count="nodeVolumes[group.id].systemCount"
                  :next-page="nodeVolumes[group.id].systemNextPage"
                  @change="loadNodeVolumes(group.id, nodeVolumes[group.id].page, $event)"
                />
              </div>
            </template>
          </div>
        </div>
      </section>
    </div>

    <ConfirmDialog
      :open="recoverTarget !== null"
      :title="t('admin.recoverVolumeTitle')"
      :message="
        recoverTarget
          ? t('admin.recoverVolumeBody', {
              node: recoverTarget.node_name,
              user: recoverTarget.username,
              size: compactNumber(recoverTarget.size_gib),
            })
          : ''
      "
      :confirm-label="t('admin.recoverVolumeConfirm')"
      :busy="recovering"
      @update:open="!$event && (recoverTarget = null)"
      @confirm="confirmRecover"
    >
      <div class="mt-4">
        <label for="recover-duration" class="mb-1.5 block text-xs font-medium text-body">
          {{ t("admin.recoverVolumeDuration") }}
        </label>
        <select id="recover-duration" v-model.number="recoverHours" class="field-input tabular-nums">
          <option v-for="hours in recoverDurationOptions" :key="hours" :value="hours">
            {{ t("admin.recoverVolumeHours", { hours }) }}
          </option>
        </select>
      </div>
    </ConfirmDialog>

    <ModalDialog
      :open="resizeTarget !== null"
      :title="t('admin.resizeVolumeTitle')"
      closed-by="closerequest"
      @update:open="!$event && (resizeTarget = null)"
    >
      <form id="resize-volume-form" class="space-y-4" @submit.prevent="confirmResize">
        <p v-if="resizeTarget" class="text-sm text-body leading-relaxed">
          {{
            t("admin.resizeVolumeBody", {
              node: resizeTarget.node_name,
              user: resizeTarget.username,
              size: compactNumber(resizeTarget.size_gib),
            })
          }}
        </p>

        <div
          v-if="resizeTarget"
          class="space-y-2 rounded-lg border border-border-subtle bg-canvas/70 px-3.5 py-2.5 text-xs"
          data-testid="resize-usage-panel"
        >
          <p v-if="resizeUsageLoading" class="text-muted">
            {{ t("admin.resizeUsageLoading") }}
          </p>
          <template v-else-if="resizeUsage?.available && resizeUsage.provisioned && resizeUsage.used_bytes != null">
            <div class="flex items-baseline justify-between gap-2 tabular-nums">
              <span class="text-muted">{{ t("admin.resizeCurrentUsage") }}</span>
              <span class="font-medium text-ink">
                {{ formatBytes(resizeUsage.used_bytes) }} / {{ compactNumber(resizeTarget.size_gib) }} GiB
              </span>
            </div>
            <MetricBar :percent="resizeUsagePercent" :tone="resizeUsagePercent > 85 ? 'warn' : 'accent'" />
            <p v-if="resizeUsage.recommended_min_gib != null" class="text-muted tabular-nums">
              {{ t("admin.resizeRecommendedMin", { min: compactNumber(resizeUsage.recommended_min_gib) }) }}
            </p>
          </template>
          <p v-else-if="resizeUsage?.available && !resizeUsage.provisioned" class="text-muted">
            {{ t("admin.resizeUsageEmpty") }}
          </p>
          <p v-else class="text-muted">
            {{ t("admin.resizeUsageUnavailable") }}
          </p>
        </div>

        <div>
          <label for="resize-volume-gib" class="mb-1.5 block text-xs font-medium text-body">
            {{ t("admin.resizeVolumeTarget") }}
          </label>
          <input
            id="resize-volume-gib"
            v-model.number="resizeSizeGib"
            type="number"
            min="1"
            step="1"
            required
            class="field-input tabular-nums"
          />
          <p
            v-if="resizeBelowRecommended && resizeUsage?.recommended_min_gib != null"
            class="mt-1.5 text-xs text-warn leading-relaxed"
            data-testid="resize-below-min-warning"
          >
            {{
              t("admin.resizeBelowMinWarning", {
                min: compactNumber(resizeUsage.recommended_min_gib),
              })
            }}
          </p>
          <p
            v-else-if="resizeTarget && Number.isInteger(resizeSizeGib) && resizeSizeGib > resizeTarget.size_gib"
            class="mt-1.5 text-xs text-muted leading-relaxed"
          >
            {{
              t("admin.resizeVolumeExpandHint", {
                delta: compactNumber(resizeSizeGib - resizeTarget.size_gib),
              })
            }}
          </p>
          <p
            v-else-if="resizeTarget && Number.isInteger(resizeSizeGib) && resizeSizeGib >= 1 && resizeSizeGib < resizeTarget.size_gib"
            class="mt-1.5 text-xs text-muted leading-relaxed"
          >
            {{
              t("admin.resizeVolumeShrinkHint", {
                target: compactNumber(resizeSizeGib),
              })
            }}
          </p>
        </div>

        <p
          v-if="resizeFormError"
          class="rounded-lg border border-danger/30 bg-danger-bg px-3 py-2 text-xs text-danger"
          role="alert"
        >
          {{ resizeFormError }}
        </p>
      </form>
      <template #footer>
        <button
          type="button"
          class="btn btn-secondary"
          :disabled="resizing"
          @click="resizeTarget = null"
        >
          {{ t("app.cancel") }}
        </button>
        <button
          type="submit"
          form="resize-volume-form"
          class="btn btn-primary"
          :disabled="!canSubmitResize"
          data-testid="resize-volume-confirm"
        >
          {{ resizing ? t("app.saving") : t("admin.resizeVolumeConfirm") }}
        </button>
      </template>
    </ModalDialog>

    <ConfirmDialog
      :open="deleteTarget !== null"
      :title="t('admin.deleteVolumeTitle')"
      :message="t('admin.deleteVolumeBody')"
      :confirm-label="t('admin.deleteVolume')"
      danger
      :busy="deleting"
      @update:open="!$event && (deleteTarget = null)"
      @confirm="confirmDelete"
    />
  </div>
</template>
