<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue';
import api, { getOperatorToken, setOperatorToken } from '@/services/api';
import { useSettingsStore } from '@/stores/settingsStore';
import { useWebSocketStore } from '@/stores/websocketStore';
import AppHeader from '@/components/common/AppHeader.vue';
import AppSidebar from '@/components/common/AppSidebar.vue';

const settingsStore = useSettingsStore();
const wsStore = useWebSocketStore();
const operatorToken = ref('');
const authenticated = ref(false);
const authError = ref('');

async function authenticate() {
  setOperatorToken(operatorToken.value);
  try {
    await api.get('/api/v1/node/info');
    authenticated.value = true;
    operatorToken.value = '';
    await wsStore.connect();
  } catch {
    setOperatorToken('');
    authError.value = 'Authentication failed. Check NODE_ADMIN_TOKEN and node availability.';
  }
}

onMounted(async () => {
  // Load settings
  settingsStore.loadSettings();

  // Apply dark mode
  if (settingsStore.darkMode) {
    document.documentElement.classList.add('dark');
  }

  operatorToken.value = getOperatorToken();
  if (operatorToken.value) await authenticate();
});

onUnmounted(() => {
  wsStore.disconnect();
});
</script>

<template>
  <div class="min-h-screen bg-gray-50 dark:bg-gray-900">
    <form v-if="!authenticated" class="p-6" @submit.prevent="authenticate">
      <label for="operator-token">Node operator token</label>
      <input
        id="operator-token" v-model="operatorToken" type="password"
        autocomplete="off" required class="border p-2 mx-2 text-black"
      />
      <button type="submit">Connect</button>
      <p role="alert">{{ authError }}</p>
    </form>
    <template v-else>
      <AppHeader />
      <div class="flex">
        <AppSidebar />
        <main class="flex-1 p-6 ml-64">
          <router-view />
        </main>
      </div>
    </template>
  </div>
</template>
