/* 网页版 ICO 图标生成器
 *
 * 安全约定：
 * - 所有文件名等用户可控内容一律走 textContent / createElement，
 *   不使用 innerHTML 拼接，避免 XSS；
 * - 图片在浏览器内先做尺寸/像素上限检查，再决定是否上传给本地服务。
 */
'use strict';

const $ = (id) => document.getElementById(id);

const ALL_SIZES = [16, 24, 32, 48, 64, 128, 256];
const MAX_EDGE = 8192;
const MAX_PIXELS = 40e6; // 前端先挡一道，减少无效请求

let selected = new Set([16, 32, 48, 256]);
let currentFile = null;
let currentImage = null;   // ImageBitmap / HTMLImageElement
let currentObjectUrl = null;
let fileSelectionVersion = 0;
let mergedBlobUrl = null;
let siteAssetsBlobUrl = null;
let bundleBlobUrl = null;
let generating = false;
let generationAuthRequired = false;

/* ---------- 服务探测 ---------- */
async function checkServer() {
  try {
    const resp = await fetch('/api/health', { cache: 'no-store' });
    const data = await resp.json();
    setBadge('服务已就绪 v' + data.version, 'ok');
    // 版本号单一来源是后端 /api/health，页面不硬编码，发版不再漏改
    document.title = 'IcoGenerator · ICO 图标生成器 v' + data.version;
    generationAuthRequired = Boolean(data.generation_auth_required);
    $('remoteAuth').hidden = !generationAuthRequired;
    if (generationAuthRequired) {
      $('generationToken').value = sessionStorage.getItem('icogen-generation-token') || '';
      if ($('generationToken').value) setMsg('authMsg', '已恢复本次会话的生成令牌', 'ok');
    }
  } catch (e) {
    setBadge('未连接到本地服务', 'err');
  }
}

function generationHeaders(extra = {}) {
  const headers = { ...extra };
  if (!generationAuthRequired) return headers;
  const token = $('generationToken').value.trim();
  if (token) headers.Authorization = 'Bearer ' + token;
  return headers;
}

function saveGenerationToken() {
  const token = $('generationToken').value.trim();
  if (!token) {
    sessionStorage.removeItem('icogen-generation-token');
    setMsg('authMsg', '已清除生成令牌', 'ok');
    return;
  }
  sessionStorage.setItem('icogen-generation-token', token);
  setMsg('authMsg', '生成令牌已保存到当前会话', 'ok');
}

function setBadge(text, kind) {
  const el = $('statusBadge');
  el.textContent = text;
  el.className = 'badge' + (kind ? ' ' + kind : '');
}

function setMsg(id, text, kind) {
  const el = $(id);
  el.textContent = text || '';
  el.className = 'msg' + (kind ? ' ' + kind : '');
}

/* ---------- 尺寸选择 ---------- */
function buildSizes() {
  const box = $('sizes');
  box.textContent = '';
  ALL_SIZES.forEach((size) => {
    const label = document.createElement('label');
    label.className = 'size';

    const input = document.createElement('input');
    input.type = 'checkbox';
    input.value = size;
    input.checked = selected.has(size);
    input.addEventListener('change', () => {
      if (input.checked) selected.add(size);
      else selected.delete(size);
      updateGenButton();
    });

    const text = document.createElement('span');
    text.textContent = size + '×' + size;

    label.appendChild(input);
    label.appendChild(text);
    box.appendChild(label);
  });
}

const PRESETS = {
  favicon: { label: 'favicon', sizes: [16, 32, 48] },
  windows: { label: 'Windows 程序', sizes: [16, 24, 32, 48, 64, 256] },
  full:    { label: '完整尺寸集', sizes: ALL_SIZES },
  small:   { label: '轻量', sizes: [16, 32] },
  mobile:  { label: '移动端 / PWA', sizes: [48, 64, 128, 256] },
};

function buildPresets() {
  const box = $('presets');
  box.textContent = '';
  Object.keys(PRESETS).forEach((key) => {
    const btn = document.createElement('button');
    btn.className = 'chip';
    btn.textContent = PRESETS[key].label;
    btn.addEventListener('click', () => {
      selected = new Set(PRESETS[key].sizes);
      $('sizes').querySelectorAll('input').forEach((input) => {
        input.checked = selected.has(Number(input.value));
      });
      updateGenButton();
      if (!generating) setMsg('genMsg', '已选择预设：' + PRESETS[key].label, 'ok');
    });
    box.appendChild(btn);
  });
}

function updateGenButton() {
  $('btnGen').disabled = generating || !currentFile || selected.size === 0;
}

/* 分级提示（docs/06 调研记录 5.1）：
   服务端返回 hints[{level, code, message}]，前端按 level 决定样式，
   不匹配中文文案——文案可改，level 与 code 稳定。 */
function renderWarnings(data) {
  const box = $('warnings');
  box.textContent = '';
  if (!data) return;

  const add = (text, level) => {
    const line = document.createElement('p');
    line.className = 'hint ' + (level || 'warn');
    line.textContent = text;
    box.appendChild(line);
  };

  const hints = data.hints;
  if (hints && hints.length) {
    hints.forEach((hint) => add(hint.message, hint.level));
    return;
  }

  // 兜底：旧版服务端只回 analysis 字段
  const analysis = data.analysis || data;
  if (analysis.will_upscale) {
    add('源图较小，以下尺寸会被放大：' + analysis.upscaled_targets.join('、') + '，可能变模糊。');
  }
  if (analysis.opaque_source) {
    add('源图不含透明通道（常见于 JPEG），生成的 PNG 变体背景将不透明。');
  }
  if (analysis.cost) add(analysis.cost, 'info');
}

/* ---------- 选图 ---------- */
async function handleFile(file) {
  const version = ++fileSelectionVersion;
  currentFile = null;
  currentImage = null;
  if (currentObjectUrl) {
    URL.revokeObjectURL(currentObjectUrl);
    currentObjectUrl = null;
  }
  updateGenButton();
  if (!file) return;
  setMsg('fileMsg', '');

  if (!/^image\//.test(file.type) && !/\.(jpe?g|png|gif|bmp|webp|tiff?|svg)$/i.test(file.name)) {
    setMsg('fileMsg', '请选择图片文件', 'err');
    return;
  }
  if (file.size > 20 * 1024 * 1024) {
    setMsg('fileMsg', '文件过大（上限 20MB）', 'err');
    return;
  }

  const url = URL.createObjectURL(file);
  const img = new Image();
  img.onload = () => {
    if (version !== fileSelectionVersion) {
      URL.revokeObjectURL(url);
      return;
    }
    const edge = Math.max(img.naturalWidth, img.naturalHeight);
    if (edge > MAX_EDGE || img.naturalWidth * img.naturalHeight > MAX_PIXELS) {
      URL.revokeObjectURL(url);
      setMsg('fileMsg', '图片尺寸过大（' + img.naturalWidth + '×' + img.naturalHeight + '）', 'err');
      return;
    }
    currentObjectUrl = url;
    currentFile = file;
    currentImage = img;
    setMsg('fileMsg', '已选择：' + file.name + '（' + img.naturalWidth + '×' + img.naturalHeight + '）', 'ok');
    updateGenButton();
  };
  img.onerror = () => {
    URL.revokeObjectURL(url);
    if (version !== fileSelectionVersion) return;
    setMsg('fileMsg', '无法解码该图片，请更换文件', 'err');
  };
  img.src = url;
}

function arrayBufferToBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  let binary = '';
  const chunk = 0x8000; // 分块避免 apply 参数过多爆栈
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

/* ---------- 生成 ---------- */
async function generate() {
  if (generating || !currentFile || selected.size === 0) return;
  if (generationAuthRequired && !$('generationToken').value.trim()) {
    setMsg('genMsg', '请先在左侧输入生成令牌', 'err');
    return;
  }

  generating = true;
  updateGenButton();
  setMsg('genMsg', '生成中…', 'busy');

  try {
    const file = currentFile;
    const sourceImage = currentImage;
    const payload = {
      filename: file.name,
      sizes: Array.from(selected).sort((a, b) => a - b),
      fit_mode: $('fit').value,
      output_name: 'favicon.ico',
      include_maskable: $('includeMaskable').checked,
      safe_zone: $('safeZone').value,
      padding: $('padding') ? (Number($('padding').value) || 0) : 0,
      trim: $('trim') ? $('trim').checked : false,
      trim_margin: $('trimMargin') ? (Number($('trimMargin').value) || 0) : 0,
      background: $('background').value,
      opaque_pad: $('padOpaque').checked,
      bitmap_format: $('bitmapFormat') ? $('bitmapFormat').value : 'bmp',
      asset_set: $('assetSet') ? $('assetSet').value : 'full',
      image_base64: arrayBufferToBase64(await file.arrayBuffer()),
    };

    const resp = await fetch('/api/generate', {
      method: 'POST',
      headers: generationHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(payload),
    });
    const data = await resp.json();
    if (!resp.ok || !data.ok) throw new Error(data.error || ('HTTP ' + resp.status));

    if (mergedBlobUrl) URL.revokeObjectURL(mergedBlobUrl);
    mergedBlobUrl = URL.createObjectURL(base64ToBlob(data.ico_base64, 'image/x-icon'));
    const sizes = data.sizes.map((size) => Array.isArray(size) ? size[0] : size);
    renderPreview(data.previews, sizes, payload.include_maskable, data.maskable_preview, sourceImage);
    renderWarnings(data);
    $('btnSaveBundle').onclick = () => downloadBundle(payload);
    refreshSiteAssetsButton(payload);
    $('resultCard').hidden = false;
    setMsg('genMsg', '生成成功：' + data.sizes.length + ' 个尺寸（' + data.size + ' 字节）', 'ok');
  } catch (e) {
    setMsg('genMsg', '生成失败：' + e.message, 'err');
  } finally {
    generating = false;
    updateGenButton();
  }
}

function base64ToBlob(b64, type) {
  const binary = atob(b64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
  return new Blob([bytes], { type: type });
}

/* 真实像素瓦片：直接展示服务端从生成 ICO 解码出的帧。 */
function renderActualTiles(previews, sizes) {
  const box = $('actualTiles');
  if (!box) return;
  box.textContent = '';
  const small = sizes.filter((s) => s <= 48);
  if (!small.length) return;

  const head = document.createElement('small');
  head.className = 'actual-head';
  head.textContent = '实际像素（未放大）';
  box.appendChild(head);

  small.forEach((size) => {
    const src = previews && previews[String(size)];
    if (!src) return;
    const cell = document.createElement('div');
    cell.className = 'tile actual';

    const img = document.createElement('img');
    img.className = 'tile-img';
    img.src = src;
    img.width = size;
    img.height = size;
    img.alt = size + '×' + size + ' 实际像素预览';

    const label = document.createElement('small');
    label.textContent = size + '×' + size;

    cell.appendChild(img);
    cell.appendChild(label);
    box.appendChild(cell);
  });
}

function drawFallbackPreview(canvas, sourceImage, px) {
  const ctx = canvas.getContext('2d');
  const w = sourceImage.naturalWidth;
  const h = sourceImage.naturalHeight;
  const side = Math.min(w, h);
  ctx.drawImage(sourceImage, (w - side) / 2, (h - side) / 2, side, side, 0, 0, px, px);
}

function renderPreview(previews, sizes, showMaskable = false, maskablePreview = null, sourceImage = null) {
  const box = $('preview');
  box.textContent = '';
  renderActualTiles(previews, sizes);

  const maxTile = 56;
  const items = showMaskable ? [...sizes, 'maskable'] : sizes;

  items.forEach((item) => {
    const cell = document.createElement('div');
    cell.className = 'tile';

    const px = Math.min(typeof item === 'number' ? item : 256, maxTile);
    const src = item === 'maskable' ? maskablePreview : (previews && previews[String(item)]);
    if (src) {
      const img = document.createElement('img');
      img.className = 'tile-img';
      img.src = src;
      img.width = px;
      img.height = px;
      img.alt = item === 'maskable' ? 'maskable 安全区预览' : item + '×' + item + ' 预览';
      cell.appendChild(img);
    } else if (sourceImage) {
      const canvas = document.createElement('canvas');
      canvas.width = px;
      canvas.height = px;
      drawFallbackPreview(canvas, sourceImage, px);
      cell.appendChild(canvas);
    }

    if (item === 'maskable') {
      cell.classList.add('maskable');
    }

    const label = document.createElement('small');
    label.textContent = item === 'maskable' ? 'maskable 安全区' : item + '×' + item;

    cell.appendChild(label);
    box.appendChild(cell);
  });
}

/* ---------- 导出 ---------- */
function triggerDownload(url, filename) {
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
}

$('btnSaveIco').addEventListener('click', () => {
  if (mergedBlobUrl) {
    triggerDownload(mergedBlobUrl, 'favicon.ico');
    setMsg('saveMsg', '已开始下载多尺寸 ICO', 'ok');
  }
});

async function downloadBundle(payload) {
  $('exportButtons').disabled = true;
  setMsg('saveMsg', '正在打包全部尺寸…', 'busy');
  try {
    const resp = await fetch('/api/bundle', {
      method: 'POST',
      headers: generationHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(payload),
    });
    if (!resp.ok) {
      const detail = await resp.json().catch(() => null);
      throw new Error((detail && detail.error) || ('HTTP ' + resp.status));
    }
    // 真正的 ZIP：由服务端用 zipfile 打包，产物与桌面版「保存全部尺寸」一致。
    const blob = await resp.blob();
    if (bundleBlobUrl) URL.revokeObjectURL(bundleBlobUrl);
    bundleBlobUrl = URL.createObjectURL(blob);
    triggerDownload(bundleBlobUrl, 'icons.zip');
    setMsg('saveMsg', '已开始下载全部尺寸 ZIP（每个尺寸一个独立 ICO）', 'ok');
  } catch (e) {
    setMsg('saveMsg', '导出失败：' + e.message, 'err');
  } finally {
    $('exportButtons').disabled = false;
  }
}

function refreshSiteAssetsButton(payload) {
  const btn = $('btnSaveSiteAssets');
  if (!btn) return;
  btn.disabled = !mergedBlobUrl;
  btn.onclick = async () => {
    if (!payload) return;
    $('exportButtons').disabled = true;
    setMsg('saveMsg', '正在生成站点物料包…', 'busy');
    try {
      const resp = await fetch('/api/site-assets', {
        method: 'POST',
        headers: generationHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({
          ...payload,
          name: $('siteAppName').value.trim() || 'My App',
          theme_color: $('siteThemeColor').value,
          asset_base_path: $('siteAssetBasePath').value.trim(),
        }),
      });
      if (!resp.ok) {
        const detail = await resp.json().catch(() => null);
        throw new Error((detail && detail.error) || ('HTTP ' + resp.status));
      }
      const blob = await resp.blob();
      if (siteAssetsBlobUrl) URL.revokeObjectURL(siteAssetsBlobUrl);
      siteAssetsBlobUrl = URL.createObjectURL(blob);
      triggerDownload(siteAssetsBlobUrl, 'site-assets.zip');
      setMsg('saveMsg', '已开始下载站点物料包', 'ok');
    } catch (e) {
      setMsg('saveMsg', '站点物料包失败：' + e.message, 'err');
    } finally {
      $('exportButtons').disabled = false;
    }
  };
}

/* ---------- 事件绑定 ---------- */
$('drop').addEventListener('click', () => $('file').click());
$('drop').addEventListener('keydown', (e) => {
  if (e.key === 'Enter' || e.key === ' ') {
    e.preventDefault();
    $('file').click();
  }
});
$('file').addEventListener('change', (e) => handleFile(e.target.files[0]));

['dragenter', 'dragover'].forEach((evt) =>
  $('drop').addEventListener(evt, (e) => {
    e.preventDefault();
    $('drop').classList.add('over');
  })
);
['dragleave', 'drop'].forEach((evt) =>
  $('drop').addEventListener(evt, (e) => {
    e.preventDefault();
    $('drop').classList.remove('over');
  })
);
$('drop').addEventListener('drop', (e) => {
  if (e.dataTransfer.files && e.dataTransfer.files[0]) handleFile(e.dataTransfer.files[0]);
});

$('btnGen').addEventListener('click', generate);
$('saveGenerationToken').addEventListener('click', saveGenerationToken);
$('generationToken').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') saveGenerationToken();
});

buildPresets();
buildSizes();
refreshSiteAssetsButton(null);
checkServer();
