<script setup lang="ts">
import { ref, watch, onMounted, onBeforeUnmount } from "vue";
import * as echarts from "echarts/core";
import { BarChart, LineChart, PieChart, CustomChart } from "echarts/charts";
import {
  GridComponent,
  TooltipComponent,
  DataZoomComponent,
  LegendComponent,
  MarkLineComponent,
} from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";
import type { EChartsCoreOption, ECharts, ECElementEvent } from "echarts/core";
import { useThemeStore } from "@/stores/theme";

echarts.use([
  BarChart,
  LineChart,
  PieChart,
  CustomChart,
  GridComponent,
  TooltipComponent,
  DataZoomComponent,
  LegendComponent,
  MarkLineComponent,
  CanvasRenderer,
]);

const props = withDefaults(
  defineProps<{
    option: EChartsCoreOption;
    height?: string;
    ariaLabel?: string;
  }>(),
  { height: "280px" },
);

const emit = defineEmits<{
  chartClick: [params: ECElementEvent];
}>();

const containerRef = ref<HTMLElement | null>(null);
const theme = useThemeStore();
let chart: ECharts | null = null;
let observer: ResizeObserver | null = null;
let rafId: number | null = null;
let cachedThemeKey = "";
let cachedInkMuted = "#67655f";
let cachedFontFamily = "";

function readThemeTokens() {
  const key = theme.resolvedTheme;
  if (cachedThemeKey === key) return;
  const style = getComputedStyle(document.documentElement);
  cachedInkMuted = style.getPropertyValue("--ink-muted").trim() || "#67655f";
  cachedFontFamily = style.getPropertyValue("--font-sans").trim();
  cachedThemeKey = key;
}

function render(shouldResize = false) {
  if (!containerRef.value) return;
  let initialized = false;
  if (!chart) {
    chart = echarts.init(containerRef.value, undefined, { renderer: "canvas" });
    chart.on("click", (params) => {
      emit("chartClick", params as ECElementEvent);
    });
    initialized = true;
  }
  readThemeTokens();
  chart.setOption(
    {
      animation: false,
      textStyle: { color: cachedInkMuted, fontFamily: cachedFontFamily },
      ...props.option,
    },
    true,
  );
  if (shouldResize && !initialized) {
    chart.resize();
  }
}

function scheduleRender(shouldResize = false) {
  if (rafId !== null) cancelAnimationFrame(rafId);
  rafId = requestAnimationFrame(() => {
    rafId = null;
    render(shouldResize);
  });
}

function dispatchAction(payload: Parameters<ECharts["dispatchAction"]>[0]) {
  chart?.dispatchAction(payload);
}

defineExpose({ dispatchAction });

onMounted(() => {
  render(false);
  if (containerRef.value) {
    observer = new ResizeObserver(() => {
      if (containerRef.value?.clientWidth && containerRef.value?.clientHeight) {
        chart?.resize();
      }
    });
    observer.observe(containerRef.value);
  }
});

watch([() => props.option, () => theme.resolvedTheme], () => {
  scheduleRender(false);
});

watch(
  () => props.height,
  () => {
    scheduleRender(true);
  },
);

onBeforeUnmount(() => {
  if (rafId !== null) {
    cancelAnimationFrame(rafId);
    rafId = null;
  }
  observer?.disconnect();
  chart?.dispose();
  chart = null;
});
</script>

<template>
  <div
    ref="containerRef"
    role="img"
    :aria-label="ariaLabel"
    class="w-full"
    :style="{ height }"
  />
</template>
