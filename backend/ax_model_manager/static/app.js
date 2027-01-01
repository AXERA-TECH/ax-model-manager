'use strict';

const $ = (id) => document.getElementById(id);
let timer = null;
let currentLogJob = null;
let logTimer = null;
let logLoading = false;
let controlEnabled = false;
let modelRows = [];
let launchModel = null;
let launchMode = 'start';
let launchManifest = null;
let launchMtpSupported = true;
let launchDflashSupported = false;
let launchPleCmmSupported = false;
let launchSupportedParallels = [1];
let launchMaxParallel = 1;
let currentDemoUrl = '';
let currentConfig = {};
let selectedApiModel = null;
let confirmResolve = null;
let launchPreviewCommand = '';
let lastRegistryModels = [];
let lastRegistryInfo = { configured: false };
let lastRegistryDownloads = [];
const CONTEXT_OPTIONS = [4096, 8192, 16384, 32768, 65536, 131072, 262144];


function applyTheme(theme) {
  const selected = theme === 'dark' ? 'dark' : 'light';
  document.documentElement.dataset.theme = selected;
  localStorage.setItem('axmm.theme', selected);
  $('theme-toggle').textContent = selected === 'light' ? '🌙' : '☀️';
  $('theme-toggle').title = selected === 'light' ? '切换到深色主题' : '切换到浅色主题';
}

function showAlert(message) {
  const alert = $('alert');
  alert.textContent = message;
  alert.classList.remove('hidden');
}

function clearAlert() {
  $('alert').classList.add('hidden');
}

function confirmDialog(message, { title = '确认操作', okText = '确定', cancelText = '取消', danger = false } = {}) {
  return new Promise(resolve => {
    const dialog = $('confirm-dialog');
    $('confirm-title').textContent = title;
    $('confirm-message').textContent = message;
    const icon = $('confirm-icon');
    icon.className = `confirm-icon${danger ? ' danger' : ''}`;
    icon.textContent = danger ? '!' : '?';
    const ok = $('confirm-ok');
    ok.textContent = okText;
    ok.className = `btn ${danger ? 'danger' : 'primary'}`;
    $('confirm-cancel').textContent = cancelText;
    confirmResolve = resolve;
    dialog.showModal();
  });
}

function closeConfirm(value) {
  const dialog = $('confirm-dialog');
  const resolve = confirmResolve;
  confirmResolve = null;
  if (dialog.open) dialog.close();
  if (resolve) resolve(value);
}

async function api(path, options = {}) {
  let response;
  try {
    response = await fetch(path, {
      ...options,
      headers: {
        ...(options.body ? { 'Content-Type': 'application/json' } : {}),
        ...(options.headers || {}),
      },
    });
  } catch (error) {
    if (error instanceof TypeError) {
      throw new Error('无法连接到 Manager 服务，请确认服务已启动或稍后重试');
    }
    throw error;
  }
  let payload = {};
  try { payload = await response.json(); } catch (_) {}
  if (!response.ok) {
    if (response.status === 403) {
      throw new Error('没有权限执行该操作，请确认 Manager 已启用控制模式');
    }
    const detail = payload?.detail;
    const message = typeof detail === 'string' ? detail : JSON.stringify(detail ?? payload);
    throw new Error(message || `HTTP ${response.status}`);
  }
  return payload;
}

function stateClass(state) {
  if (['running', 'ready'].includes(state)) return 'running';
  if (['starting', 'loading', 'stopping'].includes(state)) return 'loading';
  if (['failed', 'invalid'].includes(state)) return 'failed';
  return '';
}

function stateLabel(state) {
  const labels = {
    running: '运行中', ready: '就绪', stopped: '已停止', stopping: '停止中',
    starting: '启动中', loading: '加载中', failed: '失败', invalid: '无效',
    discovered: '已发现', queued: '排队中', succeeded: '成功', cancelled: '已取消',
  };
  return labels[state] || state || '—';
}

function actionLabel(action) {
  const labels = { start: '启动', stop: '停止', restart: '重启', switch: '切换' };
  return labels[action] || action || '—';
}

function formatSize(bytes) {
  if (!Number.isFinite(bytes)) return '—';
  if (bytes >= 1e9) return `${(bytes / 1e9).toFixed(1)} GB`;
  if (bytes >= 1e6) return `${(bytes / 1e6).toFixed(1)} MB`;
  return `${Math.round(bytes / 1e3)} KB`;
}

function formatKb(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return '—';
  // tempmon and /proc report KiB; dividing twice yields GiB, not GB.
  return `${(number / 1024 / 1024).toFixed(1)} GiB`;
}

function formatNumber(value, digits = 1) {
  const number = Number(value);
  return Number.isFinite(number) ? number.toFixed(digits) : '—';
}

function formatTime(value) {
  if (!value) return '—';
  return new Date(value * 1000).toLocaleString('zh-CN', { hour12: false });
}

function errorText(detail) {
  if (!detail) return '';
  if (typeof detail === 'string') return detail;
  if (detail.message) return detail.message;
  return JSON.stringify(detail);
}

function publicRuntimeOrigin(port) {
  const protocol = location.protocol === 'https:' ? 'https:' : 'http:';
  return `${protocol}//${location.hostname}:${port}`;
}

function specModeLabel(active) {
  if (!active) return '';
  if (active.spec_type === 'draft-dflash') return 'DFlash2';
  if (active.spec_type === 'draft-mtp' || active.mtp) return 'MTP';
  return '';
}

function liteWebUiUrl(activeModel) {
  const active = activeModel?.active_job;
  if (!active?.port) return '';

  const url = new URL(`${location.protocol}//${location.hostname}:18100/`);
  url.searchParams.set('api', publicRuntimeOrigin(active.port));
  const modelId = active.runtime_models?.[0] || activeModel.id;
  if (modelId) url.searchParams.set('model', modelId);
  if (activeModel.name) url.searchParams.set('modelName', activeModel.name);
  const context = Number(active.context);
  if (Number.isFinite(context) && context > 0) url.searchParams.set('ctx', String(context));
  if (active.mtp !== undefined && active.mtp !== null) {
    url.searchParams.set('mtp', active.mtp ? '1' : '0');
  }
  if (active.spec_type) {
    url.searchParams.set('spec', active.spec_type);
  }
  // LiteWebUI is on a different origin than the Manager; use the read-only
  // CORS-enabled snapshot so the chat status strip can display live data.
  const managerPort = Number(location.port) || 18090;
  url.searchParams.set('metrics', `${publicRuntimeOrigin(managerPort)}/api/v1/resources/public`);
  return url.toString();
}

function concurrentBenchUrl(activeModel) {
  const active = activeModel?.active_job;
  if (!active?.port) return '';
  const liteUrl = `${location.protocol}//${location.hostname}:18100/`;
  const runtimeEndpoint = publicRuntimeOrigin(active.port);
  const modelId = active.runtime_models?.[0] || activeModel.id || '';
  const np = Number(active.parallel) || 1;
  const managerPort = Number(location.port) || 18090;
  const managerOrigin = publicRuntimeOrigin(managerPort);
  return `${liteUrl}?endpoint=${encodeURIComponent(runtimeEndpoint)}&model=${encodeURIComponent(modelId)}&mode=concurrent&parallel=${encodeURIComponent(String(np))}&relay=${encodeURIComponent(managerOrigin + '/api/v1/concurrent-stream')}&metrics=${encodeURIComponent(managerOrigin + '/api/v1/resources/public')}`;
}

async function copyText(text, button) {
  try {
    await navigator.clipboard.writeText(text);
    const original = button.textContent;
    button.textContent = '已复制';
    setTimeout(() => { button.textContent = original; }, 1200);
  } catch (_) {
    const area = document.createElement('textarea');
    area.value = text;
    area.style.position = 'fixed';
    area.style.opacity = '0';
    document.body.append(area);
    area.select();
    document.execCommand('copy');
    area.remove();
    const original = button.textContent;
    button.textContent = '已复制';
    setTimeout(() => { button.textContent = original; }, 1200);
  }
}

function copyButton(text, label = 'Copy') {
  const button = document.createElement('button');
  button.className = 'small';
  button.textContent = label;
  button.onclick = () => copyText(text, button);
  return button;
}

function apiBox(title, node, actions = []) {
  const box = document.createElement('div');
  box.className = 'api-box';
  const caption = document.createElement('span');
  caption.className = 'api-caption';
  caption.textContent = title;
  box.append(caption, node);
  if (actions.length) {
    const row = document.createElement('div');
    row.className = 'api-actions';
    row.append(...actions);
    box.append(row);
  }
  return box;
}

function renderActiveApi(models) {
  const container = $('active-api');
  const statePill = $('api-state');
  container.replaceChildren();

  const activeModels = models.filter(model => model.active_job?.port && !model.stopping);
  if (!activeModels.length) {
    selectedApiModel = null;
    statePill.className = 'pill';
    statePill.textContent = '没有运行中的模型';
    const message = document.createElement('p');
    message.className = 'message';
    message.style.margin = '0';
    message.textContent = '启动模型后显示 API 地址、模型 ID 和请求示例。';
    container.append(message);
    return;
  }

  if (!activeModels.some(model => model.id === selectedApiModel)) {
    selectedApiModel = activeModels[0].id;
  }
  const selected = activeModels.find(model => model.id === selectedApiModel) || activeModels[0];
  const active = selected.active_job;
  const state = active.state || 'unknown';

  statePill.className = `pill ${stateClass(state)}`;
  const specLabel = specModeLabel(active);
  const specSuffix = specLabel ? ` · ${specLabel}` : '';
  const npSuffix = Number(active.parallel) > 1 ? ` · NP=${active.parallel}` : '';
  statePill.textContent = activeModels.length === 1
    ? `${selected.name} · ${stateLabel(state)}${specSuffix}${npSuffix}`
    : `${activeModels.length} 个运行时`;

  const tabs = document.createElement('div');
  tabs.className = 'runtime-tabs';
  if (activeModels.length > 1) {
    for (const model of activeModels) {
      const tab = document.createElement('button');
      tab.type = 'button';
      tab.className = `runtime-tab${model.id === selected.id ? ' active' : ''}`;
      const dot = document.createElement('span');
      dot.className = 'dot';
      const label = document.createElement('span');
      label.textContent = model.name;
      const port = document.createElement('span');
      port.className = 'port';
      port.textContent = `:${model.active_job.port}`;
      tab.append(dot, label, port);
      tab.onclick = () => {
        selectedApiModel = model.id;
        renderActiveApi(modelRows);
      };
      tabs.append(tab);
    }
  }

  const base = `${publicRuntimeOrigin(active.port)}/v1`;
  const modelId = active.runtime_models?.[0] || selected.id;
  const isImageGen = (selected.capabilities || []).includes('image_gen');

  const baseUrlNode = document.createElement('div');
  const baseLink = document.createElement('a');
  baseLink.href = base;
  baseLink.target = '_blank';
  baseLink.rel = 'noopener';
  baseLink.textContent = base;
  baseUrlNode.append(baseLink);

  const modelNode = document.createElement('code');
  modelNode.textContent = modelId;
  modelNode.title = active.runtime_models?.length
    ? active.runtime_models.join('\n')
    : '运行时就绪后会刷新实际模型 ID';

  const curl = isImageGen
    ? [
        `curl ${base}/images/generations \\`,
        `  -H 'Content-Type: application/json' \\`,
        `  --data-binary '{"model":"${modelId}","prompt":"a lighthouse","size":"1024x1024","response_format":"url"}'`,
      ].join('\n')
    : [
        `curl ${base}/chat/completions \\`,
        `  -H 'Content-Type: application/json' \\`,
        `  --data-binary '{"model":"${modelId}","messages":[{"role":"user","content":"Hello"}]}'`,
      ].join('\n');
  const requestNode = document.createElement('pre');
  requestNode.textContent = curl;

  const configNode = document.createElement('div');
  configNode.className = 'message';
  configNode.style.margin = '0';
  const activeNp = Number(active.parallel) || 1;
  configNode.textContent = `投机解码 ${specLabel || '关闭'} · 并发 NP=${activeNp} · profile ${active.profile || 'default'}`;

  const actions = [
    copyButton(base, '复制 Base URL'),
    isImageGen ? copyButton(base, '复制 API 地址') : copyButton(`${base}/chat/completions`, '复制 Chat URL'),
  ];
  if (isImageGen) {
    const web = document.createElement('a');
    web.className = 'button-link';
    web.href = `${publicRuntimeOrigin(active.port)}/`;
    web.target = '_blank';
    web.rel = 'noopener';
    web.textContent = '打开生图网页';
    actions.push(web);
  } else {
    const lite = document.createElement('a');
    lite.className = 'button-link';
    lite.href = liteWebUiUrl(selected);
    lite.target = '_blank';
    lite.rel = 'noopener';
    lite.textContent = 'LiteWebUI';
    const bench = document.createElement('a');
    bench.className = 'button-link';
    bench.href = concurrentBenchUrl(selected);
    bench.target = '_blank';
    bench.rel = 'noopener';
    bench.textContent = '多用户并发测速';
    actions.push(lite, bench);
  }

  const grid = document.createElement('div');
  grid.className = 'api-grid';
  grid.append(
    apiBox('推理配置', configNode),
    apiBox(`Base URL · ${selected.name}`, baseUrlNode, actions),
    apiBox(`模型 ID · ${selected.name}`, modelNode, [copyButton(modelId, '复制模型 ID')]),
    apiBox(isImageGen ? `生图请求 · ${selected.name}` : `Chat 请求 · ${selected.name}`, requestNode, [copyButton(curl, '复制 curl')]),
  );
  container.append(tabs, grid);
}
async function loadLiteWebUiStatus() {
  const el = $('lite-webui-version');
  if (!el) return;
  try {
    const status = await api('/api/v1/litewebui');
    if (!status.installed) {
      el.textContent = `LiteWebUI 未部署（${status.detail}）。部署到 :18100 后点「刷新」。`;
      el.className = 'message demo-message error';
      return;
    }
    const features = status.features || {};
    const missing = Object.keys(features).filter(key => !features[key]);
    if (missing.length) {
      el.textContent = `LiteWebUI 版本偏旧（${status.bundle || '未知'}）：缺少 ${missing.join('、')}，建议重新部署最新版。`;
      el.className = 'message demo-message error';
      return;
    }
    const labels = [
      features.context_detect ? '上下文自动探测' : '',
      features.copy_fallback ? 'Copy 兼容 HTTP' : '',
    ].filter(Boolean).join(' · ');
    el.textContent = `LiteWebUI ${status.bundle || ''} · ${labels}`;
    el.className = 'message demo-message';
  } catch (error) {
    el.textContent = `LiteWebUI 状态未知：${error.message}`;
    el.className = 'message demo-message';
  }
}

function renderLiteWebUi(models) {
  const frame = $('lite-webui-frame');
  const statePill = $('lite-webui-state');
  const openLink = $('lite-webui-open');
  const concurrentLink = $('lite-webui-concurrent');
  const reloadButton = $('lite-webui-reload');
  const activeModels = models.filter(model => model.active_job?.port && !model.stopping);
  const desiredUrl = liteWebUiUrl(activeModels[0]);

  if (!desiredUrl) {
    currentDemoUrl = '';
    frame.classList.add('hidden');
    frame.removeAttribute('src');
    openLink.classList.add('hidden');
    if (concurrentLink) concurrentLink.classList.add('hidden');
    reloadButton.disabled = true;
    statePill.className = 'pill';
    statePill.textContent = '没有运行中的模型';
    return;
  }

  const activeModel = activeModels[0];
  const active = activeModel.active_job;
  const state = active.state || 'unknown';
  statePill.className = `pill ${stateClass(state)}`;
  const specLabel = specModeLabel(active);
  const specSuffix = specLabel ? ` · ${specLabel}` : '';
  const npSuffix = Number(active.parallel) > 1 ? ` · NP=${active.parallel}` : '';
  statePill.textContent = activeModels.length === 1
    ? `${activeModel.name} · ${stateLabel(state)}${specSuffix}${npSuffix}`
    : `${activeModels.length} 个运行时 · 首个 ${activeModel.name}`;

  openLink.classList.remove('hidden');
  openLink.href = desiredUrl;
  if (concurrentLink) {
    const isImageGen = (activeModel.capabilities || []).includes('image_gen');
    const benchHref = isImageGen ? '' : concurrentBenchUrl(activeModel);
    concurrentLink.classList.toggle('hidden', !benchHref);
    if (benchHref) concurrentLink.href = benchHref;
  }
  reloadButton.disabled = false;
  frame.classList.remove('hidden');
  if (currentDemoUrl !== desiredUrl) {
    currentDemoUrl = desiredUrl;
    frame.src = desiredUrl;
  }
}

// Board agents report the silicon name (e.g. AX8860P_CHIP); the product is
// marketed as A256S, so show the marketing name while the raw value stays in
// the API for tooling that depends on it.
function displayChipType(value) {
  const text = String(value || '');
  return /ax8860/i.test(text) ? 'A256S' : text;
}

function deviceCard(title, value, details = [], chips = [], className = '') {
  const card = document.createElement('article');
  card.className = `device-card ${className}`.trim();
  const heading = document.createElement('h3');
  heading.textContent = title;
  const output = document.createElement('div');
  output.className = 'device-value';
  output.textContent = value;
  card.append(heading, output);

  for (const detail of details.filter(Boolean)) {
    const element = document.createElement('div');
    element.className = 'device-detail';
    element.textContent = detail;
    card.append(element);
  }

  if (chips.length) {
    const container = document.createElement('div');
    container.className = 'device-chips';
    for (const [label, title] of chips.filter(Boolean)) {
      const pill = document.createElement('span');
      pill.className = 'pill';
      pill.textContent = label;
      if (title) pill.title = title;
      container.append(pill);
    }
    card.append(container);
  }
  return card;
}

function summaryPill(label, title = '') {
  const pill = document.createElement('span');
  pill.className = 'pill';
  pill.textContent = label;
  if (title) pill.title = title;
  return pill;
}

function setRing(key, percent, value, label) {
  const circle = $(`ring-${key}`);
  if (!circle) return;
  const circumference = 2 * Math.PI * 46;
  const bounded = Math.min(100, Math.max(0, Number(percent) || 0));
  circle.style.strokeDasharray = `${circumference}`;
  circle.style.strokeDashoffset = `${circumference * (1 - bounded / 100)}`;
  const valueNode = $(`ring-${key}-value`);
  if (valueNode) valueNode.textContent = value;
  const labelNode = $(`ring-${key}-label`);
  if (labelNode) labelNode.textContent = label;
}

function renderDeviceResources(resources = {}) {
  const status = $('device-status');
  const identity = $('device-identity');
  const grid = $('device-grid');
  identity.replaceChildren();
  grid.replaceChildren();

  if (!resources.available) {
    status.className = 'pill failed';
    status.textContent = '设备离线';
    $('device-name').textContent = 'A256S 开发板';
    $('device-sub').textContent = `${location.hostname} · 设备信息不可用`;
    setRing('cpu', 0, '—', 'CPU 使用率');
    setRing('npu-util', 0, '—', 'NPU 使用率');
    setRing('os', 0, '—', 'OS 内存');
    setRing('cmm', 0, '—', 'CMM 内存');
    setRing('ddr', 0, '—', 'DDR 带宽');
    setRing('npu', 0, '—', 'SoC 温度');
    identity.append(summaryPill('设备指标不可用'));
    const message = document.createElement('p');
    message.className = 'message';
    message.style.margin = '0';
    message.textContent = '请检查板子 8080 端口上的 tempmon。';
    grid.append(message);
    return;
  }

  status.className = 'pill running';
  status.textContent = '设备在线';
  const agent = resources.agent || {};
  const load = resources.load || {};
  const cpu = resources.cpu || {};
  const cmm = resources.cmm || {};
  const memory = resources.os_memory || {};
  const npu = resources.npu || {};
  const net = resources.net || {};
  const llama = resources.llama || {};
  const usedMemory = Number(memory.total_kb || 0) - Number(memory.avail_kb || 0);
  const maxTemp = Number(resources.npu_max_temp_c);
  const cmmUsed = Number(cmm.used_kb || 0);
  const cmmTotal = Number(cmm.total_kb || 0);
  const osTotal = Number(memory.total_kb || 0);
  const cpuPercent = Number(cpu.percent);
  const npuUtil = Number(npu.util_avg);
  const ddr = resources.ddr || {};
  const ddrBw = Number(ddr.used_bw_gbps);
  setRing('cpu', Number.isFinite(cpuPercent) ? cpuPercent : 0, Number.isFinite(cpuPercent) ? `${cpuPercent.toFixed(0)}%` : '—', 'CPU 使用率');
  setRing('npu-util', Number.isFinite(npuUtil) ? npuUtil : 0, Number.isFinite(npuUtil) ? `${npuUtil.toFixed(0)}%` : '—', 'NPU 使用率');
  setRing('os', osTotal ? usedMemory / osTotal * 100 : 0, osTotal ? (usedMemory / 1024 / 1024).toFixed(1) : '—', osTotal ? `OS / ${(osTotal / 1024 / 1024).toFixed(0)} GiB` : 'OS 内存');
  setRing('cmm', cmmTotal ? cmmUsed / cmmTotal * 100 : 0, cmmTotal ? (cmmUsed / 1024 / 1024).toFixed(1) : '—', cmmTotal ? `CMM / ${(cmmTotal / 1024 / 1024).toFixed(0)} GiB` : 'CMM 内存');
  setRing('ddr', Number.isFinite(ddrBw) ? ddrBw / 20 * 100 : 0, Number.isFinite(ddrBw) ? ddrBw.toFixed(2) : '—', 'DDR GB/s');
  setRing('npu', Number.isFinite(maxTemp) ? maxTemp / 85 * 100 : 0, Number.isFinite(maxTemp) ? `${maxTemp.toFixed(0)}°` : '—', 'SoC 温度');
  $('device-name').textContent = 'A256S 开发板';
  $('device-sub').textContent = `${location.hostname} · ${agent.bsp_version || 'BSP —'} · agent ${agent.version || '—'}`;

  // Only the most decision-relevant metrics are always visible. Detailed
  // identity, per-zone temperatures, clocks, and filesystem usage stay folded.
  identity.append(
    summaryPill(
      `CPU ${formatNumber(cpu.percent)}% / 负载 ${formatNumber(load['1'])}`,
      `5 分钟负载 ${formatNumber(load['5'])} · 15 分钟负载 ${formatNumber(load['15'])}`,
    ),
    summaryPill(
      Number.isFinite(npuUtil) ? `NPU 使用率 ${formatNumber(npuUtil)}%` : 'NPU 使用率 —',
      npu.tdp_freq_mhz ? `TDP ${npu.tdp_freq_mhz} MHz` : '',
    ),
    summaryPill(
      memory.total_kb ? `OS ${formatKb(usedMemory)} / ${formatKb(memory.total_kb)}` : 'OS —',
      memory.avail_kb ? `可用 ${formatKb(memory.avail_kb)}` : '',
    ),
    summaryPill(
      cmm.total_kb ? `CMM ${formatKb(cmm.used_kb)} / ${formatKb(cmm.total_kb)}` : 'CMM —',
      cmm.total_kb ? `可用 ${formatKb(Number(cmm.total_kb) - Number(cmm.used_kb || 0))}` : '',
    ),
    summaryPill(
      Number.isFinite(ddrBw) ? `DDR ${formatNumber(ddrBw, 2)} GB/s` : 'DDR —',
      'All DDR USED BW',
    ),
    summaryPill(
      Number.isFinite(maxTemp) ? `SoC ${formatNumber(maxTemp)}°C` : 'SoC —',
      (resources.thermal_zones || [])
        .map(zone => `${zone.type || zone.name}: ${formatNumber(zone.c)}°C`)
        .join('\n'),
    ),
    summaryPill(
      net.rx_mbps == null && net.tx_mbps == null ? 'NET —' : `NET ↓${formatNumber(net.rx_mbps)}/↑${formatNumber(net.tx_mbps)}`,
      [
        net.rx_bytes != null ? `接收总量 ${formatSize(Number(net.rx_bytes) * 1024)}` : '',
        net.tx_bytes != null ? `发送总量 ${formatSize(Number(net.tx_bytes) * 1024)}` : '',
      ].filter(Boolean).join('\n'),
    ),
    summaryPill(
      `LLAMA ${llama.process_count ?? 0}`,
      [
        llama.rss_kb != null ? `RSS ${formatKb(llama.rss_kb)}` : '',
        llama.listening_ports?.length ? `端口 ${llama.listening_ports.join(', ')}` : '',
        ...(llama.processes || []).map(process => `PID ${process.pid} · RSS ${formatKb(process.rss_kb)}`),
      ].filter(Boolean).join('\n'),
    ),
  );

  const temperatureClass = maxTemp >= 70 ? ' hot' : maxTemp >= 55 ? ' warn' : '';
  grid.append(
    deviceCard(
      '设备标识',
      displayChipType(agent.chip_type) || '—',
      [
        agent.version ? `Agent ${agent.version}` : '',
        agent.bsp_version || '',
        resources.sampled_at ? `采样 ${new Date(resources.sampled_at * 1000).toLocaleTimeString()}` : '',
      ],
    ),
    deviceCard(
      'DDR 带宽',
      Number.isFinite(ddrBw) ? `${formatNumber(ddrBw, 2)} GB/s` : '—',
      ['All DDR USED BW'],
    ),
    deviceCard(
      'CPU',
      `${cpu.cores || 0} 核`,
      [
        `负载 ${formatNumber(load['1'])} / ${formatNumber(load['5'])} / ${formatNumber(load['15'])}`,
        cpu.frequency_min_mhz === cpu.frequency_max_mhz
          ? `${formatNumber(cpu.frequency_min_mhz / 1000, 2)} GHz`
          : `${formatNumber(cpu.frequency_min_mhz / 1000, 2)}–${formatNumber(cpu.frequency_max_mhz / 1000, 2)} GHz`,
      ],
    ),
    deviceCard(
      'SoC 温度区域',
      Number.isFinite(maxTemp) ? `${formatNumber(maxTemp)} °C` : '—',
      [Number.isFinite(maxTemp) ? (maxTemp >= 70 ? 'high' : maxTemp >= 55 ? 'warm' : 'normal') : ''],
      (resources.thermal_zones || []).map(zone => [
        `${zone.type || zone.name || '区域'} ${formatNumber(zone.c)}°C`,
        `${zone.name || ''} ${zone.type || ''}`.trim(),
      ]),
      temperatureClass,
    ),
    deviceCard(
      'NPU 时钟',
      npu.tdp_freq_mhz ? `${npu.tdp_freq_mhz} MHz TDP` : '—',
      [Number.isFinite(npuUtil) ? `使用率 ${formatNumber(npuUtil)}%` : ''],
      (npu.clock_mhz || []).map(value => [`${formatNumber(value, 0)} MHz`]),
    ),
  );

  const diskCard = document.createElement('article');
  diskCard.className = 'device-card';
  const diskTitle = document.createElement('h3');
  diskTitle.textContent = 'Disks';
  const diskValue = document.createElement('div');
  diskValue.className = 'device-value';
  diskValue.textContent = `${resources.disks?.length || 0} 个文件系统`;
  const bars = document.createElement('div');
  bars.className = 'device-bars';
  for (const disk of resources.disks || []) {
    const row = document.createElement('div');
    row.className = 'device-bar-row';
    const label = document.createElement('span');
    const name = document.createElement('span');
    name.textContent = disk.mount || disk.fs || 'disk';
    const usage = document.createElement('b');
    const percent = disk.total_kb ? Number(disk.used_kb || 0) / Number(disk.total_kb) * 100 : 0;
    usage.textContent = `${percent.toFixed(1)}% · 可用 ${formatKb(disk.avail_kb)}`;
    label.append(name, usage);
    const bar = document.createElement('div');
    bar.className = 'bar';
    const fill = document.createElement('div');
    fill.className = 'fill';
    fill.style.width = `${Math.min(100, Math.max(0, percent))}%`;
    bar.append(fill);
    row.append(label, bar);
    bars.append(row);
  }
  diskCard.append(diskTitle, diskValue, bars);
  if (!resources.disks?.length) {
    const empty = document.createElement('div');
    empty.className = 'device-detail';
    empty.textContent = '未上报文件系统数据';
    diskCard.append(empty);
  }
  grid.append(diskCard);
}

function renderRuntimeReconciliation(reconciliation = {}) {
  const container = $('runtime-reconciliation');
  if (!container) return;
  container.replaceChildren();
  const orphans = reconciliation.orphans || [];
  if (!orphans.length) {
    const message = document.createElement('p');
    message.className = 'message';
    message.style.margin = '0';
    message.textContent = `运行时状态一致 · ${reconciliation.active_runtime_count ?? 0} 个活动运行时 · 无孤儿单元`;
    container.append(message);
    return;
  }
  for (const orphan of orphans) {
    const row = document.createElement('div');
    row.className = 'runtime-orphan';
    const info = document.createElement('code');
    info.textContent = `${orphan.runtime_id}:${orphan.port || '?'} · PID ${orphan.pid || '?'}`;
    const actions = document.createElement('div');
    actions.className = 'runtime-orphan-actions';
    const adopt = document.createElement('button');
    adopt.className = 'small';
    adopt.textContent = '接管';
    adopt.onclick = () => control(`/api/v1/runtimes/${orphan.runtime_id}/adopt`, {});
    const stop = document.createElement('button');
    stop.className = 'small danger';
    stop.textContent = '停止';
    stop.onclick = () => control(`/api/v1/runtimes/${orphan.runtime_id}/stop`, {});
    actions.append(adopt, stop);
    row.append(info, actions);
    container.append(row);
  }
}

function modelIcon(model) {
  const caps = model.capabilities || [];
  const name = `${model.name || ''} ${model.id || ''}`.toLowerCase();
  if (caps.includes('image_gen')) return { text: 'H3', cls: 'purple' };
  if (caps.includes('tts')) return { text: 'TTS', cls: 'orange' };
  if (caps.includes('audio')) return { text: 'ASR', cls: 'green' };
  // Only dedicated OCR packages are OCR; a plain VLM (text + image) is still an LLM.
  if (name.includes('ocr')) return { text: 'OCR', cls: 'green' };
  return { text: 'LLM', cls: 'blue' };
}

function renderModels(models, config = {}) {
  modelRows = models;
  const showInvalid = $('show-invalid').checked;
  const query = ($('model-search')?.value || '').trim().toLowerCase();
  const capability = $('capability-filter')?.value || '';
  const statusFilter = $('status-filter')?.value || '';
  const container = $('models');
  const anyActive = models.some(model => Boolean(model.active_job) && !model.stopping);
  const activeCount = models.filter(model => model.active_job?.action === 'start' && !model.stopping).length;
  const modelLimit = Number(config.max_running_models || 1);
  container.replaceChildren();
  for (const model of models) {
    if (!showInvalid && !model.valid && statusFilter !== 'invalid') continue;
    if (query && !`${model.name} ${model.id} ${(model.capabilities || []).join(' ')}`.toLowerCase().includes(query)) continue;
    if (capability && !(model.capabilities || []).includes(capability)) continue;
    const active = model.active_job;
    const stopping = Boolean(model.stopping) || active?.state === 'stopping';
    const isStarted = (Boolean(active) && !['stopped', 'failed'].includes(active?.state)) || stopping;
    const isStopped = (!active || ['stopped', 'failed'].includes(active?.state)) && !stopping;
    if (statusFilter === 'started' && !isStarted) continue;
    if (statusFilter === 'stopped' && !isStopped) continue;
    if (statusFilter === 'ready' && (active || stopping || !model.ready_to_start)) continue;
    if (statusFilter === 'invalid' && model.valid) continue;
    const isTask = model.runtime_type === 'task';
    const isImageGen = (model.capabilities || []).includes('image_gen');
    const state = stopping ? 'stopping' : (active?.state || (model.ready_to_start ? 'ready' : model.valid ? 'stopped' : 'invalid'));
    const card = document.createElement('article');
    card.className = 'model-card';

    const title = document.createElement('div');
    title.className = 'model-title';
    const name = document.createElement('strong');
    name.textContent = model.name;
    name.title = model.name;
    const statePill = document.createElement('span');
    statePill.className = `pill ${stateClass(state)}`;
    statePill.textContent = stateLabel(state);
    const icon = document.createElement('div');
    const iconInfo = modelIcon(model);
    icon.className = `model-icon ${iconInfo.cls}`;
    icon.textContent = iconInfo.text;
    title.append(icon, name, statePill);

    const id = document.createElement('div');
    id.className = 'model-id';
    id.textContent = `${model.id} · ${model.relative_directory}`;

    const metadata = document.createElement('div');
    metadata.className = 'metadata';
    if (Number(model.max_parallel) > 1) {
      const capPill = document.createElement('span');
      capPill.className = 'pill accent';
      capPill.textContent = `最大 ${model.max_parallel} 并发`;
      const tiers = Array.isArray(model.supported_parallels) && model.supported_parallels.length
        ? model.supported_parallels.join('/')
        : String(model.max_parallel);
      capPill.title = `支持并发档位：NP ${tiers}`;
      metadata.append(capPill);
    }
    if (active?.port && !stopping && !isImageGen) {
      const activeNpPill = document.createElement('span');
      activeNpPill.className = 'pill running';
      activeNpPill.textContent = `NP=${Number(active.parallel) || 1}`;
      activeNpPill.title = '当前运行并发槽位 (-np)';
      metadata.append(activeNpPill);
    }
    for (const item of [
      model.manifest_source,
      formatSize(model.size_bytes),
      ...(model.capabilities || []),
      model.api_type || '',
      model.runtime_type === 'task' ? '一次性任务' : '',
      ...(model.profiles || []),
      active?.port && !stopping ? `:${active.port}` : '',
      specModeLabel(active),
    ].filter(Boolean)) {
      const pill = document.createElement('span');
      pill.className = 'pill';
      pill.textContent = item;
      metadata.append(pill);
    }

    const message = document.createElement('div');
    if (model.errors?.length) {
      message.className = 'message error';
      message.textContent = model.errors.slice(0, 2).join(' · ');
    } else {
      message.className = 'message';
      message.textContent = model.warnings?.length ? model.warnings.join(' · ') : '文件校验通过';
    }

    const actions = document.createElement('div');
    actions.className = 'model-actions';
    const details = document.createElement('button');
    details.className = 'small';
    details.textContent = 'Details';
    details.onclick = () => openModelDialog(model);
    actions.append(details);
    if (controlEnabled) {
      if (model.manifest_source === 'draft' && model.valid) {
        const confirm = document.createElement('button');
        confirm.className = 'small primary';
        confirm.textContent = '确认 manifest';
        confirm.onclick = () => control(`/api/v1/models/${model.id}/manifest/confirm`, {});
        actions.append(confirm);
      }
      if (!active && model.ready_to_start && !isTask && !stopping) {
        const start = document.createElement('button');
        start.className = 'small primary';
        start.textContent = isImageGen
          ? (activeCount >= modelLimit ? '强制启动' : '启动')
          : (activeCount >= modelLimit ? '强制启动…' : '启动…');
        start.onclick = () => (isImageGen
          ? startImageGen(model, 'start', activeCount >= modelLimit)
          : openLaunchDialog(model, 'start'));
        actions.append(start);
      }
      if (model.valid && !isImageGen) {
        const options = document.createElement('button');
        options.className = 'small';
        options.textContent = 'Options…';
        options.title = '编辑该模型的 Profile 和启动参数';
        options.onclick = () => openLaunchDialog(model, active ? 'restart' : 'start');
        actions.append(options);
      }
      if (!active && anyActive && model.ready_to_start && !isTask) {
        const switchButton = document.createElement('button');
        switchButton.className = 'small';
        switchButton.textContent = isImageGen ? '切换到' : '切换到…';
        switchButton.onclick = () => (isImageGen
          ? startImageGen(model, 'switch')
          : openLaunchDialog(model, 'switch'));
        actions.append(switchButton);
      }
      if (active || stopping) {
        if (stopping) {
          const pending = document.createElement('button');
          pending.className = 'small';
          pending.disabled = true;
          pending.textContent = '停止中…';
          actions.append(pending);
        } else {
          const stop = document.createElement('button');
          stop.className = 'small danger';
          stop.textContent = '停止';
          stop.onclick = () => stopModel(model.id);
          actions.append(stop);
          const restart = document.createElement('button');
          restart.className = 'small';
          restart.textContent = '重启…';
          restart.onclick = () => (isImageGen
            ? control(`/api/v1/models/${model.id}/restart`, { profile: 'default' })
            : openLaunchDialog(model, 'restart'));
          actions.append(restart);
          if (isImageGen && active.port) {
            const open = document.createElement('button');
            open.className = 'small';
            open.textContent = '打开网页';
            open.title = `打开 ${active.port} 端口的生图网页`;
            open.onclick = () => window.open(`http://${window.location.hostname}:${active.port}/`, '_blank');
            actions.append(open);
          }
        }
      }
    }
    if (active && active.port && !stopping && !isImageGen) {
      const liteLink = document.createElement('a');
      liteLink.className = 'small';
      liteLink.href = liteWebUiUrl(model);
      liteLink.target = '_blank';
      liteLink.rel = 'noopener';
      liteLink.textContent = 'LiteWebUI';
      actions.append(liteLink);

      const benchBtn = document.createElement('a');
      benchBtn.className = 'small accent';
      benchBtn.href = concurrentBenchUrl(model);
      benchBtn.target = '_blank';
      benchBtn.rel = 'noopener';
      benchBtn.textContent = '多用户并发测速';
      benchBtn.title = `在 LiteWebUI 中启动 NP=${Number(active.parallel) || 1} 多用户并发测速`;
      actions.append(benchBtn);
    }

    card.append(title, id, metadata, message, actions);
    container.append(card);
  }
  if (!container.children.length) {
    const empty = document.createElement('div');
    empty.className = 'message';
    empty.textContent = '没有模型';
    container.append(empty);
  }
}

const REGISTRY_STATUS = {
  installed: { label: '已安装', cls: 'running' },
  outdated: { label: '有新版本', cls: 'loading' },
  not_installed: { label: '未安装', cls: '' },
  untracked: { label: '已安装 · 未核对版本', cls: 'running' },
  local_only: { label: '仅本机 · 仓库没有', cls: 'failed' },
};

function registryStatus(status) {
  return REGISTRY_STATUS[status] || { label: status || '未知', cls: '' };
}

function emptyHint(text) {
  const empty = document.createElement('div');
  empty.className = 'message';
  empty.textContent = text;
  return empty;
}

function registryEmptyState() {
  const wrap = document.createElement('div');
  wrap.className = 'message registry-empty';
  const title = document.createElement('b');
  title.textContent = '尚未配置内网模型仓库';
  const text = document.createElement('p');
  text.textContent = '在 config.json 中设置 registry_url，或联系管理员获取 ModelZoo 地址；配置后即可在这里安装、更新模型。';
  const actions = document.createElement('div');
  actions.className = 'model-actions';
  const settings = document.createElement('button');
  settings.className = 'small';
  settings.textContent = '打开设置';
  settings.onclick = () => switchTab('settings');
  actions.append(settings);
  wrap.append(title, text, actions);
  return wrap;
}

function renderRegistry(models, registry, downloads) {
  const grid = $('registry-models');
  const statePill = $('registry-state');
  const urlEl = $('registry-url');
  const syncedEl = $('registry-synced');
  if (!grid || !statePill) return;

  if (!registry || !registry.configured) {
    statePill.className = 'pill failed';
    statePill.textContent = '未配置';
    urlEl.textContent = '在 config.json 里设置 registry_url';
    syncedEl.textContent = '';
    grid.replaceChildren(registryEmptyState());
    return;
  }

  statePill.className = `pill ${registry.reachable ? 'running' : 'failed'}`;
  statePill.textContent = registry.reachable
    ? '已连接'
    : (registry.from_cache ? '离线（缓存）' : '连接失败');
  urlEl.textContent = registry.url || '—';
  urlEl.title = registry.error || '';
  syncedEl.textContent = registry.generated_at
    ? `索引 ${formatTime(registry.generated_at)} · ${registry.model_count ?? 0} 个模型`
    : '';

  const filter = $('registry-filter')?.value || '';
  const jobsByModel = new Map();
  for (const job of downloads || []) {
    if (!jobsByModel.has(job.model)) jobsByModel.set(job.model, job);
  }
  const rows = (models || []).filter(model => !filter || model.status === filter);
  grid.replaceChildren();

  for (const model of rows) {
    const job = jobsByModel.get(model.id);
    const status = registryStatus(model.status);
    const card = document.createElement('article');
    card.className = 'model-card';

    const title = document.createElement('div');
    title.className = 'model-title';
    const icon = document.createElement('div');
    const iconInfo = modelIcon(model);
    icon.className = `model-icon ${iconInfo.cls}`;
    icon.textContent = iconInfo.text;
    const name = document.createElement('strong');
    name.textContent = model.name || model.id;
    name.title = model.name || model.id;
    const pill = document.createElement('span');
    pill.className = `pill ${status.cls}`;
    pill.textContent = status.label;
    title.append(icon, name, pill);

    const id = document.createElement('div');
    id.className = 'model-id';
    id.textContent = model.id;
    id.title = model.id;

    const metadata = document.createElement('div');
    metadata.className = 'metadata';
    for (const item of [
      formatSize(model.size_bytes || 0),
      ...(model.capabilities || []),
      model.revision ? `版本 ${model.revision}` : '',
      model.local_revision && model.local_revision !== model.revision
        ? `本地 ${model.local_revision}` : '',
    ].filter(Boolean)) {
      const chip = document.createElement('span');
      chip.className = 'pill';
      chip.textContent = item;
      metadata.append(chip);
    }

    const message = document.createElement('div');
    message.className = 'message';
    if (job && ['failed'].includes(job.state) && job.error) {
      message.classList.add('error');
      message.textContent = job.error;
    } else if (model.status === 'outdated') {
      message.textContent = '仓库里有更新的版本，只下载变化的文件';
    } else if (model.status === 'not_installed') {
      message.textContent = '点「安装」从内网仓库下载';
    } else if (model.status === 'untracked') {
      message.textContent = '本机已有这个模型，但没和仓库比对过版本。点「检查更新」确认是不是最新';
    } else if (model.status === 'local_only') {
      message.textContent = '只有本机有，仓库里没有这个模型';
    } else {
      message.textContent = '和仓库里的版本一致';
    }

    card.append(title, id, metadata, message);

    if (job && ['queued', 'downloading', 'verifying', 'installing', 'paused'].includes(job.state)) {
      const percent = job.total_bytes
        ? Math.round((job.downloaded_bytes / job.total_bytes) * 100) : 0;
      const progress = document.createElement('div');
      progress.className = 'registry-progress';
      const bar = document.createElement('div');
      bar.className = 'bar';
      const fill = document.createElement('span');
      fill.style.width = `${Math.min(100, percent)}%`;
      bar.append(fill);
      const meta = document.createElement('div');
      meta.className = 'meta';
      const left = document.createElement('span');
      left.textContent = `${formatSize(job.downloaded_bytes)} / ${formatSize(job.total_bytes)}`;
      const right = document.createElement('span');
      const speed = job.speed_bps ? `${(job.speed_bps / 1e6).toFixed(1)} MB/s` : '';
      const eta = job.eta_seconds ? `剩余 ${Math.round(job.eta_seconds)}s` : '';
      right.textContent = [speed, eta, job.current_file].filter(Boolean).join(' · ');
      meta.append(left, right);
      progress.append(bar, meta);
      card.append(progress);
    }

    const actions = document.createElement('div');
    actions.className = 'model-actions';
    const busy = job && ['queued', 'downloading', 'verifying', 'installing'].includes(job.state);
    if (controlEnabled) {
      if (busy) {
        const pause = document.createElement('button');
        pause.className = 'small';
        pause.textContent = '暂停';
        pause.onclick = () => registryJob(job.job_id, 'pause');
        const cancel = document.createElement('button');
        cancel.className = 'small';
        cancel.textContent = '取消';
        cancel.onclick = () => registryJob(job.job_id, 'cancel');
        actions.append(pause, cancel);
      } else if (job && job.state === 'paused') {
        const resume = document.createElement('button');
        resume.className = 'small primary';
        resume.textContent = '继续';
        resume.onclick = () => registryJob(job.job_id, 'resume');
        const cancel = document.createElement('button');
        cancel.className = 'small';
        cancel.textContent = '取消';
        cancel.onclick = () => registryJob(job.job_id, 'cancel');
        actions.append(resume, cancel);
      } else if (job && job.state === 'failed') {
        const retry = document.createElement('button');
        retry.className = 'small primary';
        retry.textContent = '重试';
        retry.onclick = () => registryJob(job.job_id, 'resume');
        actions.append(retry);
      } else if (model.status === 'outdated' || model.status === 'not_installed'
                 || model.status === 'untracked') {
        const install = document.createElement('button');
        install.className = 'small primary';
        install.textContent = model.status === 'outdated' ? '更新到最新'
          : (model.status === 'untracked' ? '检查更新' : '安装');
        install.onclick = () => registryInstall(model.id);
        actions.append(install);
      }
    }
    if (actions.children.length) card.append(actions);
    grid.append(card);
  }

  if (!rows.length) {
    grid.append(emptyHint(
      (models || []).length ? '当前筛选条件下没有模型' : '仓库里还没有模型',
    ));
  }
}

async function registryInstall(modelId) {
  try {
    await api(`/api/v1/registry/models/${encodeURIComponent(modelId)}/install`, { method: 'POST' });
    await refresh();
  } catch (error) {
    showAlert(error.message);
  }
}

async function registryJob(jobId, action) {
  try {
    await api(`/api/v1/downloads/${jobId}/${action}`, { method: 'POST' });
    await refresh();
  } catch (error) {
    showAlert(error.message);
  }
}

function renderJobs(jobs) {
  const container = $('jobs');
  container.replaceChildren();
  for (const job of jobs.slice(0, 40)) {
    const row = document.createElement('article');
    row.className = 'job';
    const head = document.createElement('div');
    head.className = 'job-row';
    const title = document.createElement('strong');
    title.textContent = `${job.model} · ${actionLabel(job.action)}`;
    const state = document.createElement('span');
    state.className = `pill ${stateClass(job.state)}`;
    state.textContent = stateLabel(job.state);
    head.append(title, state);
    const detail = document.createElement('div');
    detail.className = 'job-detail';
    detail.textContent = `${job.job_id} · ${formatTime(job.created_at)} · ${job.port ? `端口 ${job.port}` : '无端口'}${job.error ? ` · ${job.error}` : ''}`;
    const actions = document.createElement('div');
    actions.className = 'model-actions';
    const log = document.createElement('button');
    log.className = 'small';
    log.textContent = '日志';
    log.onclick = () => openLog(job.job_id);
    actions.append(log);
    row.append(head, detail, actions);
    container.append(row);
  }
  if (!container.children.length) {
    const empty = document.createElement('div');
    empty.className = 'message';
    empty.textContent = '没有任务';
    container.append(empty);
  }
}

function renderAudit(records) {
  const body = $('audit');
  body.replaceChildren();
  for (const record of records.slice(-100).reverse()) {
    const tr = document.createElement('tr');
    const cells = [
      formatTime(record.at),
      record.action,
      record.model || '',
      record.job || '',
      JSON.stringify(Object.fromEntries(Object.entries(record).filter(([key]) => !['at','action','model','job'].includes(key)))),
    ];
    for (const value of cells) {
      const td = document.createElement('td');
      td.textContent = value;
      tr.append(td);
    }
    body.append(tr);
  }
}

let refreshInFlight = false;

async function refresh() {
  if (refreshInFlight) return;
  refreshInFlight = true;
  try {
    const [dashboard, models, jobs, audit, registryPayload] = await Promise.all([
      api('/api/v1/dashboard'),
      api('/api/v1/models'),
      api('/api/v1/jobs'),
      api('/api/v1/audit?limit=100'),
      api('/api/v1/registry/models').catch(() => null),
    ]);
    clearAlert();
    controlEnabled = Boolean(dashboard.config?.enable_control);
    currentConfig = dashboard.config || {};
    $('subheader').textContent = `${dashboard.version} · ${dashboard.config?.process_backend || 'none'} · ${dashboard.config?.model_root}`;
    $('metric-manager').textContent = dashboard.config?.read_only ? 'read-only' : 'control';
    $('metric-models').textContent = dashboard.model_count;
    $('metric-valid').textContent = dashboard.valid_model_count;
    $('metric-active').textContent = `${dashboard.active_job_count}/${dashboard.configured_model_limit ?? '—'}`;
    const limitSelect = $('max-running-models');
    if (document.activeElement !== limitSelect) {
      limitSelect.value = String(dashboard.configured_model_limit || dashboard.config?.max_running_models || 1);
    }
    $('save-model-limit').disabled = !controlEnabled;
    const resources = dashboard.resources || {};
    $('settings-model-root').textContent = dashboard.config?.model_root || '—';
    $('settings-manager-port').textContent = String(dashboard.config?.manager_port || '—');
    $('settings-backend').textContent = dashboard.config?.process_backend || '—';
    $('settings-device-ip').textContent = location.hostname;
    $('settings-agent').textContent = resources.agent?.version || '—';
    $('settings-bsp').textContent = resources.agent?.bsp_version || '—';
    const topStatus = $('top-status');
    if (topStatus) {
      const online = Boolean(resources.available);
      topStatus.className = `status-pill ${online ? 'online' : 'offline'}`;
      topStatus.textContent = online ? '已连接' : '未连接';
    }
    const docsUrl = `${location.origin}/docs`;
    const managerUrl = `${location.origin}/`;
    const liteUrl = `${location.protocol}//${location.hostname}:18100/`;
    $('settings-docs-link').href = docsUrl;
    $('settings-litewebui').href = liteUrl;
    $('verify-manager-link').href = managerUrl;
    $('verify-manager-link').textContent = managerUrl;
    $('verify-docs-link').href = docsUrl;
    $('verify-docs-link').textContent = docsUrl;
    $('verify-litewebui-link').href = liteUrl;
    $('verify-litewebui-link').textContent = liteUrl;
    renderDeviceResources(resources);
    renderRuntimeReconciliation(dashboard.runtime_reconciliation || {});
    renderModels(models.models, dashboard.config || {});
    lastRegistryModels = registryPayload?.models || [];
    lastRegistryInfo = registryPayload?.registry || { configured: false };
    lastRegistryDownloads = registryPayload?.downloads || [];
    renderRegistry(
      lastRegistryModels,
      lastRegistryInfo,
      lastRegistryDownloads,
    );
    renderActiveApi(models.models);
    renderLiteWebUi(models.models);
    loadLiteWebUiStatus();
    renderJobs(jobs.jobs);
    renderAudit(audit.records);
  } catch (error) {
    const topStatus = $('top-status');
    if (topStatus) {
      topStatus.className = 'status-pill offline';
      topStatus.textContent = '连接中断';
    }
    showAlert(error.message);
  } finally {
    refreshInFlight = false;
  }
}

function detailRow(label, value, title = '') {
  const row = document.createElement('div');
  row.className = 'detail-row';
  const key = document.createElement('span');
  key.textContent = label;
  const output = document.createElement('b');
  output.textContent = value;
  if (title) output.title = title;
  row.append(key, output);
  return row;
}

async function openModelDialog(model) {
  try {
    const detail = await api(`/api/v1/models/${model.id}`);
    const isImageGen = (detail.capabilities || []).includes('image_gen');
    $('model-dialog-title').textContent = detail.name || detail.id;
    $('model-dialog-subtitle').textContent = `${detail.id} · ${detail.directory}`;
    const summary = $('model-detail-summary');
    summary.replaceChildren();
    const runtimePort = detail.active_job?.port;
    const apiBase = runtimePort ? `http://${window.location.hostname}:${runtimePort}` : null;
    for (const [label, value] of [
      ['状态', stateLabel(detail.active_job?.state || (detail.ready_to_start ? 'ready' : detail.valid ? 'stopped' : 'invalid'))],
      ['运行类型', detail.runtime_type === 'task' ? '一次性任务' : '长驻服务'],
      ['Manifest', detail.manifest_source],
      ['有效', detail.valid ? '是' : '否'],
      ['大小', formatSize(detail.size_bytes)],
      ['文件', detail.file_count ?? '—'],
      ...(isImageGen ? [
        ['引擎', detail.manifest?.engine || '—'],
        ['API', detail.manifest?.api?.type || '—'],
        ['接口', (detail.manifest?.api?.endpoints || []).join('  ') || '—'],
        ['API 地址', apiBase || '—'],
        ['网页', apiBase ? `${apiBase}${detail.manifest?.api?.web_ui || '/'}` : '—'],
      ] : [
        ['上下文', detail.max_context?.toLocaleString() || '—'],
        ['并发能力', Number(detail.max_parallel) > 1
          ? `最大 ${detail.max_parallel} 并发 (NP ${(detail.supported_parallels || [1]).join('/')})`
          : '单并发 (NP=1)'],
        ['默认输出', detail.defaults?.max_output_tokens?.toLocaleString() || '—'],
        ['KV 缓存', detail.defaults?.kv_cache_quantization || '—'],
        ['注意力', detail.defaults?.attention_quantization || '—'],
        ['投机解码', (() => {
          const supported = [
            detail.dflash_supported ? 'DFlash2' : '',
            detail.mtp_supported ? 'MTP' : '',
          ].filter(Boolean);
          if (supported.length) return `支持 ${supported.join(' / ')}`;
          if (detail.defaults?.speculative?.enabled === undefined) return '—';
          return detail.defaults.speculative.enabled
            ? detail.defaults.speculative.type || '启用'
            : '关闭';
        })()],
      ]),
      ['能力', (detail.capabilities || []).join(', ') || '—'],
      ['Profile', (detail.profiles || []).join(', ') || '—'],
    ]) {
      summary.append(detailRow(label, String(value)));
    }

    const artifacts = $('model-detail-artifacts');
    artifacts.replaceChildren();
    for (const artifact of detail.artifacts || []) {
      const state = artifact.exists
        ? `${artifact.path}${artifact.executable ? ' · 可执行' : ''}`
        : (artifact.errors?.join('; ') || '缺失');
      artifacts.append(detailRow(artifact.key, state));
    }

    const jobs = $('model-detail-jobs');
    jobs.replaceChildren();
    for (const job of detail.recent_jobs || []) {
      jobs.append(detailRow(
        `${actionLabel(job.action)} · ${stateLabel(job.state)}`,
        `${job.job_id} · ${formatTime(job.created_at)}${job.failure_code ? ` · ${job.failure_code}` : job.error ? ` · ${job.error}` : ''}`,
      ));
    }
    if (!(detail.recent_jobs || []).length) jobs.append(detailRow('最近任务', '无'));
    $('model-detail-manifest').textContent = JSON.stringify(detail.manifest, null, 2);
    $('model-dialog').showModal();
  } catch (error) {
    showAlert(error.message);
  }
}

async function saveModelLimit() {
  const value = Number($('max-running-models').value);
  if (!Number.isFinite(value) || value < 1) return;
  if (value > 1 && !(await confirmDialog(
    `允许最多 ${value} 个模型运行时并发？\n\n请确认 OS 和 CMM 内存充足。每个运行时使用独立端口。`,
    { title: '调整并发上限' },
  ))) return;
  try {
    await api('/api/v1/config', {
      method: 'PUT',
      body: JSON.stringify({ max_running_models: value }),
    });
    clearAlert();
    await refresh();
  } catch (error) {
    showAlert(error.message);
  }
}

async function openSettings() {
  try {
    currentConfig = await api('/api/v1/config');
  } catch (_) {}
  $('model-root-input').value = currentConfig?.model_root || '';
  const result = $('settings-result');
  result.className = 'settings-result hidden';
  result.textContent = '';
  $('settings-dialog').showModal();
}

function translateModelError(text) {
  return String(text)
    .replace(/^model_root does not exist: /, '目录不存在：')
    .replace(/^model_root is not a directory: /, '不是目录：')
    .replace(/^model_root is not readable: /, '目录不可读：')
    .replace(/^model_root must be an absolute path$/, '必须使用绝对路径')
    .replace(/^model_root cannot be \/$/, '不能使用根目录 /')
    .replace(/^model_root cannot overlap the manager data directory$/, '不能与 Manager 数据目录重叠')
    .replace(/^model_root is empty$/, '模型根目录不能为空')
    .replace(/^invalid model_root$/, '模型根目录无效')
    .replace(/^stop running models before changing model_root$/, '修改模型根目录前请先停止运行中的模型')
    .replace(/^cannot set limit below active runtime count$/, '并发上限不能低于当前运行中的模型数');
}

function renderSettingsResult(result) {
  const output = $('settings-result');
  const errors = Array.isArray(result?.errors) ? result.errors : [];
  const errorText = errors
    .map(item => typeof item === 'string'
      ? translateModelError(item)
      : `${item.id || 'model'}: ${(item.errors || []).map(translateModelError).join(', ')}`)
    .join('\n');
  const failed = result?.valid === false;
  output.className = `settings-result ${failed ? 'error' : 'ok'}`;
  if (failed) {
    output.textContent = `模型根目录不可用。\n${errorText || '校验失败'}`;
    return;
  }
  const count = result?.count ?? result?.model_count ?? '—';
  const valid = result?.valid_count ?? '—';
  const ready = result?.ready_to_start_count ?? '—';
  output.textContent = [
    `模型根目录：${result?.model_root || $('model-root-input').value}`,
    `发现模型：${count}`,
    `有效：${valid}`,
    `可启动：${ready}`,
  ].join('\n') + (errorText ? `\n\n模型问题：\n${errorText}` : '');
}

async function validateModelRoot() {
  const value = $('model-root-input').value.trim();
  if (!value) return;
  try {
    const result = await api('/api/v1/config/validate', {
      method: 'POST',
      body: JSON.stringify({ model_root: value }),
    });
    renderSettingsResult(result);
  } catch (error) {
    renderSettingsError(error);
  }
}

function renderSettingsError(error) {
  const output = $('settings-result');
  output.className = 'settings-result error';
  let message = error?.message || String(error);
  try {
    const detail = JSON.parse(message);
    if (detail?.message) {
      message = translateModelError(detail.message);
      if (Array.isArray(detail.errors) && detail.errors.length) {
        message += '\n' + detail.errors.map(translateModelError).join('\n');
      }
    }
  } catch (_) {}
  output.textContent = message;
}

async function saveModelRoot() {
  const value = $('model-root-input').value.trim();
  if (!value) return;
  try {
    // Validate first so a typo or a non-existent path is reported inside the
    // dialog instead of only in the alert behind the modal overlay.
    const check = await api('/api/v1/config/validate', {
      method: 'POST',
      body: JSON.stringify({ model_root: value }),
    });
    if (check?.valid === false) {
      renderSettingsResult(check);
      return;
    }
    await api('/api/v1/config', {
      method: 'PUT',
      body: JSON.stringify({ model_root: value }),
    });
    const result = await api('/api/v1/models/scan', { method: 'POST' });
    currentConfig.model_root = result.model_root;
    renderSettingsResult(result);
    clearAlert();
    await refresh();
  } catch (error) {
    renderSettingsError(error);
  }
}

async function control(path, body) {
  try {
    if (body) {
      let action = '执行';
      if (path.endsWith('/start')) action = '启动';
      else if (path.endsWith('/stop')) action = '停止';
      else if (path.endsWith('/restart')) action = '重启';
      else if (path.endsWith('/switch-to')) action = '切换到';
      else if (path.endsWith('/manifest/confirm')) action = '确认';
      else if (path.endsWith('/adopt')) action = '接管';
      const modelMatch = path.match(/\/models\/([^/]+)/);
      const modelId = modelMatch ? decodeURIComponent(modelMatch[1]) : '';
      const ok = await confirmDialog(
        modelId ? `确认${action}模型 ${modelId}？` : `确认${action}该模型？`,
        { title: `${action}模型`, okText: action, danger: action === '停止' },
      );
      if (!ok) return;
    }
    const result = await api(path, { method: 'POST', body: JSON.stringify(body || {}) });
    clearAlert();
    // Stop jobs do not own a runtime log; opening their log dialog automatically
    // previously produced an empty page immediately after clicking Stop.
    if (result?.job && result.job.action !== "stop") await openLog(result.job.job_id);
    await refresh();
  } catch (error) {
    showAlert(error.message);
    await refresh();
  }
}

function finiteNumber(value, fallback) {
  if (value === '' || value === null || value === undefined) return fallback;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function currentSamplingPayload() {
  return {
    temperature: finiteNumber($('temperature').value, 0),
    top_k: finiteNumber($('top-k').value, 0),
    top_p: finiteNumber($('top-p').value, 1),
    min_p: finiteNumber($('min-p').value, 0),
    repeat_last_n: finiteNumber($('repeat-last-n').value, 0),
    repeat_penalty: finiteNumber($('repeat-penalty').value, 1),
    presence_penalty: finiteNumber($('presence-penalty').value, 0),
    frequency_penalty: finiteNumber($('frequency-penalty').value, 0),
  };
}

function parseExtraArgsText(raw) {
  const text = String(raw || '').trim();
  if (!text) return [];
  const tokens = [];
  let current = '';
  let quote = null;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quote) {
      if (ch === quote) {
        quote = null;
      } else {
        current += ch;
      }
    } else if (ch === '"' || ch === "'") {
      quote = ch;
    } else if (/\s/.test(ch)) {
      if (current) {
        tokens.push(current);
        current = '';
      }
    } else {
      current += ch;
    }
  }
  if (current) tokens.push(current);
  return tokens;
}

function formatExtraArgsText(args) {
  if (!Array.isArray(args) || !args.length) return '';
  return args.map(item => (/\s/.test(String(item)) ? `"${String(item).replace(/"/g, '\\"')}"` : String(item))).join(' ');
}

function triStateToBool(value) {
  if (value === 'on') return true;
  if (value === 'off') return false;
  return null;
}

function boolToTriState(value) {
  if (value === true) return 'on';
  if (value === false) return 'off';
  return 'default';
}

const TOGGLE_NUMBER_FIELDS = [
  ['enable-cache-ram', 'cache-ram', 'cache_ram'],
  ['enable-ctxcp', 'ctxcp', 'ctxcp'],
  ['enable-cache-reuse', 'cache-reuse', 'cache_reuse'],
  ['enable-image-max-tokens', 'image-max-tokens', 'image_max_tokens'],
  ['enable-parallel', 'parallel', 'parallel'],
  ['enable-threads', 'threads', 'threads'],
  ['enable-http-threads', 'http-threads', 'http_threads'],
];

function syncLaunchFieldStates() {
  for (const [checkId, inputId] of TOGGLE_NUMBER_FIELDS) {
    const check = $(checkId);
    const input = $(inputId);
    if (check && input) input.disabled = !check.checked;
  }
  const effectiveNp = $('enable-parallel')?.checked
    ? finiteNumber($('parallel')?.value, 1)
    : 1;
  const pillsContainer = $('parallel-pills');
  if (pillsContainer) {
    pillsContainer.querySelectorAll('.np-pill').forEach(btn => {
      const npVal = Number(btn.dataset.np);
      const supported = npVal <= launchMaxParallel;
      btn.disabled = !supported;
      btn.title = supported
        ? `设置并发槽位 -np ${npVal}`
        : '当前模型内核未包含该并发档位';
      btn.classList.toggle('active', supported && effectiveNp === npVal);
    });
  }
  const pleHint = $('parallel-ple-hint');
  if (pleHint) {
    pleHint.classList.toggle('hidden', !(launchPleCmmSupported && effectiveNp >= 16));
  }
  const specMode = !$('mtp')?.disabled ? ($('mtp')?.value || 'off') : 'off';
  const specOn = specMode === 'on' || specMode === 'dflash';
  if ($('spec-draft-n-max')) $('spec-draft-n-max').disabled = !specOn;
  if ($('spec-draft-sampling')) $('spec-draft-sampling').disabled = specMode !== 'on';
  const samplingOn = Boolean($('enable-sampling')?.checked);
  const samplingGrid = $('sampling-grid');
  if (samplingGrid) {
    samplingGrid.querySelectorAll('input').forEach(el => {
      el.disabled = !samplingOn;
    });
  }
}

function selectParallelTier(tier) {
  const np = Number(tier);
  if (!Number.isFinite(np) || np < 1 || np > launchMaxParallel) return;
  if ($('enable-parallel')) $('enable-parallel').checked = true;
  if ($('parallel')) $('parallel').value = String(np);
  if (np >= 4) {
    if ($('kv-unified')) $('kv-unified').checked = true;
    const preset = np >= 16
      ? { ctxcp: 2, cacheRam: 1024 }
      : np >= 8
        ? { ctxcp: 4, cacheRam: 1024 }
        : { ctxcp: 6, cacheRam: 1024 };
    if ($('enable-ctxcp') && $('ctxcp')) {
      $('enable-ctxcp').checked = true;
      $('ctxcp').value = String(preset.ctxcp);
    }
    if ($('enable-cache-ram') && $('cache-ram')) {
      $('enable-cache-ram').checked = true;
      $('cache-ram').value = String(preset.cacheRam);
    }
  } else if (np === 1) {
    if ($('kv-unified')) $('kv-unified').checked = false;
  }
  syncLaunchFieldStates();
}

function onSpecTypeChanged() {
  const mode = $('mtp')?.value || 'off';
  const nMaxEl = $('spec-draft-n-max');
  if (nMaxEl) {
    const current = Number(nMaxEl.value);
    if (mode === 'dflash' && (!current || current === 3)) {
      nMaxEl.value = '7';
    } else if (mode === 'on' && (!current || current === 7)) {
      nMaxEl.value = '3';
    }
  }
  syncLaunchFieldStates();
}

function currentLaunchPayload() {
  const ctxVal = finiteNumber($('context').value, 32768);
  const unsetFields = [];
  const specMode = !$('mtp')?.disabled ? ($('mtp')?.value || 'off') : 'off';
  const specTypeMap = { off: 'none', on: 'draft-mtp', dflash: 'draft-dflash' };
  const specType = specTypeMap[specMode] || 'none';
  const payload = {
    profile: $('profile').value || 'default',
    context: ctxVal > 0 ? ctxVal : 32768,
    batch: $('batch').value === '' ? null : Number($('batch').value),
    ubatch: $('ubatch').value === '' ? null : Number($('ubatch').value),
    mtp: specMode === 'on',
    spec_type: specType,
    metrics: $('metrics').checked,
    reasoning: $('reasoning').value || 'off',
    reasoning_effort: $('reasoning-effort').value || 'default',
  };

  if (payload.batch === null) unsetFields.push('batch');
  if (payload.ubatch === null) unsetFields.push('ubatch');

  for (const [selectId, fieldName] of [
    ['cache-prompt', 'cache_prompt'],
    ['jinja', 'jinja'],
    ['reasoning-preserve', 'reasoning_preserve'],
  ]) {
    const tri = triStateToBool($(selectId)?.value);
    if (tri === null) {
      unsetFields.push(fieldName);
    } else {
      payload[fieldName] = tri;
    }
  }

  if ($('kv-unified')?.checked) {
    payload.kv_unified = true;
  } else {
    unsetFields.push('kv_unified');
  }

  for (const [checkId, inputId, fieldName] of TOGGLE_NUMBER_FIELDS) {
    const enabled = Boolean($(checkId)?.checked);
    const raw = $(inputId)?.value;
    if (enabled && raw !== '' && raw !== undefined && Number.isFinite(Number(raw))) {
      payload[fieldName] = Number(raw);
    } else {
      unsetFields.push(fieldName);
    }
  }

  if (specMode === 'dflash') {
    payload.spec_draft_n_max = finiteNumber($('spec-draft-n-max')?.value, 7);
    unsetFields.push('spec_draft_sampling');
  } else if (specMode === 'on') {
    payload.spec_draft_n_max = finiteNumber($('spec-draft-n-max')?.value, 3);
    payload.spec_draft_sampling = $('spec-draft-sampling')?.value || 'greedy';
  } else {
    unsetFields.push('spec_draft_n_max', 'spec_draft_sampling');
  }

  const extraArgs = parseExtraArgsText($('extra-args')?.value);
  if (extraArgs.length) {
    payload.extra_args = extraArgs;
  } else {
    unsetFields.push('extra_args');
  }

  if ($('enable-sampling')?.checked) {
    payload.sampling = currentSamplingPayload();
  } else {
    unsetFields.push('sampling');
  }

  const pleCmmEl = $('ple-cmm');
  const pleCmmVal = launchPleCmmSupported && pleCmmEl ? (pleCmmEl.value || 'default') : 'default';
  if (['auto', 'on', 'off'].includes(pleCmmVal)) {
    payload.ple_cmm = pleCmmVal;
  } else {
    unsetFields.push('ple_cmm');
  }

  if (unsetFields.length) {
    payload.unset_fields = unsetFields;
  }
  return payload;
}

function stopModel(id) {
  control(`/api/v1/models/${encodeURIComponent(id)}/stop`, { timeout_seconds: 15 });
}

// Image-generation runtimes carry a fixed launch template, so they are
// started directly with their default profile instead of the LLM dialog.
function startImageGen(model, mode = 'start', force = false) {
  const encoded = encodeURIComponent(model.id);
  const endpoint = mode === 'switch'
    ? `/api/v1/models/${encoded}/switch-to`
    : mode === 'restart'
      ? `/api/v1/models/${encoded}/restart`
      : `/api/v1/models/${encoded}/start`;
  const payload = { profile: 'default' };
  if (mode === 'start' && force) payload.force = true;
  control(endpoint, payload);
}

function applyLaunchProfile(name) {
  const profile = launchManifest?.profiles?.[name] || {};
  const configuredContext = Number(profile.context);
  const context = Number.isFinite(configuredContext) && configuredContext > 0
    ? configuredContext
    : 32768;
  const ctxSelect = $('context');
  if (ctxSelect && !Array.from(ctxSelect.options).some(opt => Number(opt.value) === context)) {
    const customOpt = document.createElement('option');
    customOpt.value = String(context);
    customOpt.textContent = `${context} (manifest)`;
    ctxSelect.append(customOpt);
  }
  $('context').value = String(context);
  $('batch').value = profile.batch ?? '';
  $('ubatch').value = profile.ubatch ?? '';
  $('cache-prompt').value = boolToTriState(profile.cache_prompt);
  $('jinja').value = boolToTriState(profile.jinja);
  $('reasoning-preserve').value = boolToTriState(profile.reasoning_preserve);

  for (const [checkId, inputId, fieldName] of TOGGLE_NUMBER_FIELDS) {
    const hasVal = profile[fieldName] !== undefined && profile[fieldName] !== null;
    $(checkId).checked = hasVal;
    $(inputId).value = hasVal ? String(profile[fieldName]) : (fieldName === 'parallel' ? '1' : '');
  }

  let specUiValue = 'off';
  let migratedLegacyMtp = false;
  if (profile.spec_type === 'draft-dflash' && launchDflashSupported) {
    specUiValue = 'dflash';
  } else if (profile.spec_type === 'draft-mtp' && launchMtpSupported) {
    specUiValue = 'on';
  } else if (!profile.spec_type && Boolean(profile.mtp)) {
    if (launchMtpSupported) {
      specUiValue = 'on';
    } else if (launchDflashSupported) {
      specUiValue = 'dflash';
      migratedLegacyMtp = true;
    }
  }
  $('mtp').value = specUiValue;
  const defaultDraftN = specUiValue === 'dflash' ? 7 : 3;
  const rawDraftN = migratedLegacyMtp && (!profile.spec_draft_n_max || profile.spec_draft_n_max <= 3)
    ? 7
    : (profile.spec_draft_n_max ?? defaultDraftN);
  $('spec-draft-n-max').value = String(rawDraftN);
  $('spec-draft-sampling').value = profile.spec_draft_sampling || 'greedy';
  $('metrics').checked = Boolean(profile.metrics);
  $('reasoning').value = ['off', 'on', 'auto'].includes(profile.reasoning) ? profile.reasoning : 'off';
  $('reasoning-effort').value = profile.reasoning_effort || 'default';
  let pleUiValue = 'default';
  if (['auto', 'on', 'off'].includes(profile.ple_cmm)) {
    pleUiValue = profile.ple_cmm;
  } else if (profile.env && profile.env.GGML_AXERA_Q4E_PLE_CMM !== undefined) {
    const rawPle = String(profile.env.GGML_AXERA_Q4E_PLE_CMM).toLowerCase();
    if (['0', 'off', 'false'].includes(rawPle)) pleUiValue = 'off';
    else if (['1', 'on', 'true'].includes(rawPle)) pleUiValue = 'on';
    else if (rawPle === 'auto') pleUiValue = 'auto';
  }
  if ($('ple-cmm')) $('ple-cmm').value = launchPleCmmSupported ? pleUiValue : 'default';
  const rawExtraArgs = Array.isArray(profile.extra_args) ? profile.extra_args : [];
  const hasKvuExtra = rawExtraArgs.some(item => item === '-kvu' || item === '--kv-unified');
  if ($('kv-unified')) {
    $('kv-unified').checked = profile.kv_unified === true || (profile.kv_unified !== false && hasKvuExtra);
  }
  const cleanedExtraArgs = rawExtraArgs.filter(item => item !== '-kvu' && item !== '--kv-unified');
  $('extra-args').value = formatExtraArgsText(cleanedExtraArgs);

  const sampling = profile.sampling || {};
  const hasSampling = Object.keys(sampling).length > 0;
  $('enable-sampling').checked = hasSampling;
  $('temperature').value = sampling.temperature ?? 0;
  $('top-k').value = sampling.top_k ?? 0;
  $('top-p').value = sampling.top_p ?? 1;
  $('min-p').value = sampling.min_p ?? 0;
  $('repeat-last-n').value = sampling.repeat_last_n ?? 0;
  $('repeat-penalty').value = sampling.repeat_penalty ?? 1;
  $('presence-penalty').value = sampling.presence_penalty ?? 0;
  $('frequency-penalty').value = sampling.frequency_penalty ?? 0;
  $('port').value = '';
  $('launch-force').checked = false;
  syncLaunchFieldStates();
}

async function openLaunchDialog(model, mode = 'start') {
  // Safety net: image-generation models never use the LLM options dialog,
  // even if a stale caller or cached bundle reaches this function.
  if ((model.capabilities || []).includes('image_gen')) {
    return startImageGen(model, mode);
  }
  try {
    const detail = await api(`/api/v1/models/${model.id}`);
    launchModel = model;
    launchMode = mode;
    launchManifest = detail.manifest || {};
    launchMtpSupported = detail.mtp_supported !== false;
    launchDflashSupported = Boolean(detail.dflash_supported);
    launchPleCmmSupported = Boolean(detail.ple_cmm_supported);
    launchSupportedParallels = Array.isArray(detail.supported_parallels) && detail.supported_parallels.length
      ? detail.supported_parallels
      : [1];
    launchMaxParallel = Number(detail.max_parallel) || Math.max(...launchSupportedParallels, 1);
    if ($('parallel')) $('parallel').max = String(launchMaxParallel);
    const pleCmmInput = $('ple-cmm');
    if (pleCmmInput) {
      pleCmmInput.disabled = !launchPleCmmSupported;
      const pleLabel = pleCmmInput.closest('label');
      if (pleLabel) {
        pleLabel.title = launchPleCmmSupported
          ? '控制 Qwen4 PLE 嵌入表是否常驻 CMM（auto / 1 常驻约 20.3 GiB / 0 走 SSD 页缓存）'
          : '仅包含 PLE 嵌入表的模型（如 Qwen4）支持该选项';
        pleLabel.style.opacity = launchPleCmmSupported ? '' : '0.45';
      }
    }
    const mtpInput = $('mtp');
    const mtpOpt = mtpInput.querySelector('option[value="on"]');
    const dflashOpt = mtpInput.querySelector('option[value="dflash"]');
    if (mtpOpt) {
      mtpOpt.disabled = !launchMtpSupported;
      mtpOpt.hidden = launchDflashSupported && !launchMtpSupported;
      mtpOpt.textContent = launchMtpSupported ? 'MTP (draft-mtp)' : 'MTP (draft-mtp · 不支持)';
    }
    if (dflashOpt) {
      dflashOpt.disabled = !launchDflashSupported;
      dflashOpt.textContent = launchDflashSupported ? 'DFlash2 (draft-dflash)' : 'DFlash2 (draft-dflash · 不支持)';
    }
    const anySpecSupported = launchMtpSupported || launchDflashSupported;
    mtpInput.disabled = !anySpecSupported;
    const mtpLabel = mtpInput.closest('label');
    if (mtpLabel) {
      mtpLabel.title = anySpecSupported
        ? (launchDflashSupported && launchMtpSupported
          ? '该模型同时支持 DFlash2 与 MTP 投机解码'
          : launchDflashSupported
            ? '该模型仅使用 DFlash2 投机解码（已停用旧版 MTP）'
            : '该模型仅支持 MTP 投机解码（不含 DFlash2 kernels）')
        : '该模型的 kernels 不包含 MTP 或 DFlash2，无法开启投机解码';
      mtpLabel.style.opacity = anySpecSupported ? '' : '0.45';
    }
    launchPreviewCommand = '';
    $('launch-preview-bar').classList.add('hidden');
    $('launch-preview-output').classList.add('hidden');
    $('launch-title').textContent = {
      start: '启动模型',
      restart: '重启模型',
      switch: '切换到模型',
    }[mode] || '模型选项';
    $('launch-model-name').textContent = `${model.name} · ${model.id}`;
    $('launch-submit').textContent = mode === 'switch' ? '切换' : mode === 'restart' ? '重启' : '启动';
    $('launch-force').parentElement.classList.toggle('hidden', mode !== 'start');
    $('launch-submit').classList.toggle(
      'hidden',
      model.runtime_type === 'task' || launchManifest?.runtime_type === 'task',
    );
    $('launch-task-message').classList.toggle(
      'hidden',
      !(model.runtime_type === 'task' || launchManifest?.runtime_type === 'task'),
    );
    const isImageGen = (model.capabilities || []).includes('image_gen');
    document.querySelectorAll('[data-llama-only]').forEach(element => {
      element.classList.toggle('hidden', isImageGen);
    });
    $('launch-imagegen-message').classList.toggle('hidden', !isImageGen);

    const profileSelect = $('profile');
    profileSelect.replaceChildren();
    for (const name of model.profiles?.length ? model.profiles : ['default']) {
      const option = document.createElement('option');
      option.value = name;
      option.textContent = name;
      profileSelect.append(option);
    }
    profileSelect.value = model.profiles?.includes('default') ? 'default' : profileSelect.firstElementChild?.value;
    applyLaunchProfile(profileSelect.value);
    if (!$('launch-dialog').open) $('launch-dialog').showModal();
  } catch (error) {
    showAlert(error.message);
  }
}

async function submitLaunchDialog() {
  if (!launchModel) return;
  const payload = { ...currentLaunchPayload() };
  const port = Number($('port').value);
  if (port) payload.port = port;
  if (launchMode === 'start') payload.force = $('launch-force').checked;
  if (launchMode !== 'start') payload.stop_timeout_seconds = 20;

  if (payload.force && !(await confirmDialog(
    '超过配置的模型数量上限强制启动？\n\n请确认 OS/CMM 内存充足。多个运行时使用独立端口。',
    { title: '强制启动' },
  ))) return;

  const endpoint = {
    start: `/api/v1/models/${launchModel.id}/start`,
    restart: `/api/v1/models/${launchModel.id}/restart`,
    switch: `/api/v1/models/${launchModel.id}/switch-to`,
  }[launchMode];
  $('launch-dialog').close();
  await control(endpoint, payload);
}

async function saveLaunchProfile() {
  if (!launchModel) return;
  const profileName = $('profile').value || 'default';
  if (!(await confirmDialog(`保存当前选项到 Profile ${profileName}（${launchModel.id}）？`, { title: '保存 Profile' }))) return;
  const payload = { ...currentLaunchPayload() };
  try {
    await api(`/api/v1/models/${launchModel.id}/profiles/${profileName}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    });
    clearAlert();
    await refresh();
  } catch (error) {
    showAlert(error.message);
  }
}

async function duplicateLaunchProfile() {
  if (!launchModel) return;
  const target = $('new-profile-name').value.trim();
  if (!target) return showAlert('请先输入新的 Profile 名称。');
  try {
    const modelEnc = encodeURIComponent(launchModel.id);
    const profEnc = encodeURIComponent($('profile').value);
    await api(`/api/v1/models/${modelEnc}/profiles/${profEnc}/duplicate`, {
      method: 'POST',
      body: JSON.stringify({ target }),
    });
    clearAlert();
    launchModel = { ...launchModel, profiles: [...new Set([...(launchModel.profiles || []), target])] };
    $('new-profile-name').value = '';
    await openLaunchDialog(launchModel, launchMode);
    $('profile').value = target;
    applyLaunchProfile(target);
    await refresh();
  } catch (error) {
    showAlert(error.message);
  }
}

async function resetLaunchProfile() {
  if (!launchModel) return;
  const profile = $('profile').value;
  if (!(await confirmDialog(`将 Profile ${profile} 重置为 manifest 原始值？`, { title: '重置 Profile' }))) return;
  try {
    const modelEnc = encodeURIComponent(launchModel.id);
    const profEnc = encodeURIComponent(profile);
    await api(`/api/v1/models/${modelEnc}/profiles/${profEnc}/reset`, {
      method: 'POST',
      body: JSON.stringify({}),
    });
    clearAlert();
    await openLaunchDialog({ ...launchModel }, launchMode);
    await refresh();
  } catch (error) {
    showAlert(error.message);
  }
}

async function deleteLaunchProfile() {
  if (!launchModel) return;
  const profile = $('profile').value;
  if (profile === 'default') return showAlert('默认 Profile 不能删除。');
  if (!(await confirmDialog(`删除 Profile ${profile}？`, { title: '删除 Profile', danger: true }))) return;
  try {
    const modelEnc = encodeURIComponent(launchModel.id);
    const profEnc = encodeURIComponent(profile);
    await api(`/api/v1/models/${modelEnc}/profiles/${profEnc}`, { method: 'DELETE' });
    clearAlert();
    launchModel = {
      ...launchModel,
      profiles: (launchModel.profiles || []).filter(item => item !== profile),
    };
    await openLaunchDialog(launchModel, launchMode);
    await refresh();
  } catch (error) {
    showAlert(error.message);
  }
}

async function diffLaunchProfile() {
  if (!launchModel) return;
  const target = $('new-profile-name').value.trim();
  if (!target) return showAlert('请输入要对比的新 Profile 名称。');
  const left = $('profile').value;
  try {
    const result = await api(
      `/api/v1/models/${encodeURIComponent(launchModel.id)}/profiles/${encodeURIComponent(left)}/diff/${encodeURIComponent(target)}`
    );
    const output = $('profile-diff');
    output.classList.remove('hidden');
    output.textContent = result.changes?.length
      ? result.changes.map(change => `${change.change.padEnd(7)} ${change.field}: ${JSON.stringify(change.left)} → ${JSON.stringify(change.right)}`).join('\n')
      : '没有差异。';
  } catch (error) {
    showAlert(error.message);
  }
}

function shellQuote(value) {
  const text = String(value);
  if (/^[A-Za-z0-9_@%+=:,./-]+$/.test(text)) return text;
  return `'${text.replace(/'/g, `'\\''`)}'`;
}

function relativeToCwd(value, cwd) {
  if (cwd && value.startsWith(`${cwd}/`)) return `./${value.slice(cwd.length + 1)}`;
  return value;
}

function buildLaunchCommand(result) {
  const cwd = result.cwd || '';
  const env = Object.entries(result.env || {});
  const argv = result.argv || [];
  const lines = [];
  if (cwd) lines.push(`cd ${shellQuote(cwd)}`, '');
  for (const [key, value] of env) lines.push(`export ${key}=${shellQuote(value)}`);
  if (env.length) lines.push('');

  const args = argv.map(value => relativeToCwd(value, cwd));
  const groups = [];
  for (let index = 0; index < args.length; index += 1) {
    const argument = args[index];
    const next = args[index + 1];
    if (argument.startsWith('-') && next !== undefined && (!next.startsWith('-') || /^-\d/.test(next))) {
      groups.push([argument, next]);
      index += 1;
    } else {
      groups.push([argument]);
    }
  }
  const parts = groups.map(group => group.map(shellQuote).join(' '));
  const command = parts.map((part, index) => {
    const prefix = index === 0 ? '' : '  ';
    const suffix = index === parts.length - 1 ? '' : ' \\';
    return `${prefix}${part}${suffix}`;
  }).join('\n');
  lines.push(command);
  return lines.join('\n');
}

async function previewLaunchCommand() {
  if (!launchModel) return;
  const payload = { ...currentLaunchPayload() };
  const port = Number($('port').value);
  if (port) payload.port = port;
  try {
    const result = await api(`/api/v1/models/${launchModel.id}/preview`, {
      method: 'POST',
      body: JSON.stringify(payload),
    });
    const command = buildLaunchCommand(result);
    launchPreviewCommand = command;
    $('launch-preview-bar').classList.remove('hidden');
    const output = $('launch-preview-output');
    output.classList.remove('hidden');
    output.textContent = command;
  } catch (error) {
    showAlert(error.message);
  }
}

async function openLog(jobId) {
  currentLogJob = jobId;
  $('log-title').textContent = `任务 ${jobId}`;
  $('log-dialog').showModal();
  await loadLog({ force: true, follow: true });
  startLogPolling();
}

async function loadLog({ force = false, follow = null } = {}) {
  if (!currentLogJob || (logLoading && !force)) return;
  const content = $('log-content');
  const nearBottom = content.scrollTop + content.clientHeight >= content.scrollHeight - 32;
  const shouldFollow = follow ?? ($('follow-log')?.checked && nearBottom);
  logLoading = true;
  try {
    const parameters = new URLSearchParams({
      lines: '400',
      search: $('log-filter').value.trim(),
      errors_only: $('log-errors-only').checked ? 'true' : 'false',
    });
    $('log-download').href = `/api/v1/jobs/${currentLogJob}/logs?${parameters.toString()}&output_format=text`;
    const result = await api(`/api/v1/jobs/${currentLogJob}/logs?${parameters.toString()}`);
    content.replaceChildren();
    if (!result.path) {
      const line = document.createElement('div');
      line.className = 'log-line warning';
      line.textContent = '该任务没有运行时日志。请打开关联的启动任务查看 llama-server 输出。';
      content.append(line);
    } else if (!result.lines.length) {
      const line = document.createElement('div');
      line.className = 'log-line';
      line.textContent = '（空日志）';
      content.append(line);
    } else {
      for (const text of result.lines) {
        const line = document.createElement('div');
        line.className = `log-line${/error|failed|failure|exception|traceback|oom|out of memory/i.test(text) ? ' error' : /warn/i.test(text) ? ' warning' : ''}`;
        line.textContent = text;
        content.append(line);
      }
    }
    if (shouldFollow) content.scrollTop = content.scrollHeight;
  } catch (error) {
    content.textContent = error.message;
  } finally {
    logLoading = false;
  }
}

function stopLogPolling() {
  if (logTimer) clearInterval(logTimer);
  logTimer = null;
}

function startLogPolling() {
  stopLogPolling();
  if (!$('auto-log')?.checked) return;
  logTimer = setInterval(() => loadLog(), 1000);
}

function switchTab(name) {
  document.querySelectorAll('.tab-link').forEach(link => {
    link.classList.toggle('active', link.dataset.tab === name);
  });
  document.querySelectorAll('.tab-panel').forEach(panel => {
    panel.classList.toggle('active', panel.id === `tab-${name}`);
  });
  if (location.hash !== `#${name}`) history.replaceState(null, '', `#${name}`);
}

document.querySelectorAll('.tab-link').forEach(link => {
  link.addEventListener('click', event => {
    event.preventDefault();
    switchTab(link.dataset.tab);
  });
});

function openDemo(kind) {
  const active = modelRows.filter(model => model.active_job?.port);
  if (kind === 'image') {
    const h3 = active.find(model => (model.capabilities || []).includes('image_gen'));
    if (!h3) return showAlert('请先在「模型」页启动 H3 Image');
    window.open(`${location.protocol}//${location.hostname}:${h3.active_job.port}/`, '_blank', 'noopener,noreferrer');
    return;
  }
  if (!active.length) return showAlert('请先在「模型」页启动一个模型');
  window.open(liteWebUiUrl(active[0]), '_blank', 'noopener,noreferrer');
}

function scheduleRefresh() {
  if (timer) clearInterval(timer);
  timer = setInterval(refresh, 2500);
}

$('refresh').onclick = async () => {
  try {
    await api('/api/v1/models/scan', { method: 'POST' });
  } catch (_) {}
  refresh();
};
$('settings').onclick = openSettings;
$('settings-close').onclick = () => $('settings-dialog').close();
$('validate-model-root').onclick = validateModelRoot;
$('save-model-root').onclick = saveModelRoot;
$('theme-toggle').onclick = () => {
  applyTheme(document.documentElement.dataset.theme === 'light' ? 'dark' : 'light');
};
$('show-invalid').onchange = () => renderModels(modelRows, currentConfig);
$('model-search').addEventListener('input', () => renderModels(modelRows, currentConfig));
$('capability-filter').addEventListener('change', () => renderModels(modelRows, currentConfig));
$('status-filter').addEventListener('change', () => renderModels(modelRows, currentConfig));
$('open-settings').onclick = openSettings;
$('save-model-limit').onclick = saveModelLimit;
$('lite-webui-reload').onclick = () => {
  const frame = $('lite-webui-frame');
  if (currentDemoUrl) frame.src = currentDemoUrl;
};
$('profile').onchange = event => applyLaunchProfile(event.target.value);
$('launch-submit').onclick = submitLaunchDialog;
$('launch-save-profile').onclick = saveLaunchProfile;
$('launch-duplicate-profile').onclick = duplicateLaunchProfile;
$('launch-reset-profile').onclick = resetLaunchProfile;
$('launch-delete-profile').onclick = deleteLaunchProfile;
$('launch-diff-profile').onclick = diffLaunchProfile;
$('launch-preview').onclick = previewLaunchCommand;
for (const [checkId] of TOGGLE_NUMBER_FIELDS) {
  if ($(checkId)) $(checkId).onchange = syncLaunchFieldStates;
}
if ($('parallel')) {
  $('parallel').addEventListener('input', syncLaunchFieldStates);
  $('parallel').addEventListener('change', syncLaunchFieldStates);
}
document.querySelectorAll('#parallel-pills .np-pill').forEach(btn => {
  btn.addEventListener('click', () => selectParallelTier(Number(btn.dataset.np)));
});
if ($('mtp')) $('mtp').onchange = onSpecTypeChanged;
if ($('enable-sampling')) $('enable-sampling').onchange = syncLaunchFieldStates;
$('copy-launch-command').onclick = () => {
  if (launchPreviewCommand) copyText(launchPreviewCommand, $('copy-launch-command'));
};
$('launch-cancel').onclick = () => $('launch-dialog').close();
$('model-dialog-close').onclick = () => $('model-dialog').close();
$('confirm-ok').onclick = () => closeConfirm(true);
$('confirm-cancel').onclick = () => closeConfirm(false);
$('confirm-dialog').addEventListener('cancel', event => {
  event.preventDefault();
  closeConfirm(false);
});
$('confirm-dialog').addEventListener('close', () => {
  if (confirmResolve) {
    confirmResolve(false);
    confirmResolve = null;
  }
});
$('launch-force').onchange = async event => {
  if (event.target.checked) {
    event.target.checked = await confirmDialog(
      '超过配置的模型数量上限启动？请确认 OS/CMM 内存充足。',
      { title: '强制启动' },
    );
  }
};
$('reload-log').onclick = () => loadLog({ force: true, follow: Boolean($('follow-log')?.checked) });
$('log-filter').oninput = () => loadLog({ force: true });
$('log-errors-only').onchange = () => loadLog({ force: true });
$('close-log').onclick = () => $('log-dialog').close();
$('auto-log').onchange = startLogPolling;
$('log-dialog').addEventListener('close', stopLogPolling);
$('registry-refresh').onclick = async () => {
  try {
    await api('/api/v1/registry/refresh', { method: 'POST' });
    await refresh();
  } catch (error) {
    showAlert(error.message);
  }
};
$('registry-filter').onchange = () => {
  const filter = $('registry-filter').value;
  renderRegistry(lastRegistryModels, lastRegistryInfo, lastRegistryDownloads);
};

document.querySelectorAll('[data-demo]').forEach(button => {
  button.addEventListener('click', () => openDemo(button.dataset.demo));
});

applyTheme(localStorage.getItem('axmm.theme') || 'light');

const initialTab = location.hash.slice(1);
if (initialTab && document.getElementById(`tab-${initialTab}`)) switchTab(initialTab);

async function bootstrap() {
  try {
    await api('/api/v1/config');
  } catch (error) {
    showAlert(error.message);
  }
  refresh();
  scheduleRefresh();
}
bootstrap();
