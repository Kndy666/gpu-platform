const BYTE_SCALES: Record<string, number> = {
  B: 1,
  KiB: 1024,
  MiB: 1024 ** 2,
  GiB: 1024 ** 3,
  TiB: 1024 ** 4,
};

export function cleanDecimal(value: number | string | null | undefined): string {
  if (value === null || value === undefined || value === "") return "";
  const raw = String(value).trim();
  if (!raw) return "";
  if (/^-?\d+(\.\d+)?$/.test(raw)) {
    const normalized = raw.includes(".") ? raw.replace(/\.?0+$/, "") : raw;
    return normalized === "-0" || normalized === "" ? "0" : normalized;
  }
  const num = Number(raw);
  return Number.isFinite(num) ? String(num) : raw;
}

export function compactNumber(value: number | string | null | undefined, digits = 1): string {
  if (value === null || value === undefined || value === "") return "—";
  const num = Number(value);
  if (!Number.isFinite(num)) return "—";
  const factor = 10 ** digits;
  const rounded = Math.round(num * factor) / factor;
  return Number.isInteger(rounded) ? String(rounded) : String(rounded);
}

export function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes)) return "—";
  const units: [number, string][] = [
    [1024 ** 4, "TiB"],
    [1024 ** 3, "GiB"],
    [1024 ** 2, "MiB"],
    [1024, "KiB"],
    [1, "B"],
  ];
  const abs = Math.abs(bytes);
  const [divisor, label] = units.find(([size]) => abs >= size || size === 1) ?? [1, "B"];
  const digits = divisor === 1 ? 0 : 1;
  return `${compactNumber(bytes / divisor, digits)} ${label}`;
}

export function formatByteRate(mibPerSec: number | null | undefined): string {
  if (mibPerSec === null || mibPerSec === undefined || !Number.isFinite(mibPerSec)) return "—";
  const bytesPerSec = Math.max(0, mibPerSec) * 1024 * 1024;
  return `${formatBytes(bytesPerSec)}/s`;
}

export function formatQuantity(
  value: number | string | null | undefined,
  unit = "GiB",
  coresLabel = "cores",
): string {
  if (value === null || value === undefined || value === "") return "—";
  const num = Number(value);
  if (!Number.isFinite(num)) return "—";
  if (unit in BYTE_SCALES) {
    if (num === 0) return `0 ${unit}`;
    return formatBytes(num * BYTE_SCALES[unit]);
  }
  if (unit === "percent") return `${compactNumber(num)}%`;
  if (unit === "cores") return `${compactNumber(num)} ${coresLabel}`;
  if (unit === "count") return compactNumber(num);
  return `${compactNumber(num)} ${unit}`.trim();
}

export function unitSuffix(unit: string, coresLabel = "cores"): string {
  if (unit === "percent") return "%";
  if (unit === "cores") return coresLabel;
  if (unit === "count") return "";
  return unit;
}

export function formatGpuMemory(gib: number | null | undefined): string {
  if (gib === null || gib === undefined || !Number.isFinite(gib)) return "—";
  if (gib <= 0) return "0 GiB";
  return `${compactNumber(gib, 2)} GiB`;
}

const dateTimeFormatCache = new Map<string, Intl.DateTimeFormat>();

function getDateTimeFormatter(
  cacheKey: string,
  locale: string,
  options: Intl.DateTimeFormatOptions,
): Intl.DateTimeFormat {
  let formatter = dateTimeFormatCache.get(cacheKey);
  if (!formatter) {
    formatter = new Intl.DateTimeFormat(locale, options);
    if (dateTimeFormatCache.size >= 64) {
      dateTimeFormatCache.clear();
    }
    dateTimeFormatCache.set(cacheKey, formatter);
  }
  return formatter;
}

function parseDateValue(value: string | number | Date | null | undefined): Date | null {
  if (value === null || value === undefined || value === "") return null;
  const date = value instanceof Date ? value : new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

export function formatDateTime(
  value: string | number | Date | null | undefined,
  locale = "en",
  timeZone = "Asia/Shanghai",
): string {
  const date = parseDateValue(value);
  if (!date) return "—";
  const loc = locale === "zh-hans" ? "zh-CN" : "en-US";
  const formatter = getDateTimeFormatter(`dt:${loc}:${timeZone}`, loc, {
    timeZone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });
  return formatter.format(date);
}

export function formatShortDateTime(
  value: string | number | Date | null | undefined,
  locale = "en",
  timeZone = "Asia/Shanghai",
): string {
  const date = parseDateValue(value);
  if (!date) return "—";
  const loc = locale === "zh-hans" ? "zh-CN" : "en-US";
  const formatter = getDateTimeFormatter(`sdt:${loc}:${timeZone}`, loc, {
    timeZone,
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });
  return formatter.format(date);
}

export function formatCalendarDate(
  year: number,
  month: number,
  day: number,
  locale = "en",
): string {
  if (locale === "zh-hans") {
    return `${year}年${String(month).padStart(2, "0")}月${String(day).padStart(2, "0")}日`;
  }
  const formatter = getDateTimeFormatter("cal-date:en-US", "en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone: "UTC",
  });
  return formatter.format(new Date(Date.UTC(year, month - 1, day)));
}

export function formatCalendarMonth(year: number, month: number, locale = "en"): string {
  if (locale === "zh-hans") {
    return `${year}年 ${month}月`;
  }
  const formatter = getDateTimeFormatter("cal-month:en-US", "en-US", {
    month: "long",
    year: "numeric",
    timeZone: "UTC",
  });
  return formatter.format(new Date(Date.UTC(year, month - 1, 1)));
}

export function formatTimeOnly(
  value: string | number | Date | null | undefined,
  locale = "en",
  timeZone = "Asia/Shanghai",
): string {
  const date = parseDateValue(value);
  if (!date) return "—";
  const loc = locale === "zh-hans" ? "zh-CN" : "en-US";
  const formatter = getDateTimeFormatter(`t:${loc}:${timeZone}`, loc, {
    timeZone,
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });
  return formatter.format(date);
}

export function toLocalDateTimeInput(iso: string | null | undefined, timeZone = "Asia/Shanghai"): string {
  const date = parseDateValue(iso);
  if (!date) return "";
  const formatter = getDateTimeFormatter(`input:en-CA:${timeZone}`, "en-CA", {
    timeZone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });
  const parts = formatter.formatToParts(date);
  const get = (type: string) => parts.find((p) => p.type === type)?.value ?? "00";
  return `${get("year")}-${get("month")}-${get("day")}T${get("hour")}:${get("minute")}`;
}

export function localInputToOffsetIso(localValue: string, offset = "+08:00"): string {
  if (!localValue) return "";
  if (/[zZ]|[+-]\d{2}:\d{2}$/.test(localValue)) return localValue;
  const normalized = localValue.length === 16 ? `${localValue}:00` : localValue;
  return `${normalized}${offset}`;
}

export function todayInZone(timeZone = "Asia/Shanghai"): string {
  const formatter = getDateTimeFormatter(`day:en-CA:${timeZone}`, "en-CA", {
    timeZone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  });
  return formatter.format(new Date());
}

export async function copyToClipboard(text: string): Promise<boolean> {
  const value = text.trim();
  if (!value) return false;
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(value);
      return true;
    }
    const textarea = document.createElement("textarea");
    textarea.value = value;
    textarea.style.position = "fixed";
    textarea.style.opacity = "0";
    document.body.appendChild(textarea);
    try {
      textarea.select();
      return document.execCommand("copy");
    } finally {
      textarea.remove();
    }
  } catch {
    return false;
  }
}
