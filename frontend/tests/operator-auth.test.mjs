// Protocol tests; use real services and Axios URL resolution with browser doubles.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { stripTypeScriptTypes } from 'node:module';
import vm from 'node:vm';
import axios from 'axios';

async function loadClients() {
  let requestInterceptor;
  const sent = [];
  const storage = new Map();
  const timers = [];
  class Socket {
    static OPEN = 1;
    readyState = 1;
    send(data) { sent.push(JSON.parse(data)); }
    close() {}
    constructor(url) { this.url = url; Socket.last = this; }
  }
  const context = vm.createContext({
    URL, console, WebSocket: Socket,
    window: { location: { href: 'https://node.test/', origin: 'https://node.test',
      protocol: 'https:', host: 'node.test' },
    setTimeout: (callback) => { timers.push(callback); return timers.length; } },
    clearTimeout: () => {},
    sessionStorage: { getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value) },
  });
  const mocks = {
    axios: { default: { create: (config) => ({ getUri: axios.create(config).getUri, interceptors: {
      request: { use: fn => { requestInterceptor = fn; } }, response: { use() {} },
    } }) } },
    pinia: { defineStore: (_name, factory) => factory },
    vue: { ref: value => ({ value }), computed: fn => ({ get value() { return fn(); } }) },
    './nodeStore': { useNodeStore: () => ({}) },
    './metricsStore': { useMetricsStore: () => ({}) },
  };
  const api = new vm.SourceTextModule(stripTypeScriptTypes(
    await readFile(new URL('../src/services/api.ts', import.meta.url), 'utf8')), { context });
  async function link(name) {
    if (name === '@/services/api') return api;
    const exports = mocks[name];
    assert.ok(exports, `Unexpected dependency ${name}`);
    return new vm.SyntheticModule(Object.keys(exports), function () {
      for (const [key, value] of Object.entries(exports)) this.setExport(key, value);
    }, { context });
  }
  await api.link(link);
  await api.evaluate();
  const websocket = new vm.SourceTextModule(stripTypeScriptTypes(
    await readFile(new URL('../src/stores/websocketStore.ts', import.meta.url), 'utf8')), { context });
  await websocket.link(link);
  await websocket.evaluate();
  return { api: api.namespace, request: config => requestInterceptor(config), sent, Socket,
    store: websocket.namespace.useWebSocketStore(), timers };
}

test('HTTP credentials are restricted to same-origin operator endpoints', async () => {
  const { api, request } = await loadClients();
  api.setOperatorToken('runtime-test-token');
  for (const url of ['/api/v1/node/info', 'https://node.test/api/v1/node/control/pause']) {
    assert.equal(request({ url, headers: {} }).headers.Authorization, 'Bearer runtime-test-token');
  }
  for (const url of ['https://external.test/api/v1/node/info', '/health', '/inference', '/api/v1/nodes']) {
    assert.equal(request({ url, headers: {} }).headers.Authorization, undefined);
  }
  assert.equal(request({ url: '/api/v1/node/info', baseURL: 'https://external.test/', headers: {} })
    .headers.Authorization, undefined);
  assert.equal(request({ url: 'https://node.test/api/v1/node/info',
    baseURL: 'https://external.test/', allowAbsoluteUrls: false, headers: {} })
    .headers.Authorization, undefined);
});

test('WebSocket authenticates before subscribing and stops retrying after 1008', async () => {
  const { api, store, sent, Socket, timers } = await loadClients();
  api.setOperatorToken('runtime-test-token');
  await store.connect();
  const socket = Socket.last;
  assert.equal(socket.url, 'wss://node.test/ws/v1/node');
  socket.onopen();
  assert.equal(sent.length, 1);
  assert.deepEqual(sent[0], { type: 'auth', token: 'runtime-test-token' });
  assert.equal(store.connected.value, false);
  socket.onmessage({ data: '{"type":"authenticated"}' });
  assert.equal(store.connected.value, true);
  assert.equal(sent[1].type, 'subscribe');
  socket.onclose({ code: 1008 });
  assert.equal(store.connected.value, false);
  assert.equal(timers.length, 0);
});
