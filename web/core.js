'use strict';

/* 脚本构建标记：排查「按钮在、点了没反应」时先确认浏览器加载的是不是这一版 */
window.__APP_BUILD__ = '2026-12-23.2';

/* 半新半旧的页面（新 app.js 配旧缓存 HTML，或反过来）会缺元素。
   以前第一处 $('#缺的').onclick = … 就抛 TypeError，整段脚本当场中断，
   后面所有绑定（选文件夹 / 导出标题清空 / 扫描并分析 / 最近项目删除）全丢。
   缺失元素一律返回一个游离 div：属性赋值是安全的空操作，脚本继续跑完。 */
const _MISSING = new Set();
const $ = (s) => {
  const el = document.querySelector(s);
  if (el) return el;
  if (!_MISSING.has(s)) {
    _MISSING.add(s);
    try { console.warn('[枫的瞬剪] 页面缺少元素：' + s + '（强制刷新一次可恢复完整界面）'); } catch (e) { /* 忽略 */ }
  }
  return document.createElement('div');
};
const $$ = (s) => Array.from(document.querySelectorAll(s));

const S = {
  ready: false, name: '', total: 0, eps: [], beats: [], highlights: [],
  endings: [], endhook: null,
  plan: null, win: new Set(), drop: new Set(), hook: null,
  endMode: 'auto', tightness: 0,
  view: { t0: 0, t1: 1 }, hover: -1, drag: null, moved: 0,
  logo: '', overlay: '', endframe: '',
  batch: {}, batchEnd: {}, bendCands: {}, hkHide: new Set(), hkAdd: [], hkFilter: 'all',
  hkPrefs: { enabled: {}, weight: {} },
  hkShift: {}, endShift: {},
  batchAlloc: 'total', batchTotal: 20, outdir: '', outShown: '', nameTpl: '',
  scanPending: false,
  hookMeta: {}, hookLimit: 100,
  hookFeedback: {},          // 误判样本索引：hkId -> good/bad
  pipeOn: false, pipeStat: null,
  auto: { deep: false, plan: null, topics: [], stats: null },
  hl: { plan: null, target: 600, endMode: 'auto', endKey: '', tail: 'auto' },
  target: 360, lead: 1, tailMode: 'auto', tailFixed: 2, efVideoDur: 0, jobTimer: null, saveTimer: null,
  jobStream: null, lastJobId: '',
  exporting: false, paused: false, cancelling: false,
};

/* ── 基础 ─────────────────────────────────────────── */
async function api(path, body, method = 'POST') {
  const opt = { method, headers: {} };
  if (body !== undefined) { opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(body); }
  const r = await fetch(path, opt);
  const t = await r.text();
  let d = null;
  try { d = t ? JSON.parse(t) : null; } catch (e) { d = { detail: t }; }
  if (!r.ok) {
    const err = new Error((d && d.detail) || ('请求失败 ' + r.status));
    err.status = r.status;
    err.code = r.headers.get('X-Drama-Code') || '';
    throw err;
  }
  return d;
}

/* 后端任务进入 FIFO 队列；未完成任务返回的 job_id 用来精准跟踪本次请求，
   队列已在后端排队，这里仍保留「正在跑」重试兼容旧服务。 */
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function apiStart(path, body, label) {
  let told = false;
  for (let i = 0; i < 300; i++) {
    try {
      const r = await api(path, body);
      S.lastJobId = (r && r.job_id) || '';
      return r;
    } catch (e) {
      if (!/正在跑/.test(e.message)) throw e;
      let j = null;
      try { j = await api('/api/job', undefined, 'GET'); } catch (x) { /* 忽略 */ }
      const cur = (j && j.msg) || '处理中';
      $('#pmsg').textContent = (label || '操作') + ' 排队中 · 当前任务：' + cur + '（完成后自动继续）';
      $('#globalbar').classList.add('on');
      if (!told) { toast('正在处理：' + cur + '，完成后再' + (label || '继续'), true); told = true; }
      await sleep(2000);
    }
  }
  throw new Error('任务一直没结束，刷新页面后重试');
}

function fmt(s) {
  s = Math.max(0, Math.round(s));
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
  return h ? h + ':' + String(m).padStart(2, '0') + ':' + String(x).padStart(2, '0')
           : m + ':' + String(x).padStart(2, '0');
}
/* 带一位小数的分:秒——微调 0.5 秒时整秒显示看不出变化 */
function fmt1(s) {
  s = Math.max(0, s);
  const m = Math.floor(s / 60), x = s - m * 60;
  return m + ':' + (x < 10 ? '0' : '') + x.toFixed(1);
}
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
}
function toast(msg, bad) {
  // 这里必须直接查 DOM：#toast 是按需创建的，用容错版 $() 会拿到游离节点
  let el = document.getElementById('toast');
  if (!el) {
    el = document.createElement('div'); el.id = 'toast';
    el.style.cssText = 'position:fixed;left:50%;bottom:28px;transform:translateX(-50%);' +
      'background:#1c2331;border:1px solid #334056;color:#dfe6f4;padding:9px 16px;border-radius:9px;' +
      'font-size:12.5px;z-index:300;box-shadow:0 10px 30px rgba(0,0,0,.5);transition:.2s;opacity:0';
    document.body.appendChild(el);
  }
  el.textContent = msg;
  el.style.borderColor = bad ? '#5a2f38' : '#334056';
  el.style.opacity = 1;
  clearTimeout(el._t);
  el._t = setTimeout(() => (el.style.opacity = 0), 2600);
}

/* ── 任务轮询 / SSE 推送 ───────────────────────────── */
/* 扫描统一收尾：以前任务报错时 watchJob 直接 return，onDone 不执行，
   #btnScan 一直是 disabled —— 重新导入时看着就像「按钮坏了」。
   现在不管成功 / 失败 / 排队超时，都从这里把按钮和遮罩恢复。 */
function endScan() {
  if (!S.scanPending) return;
  S.scanPending = false;
  $('#btnScan').disabled = false;
  impHide();
}
const PHASE_LABEL = { queued: '排队中', index: '分集与字幕', ocr: '画面字幕识别',
  acts: '画面动作扫描', analyze: '剧情分析', done: '完成', error: '出错' };
function closeJobStream() {
  if (S.jobStream) {
    try { S.jobStream.close(); } catch (e) { /* 忽略 */ }
    S.jobStream = null;
  }
}
function watchJob(onDone, onFail, onCancel) {
  clearInterval(S.jobTimer);
  S.jobTimer = null;
  closeJobStream();
  $('#globalbar').classList.add('on');
  let finished = false;
  const handle = (j) => {
    if (finished || !j) return;
    const pct = j.progress || 0;
    // 导出任务：按钮跟着后端状态走（暂停 / 继续 / 正在取消），
    // 重复点、取消后再刷新都不会让界面和后端对不上
    if (j.cancel_supported) exportUi(true, { paused: j.paused, cancelling: j.cancel_requested });
    $('#progBar').style.width = pct + '%';
    $('#globalbar').style.width = pct + '%';
    $('#pmsg').textContent = j.msg || '';
    // 导入遮罩上显示当前阶段（index / ocr / acts / analyze），
    // 几十集时用户能一眼看出卡在哪一步，而不是只有一个百分比
    if (S.scanPending && $('#impSub')) {
      $('#impSub').textContent = (PHASE_LABEL[j.phase] || '处理中') + ' · ' + (j.msg || '');
    }
    if (j.state === 'done' || j.state === 'error' || j.state === 'cancelled') {
      finished = true;
      clearInterval(S.jobTimer);
      S.jobTimer = null;
      closeJobStream();
      endScan();
      impHide();
      $('#globalbar').classList.remove('on');
      exportUi(false);
      // 取消停在当前进度上，不装成 100%，也不清零——用户能看到停在哪
      $('#progBar').style.width = j.state === 'done' ? '100%'
        : (j.state === 'cancelled' ? pct + '%' : '0');
      if (j.state === 'cancelled') {
        $('#pmsg').textContent = j.msg || '已取消，未保留未完成文件';
        toast('已取消导出：未完成的文件已删除');
        onCancel && onCancel();
        return;
      }
      if (j.state === 'error') {
        $('#pmsg').textContent = '出错：' + j.msg;
        toast(j.msg, true);
        if (onFail) onFail(j.msg);
        return;
      }
      $('#pmsg').textContent = '完成';
      onDone && onDone(j.result);
    }
  };
  // 只跟踪本次请求对应的 job_id：后端排队后 /api/job 默认返回当前任务，
  // 不指定 id 会看到别的任务的进度。
  const jid = S.lastJobId || '';
  const qs = jid ? '?job_id=' + encodeURIComponent(jid) : '';
  const poll = async () => {
    let j;
    try { j = await api('/api/job' + qs, undefined, 'GET'); } catch (e) { return; }
    handle(j);
  };
  const startPolling = () => {
    if (S.jobTimer || finished) return;
    poll();
    S.jobTimer = setInterval(poll, 700);
  };
  if (window.EventSource) {
    try {
      const es = new EventSource('/api/job/stream' + qs);
      S.jobStream = es;
      es.onmessage = (ev) => {
        try { handle(JSON.parse(ev.data)); } catch (e) { /* 忽略坏帧 */ }
      };
      es.onerror = () => {
        // SSE 断开就切轮询兜底，不让任务进度卡住
        if (S.jobStream === es) closeJobStream();
        startPolling();
      };
    } catch (e) { startPolling(); }
  } else {
    startPolling();
  }
}
