<script setup>
import { computed, ref } from "vue";
import { showFailToast, showSuccessToast } from "vant";
import { cancelDietChange, confirmDietChange } from "../api/ai";

// 只渲染后端给的受限 DTO（记录 id、前后值、口径）。按钮是否可点由 status 决定，
// 不信任本地"我点过了"的记忆：刷新后 status 来自变更单本身。
const props = defineProps({
  preview: { type: Object, required: true },
});

const emit = defineEmits(["resolved"]);

const status = ref(props.preview.status || "PENDING");
const busy = ref("");

const isPending = computed(() => status.value === "PENDING");
const isDelete = computed(() => props.preview.action === "delete");
const items = computed(() => props.preview.items || []);

const statusText = computed(() => {
  if (status.value === "APPLIED") return "已写入";
  if (status.value === "CANCELLED") return "已取消";
  if (status.value === "EXPIRED") return "已过期";
  return "待确认";
});

const deltaText = computed(() => {
  const delta = props.preview.kcalDelta;
  if (delta === null || delta === undefined) return "";
  const sign = delta > 0 ? "+" : "";
  return `合计 ${sign}${Number(delta).toFixed(2)} kcal`;
});

const expireText = computed(() => {
  const raw = props.preview.expiresAt;
  if (!raw || !isPending.value) return "";
  // 只到分钟：秒级倒计时只会让用户紧张，也没有操作价值。
  const time = raw.replace("T", " ").slice(11, 16);
  return `请在 ${time} 前确认`;
});

function valueText(value, unit) {
  if (value === null || value === undefined) return "未记录";
  const text = typeof value === "number" && !Number.isInteger(value)
    ? value.toFixed(2)
    : String(value);
  return unit ? `${text} ${unit}` : text;
}

async function confirm() {
  if (!isPending.value || busy.value) return;
  busy.value = "confirm";
  try {
    const result = await confirmDietChange(props.preview.changeId);
    status.value = result?.status || "APPLIED";
    showSuccessToast(result?.message || "已写入");
    emit("resolved", { changeId: props.preview.changeId, status: status.value });
  } catch (error) {
    // 过期/已被改过会返回 409：按服务端状态显示，不留在"可确认"上误导用户。
    if (error?.status === 409) status.value = "EXPIRED";
    showFailToast(error?.message || "确认失败，请刷新后重试");
  } finally {
    busy.value = "";
  }
}

async function cancel() {
  if (!isPending.value || busy.value) return;
  busy.value = "cancel";
  try {
    await cancelDietChange(props.preview.changeId);
    status.value = "CANCELLED";
    emit("resolved", { changeId: props.preview.changeId, status: status.value });
  } catch (error) {
    showFailToast(error?.message || "取消失败，请稍后再试");
  } finally {
    busy.value = "";
  }
}
</script>

<template>
  <div class="change-card" :class="{ done: !isPending }">
    <p class="change-head">
      <span>{{ isDelete ? "待删除的记录" : "待修改的记录" }}</span>
      <span class="change-status" :class="status.toLowerCase()">{{ statusText }}</span>
      <span v-if="deltaText" class="change-delta">{{ deltaText }}</span>
    </p>

    <ul class="change-list">
      <li v-for="item in items" :key="item.recordId">
        <p class="change-line">
          <span class="change-food">{{ item.foodName }}</span>
          <span class="change-meta">{{ item.recordDate }} · {{ item.mealType }}</span>
        </p>
        <p v-for="field in item.fields" :key="field.key" class="change-field">
          {{ field.title }}：<span class="before">{{ valueText(field.before, field.unit) }}</span>
          <span class="arrow">→</span>
          <span class="after">{{ valueText(field.after, field.unit) }}</span>
        </p>
        <p v-if="isDelete" class="change-field">
          {{ valueText(item.quantityG, "g") }} · {{ valueText(item.kcal, "kcal") }}
        </p>
      </li>
    </ul>

    <p v-if="props.preview.assumptions && props.preview.assumptions.length" class="change-note">
      口径：{{ props.preview.assumptions.join("；") }}
    </p>
    <p v-for="warning in props.preview.warnings || []" :key="warning" class="change-warning">
      {{ warning }}
    </p>
    <p v-if="expireText" class="change-note">{{ expireText }}</p>

    <div v-if="isPending" class="change-actions">
      <button type="button" class="ghost" :disabled="!!busy" @click="cancel">取消</button>
      <button
        type="button"
        :class="isDelete ? 'danger' : 'primary'"
        :disabled="!!busy"
        @click="confirm"
      >
        {{ busy === "confirm" ? "处理中…" : isDelete ? "确认删除" : "确认修改" }}
      </button>
    </div>
  </div>
</template>

<style scoped>
.change-card {
  min-width: 0;
  margin-top: 10px;
  padding: 12px;
  border: 1px solid var(--line);
  border-radius: 14px;
  background: var(--brand-soft);
}
.change-card.done { opacity: 0.72; }
.change-head {
  margin: 0 0 8px;
  display: flex;
  gap: 8px;
  align-items: baseline;
  flex-wrap: wrap;
  font-size: 12px;
  font-weight: 700;
  color: var(--ink);
}
.change-status { font-size: 11px; font-weight: 600; color: var(--muted); }
.change-status.applied { color: #16a34a; }
.change-status.cancelled,
.change-status.expired { color: #b45309; }
.change-delta { font-size: 11px; font-weight: 600; color: var(--muted); }
.change-list { list-style: none; margin: 0; padding: 0; }
.change-list li {
  padding: 8px 10px;
  margin-bottom: 6px;
  border-radius: 10px;
  background: #fff;
}
.change-line { margin: 0 0 4px; display: flex; gap: 8px; align-items: baseline; }
/* 长菜名可以折行，日期餐次不能被挤成两行（"午/餐"断行比省略号更难读）。 */
.change-food {
  flex: 1 1 auto;
  min-width: 0;
  font-size: 12px;
  font-weight: 700;
  color: var(--ink);
  overflow-wrap: anywhere;
}
.change-meta { flex: 0 0 auto; font-size: 11px; color: var(--muted); white-space: nowrap; }
.change-field { margin: 2px 0; font-size: 12px; color: var(--ink); }
.change-field .before { color: var(--muted); text-decoration: line-through; }
.change-field .arrow { margin: 0 4px; color: var(--muted); }
.change-field .after { font-weight: 700; }
.change-note { margin: 6px 0 0; font-size: 11px; color: var(--muted); line-height: 1.6; }
.change-warning { margin: 6px 0 0; font-size: 11px; color: #b45309; }
.change-actions { display: flex; gap: 8px; margin-top: 10px; }
.change-actions button {
  flex: 1;
  padding: 8px 10px;
  border-radius: 10px;
  border: 1px solid var(--line);
  background: #fff;
  font-size: 12px;
  font-weight: 600;
  color: var(--ink);
}
.change-actions button.primary { background: var(--brand); border-color: var(--brand); color: #fff; }
.change-actions button.danger { background: #dc2626; border-color: #dc2626; color: #fff; }
.change-actions button:disabled { opacity: 0.6; }
</style>
