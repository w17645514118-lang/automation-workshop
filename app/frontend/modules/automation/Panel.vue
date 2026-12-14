<script setup lang="ts">
import { ref, onMounted, onUnmounted } from "vue";

function frameSource() {
  const run = location.hash.match(/^#module\/automation\/([a-f0-9]{32})$/);
  return "/automation/" + (run ? "#run/" + run[1] : "");
}

const source = ref(frameSource());
function syncRoute() {
  source.value = frameSource();
}
onMounted(() => window.addEventListener("hashchange", syncRoute));
onUnmounted(() => window.removeEventListener("hashchange", syncRoute));
</script>

<template>
  <iframe title="自动化工坊" :src="source" class="automation-panel" />
</template>

<style scoped>
.automation-panel {
  display: block;
  width: 100%;
  height: 100%;
  min-height: 70vh;
  border: 0;
}
</style>
