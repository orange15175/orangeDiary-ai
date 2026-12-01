<script setup>
import { computed } from "vue";

// 只渲染后端给出的受限 DTO：列、行、图表类型。不执行任何模型生成的代码或配置。
const props = defineProps({
  result: { type: Object, required: true },
});

// 图表最多画几行：类别超过这个数，横向条会拉成两三屏，还不如看表。
const CHART_MAX_ROWS = 12;

const columns = computed(() => props.result.columns || []);
const rows = computed(() => (props.result.rows || []).slice(0, 50));
const status = computed(() => props.result.status || "ok");
const chart = computed(() => (rows.value.length ? props.result.chart : null));

const statusText = computed(() => {
  if (status.value === "empty") return "没有符合条件的记录";
  const notes = [];
  if (status.value === "truncated") {
    notes.push(`结果较多，仅展示前 ${props.result.rowCount} 行`);
  } else if ((props.result.rowCount || 0) > rows.value.length) {
    // 历史恢复时行数可能被服务端裁剪过，这里如实说明，不让用户以为只有这几条。
    notes.push(`仅展示前 ${rows.value.length} 行`);
  }
  if (props.result.historyNote) notes.push(props.result.historyNote);
  return notes.join("；");
});

/** 大于 100 的数值不留小数（812 而不是 812.00），小数最多两位且去掉末尾 0。 */
function formatNumber(value) {
  if (!Number.isFinite(value)) return "—";
  if (Math.abs(value) >= 100) return String(Math.round(value));
  return String(Math.round(value * 100) / 100);
}

function withUnit(value, unit) {
  const text = formatNumber(value);
  if (!unit) return text;
  return unit === "%" ? `${text}%` : `${text} ${unit}`;
}

function cellText(value, column) {
  if (value === null || value === undefined) return "未记录";
  if (column.role === "number" && typeof value === "number") {
    const text = Number.isInteger(value) ? String(value) : Number(value).toFixed(2);
    return column.unit === "%" ? `${text}%` : text;
  }
  return String(value);
}

const primarySeries = computed(() => chart.value?.series?.[0] || null);

/** 横轴若是日期，只认到"月-日"，完整年份放 title 里。 */
function shortLabel(value, isDate) {
  const text = String(value ?? "");
  if (isDate && /^\d{4}-\d{2}-\d{2}/.test(text)) return text.slice(5, 10);
  return text;
}

const isDateAxis = computed(() => {
  const key = chart.value?.x;
  if (!key) return false;
  return columns.value.some((column) => column.key === key && column.role === "date");
});

/** 柱状：按行序（与表格一致）算百分比宽度，不做排序——排序会让图表和表格对不上号。 */
const bars = computed(() => {
  const spec = chart.value;
  const series = primarySeries.value;
  if (!spec || spec.type !== "bar" || !series) return [];
  const items = rows.value
    .slice(0, CHART_MAX_ROWS)
    .map((row) => ({
      label: shortLabel(row[spec.x], isDateAxis.value),
      fullLabel: String(row[spec.x] ?? ""),
      value: Number(row[series.key]),
    }))
    .filter((item) => Number.isFinite(item.value));
  const max = Math.max(...items.map((item) => item.value), 0);
  return items.map((item) => ({
    ...item,
    width: max > 0 ? Math.max((item.value / max) * 100, 1.5) : 0,
    text: withUnit(item.value, series.unit),
  }));
});

const barsHidden = computed(() => (chart.value?.type === "bar" ? Math.max(rows.value.length - CHART_MAX_ROWS, 0) : 0));

/** 折线：320×132 的坐标系，留出上方数值与下方日期标签的位置。 */
const line = computed(() => {
  const spec = chart.value;
  const series = primarySeries.value;
  if (!spec || spec.type !== "line" || !series) return null;
  const points = rows.value
    .map((row) => ({
      label: shortLabel(row[spec.x], true),
      fullLabel: String(row[spec.x] ?? ""),
      value: Number(row[series.key]),
    }))
    .filter((point) => Number.isFinite(point.value));
  if (points.length < 2) return null;

  const width = 320;
  const height = 132;
  const padX = 16;
  const top = 24;
  const bottom = 104;
  const max = Math.max(...points.map((point) => point.value));
  const min = Math.min(...points.map((point) => point.value));
  const span = max - min || 1;
  const step = (width - padX * 2) / (points.length - 1);
  const y = (value) => bottom - ((value - min) / span) * (bottom - top);

  const plotted = points.map((point, index) => ({
    ...point,
    x: padX + index * step,
    y: y(point.value),
  }));
  return {
    width,
    height,
    top,
    bottom,
    padX,
    points: plotted,
    polyline: plotted.map((point) => `${point.x},${point.y}`).join(" "),
    peak: plotted.reduce((best, point) => (point.value > best.value ? point : best), plotted[0]),
    series,
  };
});
</script>

<template>
  <div class="data-card">
    <p class="data-head">
      数据结果
      <span v-if="statusText" class="data-note">{{ statusText }}</span>
      <span v-else-if="rows.length > 1" class="data-note">共 {{ rows.length }} 项</span>
    </p>

    <div v-if="bars.length" class="bar-chart">
      <div v-for="(item, index) in bars" :key="index" class="bar-row">
        <span class="bar-label" :title="item.fullLabel">{{ item.label }}</span>
        <span class="bar-track">
          <span class="bar-fill" :style="{ width: `${item.width}%` }"></span>
        </span>
        <span class="bar-value">{{ item.text }}</span>
      </div>
      <p v-if="barsHidden" class="chart-note">图上只画前 {{ bars.length }} 项，完整数据见下表。</p>
    </div>

    <svg
      v-else-if="line"
      class="data-chart"
      :viewBox="`0 0 ${line.width} ${line.height}`"
      role="img"
      :aria-label="`${line.series.name || '数据'}趋势图`"
    >
      <line
        :x1="line.padX"
        :y1="line.bottom"
        :x2="line.width - line.padX"
        :y2="line.bottom"
        stroke="var(--line)"
        stroke-width="1"
      />
      <polyline :points="line.polyline" fill="none" stroke="var(--brand)" stroke-width="2" stroke-linejoin="round" />
      <g v-for="(point, index) in line.points" :key="index">
        <circle :cx="point.x" :cy="point.y" r="3" fill="#fff" stroke="var(--brand)" stroke-width="2" />
      </g>
      <text
        :x="line.peak.x"
        :y="line.peak.y - 10"
        text-anchor="middle"
        class="chart-label"
      >
        {{ withUnit(line.peak.value, line.series.unit) }}
      </text>
      <text
        :x="line.padX"
        :y="line.height - 8"
        text-anchor="start"
        class="chart-tick"
      >
        {{ line.points[0].label }}
      </text>
      <text
        :x="line.width - line.padX"
        :y="line.height - 8"
        text-anchor="end"
        class="chart-tick"
      >
        {{ line.points[line.points.length - 1].label }}
      </text>
    </svg>

    <div v-if="rows.length" class="data-table-wrap">
      <table>
        <thead>
          <tr>
            <th
              v-for="column in columns"
              :key="column.key"
              :class="{ numeric: column.role === 'number' }"
            >
              {{ column.title }}<span v-if="column.unit" class="unit">（{{ column.unit }}）</span>
            </th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(row, index) in rows" :key="index">
            <td
              v-for="column in columns"
              :key="column.key"
              :class="{ muted: row[column.key] === null, numeric: column.role === 'number' }"
            >
              {{ cellText(row[column.key], column) }}
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <p v-else class="data-empty">这段时间没有符合条件的记录。</p>

    <p v-if="props.result.assumptions && props.result.assumptions.length" class="data-assumptions">
      口径：{{ props.result.assumptions.join("；") }}
    </p>
  </div>
</template>

<style scoped>
.data-card {
  margin-top: 10px;
  padding: 12px;
  border: 1px solid var(--line);
  border-radius: 14px;
  background: var(--brand-soft);
}
.data-head {
  margin: 0 0 10px;
  font-size: 12px;
  font-weight: 700;
  color: var(--ink);
  display: flex;
  gap: 8px;
  align-items: baseline;
  flex-wrap: wrap;
}
.data-note { font-weight: 500; color: var(--muted); font-size: 11px; }
.bar-chart { display: flex; flex-direction: column; gap: 6px; margin-bottom: 10px; }
.bar-row { display: flex; align-items: center; gap: 8px; }
.bar-label {
  flex: 0 0 84px;
  font-size: 12px;
  color: var(--ink);
  text-align: right;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.bar-track { flex: 1 1 auto; height: 10px; border-radius: 5px; background: rgba(0, 0, 0, 0.06); overflow: hidden; }
.bar-fill { display: block; height: 100%; border-radius: 5px; background: var(--brand); }
.bar-value {
  flex: 0 0 auto;
  min-width: 58px;
  font-size: 12px;
  color: var(--muted);
  text-align: right;
  font-variant-numeric: tabular-nums;
}
.chart-note { margin: 2px 0 0; font-size: 11px; color: var(--muted); }
.data-chart { width: 100%; height: auto; display: block; margin-bottom: 10px; }
.chart-label { font-size: 11px; fill: var(--ink); font-variant-numeric: tabular-nums; }
.chart-tick { font-size: 10px; fill: var(--muted); }
.data-table-wrap { max-height: 260px; overflow: auto; border-radius: 10px; background: #fff; -webkit-overflow-scrolling: touch; }
table { width: 100%; border-collapse: collapse; font-size: 12px; }
th, td { padding: 7px 10px; text-align: left; white-space: nowrap; }
/* 手机上一屏放不下 4 列，横向滑动时把首列（日期）钉住，
   否则滑到右边就不知道这一行是哪天的。 */
th:first-child, td:first-child {
  position: sticky;
  left: 0;
  z-index: 1;
  box-shadow: 1px 0 0 var(--line);
}
th {
  position: sticky;
  top: 0;
  z-index: 2;
  background: var(--brand-soft);
  color: var(--muted);
  font-weight: 700;
  border-bottom: 1px solid var(--line);
}
th:first-child { z-index: 3; }
th.numeric, td.numeric { text-align: right; font-variant-numeric: tabular-nums; }
td { color: var(--ink); border-bottom: 1px solid rgba(0, 0, 0, 0.04); background: #fff; }
td.muted { color: var(--muted); }
.unit { font-weight: 500; }
.data-empty { margin: 4px 0; font-size: 12px; color: var(--muted); }
.data-assumptions { margin: 8px 0 0; font-size: 11px; color: var(--muted); line-height: 1.6; }
</style>
