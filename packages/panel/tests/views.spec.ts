import { describe, it, expect, vi, beforeEach } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createRouter, createMemoryHistory } from "vue-router";
import { i18n } from "@/i18n";
import { api, type UserProfile, type VolumeItem } from "@/api/endpoints";
import { ApiError } from "@/api/client";
import { useAuthStore } from "@/stores/auth";
import { useNotificationsStore } from "@/stores/notifications";
import LoginView from "@/views/LoginView.vue";
import NewRequestView from "@/views/NewRequestView.vue";
import AccountView from "@/views/AccountView.vue";
import DatasetsView from "@/views/DatasetsView.vue";
import InboxView from "@/views/InboxView.vue";
import PerformanceView from "@/views/admin/PerformanceView.vue";
import StorageView from "@/views/admin/StorageView.vue";
import ConfirmDialog from "@/components/ui/ConfirmDialog.vue";
import QuotaFields from "@/components/domain/QuotaFields.vue";

const userFixture: UserProfile = {
  id: 1,
  username: "researcher",
  first_name: "Researcher",
  email: "r@example.com",
  is_active: true,
  is_staff: false,
  is_superuser: false,
  group: { id: 1, name: "Members" },
  home_quota_gib: 50,
  resource_limits: {},
  effective_limits: {
    unlimited: false,
    concurrent_tasks: 2,
    interactive_hours: 12,
    extension_limit: 1,
    approval_mode: "automatic",
  },
  extension_limit: 1,
  approval_mode: "automatic",
  features: { public_datasets: false, synchronization: false, notifications: false },
  pending_approval_count: 0,
  language: "en",
  timezone: "Asia/Shanghai",
};

describe("View behavioral contracts", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.restoreAllMocks();
    vi.stubGlobal(
      "matchMedia",
      vi.fn().mockReturnValue({
        matches: false,
        media: "",
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      }),
    );
  });

  it("LoginView authenticates and redirects to target route, or surfaces API errors", async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: "/login", component: LoginView },
        { path: "/environments", component: { template: "<div>envs</div>" } },
      ],
    });
    await router.push("/login?next=/environments");
    await router.isReady();

    vi.spyOn(api, "getCsrf").mockResolvedValue("csrf-ok");
    const signInSpy = vi
      .spyOn(api, "signIn")
      .mockRejectedValueOnce(new ApiError(401, "invalid_credentials", "Bad credentials"))
      .mockResolvedValueOnce({ csrf_token: "csrf-2", user: userFixture });

    const wrapper = mount(LoginView, {
      global: { plugins: [router, i18n] },
    });

    await wrapper.find("#login-username").setValue("researcher");
    await wrapper.find("#login-password").setValue("wrong");
    await wrapper.find("form").trigger("submit");
    await flushPromises();

    expect(wrapper.find('[role="alert"]').exists()).toBe(true);
    expect(router.currentRoute.value.path).toBe("/login");

    await wrapper.find("#login-password").setValue("correct");
    await wrapper.find("form").trigger("submit");
    await flushPromises();

    expect(signInSpy).toHaveBeenCalledTimes(2);
    expect(router.currentRoute.value.path).toBe("/environments");
  });

  it("NewRequestView preserves purpose across server switches and submits slot extensions cleanly", async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: "/environments/new", component: NewRequestView, props: { mode: "interactive" } },
        { path: "/tasks/:id", component: { template: "<div>detail</div>" } },
      ],
    });
    await router.push("/environments/new");
    await router.isReady();

    const auth = useAuthStore();
    auth.user = userFixture;
    auth.initialized = true;

    const makeOptions = (nodeId: number, name: string) => ({
      node: { id: nodeId, name, state: "online" },
      nodes: [
        { id: 1, name: "gpu-01", state: "online" },
        { id: 2, name: "gpu-02", state: "online" },
      ],
      images: [{ id: `img-${nodeId}`, name: `PyTorch-${nodeId}`, shared: true }],
      environments: [],
      source_workspaces: {},
      resources: [
        { key: "cpu", label_text: "CPU", unit: "cores", accounting: "task", requestable: true, default: 4, minimum: 1, maximum: 32, integral: true },
        { key: "memory", label_text: "RAM", unit: "GiB", accounting: "task", requestable: true, default: 16, minimum: 1, maximum: 128, integral: true },
        { key: "gpu_compute", label_text: "Compute", unit: "percent", accounting: "task", requestable: true, allocation_group: "gpu", allocation_field: "compute_percent", default: 100, minimum: 1, maximum: 100, integral: true, limit: 100, per_allocation_limit: 100 },
        { key: "gpu_memory", label_text: "VRAM", unit: "GiB", accounting: "task", requestable: true, allocation_group: "gpu", allocation_field: "memory_gib", default: 16, minimum: 1, maximum: 48, integral: true, limit: 48, per_allocation_limit: 48 },
      ],
      defaults: {
        node: nodeId,
        image: `img-${nodeId}`,
        starts_at: "2026-11-27T10:00:00+08:00",
        ends_at: "2026-11-27T14:00:00+08:00",
        working_dir: "/workspace",
        volume_sizes: { home: 50, work: 20 },
        resource_quantities: { cpu: "4", memory: "16" },
        resource_allocations: {},
      },
      capacity: {
        fresh: true,
        device_label: "GPU",
        device_memory_label: "VRAM",
        device_details_label: "GPUs",
        resources: [],
        gpus: [{ node_id: nodeId, node_name: name, index: 0, ready: true, compute_percent: 100, memory_gib: 48, memory_total_gib: 48 }],
      },
    });

    vi.spyOn(api, "getRequestOptions")
      .mockResolvedValueOnce(makeOptions(1, "gpu-01"))
      .mockResolvedValueOnce(makeOptions(2, "gpu-02"));
    vi.spyOn(api, "getMe").mockResolvedValue(userFixture);
    const createSpy = vi.spyOn(api, "createTask").mockResolvedValue({ id: "task-99" } as never);

    const wrapper = mount(NewRequestView, {
      props: { mode: "interactive" },
      global: { plugins: [router, i18n] },
    });
    await flushPromises();

    await wrapper.find("#req-purpose").setValue("ResNet training");
    await wrapper.find("#req-server").setValue("2");
    await flushPromises();

    // Purpose survives server change, while image updates to node 2
    expect((wrapper.find("#req-purpose").element as HTMLInputElement).value).toBe("ResNet training");
    expect((wrapper.find("#req-image").element as HTMLSelectElement).value).toBe("img-2");

    // Submit form
    await wrapper.find("form").trigger("submit");
    await flushPromises();

    expect(createSpy).toHaveBeenCalledTimes(1);
    const submittedPayload = createSpy.mock.calls[0][0] as Record<string, unknown>;
    expect(submittedPayload.node).toBe(2);
    expect(submittedPayload.purpose).toBe("ResNet training");
    expect("gpu" in submittedPayload).toBe(false);
    expect(router.currentRoute.value.path).toBe("/tasks/task-99");
  });

  it("ConfirmDialog uses native dialog showModal and emits confirm/cancel", async () => {
    const showModal = vi.fn();
    const close = vi.fn();
    HTMLDialogElement.prototype.showModal = showModal;
    HTMLDialogElement.prototype.close = close;

    const wrapper = mount(ConfirmDialog, {
      props: {
        open: false,
        title: "Confirm action",
        message: "Proceed?",
        danger: true,
      },
      global: { plugins: [i18n] },
    });

    await wrapper.setProps({ open: true });
    expect(showModal).toHaveBeenCalledTimes(1);

    const buttons = wrapper.findAll("footer button");
    await buttons[1].trigger("click");
    expect(wrapper.emitted("confirm")).toHaveLength(1);

    await buttons[0].trigger("click");
    expect(wrapper.emitted("update:open")?.[0]).toEqual([false]);
  });

  it("AccountView renders SSH key management and submits new keys", async () => {
    const auth = useAuthStore();
    auth.user = userFixture;
    auth.initialized = true;

    vi.spyOn(api, "listKeys").mockResolvedValue({ items: [], count: 0, page: 1, page_size: 20, next_page: null });
    vi.spyOn(api, "listTokens").mockResolvedValue({ items: [], count: 0, page: 1, page_size: 20, next_page: null });
    vi.spyOn(api, "getUserNotificationChannels").mockResolvedValue({ channels: [] });
    const addKeySpy = vi.spyOn(api, "addKey").mockResolvedValue({
      id: 10,
      name: "Workstation",
      public_key: "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA demo@host",
      fingerprint: "SHA256:demo",
      enabled: true,
    });

    const wrapper = mount(AccountView, {
      global: { plugins: [i18n] },
    });
    await flushPromises();

    await wrapper.find("#ssh-name").setValue("Workstation");
    await wrapper.find("#ssh-pub").setValue("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA demo@host");
    await wrapper.find("form").trigger("submit");
    await flushPromises();

    expect(addKeySpy).toHaveBeenCalledWith({
      name: "Workstation",
      public_key: "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA demo@host",
    });
  });

  it("DatasetsView opens directory entries returned by the API", async () => {
    const auth = useAuthStore();
    auth.user = userFixture;
    auth.initialized = true;

    const listSpy = vi
      .spyOn(api, "listDatasets")
      .mockResolvedValueOnce({
        node: { id: 1, name: "main" },
        nodes: [{ id: 1, name: "main" }],
        items: [{ name: "Qwen", path: "Qwen", kind: "directory", modified: "2026-11-20T08:00:00Z" }],
        count: 1,
        page: 1,
        page_size: 50,
        next_page: null,
      })
      .mockResolvedValueOnce({
        node: { id: 1, name: "main" },
        nodes: [{ id: 1, name: "main" }],
        items: [{ name: "config.json", path: "Qwen/config.json", kind: "file", size_bytes: 1024, modified: "2026-11-20T08:00:00Z" }],
        count: 1,
        page: 1,
        page_size: 50,
        next_page: null,
      });

    const wrapper = mount(DatasetsView, {
      global: { plugins: [i18n] },
    });
    await flushPromises();

    const dirButton = wrapper.find("tbody button");
    expect(dirButton.exists()).toBe(true);
    await dirButton.trigger("click");
    await flushPromises();

    expect(listSpy).toHaveBeenLastCalledWith(expect.objectContaining({ node: 1, path: "Qwen" }));
    expect(wrapper.find('tbody a[href*="/datasets/download"]').exists()).toBe(true);
  });

  it("QuotaFields normalizes decimal quota values for display and emits numeric edits", async () => {
    const wrapper = mount(QuotaFields, {
      props: {
        idPrefix: "grp",
        resources: [
          { key: "cpu", label_text: "CPU", unit: "cores", integral: true },
          { key: "gpu_memory", label_text: "VRAM", unit: "GiB", allocation_group: "gpu", integral: false },
        ],
        modelValue: {
          unlimited: false,
          concurrent_tasks: 1,
          interactive_hours: 24,
          extension_limit: 1,
          approval_mode: "automatic",
          home_size_gib: 50,
          resource_limits: { cpu: "8.0000000000", gpu_memory: "24.5000000000" },
          per_allocation_limits: { gpu_memory: "12.0000000000" },
        },
      },
      global: { plugins: [i18n] },
    });

    expect((wrapper.find("#grp-res-cpu").element as HTMLInputElement).value).toBe("8");
    expect((wrapper.find("#grp-res-gpu_memory").element as HTMLInputElement).value).toBe("24.5");
    expect((wrapper.find("#grp-alloc-gpu_memory").element as HTMLInputElement).value).toBe("12");

    await wrapper.find("#grp-res-cpu").setValue("16");
    const emitted = wrapper.emitted("update:modelValue")?.[0]?.[0] as { resource_limits: Record<string, unknown> };
    expect(emitted.resource_limits.cpu).toBe(16);
  });

  it("InboxView marks all unread notifications as read and disables repeat activation", async () => {
    const auth = useAuthStore();
    auth.user = userFixture;
    auth.initialized = true;
    const notices = useNotificationsStore();
    notices.unreadCount = 2;

    vi.spyOn(api, "listInbox").mockResolvedValue({
      items: [
        {
          id: 1,
          title: "Notice 1",
          content: "Body 1",
          link: "",
          sent_at: "2026-11-29T08:00:00Z",
          unread: true,
          withdrawn: false,
          seconds: null,
        },
        {
          id: 2,
          title: "Notice 2",
          content: "Body 2",
          link: "",
          sent_at: "2026-11-29T08:01:00Z",
          unread: true,
          withdrawn: false,
          seconds: null,
        },
      ],
      count: 2,
      page: 1,
      page_size: 20,
      next_page: null,
    });
    const markAllSpy = vi.spyOn(api, "markAllInboxRead").mockResolvedValue({ updated: 2, unread: 0 });
    vi.spyOn(api, "pollReminders").mockResolvedValue({ unread: 0, toasts: [], banners: [], remove: [] });

    const wrapper = mount(InboxView, {
      global: { plugins: [i18n], stubs: { RouterLink: true } },
    });
    await flushPromises();

    const button = wrapper.find('[data-testid="inbox-mark-all-read"]');
    expect(button.attributes("aria-disabled")).toBe("false");

    await button.trigger("click");
    await flushPromises();

    expect(markAllSpy).toHaveBeenCalledTimes(1);
    expect(notices.unreadCount).toBe(0);
    expect(button.attributes("aria-disabled")).toBe("true");

    await button.trigger("click");
    await flushPromises();
    expect(markAllSpy).toHaveBeenCalledTimes(1);
  });

  it("PerformanceView aborts superseded history requests and reuses recent cache on metric toggle", async () => {
    const auth = useAuthStore();
    auth.user = { ...userFixture, is_staff: true };
    auth.initialized = true;

    vi.spyOn(api, "getPerformance").mockResolvedValue({
      nodes: [],
      archive: { used_mib: 12, max_mib: 256, last_at: "2026-11-29T08:00:00Z" },
      archive_notice: null,
    } as never);

    const makeHistory = (metric: string, label: string) => ({
      history: {
        timestamps: [1764403200000, 1764403260000],
        nodes: [{ id: 1, name: "main", color: 0, points: [[10, 8, 12, 1], [15, 11, 18, 1]], mean: 12.5, peak: 18, samples: 2 }],
        step: 60,
        label,
        unit: "%",
        days: 1,
        has_data: true,
        zone: "Asia/Shanghai",
        coverage_note: null,
      },
      history_nodes: [{ id: 1, name: "main", selected: true }],
      history_ranges: [1, 7],
      history_metric: metric,
      history_metrics: { cpu: "CPU usage", memory: "Memory usage", disk: "Disk usage" },
    });

    const signals: AbortSignal[] = [];
    const memoryResolvers: Array<(value: unknown) => void> = [];
    const historySpy = vi.spyOn(api, "getPerformanceHistory").mockImplementation((query, signal) => {
      if (signal) signals.push(signal);
      if (query.metric === "memory") {
        return new Promise((resolve) => {
          memoryResolvers.push(resolve);
        }) as never;
      }
      return Promise.resolve(makeHistory(query.metric ?? "cpu", query.metric === "disk" ? "Disk usage" : "CPU usage")) as never;
    });

    const wrapper = mount(PerformanceView, {
      global: { plugins: [i18n], stubs: { EChartBox: true } },
    });
    await flushPromises();
    expect(historySpy).toHaveBeenCalledTimes(1);

    const metricSelect = wrapper.find('select[aria-label="Metric"]');
    await metricSelect.setValue("memory");
    await flushPromises();
    expect(historySpy).toHaveBeenCalledTimes(2);
    expect(signals[1]?.aborted).toBe(false);

    // Switch again before memory resolves -> memory request must be aborted
    await metricSelect.setValue("disk");
    await flushPromises();
    expect(signals[1]?.aborted).toBe(true);
    expect(historySpy).toHaveBeenCalledTimes(3);
    memoryResolvers[0]?.(makeHistory("memory", "Memory usage"));
    await flushPromises();

    // Switching back to cpu hits client cache (no 4th HTTP request)
    await metricSelect.setValue("cpu");
    await flushPromises();
    expect(historySpy).toHaveBeenCalledTimes(3);

    wrapper.unmount();
  });

  it("StorageView submits home volume resize and renders resizing state and terminal errors", async () => {
    const auth = useAuthStore();
    auth.user = { ...userFixture, is_staff: true };
    auth.initialized = true;

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: "/", component: { template: "<div />" } }],
    });
    await router.push("/");
    await router.isReady();

    const baseVolume: VolumeItem = {
      id: "vol-home-1",
      user_id: 11,
      username: "hj",
      node_id: 1,
      node_name: "8x30801",
      pool_id: 2,
      pool_name: "disk1",
      request_id: null,
      request_name: null,
      kind: "home",
      size_gib: 1024,
      location: "volume-hj",
      state: "bound",
      retain_until: null,
      notified_at: null,
      deletion_error: "",
      created_at: "2026-12-01T00:00:00Z",
      busy: false,
      can_recover: false,
      can_resize: true,
      resize_target_gib: null,
      resize_error: { code: "storage.resize_insufficient_space", message: "Existing data exceeds target size." },
    };
    const resizingVolume: VolumeItem = {
      ...baseVolume,
      state: "resizing",
      busy: true,
      can_resize: false,
      resize_target_gib: 200,
      resize_error: null,
    };

    vi.spyOn(api, "listNodes").mockResolvedValue({
      items: [{ id: 1, name: "8x30801", state: "online", state_label: "Online" }],
      count: 1,
      page: 1,
      page_size: 100,
      next_page: null,
    } as never);
    let currentVol: VolumeItem = baseVolume;
    vi.spyOn(api, "getStorage").mockImplementation(async () => ({
      pools: [
        {
          id: 2,
          node_id: 1,
          node_name: "8x30801",
          name: "disk1",
          kind: "data",
          capacity_gib: 4000,
          free_gib: 2000,
          reserved_gib: 1024,
          available_gib: 2000,
          percent: 50,
          healthy: true,
          observed_at: "2026-12-09T03:00:00Z",
        },
      ],
      volumes: { items: [currentVol], count: 1, page: 1, page_size: 15, next_page: null },
      system_volumes: { items: [], count: 0, page: 1, page_size: 15, next_page: null },
    }) as never);
    const usageSpy = vi.spyOn(api, "getVolumeUsage").mockResolvedValue({
      used_bytes: Math.round(215.5 * 1024 ** 3),
      capacity_bytes: 1007 * 1024 ** 3,
      available_bytes: Math.round(749.9 * 1024 ** 3),
      recommended_min_gib: 235,
      provisioned: true,
      mounted: false,
      available: true,
    });
    const resizeSpy = vi.spyOn(api, "resizeVolume").mockImplementation(async () => {
      currentVol = resizingVolume;
      return resizingVolume;
    });

    const wrapper = mount(StorageView, {
      global: { plugins: [i18n, router], stubs: { RouterLink: true, Teleport: true } },
    });
    await flushPromises();

    // Expand node volumes table
    await wrapper.find('button[aria-expanded="false"]').trigger("click");
    await flushPromises();
    expect(wrapper.text()).toContain("Existing data exceeds target size.");

    // Open resize modal, verify live usage panel & below-min warning, then submit shrink
    await wrapper.find('[data-testid="resize-volume-btn"]').trigger("click");
    await flushPromises();
    expect(usageSpy).toHaveBeenCalledWith("vol-home-1");
    expect(wrapper.find('[data-testid="resize-usage-panel"]').text()).toContain("215.5 GiB / 1024 GiB");
    expect(wrapper.find('[data-testid="resize-usage-panel"]').text()).toContain("235 GiB");
    await wrapper.find("#resize-volume-gib").setValue("200");
    await flushPromises();
    expect(wrapper.find('[data-testid="resize-below-min-warning"]').exists()).toBe(true);
    await wrapper.find("#resize-volume-form").trigger("submit");
    await flushPromises();

    expect(resizeSpy).toHaveBeenCalledWith("vol-home-1", 200);
    expect(wrapper.text()).toContain("1024 → 200 GiB");
    expect(wrapper.find('[data-testid="resize-volume-btn"]').exists()).toBe(false);

    wrapper.unmount();
  });
});
