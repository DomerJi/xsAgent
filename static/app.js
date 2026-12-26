const $ = s => document.querySelector(s);
const GENERAL = '';  // 普通对话：不访问本地文件
let grants = [];
const openTasks = new Set();
let shellMode = '';
let busy = false;
let me = null;         // 当前登录用户
let canManage = false; // 是否可以管理本地文件夹任务（管理员）

// ---------------------------------------------------------------- 对话记录：保存在服务端，按用户、按任务隔离
// store.rounds 只是当前页面的缓存；summary 是每个任务的轮数和待审批。
let store = {active: GENERAL, rounds: {}, summary: {}};

function roundsOf(key) { return store.rounds[key] || (store.rounds[key] = []); }

function activeKeyStorage() { return 'agent_active_task_' + (me ? me.id : ''); }

async function loadHistory(key) {
  const data = await getJSON('/history?task_key=' + encodeURIComponent(key));
  store.rounds[key] = (data.rounds || []).map(r => Object.assign(r, {id: r.thread_id}));
  return store.rounds[key];
}

async function refreshTasks() {
  const data = await getJSON('/tasks');
  store.summary = data.summary || {};
  applyWorkspace(data);
}

function findRound(id) {
  for (const [key, list] of Object.entries(store.rounds)) {
    const round = list.find(r => r.id === id);
    if (round) return {key, round};
  }
  return null;
}

function updateRound(id, patch) {
  const hit = findRound(id);
  if (!hit) return;
  Object.assign(hit.round, patch);
  if (hit.key === store.active) replaceRoundNode(hit.round);
}

function taskName(key) {
  if (key === GENERAL) return '普通对话';
  return key.split('/').filter(Boolean).pop() || key;
}

function grantOf(key) { return grants.find(g => g.path === key); }

const MODE_LABEL = {read: '可读', readwrite: '可写', none: '禁止读写'};
const APPROVAL_LABEL = {auto: '全部允许', smart: '智能询问', always: '每次询问'};

function makeSelect(options, value, onChange) {
  const select = el('select');
  Object.entries(options).forEach(([key, label]) => {
    const option = el('option', '', label);
    option.value = key;
    if (key === value) option.selected = true;
    select.appendChild(option);
  });
  select.addEventListener('click', e => e.stopPropagation());
  select.addEventListener('change', e => { e.stopPropagation(); onChange(select.value, select); });
  return select;
}

async function updateGrant(grant, patch, select) {
  if (patch.approval === 'auto' && !confirm('全部允许后，这个任务里的写文件和执行命令都不再询问你。\n文件夹范围限制和危险命令拦截仍然有效。确定吗？')) {
    select.value = grant.approval;
    return;
  }
  try {
    applyWorkspace(await postJSON('/workspace/update', Object.assign({path: grant.path}, patch)));
    workspaceMsg('已更新“' + taskName(grant.path) + '”的设置。');
  } catch (e) {
    workspaceMsg('更新失败：' + e.message, true);
    renderTasks();
  }
}

// ---------------------------------------------------------------- 工具函数
async function api(path, opts) {
  const r = await fetch(path, Object.assign({credentials: 'same-origin'}, opts || {}));
  const data = await r.json().catch(() => ({}));
  if (r.status === 401 && !path.startsWith('/auth/')) {
    me = null;
    cloudState = null;
    renderCloudSwitch();
    renderUserBox();
    showLogin('登录已失效，请重新登录。');
    throw new Error('请先登录');
  }
  if (!r.ok) throw new Error(data.detail || ('HTTP ' + r.status));
  return data;
}
const getJSON = path => api(path);
const postJSON = (path, body) => api(path, {
  method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body || {})
});

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function escapeHtml(text) {
  return String(text)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function renderInline(text) {
  return String(text)
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/__([^_]+)__/g, '<strong>$1</strong>')
    .replace(/\*([^*]+)\*/g, '<em>$1</em>')
    .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>')
    .replace(/\[([^\]]+)\]\((\/toolkits\/exports\/[A-Za-z0-9_\-]+\.xlsx)\)/g, '<a href="$2" download>$1</a>');
}

function renderMarkdown(src) {
  let raw = String(src || '').replace(/\r\n/g, '\n').trim();
  const wrapped = raw.match(/^```(?:markdown|md)?\n([\s\S]*?)\n```$/i);
  if (wrapped) raw = wrapped[1];
  const escaped = escapeHtml(raw);
  const fences = [];
  let html = escaped.replace(/```([\s\S]*?)```/g, (_, code) => {
    const cleaned = code.replace(/^\w+\n/, '');
    fences.push('<pre><code>' + cleaned.replace(/^\n/, '') + '</code></pre>');
    return '@@FENCE' + (fences.length - 1) + '@@';
  });
  html = html.replace(/^###### (.*)$/gm, '<h4>$1</h4>')
    .replace(/^##### (.*)$/gm, '<h4>$1</h4>')
    .replace(/^#### (.*)$/gm, '<h4>$1</h4>')
    .replace(/^### (.*)$/gm, '<h3>$1</h3>')
    .replace(/^## (.*)$/gm, '<h2>$1</h2>')
    .replace(/^# (.*)$/gm, '<h1>$1</h1>')
    .replace(/^---$/gm, '<hr>')
    .replace(/^&gt; (.*)$/gm, '<blockquote>$1</blockquote>');

  const lines = html.split('\n');
  const out = [];
  let listType = null;
  let tableRows = [];
  const closeList = () => {
    if (listType) { out.push(listType === 'ol' ? '</ol>' : '</ul>'); listType = null; }
  };
  const flushTable = () => {
    if (!tableRows.length) return;
    const parsed = tableRows
      .filter(row => !/^\s*\|?[\s:|-]+$/.test(row))
      .map(row => row.replace(/^\||\|$/g, '').split('|').map(cell => renderInline(cell.trim())));
    if (parsed.length) {
      out.push('<table>');
      parsed.forEach((cells, idx) => {
        const tag = idx === 0 ? 'th' : 'td';
        out.push('<tr>' + cells.map(cell => '<' + tag + '>' + cell + '</' + tag + '>').join('') + '</tr>');
      });
      out.push('</table>');
    }
    tableRows = [];
  };
  lines.forEach((line, idx) => {
    if (/^\s*\|.+\|\s*$/.test(line)) {
      closeList();
      tableRows.push(line);
      return;
    }
    flushTable();
    const ul = line.match(/^[-*] (.*)$/);
    const ol = line.match(/^\d+[\.\)] (.*)$/);
    if (ul) {
      if (listType !== 'ul') { closeList(); out.push('<ul>'); listType = 'ul'; }
      out.push('<li>' + renderInline(ul[1]) + '</li>');
      return;
    }
    if (ol) {
      if (listType !== 'ol') { closeList(); out.push('<ol>'); listType = 'ol'; }
      out.push('<li>' + renderInline(ol[1]) + '</li>');
      return;
    }
    if (!line.trim()) {
      const next = lines.slice(idx + 1).find(item => item.trim());
      const nextUl = next && /^[-*] /.test(next);
      const nextOl = next && /^\d+[\.\)] /.test(next);
      if ((listType === 'ul' && nextUl) || (listType === 'ol' && nextOl)) return;
      closeList();
      out.push('');
      return;
    }
    closeList();
    if (/^<h[1-4]>/.test(line)) {
      out.push(line.replace(/^(<h[1-4]>)([\s\S]*)(<\/h[1-4]>)$/, (_, open, text, close) => open + renderInline(text) + close));
    } else if (/^<blockquote>/.test(line)) {
      out.push(line.replace(/^<blockquote>([\s\S]*)<\/blockquote>$/, (_, text) => '<blockquote>' + renderInline(text) + '</blockquote>'));
    } else if (/^<(pre|hr)/.test(line) || /^@@FENCE\d+@@$/.test(line)) out.push(line);
    else out.push('<p>' + renderInline(line) + '</p>');
  });
  flushTable();
  closeList();
  return out.join('\n').replace(/@@FENCE(\d+)@@/g, (_, i) => fences[Number(i)]);
}

function normalizePlan(plan) {
  if (Array.isArray(plan)) {
    return plan.map(step => {
      if (step && typeof step === 'object') {
        const goal = String(step.goal || '').trim();
        return step.tool ? goal + '（工具：' + step.tool + '）' : goal;
      }
      return String(step || '').trim();
    }).filter(Boolean);
  }
  if (typeof plan === 'string' && plan.trim()) {
    return plan.split(/\n+/).map(step => step.replace(/^\s*\d+[\.\)、]\s*/, '').trim()).filter(Boolean);
  }
  return [];
}

// ---------------------------------------------------------------- 调用记录（每轮对话各自一份）
const LLM_STAGES = [['plan', '规划'], ['execute', '执行'], ['reflect', '反思'], ['finalize', '汇总'], ['local_answer', '本地回答']];
const isLocalCall = c => c.stage === 'local_answer' || String(c.model || '').startsWith('本地');
const CATEGORIES = [['tool', '本地工具'], ['file', '本地文件与命令'], ['knowledge', '本地知识库'], ['skill', 'Skill']];

function stageLabel(stage) {
  const hit = LLM_STAGES.find(([key]) => key === stage);
  return hit ? hit[1] : (stage || '未知');
}

function renderCallItem(item) {
  const wrap = el('div', 'history-item');
  wrap.appendChild(el('div', '', '调用：' + (item.name || 'unknown') + (item.input ? '（' + item.input + '）' : '')));
  if (item.step) wrap.appendChild(el('div', 'meta', '步骤：' + item.step));
  const output = el('pre');
  output.textContent = item.ok && item.output ? '返回：' + item.output
    : '返回：无\n原因：' + (item.empty_reason || '没有返回内容。');
  wrap.appendChild(output);
  if (item.ok && item.output && item.empty_reason) wrap.appendChild(el('div', 'meta', '说明：' + item.empty_reason));
  if (item.note) wrap.appendChild(el('div', 'meta', '备注：' + item.note));
  return wrap;
}

function renderLlmGroup(llmCalls) {
  const group = el('div', 'history-group');
  group.appendChild(el('h4', '', '大模型调用（' + llmCalls.length + ' 次）'));
  if (!llmCalls.length) {
    group.appendChild(el('div', 'history-empty', '本轮没有大模型调用记录。'));
    return group;
  }
  const totalMs = llmCalls.reduce((n, c) => n + (c.ms || 0), 0);
  const tokens = llmCalls.reduce((n, c) => n + (c.tokens_in || 0) + (c.tokens_out || 0), 0);
  const cost = llmCalls.reduce((n, c) => n + (c.cost || 0), 0);
  group.appendChild(el('div', 'meta', LLM_STAGES
    .map(([key, label]) => label + ' ' + llmCalls.filter(c => c.stage === key).length)
    .join(' · ') + ' · 总耗时 ' + (totalMs / 1000).toFixed(1) + ' 秒' +
    (tokens ? ' · ' + tokens + ' token · 约 ¥' + cost.toFixed(4) : '')));
  llmCalls.forEach((c, i) => {
    const item = el('div', 'history-item');
    const head = el('div', '');
    head.appendChild(el('span', 'src-chip ' + (isLocalCall(c) ? 'local' : 'cloud'), isLocalCall(c) ? '本地' : '云端'));
    head.appendChild(document.createTextNode(' ' + (i + 1) + '. ' + stageLabel(c.stage) + ' · ' + (c.model || '') +
      ' · ' + ((c.ms || 0) / 1000).toFixed(1) + ' 秒' +
      (c.tokens_in || c.tokens_out ? ' · 输入 ' + (c.tokens_in || 0) + ' / 输出 ' + (c.tokens_out || 0) + ' token' : '') +
      (c.ok === false ? ' · 失败' : '')));
    item.appendChild(head);
    if (c.step) item.appendChild(el('div', 'meta', '步骤：' + c.step));
    if (c.error) item.appendChild(el('div', 'meta', '错误：' + c.error));
    group.appendChild(item);
  });
  return group;
}

function renderCalls(round) {
  const calls = round.calls || [];
  const llmCalls = round.llm_calls || [];
  const box = el('details', 'calls');
  box.appendChild(el('summary', '', '调用记录（工具 ' + calls.length + ' · 大模型 ' + llmCalls.length + ' 次）'));
  // 展开时才生成内容，长对话也不会一次渲染上百条记录。
  box.addEventListener('toggle', () => {
    if (!box.open || box.dataset.filled) return;
    box.dataset.filled = '1';
    box.appendChild(renderLlmGroup(llmCalls));
    CATEGORIES.forEach(([category, label]) => {
      const items = calls.filter(item => (item.category || 'tool') === category);
      if (!items.length) return;
      const group = el('div', 'history-group');
      group.appendChild(el('h4', '', label + '（' + items.length + '）'));
      items.forEach(item => group.appendChild(renderCallItem(item)));
      box.appendChild(group);
    });
  });
  return box;
}

// ---------------------------------------------------------------- 一轮对话的渲染
function approvalLines(round) {
  const approval = round.approval || {};
  const parsed = approval.parsed_input || {};
  const tool = approval.tool || '';
  const lines = ['步骤：' + (approval.step || ''), '工具：' + tool];
  if (approval.approval_reason) lines.push('为什么询问：' + approval.approval_reason);
  let title = '需要审批：' + tool;
  if (tool === 'run_shell') {
    title = '需要审批：执行命令';
    lines.push('命令：' + (parsed.command || ''), '工作目录：' + (approval.cwd || ''), '限制：' + (approval.confinement || ''));
  } else if (tool === 'run_skill_script') {
    title = '需要审批：运行 skill 脚本';
    const args = JSON.stringify(parsed.input || {}, null, 2);
    lines.push('脚本：skills/' + (approval.script || (parsed.skill + '/scripts/' + parsed.script)),
      '工作目录（结果写到这里）：' + (approval.cwd || ''), '限制：' + (approval.confinement || ''),
      '', '── 参数', args.length > 4000 ? args.slice(0, 4000) + '\n…（共 ' + args.length + ' 字符，已截断显示）' : args);
  } else if (tool === 'write_file') {
    const files = parsed.files || [];
    const info = approval.files || [];
    title = '需要审批：写入 ' + files.length + ' 个文件';
    lines.push('合计：' + (approval.bytes || 0) + ' 字节');
    files.forEach((f, i) => {
      const meta = info[i] || {};
      lines.push('', '── ' + (meta.path || f.path) + (meta.exists ? '（已存在，将被覆盖）' : '（新文件）'), f.content || '');
    });
  } else {
    lines.push('参数：' + JSON.stringify(parsed || approval.tool_input || ''));
  }
  return {title, text: lines.join('\n'), tool};
}

function renderRound(round) {
  const node = el('div', 'round');
  node.dataset.id = round.id;
  const user = el('div', 'msg-user');
  user.appendChild(el('div', '', round.task));
  node.appendChild(user);

  const steps = normalizePlan(round.plan);
  if (steps.length) {
    const plan = el('div', 'item');
    plan.appendChild(el('div', 'tag', '计划'));
    const ol = el('ol', 'plan-steps');
    steps.forEach(step => ol.appendChild(el('li', '', step)));
    plan.appendChild(ol);
    node.appendChild(plan);
  }

  if (round.status === 'running') {
    node.appendChild(renderLive(round));
  } else if (round.status === 'interrupted' && (round.approval || {}).type === 'toolkit_choice') {
    node.appendChild(renderToolkitChoice(round));
  } else if (round.status === 'interrupted') {
    const info = approvalLines(round);
    const card = el('div', 'approval');
    card.appendChild(el('h3', '', info.title));
    card.appendChild(el('pre', '', info.text));
    const row = el('div', 'row');
    const ok = el('button', '', ['run_shell', 'run_skill_script'].includes(info.tool) ? '批准执行' : '批准写入');
    const no = el('button', 'danger', '拒绝');
    ok.disabled = no.disabled = busy;
    ok.onclick = () => resumeRound(round.id, true);
    no.onclick = () => resumeRound(round.id, false);
    row.append(ok, no);
    card.appendChild(row);
    node.appendChild(card);
  } else if (round.status === 'error') {
    node.appendChild(el('div', 'item error', '出错了：' + (round.error || '未知错误')));
  } else {
    const answer = el('div', 'item');
    answer.appendChild(el('div', 'tag', '回答'));
    const body = el('div', 'md');
    body.innerHTML = renderMarkdown(round.answer || '（无输出）');
    foldMetaSections(body);
    answer.appendChild(body);
    if (round.status === 'done' && round.answer) answer.appendChild(answerActions(round));
    node.appendChild(answer);
  }
  if ((round.calls || []).length || (round.llm_calls || []).length) node.appendChild(renderCalls(round));
  if (round._reveal) {
    delete round._reveal;
    const body = node.querySelector('.md');
    if (body) requestAnimationFrame(() => revealLines(body, [node.querySelector('.answer-actions'), node.querySelector('details.calls')]));
  }
  return node;
}

// ---------------------------------------------------------------- 回答末尾的「来源」「信息缺口」折叠成小节
// 只改页面显示；复制和下载用的是原始回答，两节内容都保留。
const META_SECTIONS = new Map([
  ['来源', '来源'], ['参考来源', '来源'], ['资料来源', '来源'], ['参考资料', '来源'],
  ['信息缺口', '信息缺口'],
]);

function metaSectionTitle(head) {
  if (!/^H[1-4]$/.test(head.tagName)) return '';
  return META_SECTIONS.get(head.textContent.trim().replace(/^\d+[.、]\s*/, '').replace(/[:：]\s*$/, '')) || '';
}

function foldMetaSections(body) {
  [...body.children].forEach(head => {
    if (head.parentNode !== body) return;
    const title = metaSectionTitle(head);
    if (!title) return;
    const level = Number(head.tagName[1]);
    const box = el('details', 'answer-meta');
    const summary = el('summary', '', title);
    const content = el('div', 'answer-meta-body');
    let next = head.nextElementSibling;
    while (next && next.tagName !== 'HR' && !metaSectionTitle(next)
           && !(/^H[1-4]$/.test(next.tagName) && Number(next.tagName[1]) <= level)) {
      const move = next;
      next = next.nextElementSibling;
      content.appendChild(move);
    }
    const count = content.querySelectorAll('li').length;
    if (count) summary.appendChild(el('span', 'answer-meta-count', count + ' 条'));
    box.append(summary, content);
    head.replaceWith(box);
  });
}

// ---------------------------------------------------------------- 回答下方的点赞、点差、复制、下载
const ICONS = {
  up: '<path d="M7 10v12"/><path d="M15 5.88 14 10h5.83a2 2 0 0 1 1.92 2.56l-2.33 8A2 2 0 0 1 17.5 22H4a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2h2.76a2 2 0 0 0 1.79-1.11L12 2a3.13 3.13 0 0 1 3 3.88Z"/>',
  down: '<path d="M17 14V2"/><path d="M9 18.12 10 14H4.17a2 2 0 0 1-1.92-2.56l2.33-8A2 2 0 0 1 6.5 2H20a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-2.76a2 2 0 0 0-1.79 1.11L12 22a3.13 3.13 0 0 1-3-3.88Z"/>',
  copy: '<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
  check: '<path d="M20 6 9 17l-5-5"/>',
  download: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m7 10 5 5 5-5"/><path d="M12 15V3"/>',
};

function iconButton(name, label) {
  const btn = el('button', 'icon-btn');
  btn.type = 'button';
  btn.title = label;
  btn.setAttribute('aria-label', label);
  btn.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true">' + ICONS[name] + '</svg>';
  return btn;
}

function setIcon(btn, name) { btn.querySelector('svg').innerHTML = ICONS[name]; }

function flashIcon(btn, name, ms) {
  setIcon(btn, 'check');
  btn.classList.add('done');
  setTimeout(() => { setIcon(btn, name); btn.classList.remove('done'); }, ms || 1500);
}

async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  // 手机通过局域网 http 访问时没有 Clipboard API，用选中文本复制兜底
  const area = el('textarea');
  area.value = text;
  area.setAttribute('readonly', '');
  area.style.cssText = 'position:fixed;top:0;left:0;opacity:0';
  document.body.appendChild(area);
  area.select();
  area.setSelectionRange(0, text.length);
  const ok = document.execCommand('copy');
  area.remove();
  if (!ok) throw new Error('浏览器不允许复制');
}

// 页面已是新版但服务没重启时，新接口会返回 FastAPI 默认的 Not Found
const actionError = e => (e.message === 'Not Found' ? '服务还是旧版本，请关闭后重新启动服务' : e.message);

function fileStem(task) {
  return (String(task || '').replace(/[\\/:*?"<>|\r\n\t]+/g, ' ').trim().slice(0, 30).trim() || '回答');
}

function saveBlob(blob, name) {
  const url = URL.createObjectURL(blob);
  const a = el('a');
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

async function downloadWord(round) {
  const r = await fetch('/export/answer.docx', {
    method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({thread_id: round.id}),
  });
  if (!r.ok) {
    const data = await r.json().catch(() => ({}));
    throw new Error(data.detail || ('HTTP ' + r.status));
  }
  saveBlob(await r.blob(), fileStem(round.task) + '.docx');
}

function answerActions(round) {
  const bar = el('div', 'answer-actions');
  const up = iconButton('up', '有帮助');
  const down = iconButton('down', '没帮助');
  const copy = iconButton('copy', '复制');
  const dl = iconButton('download', '下载');
  const status = el('span', 'action-msg');
  const say = (text, bad) => {
    status.textContent = text;
    status.classList.toggle('bad', !!bad);
    clearTimeout(status._t);
    status._t = setTimeout(() => { status.textContent = ''; }, 2500);
  };
  const paint = () => {
    up.classList.toggle('on', round.feedback === 'up');
    down.classList.toggle('on', round.feedback === 'down');
    up.setAttribute('aria-pressed', round.feedback === 'up');
    down.setAttribute('aria-pressed', round.feedback === 'down');
  };
  const rate = async value => {
    const next = round.feedback === value ? '' : value;
    const prev = round.feedback;
    round.feedback = next;
    paint();
    try {
      await postJSON('/feedback', {thread_id: round.id, value: next});
      if (next) say(next === 'up' ? '感谢反馈' : '已记录，我们会改进');
    } catch (e) {
      round.feedback = prev;
      paint();
      say('反馈失败：' + actionError(e), true);
    }
  };
  up.onclick = () => rate('up');
  down.onclick = () => rate('down');
  copy.onclick = async () => {
    try {
      await copyText(round.answer || '');
      flashIcon(copy, 'copy');
      say('已复制（Markdown）');
    } catch (e) {
      say('复制失败：' + e.message, true);
    }
  };

  const wrap = el('div', 'dl-wrap');
  const menu = el('div', 'dl-menu');
  menu.hidden = true;
  const md = el('button', '', 'Markdown（.md）');
  const word = el('button', '', 'Word（.docx）');
  md.type = word.type = 'button';
  menu.append(md, word);
  const closeMenu = () => { menu.hidden = true; document.removeEventListener('click', outside, true); };
  const outside = e => { if (!wrap.contains(e.target)) closeMenu(); };
  dl.setAttribute('aria-haspopup', 'menu');
  dl.onclick = () => {
    if (!menu.hidden) return closeMenu();
    menu.hidden = false;
    document.addEventListener('click', outside, true);
  };
  md.onclick = () => {
    closeMenu();
    const text = '# ' + String(round.task || '').trim() + '\n\n' + (round.answer || '') + '\n';
    saveBlob(new Blob([text], {type: 'text/markdown;charset=utf-8'}), fileStem(round.task) + '.md');
    say('已下载 Markdown');
  };
  word.onclick = async () => {
    closeMenu();
    dl.disabled = true;
    say('正在生成 Word…');
    try {
      await downloadWord(round);
      say('已下载 Word');
    } catch (e) {
      say('下载失败：' + actionError(e), true);
    } finally {
      dl.disabled = false;
    }
  };
  wrap.append(dl, menu);
  paint();
  bar.append(up, down, copy, wrap, status);
  return bar;
}

// ---------------------------------------------------------------- 运行中的进度与逐行显示
const NODE_LABEL = {
  retrieve_memory: '检索记忆与知识库', plan: '规划中', execute: '执行步骤', reflect: '检查结果',
  advance: '进入下一步', approve_write: '等待审批', finalize: '汇总回答', local_answer: '本地模型回答中（约半分钟）',
  run_toolkit: '按工具包步骤处理', toolkit_answer: '汇总并分析',
};
const CATEGORY_CHIP = {tool: '工具', file: '文件', knowledge: '知识库', skill: 'Skill', toolkit: '工具包'};
const liveCache = {};
let liveTimer = null;
const reduceMotion = () => matchMedia('(prefers-reduced-motion: reduce)').matches;

function renderLive(round) {
  const card = el('div', 'item live');
  card.dataset.live = round.id;
  card.dataset.started = round.started || (round.created ? round.created * 1000 : Date.now());
  const head = el('div', 'live-head');
  head.appendChild(el('span', 'spinner'));
  head.appendChild(el('span', 'live-stage', 'Agent 准备中'));
  const dots = el('span', 'dots');
  dots.append(el('span'), el('span'), el('span'));
  head.appendChild(dots);
  head.appendChild(el('span', 'live-time', ''));
  card.appendChild(head);
  card.appendChild(el('ol', 'live-steps'));
  const ticker = el('div', 'ticker');
  ticker.appendChild(el('div', 'tick shimmer live-now', '正在启动…'));
  card.appendChild(ticker);
  const answer = el('div', 'live-answer md');
  if (liveText[round.id]) answer.innerHTML = renderMarkdown(liveText[round.id]);
  card.appendChild(answer);
  updateLive(card, liveCache[round.id], false);
  clearTimeout(liveTimer);
  liveTimer = setTimeout(pollLive, 300);
  return card;
}

function liveEvents(data) {
  const tools = (data.calls || []).map(c => ({at: c.at || 0, key: 't' + c.at + c.name, tool: c}));
  const llms = (data.llm_calls || []).map(c => ({at: c.at || 0, key: 'l' + c.at + c.stage, llm: c}));
  return tools.concat(llms).sort((a, b) => a.at - b.at);
}

function tickNode(ev) {
  const row = el('div', 'tick');
  if (ev.llm) {
    const c = ev.llm, local = isLocalCall(c);
    if (c.ok === false) row.classList.add('bad');
    row.appendChild(el('span', 'src-chip ' + (local ? 'local' : 'cloud'), local ? '本地' : '云端'));
    row.appendChild(document.createTextNode(stageLabel(c.stage) + (c.step ? '：' + c.step : '')));
    row.appendChild(el('span', 'meta-r', `${c.model || ''} · ${((c.ms || 0) / 1000).toFixed(1)} 秒${c.ok === false ? ' · 失败' : ''}`));
  } else {
    const c = ev.tool, cat = c.category || 'tool';
    if (c.ok === false) row.classList.add('bad');
    row.appendChild(el('span', 'src-chip ' + cat, CATEGORY_CHIP[cat] || '工具'));
    row.appendChild(document.createTextNode((c.name || '') + (c.input ? '（' + c.input + '）' : '')));
    row.appendChild(el('span', 'meta-r', c.ok === false ? '无结果' : '✓'));
  }
  row.title = row.textContent;
  return row;
}

function updateLive(card, data, animate) {
  const started = Number(card.dataset.started);
  card.querySelector('.live-time').textContent = Math.max(0, Math.round((Date.now() - started) / 1000)) + ' 秒';
  if (!data || !data.running) return;
  const label = NODE_LABEL[data.node] || data.node || '执行中';
  card.querySelector('.live-stage').textContent = label;

  const steps = normalizePlan(data.plan);
  const ol = card.querySelector('.live-steps');
  if (ol.childElementCount !== steps.length) {
    ol.innerHTML = '';
    steps.forEach(s => ol.appendChild(el('li', animate ? 'tick-in' : '', s)));
  }
  const afterSteps = ['finalize', 'local_answer'].includes(data.node);
  [...ol.children].forEach((li, i) => {
    li.classList.toggle('done', afterSteps || i < data.step_index);
    li.classList.toggle('current', !afterSteps && i === data.step_index);
  });

  const ticker = card.querySelector('.ticker');
  const now = ticker.querySelector('.live-now');
  const seen = new Set([...ticker.querySelectorAll('[data-key]')].map(n => n.dataset.key));
  let added = false;
  liveEvents(data).forEach(ev => {
    if (seen.has(ev.key)) return;
    const row = tickNode(ev);
    row.dataset.key = ev.key;
    if (animate) row.classList.add('tick-in');
    ticker.insertBefore(row, now);
    added = true;
  });
  now.textContent = '正在' + label.replace(/中.*$/, '') + '…';
  if (added || !animate) ticker.scrollTo({top: ticker.scrollHeight, behavior: animate && !reduceMotion() ? 'smooth' : 'auto'});
}

async function pollLive() {
  clearTimeout(liveTimer);
  const cards = [...document.querySelectorAll('.live[data-live]')];
  if (!cards.length || !me) return;
  for (const card of cards) {
    const id = card.dataset.live;
    const query = String(id).startsWith('tmp-')
      ? 'task_key=' + encodeURIComponent(store.active) + '&since=' + (Number(card.dataset.started) / 1000 - 5)
      : 'thread_id=' + encodeURIComponent(id);
    try {
      const data = await getJSON('/progress?' + query);
      if (data.running) liveCache[id] = data;
      if (data.running && data.thread_id) openStream(id, data.thread_id);
    } catch (e) {}
    if (card.isConnected) updateLive(card, liveCache[id], true);
  }
  liveTimer = setTimeout(pollLive, 1000);
}

// 回答边生成边显示（SSE）；一轮结束后换成保存的完整回答。
const liveText = {}, liveStreams = {};

function paintLiveAnswer(id) {
  const box = document.querySelector('.live[data-live="' + CSS.escape(String(id)) + '"] .live-answer');
  if (!box) return;
  const log = $('#log');
  const follow = log.scrollHeight - log.scrollTop - log.clientHeight < 160;
  box.innerHTML = renderMarkdown(liveText[id] || '');
  if (follow) log.scrollTop = log.scrollHeight;
}

function openStream(id, threadId) {
  if (liveStreams[id]) return;
  const es = new EventSource('/answer_stream?thread_id=' + encodeURIComponent(threadId));
  liveStreams[id] = es;
  let pending = false;
  es.onmessage = (e) => {
    const d = JSON.parse(e.data);
    liveText[id] = (d.reset ? '' : (liveText[id] || '')) + d.text;
    if (pending) return;
    pending = true;
    requestAnimationFrame(() => { pending = false; paintLiveAnswer(id); });
  };
  es.addEventListener('done', () => es.close());
  es.onerror = () => es.close();
}

// 返回这一轮是否已经流式显示过回答（显示过就不再逐行播放一遍）
function closeStream(id) {
  if (liveStreams[id]) liveStreams[id].close();
  delete liveStreams[id];
  const shown = !!liveText[id];
  delete liveText[id];
  return shown;
}

// 回答一行一行出现：列表、表格按行，其余按段落；页面停在底部时跟着滚动。
function revealLines(body, extra) {
  const lines = [];
  [...body.children].forEach(ch => {
    if (/^(UL|OL)$/.test(ch.tagName)) lines.push(...ch.children);
    else if (ch.tagName === 'TABLE') lines.push(...ch.querySelectorAll('tr'));
    else lines.push(ch);
  });
  (extra || []).forEach(n => n && lines.push(n));
  if (reduceMotion() || lines.length < 2) return;
  const log = $('#log');
  lines.forEach(n => n.classList.add('line-hide'));
  const step = Math.max(40, Math.min(140, 4000 / lines.length));
  let i = 0;
  const timer = setInterval(() => {
    if (!body.isConnected || i >= lines.length) {
      clearInterval(timer);
      lines.forEach(n => n.classList.remove('line-hide'));
      return;
    }
    const follow = log.scrollHeight - log.scrollTop - log.clientHeight < 160;
    lines[i].classList.remove('line-hide');
    lines[i].classList.add('line-in');
    i++;
    if (follow) log.scrollTop = log.scrollHeight;
  }, step);
}

function replaceRoundNode(round) {
  const old = document.querySelector('.round[data-id="' + CSS.escape(round.id) + '"]');
  const fresh = renderRound(round);
  if (old) {
    const wasOpen = old.querySelector('details.calls')?.open;
    old.replaceWith(fresh);
    if (wasOpen) fresh.querySelector('details.calls')?.setAttribute('open', '');
  } else {
    $('#logInner').querySelector('.empty-state')?.remove();
    $('#logInner').appendChild(fresh);
  }
  scrollToBottom();
}

function scrollToBottom() {
  const log = $('#log');
  log.scrollTop = log.scrollHeight;
}

function renderLog() {
  const inner = $('#logInner');
  inner.innerHTML = '';
  const rounds = roundsOf(store.active);
  if (!rounds.length) {
    const empty = el('div', 'empty-state');
    empty.textContent = cloudState && !cloudState.cloud_enabled
      ? '已关闭云端模型：由本地模型 ' + cloudState.local_model + ' 回答，内容不会发到云端。\n'
        + '本地模型不联网、不读写文件，每次回答大约半分钟。在下方输入问题开始。'
      : store.active === GENERAL
      ? '普通对话：可以联网搜索、查百科、计算，不会访问本地文件。\n在下方输入任务开始。'
      : grantOf(store.active) && grantOf(store.active).mode === 'none'
        ? '任务文件夹：' + store.active + '\n当前权限是“禁止读写”，Agent 不会访问这个文件夹。可以在左侧改成“可读”或“可写”。'
        : '任务文件夹：' + store.active + '\n这个任务里，Agent 只能访问这个文件夹。在下方输入任务开始。';
    empty.style.whiteSpace = 'pre-wrap';
    inner.appendChild(empty);
  }
  rounds.forEach(round => inner.appendChild(renderRound(round)));
  scrollToBottom();
  schedulePoll();
}

// 刷新页面时还在执行的对话：服务端会继续跑完，这里每隔几秒取一次最新记录。
let pollTimer = null;
function schedulePoll() {
  clearTimeout(pollTimer);
  if (busy || !roundsOf(store.active).some(r => r.status === 'running' && !String(r.id).startsWith('tmp-'))) return;
  pollTimer = setTimeout(async () => {
    if (busy || !me) return;
    const key = store.active;
    try {
      await loadHistory(key);
      if (key === store.active) renderLog();
      refreshTasks().catch(() => {});
    } catch (e) {
      if (key === store.active) schedulePoll();
    }
  }, 4000);
}

// ---------------------------------------------------------------- 右侧任务列表
function renderTasks() {
  const list = $('#taskList');
  list.innerHTML = '';
  const keys = [GENERAL].concat(grants.map(g => g.path));
  keys.forEach(key => {
    const grant = grantOf(key);
    const info = store.summary[key] || {rounds: 0, waiting: false};
    const waiting = info.waiting;
    const item = el('div', 'task' + (key === store.active ? ' active' : ''));
    const head = el('div', 'task-head');
    head.appendChild(el('div', 'task-name', taskName(key)));
    const open = grant && openTasks.has(key);
    if (grant) {
      const reveal = el('button', 'toggle', '📂 打开');
      reveal.title = '在访达里打开这个文件夹';
      reveal.onclick = async (e) => {
        e.stopPropagation();
        try { await postJSON('/workspace/open', {path: grant.path}); }
        catch (err) { workspaceMsg('打开失败：' + err.message, true); }
      };
      head.appendChild(reveal);
      const toggle = el('button', 'toggle', open ? '▴' : '▾');
      toggle.title = open ? '收起权限设置' : '展开权限设置';
      toggle.onclick = (e) => {
        e.stopPropagation();
        if (openTasks.has(key)) openTasks.delete(key); else openTasks.add(key);
        renderTasks();
      };
      head.appendChild(toggle);
    }
    item.appendChild(head);
    if (grant) {
      const path = el('div', 'task-path', grant.path);
      path.title = grant.path;
      item.appendChild(path);
    }
    const meta = el('div', 'task-meta');
    const badgeClass = !grant ? ' none' : grant.mode === 'readwrite' ? ' rw' : grant.mode === 'none' ? ' off' : '';
    meta.appendChild(el('span', 'badge' + badgeClass, grant ? MODE_LABEL[grant.mode] : '不访问本地文件'));
    if (grant && grant.mode === 'readwrite') meta.appendChild(el('span', '', APPROVAL_LABEL[grant.approval || 'always']));
    meta.appendChild(el('span', '', info.rounds + ' 轮'));
    if (waiting) meta.appendChild(el('span', 'badge wait', '待审批'));
    item.appendChild(meta);
    if (open) {
      const perm = el('div', 'perm');
      perm.onclick = (e) => e.stopPropagation();
      perm.appendChild(el('span', '', '文件夹权限'));
      perm.appendChild(makeSelect(MODE_LABEL, grant.mode, (value, select) => updateGrant(grant, {mode: value}, select)));
      perm.appendChild(el('span', '', '写文件/命令'));
      const approval = makeSelect(APPROVAL_LABEL, grant.approval || 'always',
        (value, select) => updateGrant(grant, {approval: value}, select));
      if (grant.mode !== 'readwrite') {
        approval.disabled = true;
        approval.title = '只有“可写”权限才会写文件或执行命令';
      }
      perm.appendChild(approval);
      const del = el('button', 'link-danger', '移除这个文件夹');
      del.onclick = async () => {
        if (!confirm('移除后 Agent 不能再访问这个文件夹。\n这个任务的对话记录会保留，重新添加同一文件夹后还能看到。')) return;
        try {
          openTasks.delete(key);
          applyWorkspace(await postJSON('/workspace/remove', {path: grant.path, mode: grant.mode}));
          if (store.active === key) setActive(GENERAL);
        } catch (err) { workspaceMsg('移除失败：' + err.message, true); }
      };
      perm.appendChild(el('span', ''));
      perm.appendChild(del);
      item.appendChild(perm);
    }
    item.onclick = () => { setActive(key); closePanels(); };
    list.appendChild(item);
  });
}

async function setActive(key) {
  store.active = key;
  localStorage.setItem(activeKeyStorage(), key);
  renderTasks();
  renderComposerMeta();
  try { await loadHistory(key); } catch (e) {}
  if (store.active === key) renderLog();
}

function renderComposerMeta() {
  const grant = grantOf(store.active);
  let text = '当前任务：普通对话（不访问本地文件）';
  if (store.active !== GENERAL && grant) {
    const parts = [MODE_LABEL[grant.mode]];
    if (grant.mode === 'readwrite') parts.push('写文件/命令：' + APPROVAL_LABEL[grant.approval || 'always']);
    text = '当前任务：' + taskName(store.active) + '（' + parts.join('，') + '）· ' + store.active;
  }
  $('#composerMeta').textContent = text;
  $('#taskTitle').textContent = text.replace('当前任务：', '');
  renderToolkitSelect();
}

function workspaceMsg(text, isError) {
  const node = $('#workspaceMsg');
  node.textContent = text || '';
  node.className = 'hint' + (isError ? ' warn' : '');
}

function applyWorkspace(data) {
  grants = data.grants || [];
  shellMode = data.shell || '';
  canManage = !!data.can_manage;
  $('#adminTools').hidden = !canManage;
  $('#sideHint').textContent = canManage
    ? '每个文件夹是一个任务，Agent 只能访问当前任务的文件夹。点 ▾ 修改权限。'
    : '你可以使用知识库和普通对话。本地文件夹任务只有管理员可以添加。';
  $('#shellMode').textContent = shellMode ? '执行命令时：' + shellMode : '';
  if (store.active !== GENERAL && !grantOf(store.active)) store.active = GENERAL;
  renderTasks();
  renderComposerMeta();
}

function showAddBox(show) {
  $('#addBox').hidden = !show;
  $('#addToggle').hidden = show;
  if (show) { workspaceMsg(''); $('#grantPath').focus(); }
}
$('#addToggle').onclick = () => showAddBox(true);
$('#grantCancel').onclick = () => { $('#grantPath').value = ''; showAddBox(false); workspaceMsg(''); };

$('#grantAdd').onclick = async () => {
  try {
    const path = $('#grantPath').value.trim();
    const data = await postJSON('/workspace', {path, mode: $('#grantMode').value, approval: $('#grantApproval').value});
    applyWorkspace(data);
    $('#grantPath').value = '';
    showAddBox(false);
    workspaceMsg('已添加，已切换到这个任务。');
    const added = grants.find(g => g.path === path) || grants[grants.length - 1];
    if (added) setActive(added.path);
  } catch (e) { workspaceMsg('添加失败：' + e.message, true); }
};

$('#grantPick').onclick = async () => {
  workspaceMsg('请在弹出的系统窗口里选择文件夹…');
  try {
    const data = await postJSON('/workspace/pick', {});
    $('#grantPath').value = data.path || '';
    workspaceMsg('已选择，确认授权方式后点“添加”。');
  } catch (e) { workspaceMsg(e.message, true); }
};

// ---------------------------------------------------------------- 发送与审批
function setBusy(value) {
  busy = value;
  $('#btn').disabled = value;
  document.querySelectorAll('.approval button').forEach(b => { b.disabled = value; });
}

// 用提交请求的返回直接完成这一轮；同步历史失败时不会丢掉已收到的回答。
async function finishRound(key, before, result, error, resuming) {
  const streamed = closeStream(before.id);
  if (!me) return;
  const rounds = roundsOf(key);
  const index = rounds.findIndex(r => r.id === before.id || (result && r.id === result.thread_id));
  if (result) {
    const settled = {
      ...before, id: result.thread_id, thread_id: result.thread_id,
      status: result.interrupted ? 'interrupted' : 'done', plan: result.plan_steps || result.plan,
      calls: result.call_log, llm_calls: result.llm_calls, answer: result.answer, approval: result.approval,
      _reveal: !streamed && !result.interrupted,
    };
    if (index >= 0) rounds[index] = settled;
    else rounds.push(settled);
  } else {
    // 请求断开时服务端可能已经写入历史，尝试同步一次；失败仍显示可读状态。
    try {
      const saved = await loadHistory(key);
      if (!me) return;
      if (!resuming && !saved.some(r => r.task === before.task && r.status === 'error'
                                     && Number(r.created) * 1000 >= before.started - 2000)) {
        saved.push({...before, status: 'error', error});
      }
    } catch (e) {
      if (!me) return;
      const local = resuming ? before : {...before, status: 'error', error};
      const current = roundsOf(key);
      const match = current.findIndex(r => r.id === before.id);
      if (match >= 0) current[match] = local;
      else current.push(local);
    }
  }
  if (key === store.active) renderLog();
}

async function send() {
  const text = $('#task').value.trim();
  if (!text || busy || !me) return;
  const key = store.active;
  const tmp = {id: 'tmp-' + Date.now(), task: text, status: 'running', started: Date.now()};
  roundsOf(key).push(tmp);
  replaceRoundNode(tmp);
  $('#task').value = '';
  autoGrow();
  setBusy(true);
  let result, error = '';
  try { result = await postJSON('/run', {task: text, folder: key, toolkit: $('#toolkitSel').value || ''}); }
  catch (e) { error = e.message; }
  setBusy(false);
  await finishRound(key, tmp, result, error, false);
  refreshTasks().catch(() => {});
}

async function resumeRound(id, approved, choice) {
  const hit = findRound(id);
  if (busy || !hit || hit.round.status !== 'interrupted') return;
  const key = store.active;
  const before = {...hit.round};
  setBusy(true);
  updateRound(id, {status: 'running', approval: null, started: Date.now()});
  let result, error = '';
  try { result = await postJSON('/resume', {
    thread_id: id, approved, choice: choice || '', approval_id: (before.approval || {}).approval_id || '',
  }); }
  catch (e) { error = e.message; }
  setBusy(false);
  await finishRound(key, before, result, error, true);
  refreshTasks().catch(() => {});
  if (error && me) alert('恢复失败：' + error);
}

function autoGrow() {
  const box = $('#task');
  box.style.height = 'auto';
  box.style.height = Math.min(box.scrollHeight, 200) + 'px';
}

$('#btn').onclick = send;
$('#task').addEventListener('input', autoGrow);
$('#task').addEventListener('keydown', (e) => {
  // 中文输入法选词时按 Enter 不发送
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); }
});

// ---------------------------------------------------------------- 弹窗
function openModal(node, options) {
  const opts = Object.assign({closable: true, wide: false}, options || {});
  const ov = $('#overlay');
  ov.innerHTML = '';
  const box = el('div', 'modal' + (opts.wide ? ' wide' : ''));
  box.appendChild(node);
  ov.appendChild(box);
  ov.hidden = false;
  ov.onclick = e => { if (opts.closable && e.target === ov) closeModal(); };
  const first = box.querySelector('input');
  if (first) setTimeout(() => first.focus(), 30);
}

function closeModal() {
  kbModalOpen = false;
  $('#overlay').hidden = true;
  $('#overlay').innerHTML = '';
  $('#connectBtn').style.visibility = '';
}

function textInput(placeholder, type, autocomplete) {
  const input = el('input');
  input.type = type || 'text';
  input.placeholder = placeholder || '';
  if (autocomplete) input.autocomplete = autocomplete;
  return input;
}

function field(parent, label, input) {
  parent.appendChild(el('label', 'field', label));
  parent.appendChild(input);
  return input;
}

function submitOnEnter(inputs, fn) {
  inputs.forEach(i => i.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.isComposing) fn(); }));
}

// ---------------------------------------------------------------- 登录、初始化、修改密码
function showSetup() {
  const box = el('div');
  box.appendChild(el('h2', '', '创建超级管理员（root）'));
  box.appendChild(el('div', 'hint', '第一次使用：设置超级管理员的账号和密码。之后由它新增管理员，管理员再新增用户。'));
  const name = field(box, '用户名', textInput('例如 admin', 'text', 'username'));
  const pass = field(box, '密码（至少 8 位，包含字母和数字）', textInput('', 'password', 'new-password'));
  const again = field(box, '再输入一次密码', textInput('', 'password', 'new-password'));
  const err = el('div', 'err');
  const btn = el('button', '', '创建并登录');
  const actions = el('div', 'actions');
  actions.appendChild(btn);
  box.append(err, actions);
  const go = async () => {
    err.textContent = '';
    if (pass.value !== again.value) { err.textContent = '两次输入的密码不一致'; return; }
    btn.disabled = true;
    try { afterLogin((await postJSON('/auth/setup', {username: name.value, password: pass.value})).user); }
    catch (e) { err.textContent = e.message; }
    btn.disabled = false;
  };
  btn.onclick = go;
  submitOnEnter([name, pass, again], go);
  openModal(box, {closable: false});
}

function showLogin(message) {
  const box = el('div');
  box.appendChild(el('h2', '', '登录'));
  box.appendChild(el('div', 'hint', message || '请使用管理员分配的账号登录。'));
  const name = field(box, '用户名', textInput('', 'text', 'username'));
  const pass = field(box, '密码', textInput('', 'password', 'current-password'));
  const err = el('div', 'err');
  const btn = el('button', '', '登录');
  const actions = el('div', 'actions');
  actions.appendChild(btn);
  box.append(err, actions);
  const go = async () => {
    err.textContent = '';
    btn.disabled = true;
    try { afterLogin((await postJSON('/auth/login', {username: name.value, password: pass.value})).user); }
    catch (e) { err.textContent = e.message; }
    btn.disabled = false;
  };
  btn.onclick = go;
  submitOnEnter([name, pass], go);
  openModal(box, {closable: false});
}

function afterLogin(user) {
  me = user;
  renderUserBox();
  if (user.must_change) { showPassword(true); return; }
  closeModal();
  startApp();
  // 关闭了云端模型时不用填 API Key，不弹模型设置
  refreshCloud().then(() => {
    if (isAdmin() && (!cloudState || cloudState.cloud_enabled)) {
      getJSON('/settings/model').then(cfg => { if (!cfg.key_set) showModelSettings(cfg); }).catch(() => {});
    }
  });
}

function isAdmin() { return !!me && (me.role === 'root' || me.role === 'admin'); }

async function showModelSettings(cfg) {
  try { cfg = cfg || await getJSON('/settings/model'); }
  catch (e) { alert(e.message); return; }
  const box = el('div');
  box.appendChild(el('h2', '', '模型设置'));
  box.appendChild(el('div', 'hint', cfg.key_set
    ? '修改后立即生效，不用重启。API Key 不会显示，留空表示保持不变。'
    : '还没有配置大模型，目前用的是离线模拟模型（只能演示流程）。填写后立即生效。'));
  const url = field(box, '接口地址（OpenAI 兼容）', textInput('https://api.deepseek.com/v1'));
  url.value = cfg.base_url || '';
  const agent = field(box, '模型名', textInput('例如 deepseek-chat'));
  agent.value = cfg.agent_model || '';
  const planner = field(box, '规划模型（可选，难任务用；留空同上）', textInput(''));
  planner.value = cfg.planner_model && cfg.planner_model !== cfg.agent_model ? cfg.planner_model : '';
  const key = field(box, 'API Key' + (cfg.key_set ? '（已设置）' : ''), textInput(cfg.key_set ? '留空则不修改' : 'sk-...', 'password', 'off'));
  const err = el('div', 'err');
  const ok = el('div', 'ok');
  const actions = el('div', 'actions');
  const cancel = el('button', 'secondary', cfg.key_set ? '取消' : '稍后再说');
  cancel.onclick = closeModal;
  const test = el('button', 'secondary', '测试连接');
  const save = el('button', '', '保存');
  actions.append(cancel, test, save);
  box.append(err, ok, actions);
  const body = () => ({base_url: url.value, agent_model: agent.value, planner_model: planner.value, api_key: key.value});
  const run = async (btn, fn) => {
    err.textContent = ''; ok.textContent = '';
    btn.disabled = true;
    try { await fn(); } catch (e) { err.textContent = e.message; }
    btn.disabled = false;
  };
  test.onclick = () => run(test, async () => {
    ok.textContent = '正在连接…';
    try { ok.textContent = '连接成功：' + (await postJSON('/settings/model/test', body())).model; }
    catch (e) { ok.textContent = ''; throw e; }
  });
  save.onclick = () => run(save, async () => {
    await postJSON('/settings/model', body());
    key.value = '';
    closeModal();
    alert('模型设置已保存，立即生效。');
  });
  openModal(box, {closable: true});
}

// ---------------------------------------------------------------- 云端模型开关（页面顶部，全局生效，只有管理员能切换）
let cloudState = null;
const TASK_PLACEHOLDER = $('#task').placeholder;

function renderCloudSwitch() {
  const sw = $('#cloudSwitch');
  sw.hidden = !me || !cloudState;
  if (sw.hidden) { $('#task').placeholder = TASK_PLACEHOLDER; return; }
  const on = cloudState.cloud_enabled;
  sw.classList.toggle('off', !on);
  sw.setAttribute('aria-checked', String(on));
  sw.disabled = !isAdmin();
  $('#cloudLabel').textContent = on ? '云端模型' : '仅本地模型';
  sw.title = (on ? '当前使用云端模型。' : '已关闭云端模型，只用本地模型 ' + cloudState.local_model + ' 回答，内容不会发到云端。')
    + (isAdmin() ? '点击切换。' : '由管理员设置。');
  $('#task').placeholder = on ? TASK_PLACEHOLDER : '已关闭云端模型：由本地模型回答（不联网、不调用工具），Enter 发送';
  if ($('#logInner .empty-state')) renderLog();
}

async function refreshCloud() {
  if (!me) { cloudState = null; renderCloudSwitch(); return; }
  try { cloudState = await getJSON('/settings/cloud'); } catch (e) { return; }
  renderCloudSwitch();
}

async function toggleCloud() {
  if (!isAdmin() || !cloudState) return;
  const enable = !cloudState.cloud_enabled;
  if (!enable) {
    if (!cloudState.local_available) {
      alert('还没有安装本地模型，不能关闭云端模型。\n请先双击 ' + cloudState.setup_script + ' 安装知识库组件。');
      return;
    }
    if (!confirm('关闭云端模型后，所有用户的对话都只用本地模型 ' + cloudState.local_model + ' 回答：\n'
      + '· 内容不会发到云端\n· 不联网搜索、不读写文件、不执行命令\n· 每次回答大约半分钟，能力比云端模型弱\n'
      + '· 工具包按规则提取字段，不生成分析\n\n确定关闭吗？')) return;
  }
  $('#cloudSwitch').disabled = true;
  try { cloudState = await postJSON('/settings/cloud', {enabled: enable}); }
  catch (e) { alert('切换失败：' + e.message); }
  renderCloudSwitch();
}

$('#cloudSwitch').onclick = toggleCloud;
window.addEventListener('focus', refreshCloud);

function showPassword(forced) {
  const box = el('div');
  box.appendChild(el('h2', '', forced ? '首次登录，请先修改密码' : '修改密码'));
  box.appendChild(el('div', 'hint', '新密码至少 8 位，需要同时包含字母和数字（或符号）。'));
  const old = field(box, forced ? '初始密码' : '当前密码', textInput('', 'password', 'current-password'));
  const pass = field(box, '新密码', textInput('', 'password', 'new-password'));
  const again = field(box, '再输入一次新密码', textInput('', 'password', 'new-password'));
  const err = el('div', 'err');
  const actions = el('div', 'actions');
  if (!forced) {
    const cancel = el('button', 'secondary', '取消');
    cancel.onclick = closeModal;
    actions.appendChild(cancel);
  }
  const btn = el('button', '', '保存新密码');
  actions.appendChild(btn);
  box.append(err, actions);
  const go = async () => {
    err.textContent = '';
    if (pass.value !== again.value) { err.textContent = '两次输入的新密码不一致'; return; }
    btn.disabled = true;
    try {
      me = (await postJSON('/auth/password', {old_password: old.value, new_password: pass.value})).user;
      renderUserBox();
      closeModal();
      if (forced) startApp(); else alert('密码已修改。');
    } catch (e) { err.textContent = e.message; }
    btn.disabled = false;
  };
  btn.onclick = go;
  submitOnEnter([old, pass, again], go);
  openModal(box, {closable: !forced});
}

async function logout() {
  try { await postJSON('/auth/logout'); } catch (e) {}
  me = null;
  cloudState = null;
  renderCloudSwitch();
  store = {active: GENERAL, rounds: {}, summary: {}};
  grants = [];
  canManage = false;
  kbState = null;
  clearTimeout(kbTimer);
  renderKBChip();
  $('#adminTools').hidden = true;
  $('#sideHint').textContent = '';
  renderUserBox();
  renderTasks();
  $('#logInner').innerHTML = '';
  showLogin('已退出登录。');
}

// ---------------------------------------------------------------- 左下角：当前用户
function renderUserBox() {
  const box = $('#userBox');
  box.innerHTML = '';
  if (!me) {
    const btn = el('button', '', '登录');
    btn.style.width = '100%';
    btn.onclick = () => showLogin();
    box.appendChild(btn);
    return;
  }
  const chip = el('div', 'user-chip');
  chip.title = '账号菜单';
  chip.appendChild(el('div', 'avatar', me.avatar));
  const info = el('div', 'user-info');
  info.appendChild(el('div', 'user-name', me.username));
  const tags = el('div', 'user-tags');
  tags.appendChild(el('span', 'badge rw', me.role_label));
  const labels = (me.kb_labels || []).length ? me.kb_labels : ['无知识库权限'];
  labels.forEach(label => tags.appendChild(el('span', 'badge' + (labels[0] === '无知识库权限' ? ' none' : ''), label)));
  info.appendChild(tags);
  chip.appendChild(info);
  chip.appendChild(el('span', 'hint', '▴'));
  chip.onclick = e => { e.stopPropagation(); toggleUserMenu(); };
  box.appendChild(chip);
}

function toggleUserMenu() {
  const old = document.querySelector('.user-menu');
  if (old) { old.remove(); return; }
  const menu = el('div', 'user-menu');
  const item = (label, fn) => {
    const b = el('button', '', label);
    b.onclick = () => { menu.remove(); closePanels(); fn(); };
    menu.appendChild(b);
  };
  item('修改密码', () => showPassword(false));
  if (isAdmin()) item('用户管理', showUsers);
  if (isAdmin()) item('模型设置', () => showModelSettings());
  item('我的长期偏好', showMemories);
  item('退出登录', logout);
  $('#userBox').appendChild(menu);
  setTimeout(() => document.addEventListener('click', function close(e) {
    if (!menu.contains(e.target)) { menu.remove(); document.removeEventListener('click', close); }
  }), 0);
}

// ---------------------------------------------------------------- 我的长期偏好
async function showMemories() {
  const box = el('div');
  box.appendChild(el('h2', '', '我的长期偏好'));
  box.appendChild(el('div', 'hint', '只属于你，在你的所有任务里生效。对话里说“记住……”或“以后……”也会自动记下。'));
  const list = el('div');
  const input = textInput('例如：回答尽量简短，先给结论');
  const add = el('button', 'small', '添加');
  const row = el('div', 'row');
  row.style.marginTop = '12px';
  row.append(input, add);
  const render = (items) => {
    list.innerHTML = '';
    if (!items.length) list.appendChild(el('div', 'history-empty', '还没有记录。'));
    items.forEach(m => {
      const line = el('div', 'history-item');
      const r = el('div', 'row');
      r.style.alignItems = 'center';
      const text = el('div', '', m.text);
      text.style.flex = '1';
      const del = el('button', 'link-danger', '删除');
      del.onclick = async () => render((await postJSON('/memories/delete', {id: m.id})).memories);
      r.append(text, del);
      line.appendChild(r);
      list.appendChild(line);
    });
  };
  add.onclick = async () => {
    if (!input.value.trim()) return;
    render((await postJSON('/memories', {text: input.value})).memories);
    input.value = '';
  };
  submitOnEnter([input], () => add.onclick());
  box.append(list, row);
  const actions = el('div', 'actions');
  const close = el('button', 'secondary', '关闭');
  close.onclick = closeModal;
  actions.appendChild(close);
  box.appendChild(actions);
  openModal(box);
  render((await getJSON('/memories')).memories || []);
}

// ---------------------------------------------------------------- 用户管理（管理员）
let kbFolders = [];

function folderPicker(selected) {
  const box = el('div', 'folder-pick');
  kbFolders.forEach(f => {
    const label = el('label');
    label.style.paddingLeft = (f.depth * 16) + 'px';
    const cb = el('input');
    cb.type = 'checkbox';
    cb.value = f.path;
    cb.checked = (selected || []).includes(f.path);
    label.append(cb, document.createTextNode(f.label));
    box.appendChild(label);
  });
  if (kbFolders.length <= 1) box.appendChild(el('div', 'hint', '提示：在 meKnowledge 里建子文件夹后，可以按子文件夹分配权限。'));
  box.values = () => [...box.querySelectorAll('input:checked')].map(i => i.value);
  return box;
}

function credentialNotice(title, items, errors) {
  const box = el('div', 'notice' + (items.length ? '' : ' bad'));
  box.appendChild(el('div', '', title));
  items.forEach(c => {
    const line = el('div');
    line.append(document.createTextNode(c.username + '：初始密码 '));
    line.appendChild(el('span', 'secret', c.password));
    if (c.kb) line.append(document.createTextNode('（知识库：' + c.kb + '）'));
    box.appendChild(line);
  });
  if (items.length) box.appendChild(el('div', 'hint', '初始密码只显示这一次，请转交给对应用户；用户首次登录必须修改密码。'));
  (errors || []).forEach(e => box.appendChild(el('div', 'warn', '第 ' + e.row + ' 行 ' + (e.username || '') + '：' + e.message)));
  return box;
}

async function showUsers() {
  try {
    const [data, kb] = await Promise.all([getJSON('/users'), getJSON('/kb/folders')]);
    kbFolders = kb.folders || [];
    renderUsersModal(data, null);
  } catch (e) { alert('打开用户管理失败：' + e.message); }
}

function renderUsersModal(data, notice) {
  const box = el('div');
  box.appendChild(el('h2', '', '用户管理'));
  box.appendChild(el('div', 'hint', data.can_create_admin
    ? '你是超级管理员：可以新增管理员和普通用户。知识库权限按 meKnowledge 下的文件夹分配。'
    : '你是管理员：可以新增和管理普通用户。知识库权限按 meKnowledge 下的文件夹分配。'));

  const toolbar = el('div', 'toolbar');
  const tpl = el('a', 'button', '下载 Excel 模板');
  tpl.href = '/users/template';
  const file = el('input');
  file.type = 'file';
  file.accept = '.xlsx';
  file.hidden = true;
  const imp = el('button', 'secondary small', '导入 Excel…');
  imp.onclick = () => file.click();
  file.onchange = async () => {
    if (!file.files.length) return;
    const fd = new FormData();
    fd.append('file', file.files[0]);
    try {
      const result = await api('/users/import', {method: 'POST', body: fd});
      renderUsersModal(result, credentialNotice(
        '导入完成：新增 ' + result.created.length + ' 个，失败 ' + result.errors.length + ' 个。', result.created, result.errors));
    } catch (e) { renderUsersModal(data, credentialNotice('导入失败：' + e.message, [], [])); }
  };
  toolbar.append(tpl, imp, file, el('span', 'hint', 'Excel 列：用户名、初始密码（可留空）、角色、知识库权限'));
  box.appendChild(toolbar);
  if (notice) box.appendChild(notice);

  box.appendChild(el('h4', '', '新增用户'));
  const form = el('div', 'add-user');
  const name = textInput('用户名', 'text', 'off');
  const pass = textInput('初始密码（留空自动生成）', 'text', 'off');
  const role = el('select');
  (data.can_create_admin ? [['user', '普通用户'], ['admin', '管理员']] : [['user', '普通用户']]).forEach(([v, l]) => {
    const o = el('option', '', l);
    o.value = v;
    role.appendChild(o);
  });
  const picker = folderPicker([]);
  form.append(name, pass, role, picker);
  const err = el('div', 'err');
  const addBtn = el('button', 'small', '新增用户');
  addBtn.onclick = async () => {
    err.textContent = '';
    try {
      const result = await postJSON('/users', {username: name.value, password: pass.value, role: role.value, kb_folders: picker.values()});
      renderUsersModal(result, credentialNotice('已新增用户。', [{
        username: result.created.username, password: result.initial_password, kb: result.created.kb_labels.join('、') || '无'
      }]));
    } catch (e) { err.textContent = e.message; }
  };
  const addRow = el('div', 'row');
  addRow.style.marginTop = '8px';
  addRow.appendChild(addBtn);
  box.append(form, addRow, err);

  const table = el('table', 'users');
  const head = el('tr');
  ['用户', '角色', '知识库权限', '状态', '操作'].forEach(h => head.appendChild(el('th', '', h)));
  table.appendChild(head);
  data.users.forEach(u => {
    const tr = el('tr');
    const who = el('td');
    const chip = el('div', 'row');
    chip.style.alignItems = 'center';
    const av = el('div', 'avatar', u.avatar);
    av.style.cssText = 'width:26px;height:26px;font-size:12px';
    chip.append(av, el('span', '', u.username + (me && u.id === me.id ? '（我）' : '')));
    who.appendChild(chip);
    tr.appendChild(who);
    tr.appendChild(el('td', '', u.role_label));
    tr.appendChild(el('td', '', u.kb_labels.join('、') || '无'));
    tr.appendChild(el('td', '', u.disabled ? '已停用' : (u.must_change ? '待首次登录改密' : '正常')));
    const ops = el('td');
    const opsRow = el('div', 'row');
    if (u.manageable) {
      const act = (label, cls, fn) => { const b = el('button', cls + ' small', label); b.onclick = fn; opsRow.appendChild(b); };
      act('修改权限', 'secondary', () => {
        const next = tr.nextSibling;
        if (next && next.classList && next.classList.contains('edit-row')) { next.remove(); return; }
        const editTr = el('tr', 'edit-row');
        const td = el('td');
        td.colSpan = 5;
        const editPicker = folderPicker(u.kb_folders);
        let editRole = null;
        if (data.can_create_admin) {
          editRole = el('select');
          [['user', '普通用户'], ['admin', '管理员']].forEach(([v, l]) => {
            const o = el('option', '', l);
            o.value = v;
            o.selected = u.role === v;
            editRole.appendChild(o);
          });
        }
        const save = el('button', 'small', '保存');
        const editErr = el('div', 'err');
        save.onclick = async () => {
          try {
            const body = {id: u.id, kb_folders: editPicker.values()};
            if (editRole) body.role = editRole.value;
            renderUsersModal(await postJSON('/users/update', body), null);
          } catch (e) { editErr.textContent = e.message; }
        };
        const r = el('div', 'row');
        r.style.marginTop = '6px';
        if (editRole) r.appendChild(editRole);
        r.appendChild(save);
        td.append(el('div', 'hint', '勾选 ' + u.username + ' 可以查阅的知识库文件夹：'), editPicker, r, editErr);
        editTr.appendChild(td);
        tr.after(editTr);
      });
      act('重置密码', 'secondary', async () => {
        if (!confirm('为 ' + u.username + ' 生成新的初始密码？对方需要用新密码登录并重新修改。')) return;
        try {
          const result = await postJSON('/users/reset', {id: u.id});
          renderUsersModal(result, credentialNotice('已重置密码。', [{username: u.username, password: result.initial_password}]));
        } catch (e) { alert(e.message); }
      });
      act(u.disabled ? '启用' : '停用', 'secondary', async () => {
        try { renderUsersModal(await postJSON('/users/update', {id: u.id, disabled: !u.disabled}), null); }
        catch (e) { alert(e.message); }
      });
      act('删除', 'danger', async () => {
        if (!confirm('删除 ' + u.username + '？这个用户的对话记录和长期偏好也会一起删除。')) return;
        try { renderUsersModal(await postJSON('/users/delete', {id: u.id}), null); }
        catch (e) { alert(e.message); }
      });
    } else {
      opsRow.appendChild(el('span', 'hint', '—'));
    }
    ops.appendChild(opsRow);
    tr.appendChild(ops);
    table.appendChild(tr);
  });
  box.appendChild(table);
  const actions = el('div', 'actions');
  const close = el('button', 'secondary', '关闭');
  close.onclick = closeModal;
  actions.appendChild(close);
  box.appendChild(actions);
  openModal(box, {wide: true});
}

// ---------------------------------------------------------------- 知识库
let kbState = null, kbTimer = null, kbModalOpen = false, kbStatusEl = null, kbLocalDraft = null;

function fmtTime(ts) { return ts ? new Date(ts * 1000).toLocaleString() : '—'; }

async function refreshKB() {
  if (!me) return;
  try { kbState = await getJSON('/kb/status'); } catch (e) { return; }
  renderKBChip();
  renderKBModal();
  clearTimeout(kbTimer);
  if (kbState.job && kbState.job.state === 'running') kbTimer = setTimeout(refreshKB, 1500);
}

function renderKBChip() {
  const box = $('#kbBox');
  box.innerHTML = '';
  box.hidden = !me || !kbState;
  if (box.hidden) return;
  const chip = el('div', 'kb-chip');
  chip.title = '查看知识库';
  chip.appendChild(el('span', '', '📚'));
  chip.appendChild(el('span', 'grow', `知识库 · ${kbState.files} 个文件`));
  const job = kbState.job || {};
  if (job.state === 'running') chip.appendChild(el('span', 'badge warn', `更新中 ${job.done || 0}/${job.total || '?'}`));
  else if (kbState.pending && kbState.pending.total) chip.appendChild(el('span', 'badge warn', `${kbState.pending.total} 个待更新`));
  chip.onclick = showKB;
  box.appendChild(chip);
}

function showKB() {
  const box = el('div');
  box.appendChild(el('h2', '', '知识库'));
  box.appendChild(el('div', 'hint', '文件放在项目的 meKnowledge 文件夹里，按文件夹分配查阅权限；对话时 Agent 会自动检索你有权限的部分。'));
  kbStatusEl = el('div');
  box.appendChild(kbStatusEl);

  const sec = el('div', 'kb-section');
  sec.appendChild(el('h4', '', '检索试试'));
  const row = el('div', 'row');
  const q = textInput('输入问题或关键词，只会检索你有权限的文件夹');
  const go = el('button', 'small', '检索');
  row.append(q, go);
  const err = el('div', 'err');
  const results = el('div');
  sec.append(row, err, results);
  box.appendChild(sec);
  const search = async () => {
    if (!q.value.trim()) return;
    err.textContent = '';
    results.innerHTML = '';
    go.disabled = true;
    try {
      const data = await postJSON('/kb/search', {query: q.value, k: 5});
      if (!data.hits.length) results.appendChild(el('div', 'hint', '没有找到相关内容。'));
      data.hits.forEach((h, i) => {
        const hit = el('div', 'kb-hit');
        hit.appendChild(el('div', 'src', `[${i + 1}] meKnowledge/${h.path}${h.location ? ' · ' + h.location : ''}`));
        hit.appendChild(document.createTextNode(h.text.slice(0, 500)));
        results.appendChild(hit);
      });
      if (data.hits[0] && data.hits[0].note) results.appendChild(el('div', 'hint', '向量检索不可用，只用了关键词检索：' + data.hits[0].note));
    } catch (e) { err.textContent = e.message; }
    go.disabled = false;
  };
  go.onclick = search;
  submitOnEnter([q], search);

  const actions = el('div', 'actions');
  const close = el('button', 'secondary', '关闭');
  close.onclick = closeModal;
  actions.appendChild(close);
  box.appendChild(actions);
  openModal(box, {wide: true});
  kbModalOpen = true;
  kbLocalDraft = null;
  renderKBModal();
  refreshKB();
}

function renderKBModal() {
  if (!kbModalOpen || !kbStatusEl || !kbState) return;
  const s = kbState, box = kbStatusEl;
  box.innerHTML = '';
  const stats = el('div', 'kb-stats');
  const stat = (value, label) => {
    const d = el('div');
    d.appendChild(el('b', '', String(value)));
    d.appendChild(document.createTextNode(label));
    stats.appendChild(d);
  };
  stat(s.files, '个文件可检索');
  stat(s.chunks, '个片段');
  stat(s.updated_at || s.built_at ? fmtTime(s.updated_at || s.built_at).split(' ')[0] : '未建立', '最近更新');
  box.appendChild(stats);
  box.appendChild(el('div', 'kb-line', '你可以查阅：' + ((s.folders || []).join('、') || '无（请联系管理员分配）')));
  if (!s.can_manage) {
    box.appendChild(el('div', 'hint', '知识库由管理员更新。'));
    return;
  }

  const svc = el('div', 'kb-section');
  svc.appendChild(el('h4', '', '服务'));
  [['Elasticsearch', s.services.es], ['向量模型', s.services.embed]].forEach(([name, st]) => {
    const line = el('div', 'kb-line');
    line.appendChild(el('span', st.ok ? 'ok-dot' : 'bad-dot'));
    line.appendChild(document.createTextNode(`${name}：${st.message}`));
    svc.appendChild(line);
  });
  box.appendChild(svc);

  const p = s.pending, job = s.job || {};
  const sec = el('div', 'kb-section');
  sec.appendChild(el('h4', '', '更新（只有管理员可以操作）'));
  if (!p.built) sec.appendChild(el('div', 'kb-line', `还没有建立索引，meKnowledge 里有 ${p.added.length} 个文件。点“增量更新”会首次建立。`));
  else if (p.total) sec.appendChild(el('div', 'kb-line', `有 ${p.total} 个文件待更新：新增 ${p.added.length}，修改 ${p.changed.length}，删除 ${p.removed.length}。`));
  else sec.appendChild(el('div', 'kb-line', '知识库已是最新。'));
  const names = [...p.added.map(x => '＋ ' + x), ...p.changed.map(x => '✎ ' + x), ...p.removed.map(x => '－ ' + x)];
  if (names.length) {
    const list = el('div', 'file-list');
    list.style.whiteSpace = 'pre';
    list.textContent = names.slice(0, 200).join('\n') + (names.length > 200 ? `\n……共 ${names.length} 个` : '');
    sec.appendChild(list);
  }
  const running = job.state === 'running';
  const bar = el('div', 'toolbar');
  const upd = el('button', 'small', '增量更新');
  const reb = el('button', 'secondary small', '重新建立');
  upd.disabled = reb.disabled = running;
  upd.onclick = () => kbJob('update');
  reb.onclick = () => { if (confirm('重新建立会重新解析 meKnowledge 里的全部文件，完成前旧索引照常可用。确定吗？')) kbJob('rebuild'); };
  bar.append(upd, reb);
  sec.appendChild(bar);
  if (running) {
    const prog = el('div', 'progress');
    const fill = el('div');
    fill.style.width = (job.total ? Math.round(job.done / job.total * 100) : 0) + '%';
    prog.appendChild(fill);
    sec.appendChild(prog);
    sec.appendChild(el('div', 'hint', `${job.kind === 'rebuild' ? '重新建立' : '增量更新'}中（${job.by}）：${job.done || 0}/${job.total || '?'}  ${job.current || ''}`));
  } else if (job.state === 'done' && job.result) {
    const r = job.result;
    sec.appendChild(el('div', 'notice', `${r.kind}完成：入库 ${r.indexed} 个文件（${r.chunks} 个片段），跳过 ${r.skipped}，失败 ${r.errors}，删除 ${r.removed}${r.unchanged ? '，内容未变 ' + r.unchanged : ''}。`));
  } else if (job.state === 'failed') {
    sec.appendChild(el('div', 'notice bad', '更新失败：' + job.error));
  }
  box.appendChild(sec);

  if (s.relevance) {
    const rv = s.relevance, cal = rv.calibration;
    const rs = el('div', 'kb-section');
    rs.appendChild(el('h4', '', '相关度阈值'));
    let how;
    if (rv.manual) how = '手动设置（config.local.env）';
    else if (cal && cal.ok) how = `按当前知识库自动校准（${fmtTime(cal.at)}）`;
    else how = '默认值（知识库片段较少，或还没校准）';
    rs.appendChild(el('div', 'kb-line', `够格 ${rv.min.toFixed(3)}，强相关 ${rv.strong.toFixed(3)}：${how}`));
    if (cal && cal.ok) {
      rs.appendChild(el('div', 'hint', `无关问题最高约 ${cal.noise_p90}，知识库原句最低约 ${cal.relevant_p10}；原句召回 ${Math.round(cal.recall * 100)}%` +
        (cal.separated ? '' : '。区分度不够，建议补充更多资料或在 data/kb_probes.json 里换一组无关问题')));
    }
    box.appendChild(rs);
  }

  if (s.skipped && s.skipped.length) {
    const sk = el('div', 'kb-section');
    sk.appendChild(el('h4', '', `没有入库的文件（${s.skipped.length}）`));
    const list = el('div', 'file-list');
    list.style.whiteSpace = 'pre-wrap';
    list.textContent = s.skipped.map(x => `${x.path}：${x.message}`).join('\n');
    sk.appendChild(list);
    box.appendChild(sk);
  }

  const lo = el('div', 'kb-section');
  lo.appendChild(el('h4', '', '仅本地处理的文件夹'));
  const llm = s.local_llm || {};
  const llmLine = el('div', 'kb-line');
  llmLine.appendChild(el('span', llm.ok ? 'ok-dot' : 'bad-dot'));
  llmLine.appendChild(document.createTextNode(llm.ok ? `本地模型：${llm.model}` : '本地模型：未安装（运行 kb_setup 下载）'));
  lo.appendChild(llmLine);
  lo.appendChild(el('div', 'hint', '勾选的文件夹被检索到时，内容不发给云端模型，整个问题由本地模型回答（约半分钟）。云端模型拒答或忽略知识库时，也会自动改由本地模型回答。'));
  if (!kbLocalDraft) kbLocalDraft = new Set(s.local_only || []);
  const tree = el('div', 'file-list');
  (s.folder_tree || []).forEach(f => {
    const row = el('label', 'kb-line');
    row.style.paddingLeft = (f.depth * 16) + 'px';
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = kbLocalDraft.has(f.path);
    cb.onchange = () => { cb.checked ? kbLocalDraft.add(f.path) : kbLocalDraft.delete(f.path); };
    row.append(cb, document.createTextNode(' ' + f.label));
    tree.appendChild(row);
  });
  lo.appendChild(tree);
  const save = el('button', 'small', '保存');
  save.onclick = async () => {
    try { kbState = await postJSON('/kb/local_only', {folders: [...kbLocalDraft]}); } catch (e) { alert(e.message); return; }
    kbLocalDraft = null;
    renderKBModal();
  };
  const loBar = el('div', 'toolbar');
  loBar.appendChild(save);
  lo.appendChild(loBar);
  box.appendChild(lo);
}

async function kbJob(kind) {
  try { kbState = await postJSON('/kb/job', {kind}); } catch (e) { alert(e.message); return; }
  renderKBChip();
  renderKBModal();
  clearTimeout(kbTimer);
  kbTimer = setTimeout(refreshKB, 1000);
}

// ---------------------------------------------------------------- 工具包
let toolkits = [], toolkitCanManage = false;

function toolkitKeyStorage() { return 'toolkit:' + (me ? me.id : '') + ':' + store.active; }

function boundToolkit() {
  const grant = store.active !== GENERAL ? grantOf(store.active) : null;
  if (grant && grant.toolkit) return grant.toolkit;
  return localStorage.getItem(toolkitKeyStorage()) || '';
}

async function refreshToolkits() {
  try {
    const data = await getJSON('/toolkits');
    toolkits = data.toolkits || [];
    toolkitCanManage = !!data.can_manage;
    toolkitConnectors = data.connectors || [];
    toolkitOcr = data.ocr || '';
  } catch (e) { toolkits = []; }
  renderToolkitChip();
  renderToolkitSelect();
}

function renderToolkitSelect() {
  const sel = $('#toolkitSel');
  if (!sel || !store) return;
  sel.innerHTML = '';
  sel.hidden = !toolkits.length;
  sel.appendChild(new Option('不用工具包', ''));
  toolkits.forEach(tk => sel.appendChild(new Option('🧰 ' + tk.name, tk.id)));
  const want = boundToolkit();
  sel.value = toolkits.some(tk => tk.id === want) ? want : '';
}

$('#toolkitSel').onchange = async () => {
  const value = $('#toolkitSel').value;
  localStorage.setItem(toolkitKeyStorage(), value);
  // 管理员在任务文件夹里选择时，同时绑定为这个任务的默认工具包
  if (toolkitCanManage && canManage && store.active !== GENERAL && grantOf(store.active)) {
    try {
      const res = await postJSON('/workspace/update', {path: store.active, toolkit: value});
      applyWorkspace(res);
      if ((res.created || []).length) workspaceMsg('已在任务文件夹里创建：' + res.created.join('、') + '，把要处理的文件放进去。');
    }
    catch (e) { workspaceMsg('绑定工具包失败：' + e.message, true); }
  }
};

function renderToolkitChip() {
  const box = $('#toolkitBox');
  box.innerHTML = '';
  box.hidden = !me;
  if (box.hidden) return;
  const chip = el('div', 'kb-chip');
  chip.title = '查看工具包';
  chip.appendChild(el('span', '', '🧰'));
  chip.appendChild(el('span', 'grow', `工具包 · ${toolkits.length} 个`));
  chip.onclick = showToolkits;
  box.appendChild(chip);
}

const OP_NAME = {load: '读表格', extract: '提取', api: '接口', check: '校验', lookup: '查找补充', compute: '计算',
  match: '核对', total: '合计', anomaly: '异常值', trend: '趋势', pattern: '规律', report: '分析'};
const OCR_NAME = {macos: 'macOS 自带文字识别', windows: 'Windows 自带文字识别', vision: '视觉模型', none: '未配置（识别不了图片）'};
let toolkitConnectors = [], toolkitOcr = '';

function showToolkits() {
  const box = el('div');
  box.appendChild(el('h2', '', '工具包'));
  box.appendChild(el('div', 'hint', '工具包按固定步骤处理资料，可核对数据、检查异常并导出结果。发送前在输入框旁选择工具包。可写任务会创建「工具包同名」文件夹，并将结果保存到「结果_月_日_时_分」；只读任务可查看、下载，但不在任务文件夹落盘。'));
  const bar = el('div', 'row tk-bar');
  const add = el('button', 'small', '＋ 新建工具包');
  add.onclick = showToolkitWizard;
  bar.appendChild(add);
  if (toolkitCanManage) {
    const conn = el('button', 'secondary small', `🔌 接口连接（${toolkitConnectors.length}）`);
    conn.onclick = showConnectors;
    bar.appendChild(conn);
  }
  box.appendChild(bar);
  if (!toolkits.length) box.appendChild(el('div', 'kb-line', '还没有你可以使用的工具包。'));
  toolkits.forEach(tk => box.appendChild(toolkitSection(tk)));
  if (toolkitCanManage) {
    box.appendChild(el('div', 'hint', `文字识别：${OCR_NAME[toolkitOcr] || toolkitOcr}。示例数据：在终端运行 .venv/bin/python -m meagent.customtool demo <文件夹>，把这个文件夹添加为任务，再选择工具包发送任务；删掉的示例用 .venv/bin/python -m meagent.customtool examples 装回。`));
  }
  openModal(box, {wide: true});
}

function toolkitSection(tk) {
  const sec = el('div', 'kb-section');
  const h = el('h4', '', tk.name + ' ');
  h.appendChild(el('span', 'badge', '可用范围：' + tk.scope_labels.join('、')));
  if (tk.created_by) h.appendChild(el('span', 'badge muted', '创建人：' + tk.created_by));
  sec.appendChild(h);
  if (tk.description) sec.appendChild(el('div', 'kb-line', tk.description));
  const inputs = (tk.folder_inputs || []).map(d => `${tk.folder}/${d}`).join('、');
  sec.appendChild(el('div', 'hint', `📁 在任务里选择后会创建「${tk.folder}」文件夹` + (inputs ? `，文件放到 ${inputs}` : '') +
    `；每次完成后结果保存在 ${tk.folder}/结果_月_日_时_分。`));
  const ol = el('ol', 'tk-steps');
  tk.steps.forEach(s => {
    let text = `${s.title}（${OP_NAME[s.op] || s.op}`;
    if (s.input) text += `：${s.input.source === 'kb' ? '知识库' : '任务文件夹'} ${s.input.path}${s.input.pattern ? ' / ' + s.input.pattern : ''}`;
    if (s.fields && s.fields.length) text += `；字段：${s.fields.join('、')}`;
    ol.appendChild(el('li', '', text + '）'));
  });
  sec.appendChild(ol);
  if (tk.can_edit) {
    const row = el('div', 'tk-del');
    const edit = el('button', 'secondary small', '编辑');
    edit.onclick = async () => {
      try { showToolkitEditor((await getJSON('/toolkits/config?id=' + encodeURIComponent(tk.id))).config, {}); }
      catch (e) { alert(e.message); }
    };
    row.appendChild(edit);
    row.appendChild(passwordDelete(`工具包「${tk.name}」`, '删除后不能恢复，绑定了它的任务会改回不用工具包。',
      '/toolkits/delete', tk.id, async () => { await refreshToolkits(); showToolkits(); }));
    sec.appendChild(row);
  }
  return sec;
}

function passwordDelete(what, warning, url, id, after) {
  const wrap = el('span', 'tk-del-inline');
  const btn = el('button', 'danger small', '删除');
  wrap.appendChild(btn);
  btn.onclick = () => {
    wrap.innerHTML = '';
    wrap.className = 'tk-del';
    wrap.appendChild(el('div', 'kb-line', `${warning}请输入你的登录密码确认删除${what}：`));
    const row = el('div', 'row');
    const pwd = textInput('登录密码', 'password', 'current-password');
    const ok = el('button', 'danger small', '确认删除');
    const cancel = el('button', 'secondary small', '取消');
    const err = el('div', 'err');
    row.append(pwd, ok, cancel);
    wrap.append(row, err);
    pwd.focus();
    const go = async () => {
      if (!pwd.value) { err.textContent = '请输入密码'; return; }
      ok.disabled = true;
      try {
        await postJSON(url, {id, password: pwd.value});
        pwd.value = '';
        await after();
      } catch (e) { err.textContent = e.message; ok.disabled = false; pwd.value = ''; pwd.focus(); }
    };
    ok.onclick = go;
    submitOnEnter([pwd], go);
    cancel.onclick = () => { wrap.innerHTML = ''; wrap.className = 'tk-del-inline'; wrap.appendChild(btn); };
  };
  return wrap;
}

function showToolkitWizard() {
  const box = el('div');
  box.appendChild(el('h2', '', '新建工具包'));
  box.appendChild(el('div', 'hint', '用自己的话描述要做的流程：读哪些文件、检查什么、怎么核对、发现问题怎么处理、最后要什么结论。大模型会参考样例文件生成配置草稿，你检查、修改后再保存。'));
  const desc = el('textarea', 'tk-desc');
  desc.rows = 5;
  desc.placeholder = '例如：每月核对供应商发票和采购订单。发票是 PDF 和图片，放在「发票」文件夹；采购订单是 Excel，放在「采购订单」文件夹。按订单号和金额核对，金额差超过 1 元的列出来问我怎么处理；同一张发票不能报两次；最后分析差异原因，导出异常清单。';
  box.appendChild(desc);
  const srcRow = el('div', 'row');
  const src = el('select');
  const folderGrant = canManage && store.active !== GENERAL && grantOf(store.active);
  if (folderGrant) src.appendChild(new Option('参考当前任务文件夹里的文件：' + store.active.split('/').pop(), 'folder'));
  src.appendChild(new Option('参考知识库文件夹里的文件', 'kb'));
  src.appendChild(new Option('不参考文件', 'none'));
  const kbPath = textInput('知识库文件夹，例如 财务/发票', 'text');
  kbPath.hidden = src.value !== 'kb';
  src.onchange = () => { kbPath.hidden = src.value !== 'kb'; };
  srcRow.append(src, kbPath);
  box.appendChild(srcRow);
  const msg = el('div', 'hint');
  const row = el('div', 'row');
  const go = el('button', '', '生成草稿');
  const blank = el('button', 'secondary', '直接写配置');
  const back = el('button', 'secondary', '返回');
  row.append(go, blank, back);
  box.append(row, msg);
  back.onclick = showToolkits;
  blank.onclick = () => showToolkitEditor(TOOLKIT_TEMPLATE(), {isNew: true});
  go.onclick = async () => {
    if (!desc.value.trim()) { msg.textContent = '请先描述想做的流程'; return; }
    go.disabled = true;
    msg.textContent = '正在生成，大模型需要十几秒到一分钟……';
    try {
      const body = {description: desc.value.trim()};
      if (src.value === 'folder') body.folder = store.active;
      if (src.value === 'kb') body.kb_path = kbPath.value.trim();
      const res = await postJSON('/toolkits/draft', body);
      const seen = (res.samples || []).map(s => `${s.path || '根目录'}（表格 ${s.tables}，文档 ${s.docs}）`).join('；');
      showToolkitEditor(res.config, {isNew: true, note: (res.by === '大模型' ? '大模型生成的草稿' : '骨架') +
        (seen ? '，参考了：' + seen : '') + (res.error ? '。还需要修改：' + res.error : '。请检查后保存。')});
    } catch (e) { msg.textContent = '生成失败：' + e.message; go.disabled = false; }
  };
  openModal(box, {wide: true});
}

const TOOLKIT_TEMPLATE = () => ({
  id: 'my_toolkit', name: '我的工具包', description: '', scope: [],
  steps: [
    {id: 'data', title: '读取数据', op: 'load', input: {source: 'workspace', path: '数据', pattern: ''},
     fields: {'日期': ['日期'], '金额': ['金额']}, types: {'日期': 'date', '金额': 'number'},
     checks: [{rule: 'required', fields: ['日期', '金额'], on_fail: {action: 'mark'}}]},
    {id: 'outliers', title: '异常值', op: 'anomaly', source: 'data', field: '金额', method: 'iqr', threshold: 3,
     on_found: {action: 'mark'}},
    {id: 'report', title: '分析与建议', op: 'report', style: 'causal', export: true, prompt: '分析异常原因，给出处理建议。'},
  ],
});

const TOOLKIT_HELP = `步骤 op：load 读表格（Excel/CSV/Word/PDF 表格）· extract 提取字段（图片/PDF/Word，preset: invoice 发票 / contract 合同）· api 调用接口连接 · check 校验 · lookup 按关键字段补字段 · compute 公式算新字段 · match 两份数据逐条核对 · total 合计比较 · anomaly 异常值（iqr / zscore）· trend 趋势预警（rise_pct / fall_pct / consecutive）· pattern 规律（集中度、整数金额 round_unit、拆分 split_below、月末 period_end_days）· report 大模型分析（style: causal 因果分析，export: true 导出异常清单）
校验 rule：required 必填 · number · date · range(min,max) · regex(pattern) · unique 不重复 · in_list(values) · sum_equals(fields 之和 = equals) · due(days 天内到期 / 已过期)
分支 on_fail / on_unmatched / on_found / on_alert / on_missing：{"action": "mark|skip|stop"} 或 {"action": "ask", "question": "...", "options": [{"label": "...", "action": "mark|skip|stop"}]}
input.source：workspace 任务文件夹 / kb 知识库；scope：能使用的知识库文件夹，[] 表示所有人（普通用户不写就是只有自己能用）。`;

function showToolkitEditor(config, opts) {
  const o = opts || {};
  const box = el('div');
  box.appendChild(el('h2', '', o.isNew ? '新建工具包 · 检查配置' : `编辑工具包「${config.name || config.id}」`));
  if (o.note) box.appendChild(el('div', 'hint', o.note));
  const details = el('details', 'tk-help');
  details.appendChild(el('summary', '', '配置格式说明'));
  details.appendChild(el('pre', '', TOOLKIT_HELP));
  box.appendChild(details);
  const area = el('textarea', 'code');
  const clean = Object.assign({}, config);
  ['version', 'created_by', 'created_at'].forEach(k => delete clean[k]);
  area.value = JSON.stringify(clean, null, 2);
  area.spellcheck = false;
  box.appendChild(area);
  const msg = el('div', 'hint');
  const row = el('div', 'row');
  const check = el('button', 'secondary', '检查');
  const save = el('button', '', '保存');
  const back = el('button', 'secondary', '返回');
  row.append(check, save, back);
  box.append(row, msg);
  const parsed = () => {
    try { return JSON.parse(area.value); }
    catch (e) { msg.className = 'err'; msg.textContent = 'JSON 格式不对：' + e.message; return null; }
  };
  check.onclick = async () => {
    const cfg = parsed();
    if (!cfg) return;
    const res = await postJSON('/toolkits/validate', {config: cfg});
    msg.className = res.ok ? 'ok' : 'err';
    msg.textContent = res.ok ? `✅ 配置没问题：${res.summary.steps.length} 个步骤（${res.summary.steps.map(s => s.title).join(' → ')}），可用范围：${res.summary.scope_labels.join('、')}` : '❌ ' + res.error;
  };
  save.onclick = async () => {
    const cfg = parsed();
    if (!cfg) return;
    save.disabled = true;
    try {
      await postJSON('/toolkits/save', {config: cfg, new: !!o.isNew});
      await refreshToolkits();
      showToolkits();
    } catch (e) { msg.className = 'err'; msg.textContent = '保存失败：' + e.message; save.disabled = false; }
  };
  back.onclick = showToolkits;
  openModal(box, {wide: true, closable: false});
}

const CONNECTOR_TEMPLATE = () => ({
  id: 'erp', name: 'ERP 系统', description: '', base_url: 'https://erp.example.com/api',
  auth: {type: 'bearer', env: 'ERP_TOKEN'}, headers: {Accept: 'application/json'}, allow_private: false, timeout: 15, scope: [],
  endpoints: {supplier: {method: 'GET', path: '/suppliers/{code}', params: {}, rows: 'data', description: '按编码查供应商'}},
});

function showConnectors() {
  const box = el('div');
  box.appendChild(el('h2', '', '接口连接'));
  box.appendChild(el('div', 'hint', '工具包里的接口步骤只能调用这里配置的接口。密钥不写进配置：auth.env 写环境变量名，在 config.local.env 里设置它的值并重启。默认不允许访问内网和本机地址，访问内网系统要打开 allow_private。只有管理员可以配置。'));
  const bar = el('div', 'row tk-bar');
  const add = el('button', 'small', '＋ 新建接口连接');
  add.onclick = () => showConnectorEditor(CONNECTOR_TEMPLATE(), true);
  const back = el('button', 'secondary small', '返回工具包');
  back.onclick = showToolkits;
  bar.append(add, back);
  box.appendChild(bar);
  if (!toolkitConnectors.length) box.appendChild(el('div', 'kb-line', '还没有接口连接。'));
  toolkitConnectors.forEach(c => {
    const sec = el('div', 'kb-section');
    sec.appendChild(el('h4', '', `${c.name}（${c.id}）`));
    if (c.description) sec.appendChild(el('div', 'kb-line', c.description));
    if (c.config) sec.appendChild(el('div', 'kb-line', '地址：' + c.config.base_url + (c.config.allow_private ? '（允许内网）' : '')));
    if (c.secret_problem) sec.appendChild(el('div', 'err', c.secret_problem));
    const ul = el('ul', 'tk-steps');
    Object.entries(c.endpoints).forEach(([k, v]) => ul.appendChild(el('li', '', `${k}：${v.method} ${v.path}${v.description ? ' — ' + v.description : ''}`)));
    sec.appendChild(ul);
    const row = el('div', 'tk-del');
    const edit = el('button', 'secondary small', '编辑');
    edit.onclick = () => showConnectorEditor(c.config, false);
    const test = el('button', 'secondary small', '测试');
    test.onclick = () => showConnectorTest(c);
    row.append(edit, test, passwordDelete(`接口连接「${c.name}」`, '用到它的工具包会无法运行。', '/connectors/delete', c.id,
      async () => { await refreshToolkits(); showConnectors(); }));
    sec.appendChild(row);
    box.appendChild(sec);
  });
  openModal(box, {wide: true});
}

function showConnectorEditor(config, isNew) {
  const box = el('div');
  box.appendChild(el('h2', '', isNew ? '新建接口连接' : `编辑接口连接「${config.name}」`));
  box.appendChild(el('div', 'hint', 'auth.type：none / bearer / header / query / basic；endpoints 里每个接口写 method（GET / POST）、path（可以用 {参数}）、rows（返回 JSON 里记录列表的位置，点号分隔）。'));
  const area = el('textarea', 'code');
  area.value = JSON.stringify(config, null, 2);
  area.spellcheck = false;
  const msg = el('div', 'hint');
  const row = el('div', 'row');
  const save = el('button', '', '保存');
  const back = el('button', 'secondary', '返回');
  row.append(save, back);
  box.append(area, row, msg);
  back.onclick = showConnectors;
  save.onclick = async () => {
    let cfg;
    try { cfg = JSON.parse(area.value); } catch (e) { msg.className = 'err'; msg.textContent = 'JSON 格式不对：' + e.message; return; }
    try { await postJSON('/connectors/save', {config: cfg}); await refreshToolkits(); showConnectors(); }
    catch (e) { msg.className = 'err'; msg.textContent = '保存失败：' + e.message; }
  };
  openModal(box, {wide: true, closable: false});
}

function showConnectorTest(c) {
  const box = el('div');
  box.appendChild(el('h2', '', `测试接口「${c.name}」`));
  const row = el('div', 'row');
  const ep = el('select');
  Object.keys(c.endpoints).forEach(k => ep.appendChild(new Option(k, k)));
  const params = textInput('参数 JSON，例如 {"base": "CNY"}', 'text');
  const go = el('button', '', '调用');
  row.append(ep, params, go);
  const out = el('pre', 'tk-test');
  const back = el('button', 'secondary', '返回');
  back.onclick = showConnectors;
  box.append(row, out, back);
  go.onclick = async () => {
    let p = {};
    try { p = params.value.trim() ? JSON.parse(params.value) : {}; } catch (e) { out.textContent = '参数不是 JSON'; return; }
    out.textContent = '调用中……';
    try {
      const res = await postJSON('/connectors/test', {id: c.id, endpoint: ep.value, params: p});
      out.textContent = `得到 ${res.count} 条记录，前几条：\n` + JSON.stringify(res.sample, null, 2);
    } catch (e) { out.textContent = '失败：' + e.message; }
  };
  openModal(box, {wide: true});
}

function renderToolkitChoice(round) {
  const a = round.approval || {};
  const card = el('div', 'approval');
  card.appendChild(el('h3', '', `工具包「${a.toolkit || ''}」需要你决定`));
  const lines = ['步骤：' + (a.step || ''), a.question || ''];
  if ((a.details || []).length) lines.push('', ...a.details);
  card.appendChild(el('pre', '', lines.join('\n')));
  const row = el('div', 'options');
  (a.options || []).forEach(label => {
    const b = el('button', '', label);
    b.disabled = busy;
    b.onclick = () => resumeRound(round.id, true, label);
    row.appendChild(b);
  });
  card.appendChild(row);
  return card;
}

// ---------------------------------------------------------------- 启动
async function startApp() {
  store = {active: localStorage.getItem(activeKeyStorage()) || GENERAL, rounds: {}, summary: {}};
  refreshKB();
  refreshToolkits();
  try { await refreshTasks(); } catch (e) { return; }
  await setActive(store.active);
}

async function boot() {
  renderUserBox();
  let status = {};
  try { status = await getJSON('/auth/status'); } catch (e) {}
  if (status.setup_needed) { showSetup(); return; }
  if (!status.user) { showLogin(); return; }
  afterLogin(status.user);
}

async function showConnect() {
  const box = el('div');
  box.appendChild(el('h2', '', '手机连接'));
  box.appendChild(el('div', 'hint', '手机和这台电脑连同一个 WiFi，用相机扫描二维码即可打开，然后用账号登录。'));
  const status = el('div', 'hint', '正在读取地址…');
  box.appendChild(status);
  openModal(box);
  $('#connectBtn').style.visibility = 'hidden';
  try {
    const data = await getJSON('/connect');
    if (!data.url) {
      status.textContent = '没有检测到局域网地址。请确认电脑已连上 WiFi。';
      return;
    }
    status.remove();
    const img = el('img', 'connect-qr');
    img.src = '/connect.svg';
    img.alt = '服务地址二维码';
    box.appendChild(img);
    box.appendChild(el('div', 'connect-url', data.url));
    (data.urls || []).slice(1).forEach(url => box.appendChild(el('div', 'hint', '其他地址：' + url)));
  } catch (e) {
    status.textContent = e.message || '读取地址失败';
  }
}

$('#connectBtn').onclick = showConnect;

function closePanels() {
  document.body.classList.remove('panel-tasks', 'panel-me');
  $('#panelMask').hidden = true;
}

function togglePanel(name) {
  const open = document.body.classList.contains(name);
  closePanels();
  if (open) return;
  document.body.classList.add(name);
  $('#panelMask').hidden = false;
}

$('#taskBtn').onclick = () => togglePanel('panel-tasks');
$('#meBtn').onclick = () => togglePanel('panel-me');
$('#panelMask').onclick = closePanels;
window.addEventListener('resize', () => {
  if (!window.matchMedia('(max-width: 900px)').matches) closePanels();
});

boot();
