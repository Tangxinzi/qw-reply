'use strict';
let loaded;
let changes = 0;
const clearKeys = new Set();

function element(tag, text, cls) {
  const item = document.createElement(tag);
  if (text !== undefined) item.textContent = text;
  if (cls) item.className = cls;
  return item;
}
function action(text, handler, cls = 'subtle-action') {
  const button = element('button', text, cls);
  button.type = 'button';
  button.onclick = handler;
  return button;
}
function stamp(ts) {
  if (!ts) return '暂无';
  return new Date(ts * 1000).toLocaleString('zh-CN', {hour12:false, timeZone:'Asia/Shanghai'});
}
async function api(path, body, method) {
  const options = {method: method || (body ? 'POST' : 'GET'), headers: {'X-QW-Console': '1'}};
  if (body instanceof FormData) {
    options.body = body;
  } else if (body) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch('/api/' + path, options);
  } catch {
    throw Error('服务连接中断，请检查后台是否运行');
  }
  const result = await response.json().catch(() => ({}));
  if (!response.ok) throw Error(result.error || '服务暂时不可用，请重试');
  return result;
}
async function busy(button, task) {
  if (button?.disabled) return;
  if (button) button.disabled = true;
  try {
    await task();
  } catch (error) {
    notify(error.message);
  } finally {
    if (button) button.disabled = false;
  }
}
function bind(id, fn) {
  const button = byId(id);
  button.onclick = () => busy(button, fn);
}
function markEdit() {
  changes += 1;
  statusText.textContent = '未保存';
  statusText.classList.add('edited');
}
function updateSecrets() {
  if (!loaded) return;
  for (const field of keyFields) {
    const remove = field.parentElement.querySelector('.forget');
    const changed = field.id === 'apiKey'
      ? textOf('baseUrl').replace(/\/+$/, '') !== loaded.values.baseUrl
      : textOf('corpId') !== loaded.values.corpId;
    const stored = loaded.saved[field.id] && !changed;
    const cleared = clearKeys.has(field.id);
    remove.hidden = !stored || !!field.value;
    remove.textContent = cleared ? '撤销' : '清除';
    field.dataset.saved = String(!remove.hidden);
    field.placeholder = field.dataset.hint;
    if (stored) field.placeholder = cleared ? '保存后清除' : '已保存，留空继续使用';
    if (loaded.saved[field.id] && changed) field.placeholder = '地址或企业已变更，请重新填写';
  }
}
for (const field of keyFields) {
  field.dataset.hint = field.placeholder;
  const remove = action('清除', () => {
    if (clearKeys.has(field.id)) clearKeys.delete(field.id);
    else clearKeys.add(field.id);
    updateSecrets();
    markEdit();
  }, 'forget icon-btn');
  remove.hidden = true;
  field.parentElement.append(remove);
}
function formData() {
  if (!loaded) throw Error('请刷新并重新读取配置');
  const values = {};
  for (const key of Object.keys(loaded.values)) {
    const input = byId(key);
    values[key] = input.type === 'checkbox' ? input.checked : input.value;
  }
  for (const input of keyFields) values[input.id] = input.value.trim();
  return {values, rev:loaded.rev, clear:[...clearKeys].filter(key => !values[key])};
}
function showSchedule() {
  for (const el of all('.hours')) el.hidden = byId('schedule').value === 'all';
}
function populate(result) {
  loaded = result;
  for (const [key, value] of Object.entries(loaded.values)) {
    const field = byId(key);
    if (field.type === 'checkbox') field.checked = value;
    else field.value = value;
  }
  for (const field of keyFields) field.value = '';
  for (const field of all('[aria-invalid]')) clearError(field);
  clearKeys.clear();
  statusText.textContent = loaded.rev ? '已保存' : '待配置';
  statusText.classList.remove('edited');
  updateSecrets();
  showSchedule();
  concealKeys();
}
async function save() {
  const ticket = changes;
  const result = await api('config', formData());
  if (changes === ticket) populate(result);
  else {
    loaded = result;
    updateSecrets();
  }
  notify(result.values.enabled ? '配置已保存，正式回复已开启' : '配置已保存，正式回复已关闭');
  await checkStatus();
}
function readyToConnect(keys) {
  if (!loaded) throw Error('请等待配置加载完成');
  for (const key of keys) {
    const input = byId(key);
    if (textOf(key) || (input.dataset.saved === 'true' && !clearKeys.has(key))) continue;
    const label = input.labels[0].firstChild.textContent.trim();
    showError(input, '请先填写' + label);
    input.focus();
    return false;
  }
  return true;
}
byId('save').onclick = () => {
  const perform = () => busy(byId('save'), save);
  if (active.checked && !loaded?.values.enabled) {
    ask('开启正式回复？','保存成功后，系统会处理所选微信客服账号的新咨询。请确认已用测试账号验证回复与人工接管。','保存并开启',perform);
  } else perform();
};
byId('reset').onclick = () => ask('重置服务配置？',
  '将停用正式回复，清除已保存的密钥、公司资料和规则，恢复初始配置。知识库和历史会话保留。',
  '确认重置', () => busy(byId('reset'), async () => {
    populate(await api('reset', {rev:loaded.rev}));
    selectTab(tabs[0]);
    startChat(false);
    await checkStatus();
    notify('配置已重置');
  }));
settings.onsubmit = event => event.preventDefault();
settings.oninput = event => {
  const field = event.target;
  clearError(field);
  markEdit();
  clearKeys.delete(field.id);
  updateSecrets();
  if (!trial && field.closest('#company, #rules')) displayLocal();
};
active.onchange = () => {
  markEdit();
  notify('点击「保存配置」后生效');
};
byId('advanced').oninput = () => { markEdit(); showSchedule(); };
function advanced(model) {
  byId('modelOptions').hidden = !model;
  byId('policyOptions').hidden = model;
  byId('advancedTitle').textContent = model ? '模型参数与费用' : '接待与回复策略';
  byId('advanced').showModal();
}
byId('showModel').onclick = () => advanced(true);
byId('showPolicy').onclick = () => advanced(false);

function waitTime(seconds) {
  if (seconds < 60) return seconds + ' 秒';
  if (seconds < 3600) return Math.floor(seconds / 60) + ' 分钟';
  return Math.floor(seconds / 3600) + ' 小时';
}
function openWorkers() {
  byId('connection').close();
  document.querySelector('[data-page=setup]').click();
  selectTab(byId('tab-rules'));
  byId('workers').focus();
  byId('workers').select();
}
byId('openRules').onclick = openWorkers;
byId('editWorkers').onclick = openWorkers;
function showCapacity(info) {
  const capacity = byId('headCapacity');
  capacity.hidden = false;
  capacity.textContent = '接待 ' + info.active + '/' + info.workers + ' · 等待 ' + info.waiting;
  const state = byId('queueState');
  state.textContent = info.enabled ? '正式回复已开启' : '正式回复已关闭';
  state.classList.toggle('idle', !info.enabled);
  byId('occupied').textContent = info.active + ' / ' + info.workers;
  byId('waiting').textContent = info.waiting + ' 人';
  byId('oldest').textContent = waitTime(info.oldest);
  byId('retrying').textContent = info.retrying + ' 人';
  byId('loadBar').style.width = Math.min(100, 100 * info.active / info.workers) + '%';
}
let statusVersion = 0;
async function checkStatus() {
  const version = ++statusVersion;
  const info = await api('status');
  if (version !== statusVersion) return;
  showCapacity(info);
  const button = byId('serviceStatus');
  button.classList.toggle('online', !!info.verified);
  button.classList.toggle('errorState', !!info.syncError);
  byId('serviceText').textContent = info.syncError ? '同步异常' : (info.verified ? '回调已验证' : '回调待验证');
  if (loaded && info.rev !== loaded.rev) statusText.textContent = '配置已更新，请刷新';
  const list = byId('diagnostics');
  list.replaceChildren();
  for (const [name,value] of [
    ['正式回复',info.enabled ? '已开启' : '已关闭'], ['回调验证',info.verified ? stamp(info.verified) : '等待平台验证'],
    ['最近回调',stamp(info.callback)], ['最近同步',stamp(info.synced)],
    ['正在接待 / 并发上限',info.active + ' / ' + info.workers + ' 人'],
    ['等待客户',info.waiting + ' 人'], ['最长已等',waitTime(info.oldest)], ['等待重试',info.retrying + ' 人'],
    ['最近客户消息',stamp(info.last)], ['待处理消息',info.pending],
    ['同步异常',info.syncError || '无'], ['上次处理异常',info.problem || '无']
  ]) {
    const line = element('div', undefined, 'line diag');
    line.append(element('b',name),element('span',value));
    list.append(line);
  }
}
bind('serviceStatus',async () => { await checkStatus(); byId('connection').showModal(); });
bind('checkStatus', checkStatus);
bind('testWx',async () => {
  if (!readyToConnect(['corpId', 'secret'])) return;
  const {accounts} = await api('accounts', formData());
  if (!accounts.length) throw Error('已连接，当前应用没有可见的客服账号');
  const list = byId('choices');
  list.replaceChildren();
  for (const item of accounts) {
    const choice = action('', () => {
      byId('kfId').value = item.open_kfid;
      clearError(byId('kfId'));
      byId('accountDialog').close();
      markEdit();
    },'choice');
    const name = element('span',item.name);
    name.append(element('small',item.open_kfid));
    const label = item.manage_privilege ? '可管理' : '待授权';
    choice.append(name,element('span',label,'badge'));
    list.append(choice);
  }
  byId('accountDialog').showModal();
});
bind('getQR',async () => {
  if (!readyToConnect(['corpId', 'secret', 'kfId'])) return;
  const {url,image} = await api('link', formData());
  byId('link').value = url;
  byId('qrImage').src = image;
  byId('download').href = image;
  byId('qr').showModal();
});
bind('copyLink',async () => {
  try {
    await navigator.clipboard.writeText(byId('link').value);
    notify('客服链接已复制');
  } catch {
    byId('link').select();
    notify('请手动复制选中的链接');
  }
});
bind('testAI',async () => {
  if (!readyToConnect(['model', 'baseUrl', 'apiKey'])) return;
  notify('正在向当前模型发送测试请求…');
  await api('model', formData());
  notify('模型连接成功，可在「AI 试聊」测试回复');
});

let trial = false;
let questions = [];
let trialHistory = [];
let started;
let sending = false;
function displayLocal() {
  const tag = !trial ? '示例对话 · ' : '今天 ';
  chat.replaceChildren(element('div', tag + timeLabel(started),'time'));
  if (textOf('welcome')) bubble('assistant',textOf('welcome'));
  for (const question of questions) {
    bubble('customer',question);
    bubble('assistant',reply(question));
  }
  chat.scrollTop = chat.scrollHeight;
}
function startChat(model, example=false) {
  if (sending) return;
  started = new Date();
  trial = model;
  questions = example ? ['你们的营业时间是？'] : [];
  trialHistory = [];
  byId('trialMode').setAttribute('aria-pressed',String(model));
  byId('mockMode').setAttribute('aria-pressed',String(!model));
  message.value = '';
  message.placeholder = model ? '向 AI 提问…' : '模拟客户提问…';
  byId('sourceHint').hidden = !model;
  byId('sourceHint').textContent = '使用当前配置试聊，按模型服务商标准计费。';
  displayLocal();
}
async function send(question) {
  if (!question || sending) return;
  if (!trial) {
    questions.push(question);
    displayLocal();
    return;
  }
  sending = true;
  const controls = all('.questions button, .mode-switch button, #restart, #composer button');
  for (const button of controls) button.disabled = true;
  bubble('customer',question);
  const waiting = bubble('assistant','正在处理…');
  chat.scrollTop = chat.scrollHeight;
  try {
    const answer = await api('chat',{...formData(), question, history:trialHistory.slice(-40)});
    waiting.querySelector('p').textContent = answer.text;
    trialHistory.push({role:'user',content:question},{role:'assistant',content:answer.text});
    byId('sourceHint').textContent = answer.sources.length
      ? '检索参考：' + answer.sources.join('、')
      : (answer.action === 'ai' ? '模型已回复' : '已命中回复规则');
  } catch (error) {
    waiting.querySelector('p').textContent = error.message;
    if (!message.value) message.value = question;
  } finally {
    chat.scrollTop = chat.scrollHeight;
    sending = false;
    for (const button of controls) button.disabled = false;
  }
}
byId('composer').onsubmit = event => {
  event.preventDefault();
  if (sending || !message.value.trim()) return;
  const text = message.value.trim();
  message.value = '';
  send(text);
  message.focus();
};
for (const button of all('[data-question]')) button.onclick = () => send(button.dataset.question);
byId('mockMode').onclick = () => { if (trial) startChat(false); };
byId('trialMode').onclick = () => { if (!trial) startChat(true); };
byId('restart').onclick = () => startChat(trial);

let documents = [];
let editing = null;
function renderDocs() {
  const root = byId('docs');
  const filter = byId('category').value;
  const query = textOf('docFilter').toLowerCase();
  root.replaceChildren();
  for (const doc of documents) {
    if (filter && doc.category !== filter) continue;
    if (!(doc.title + doc.summary).toLowerCase().includes(query)) continue;
    const item = element('div',undefined,'entry');
    const line = element('div',undefined,'line');
    line.append(element('span',doc.category,'badge'),element('span',doc.size + ' 字','hint'));
    const actions = element('div',undefined,'line');
    actions.append(action('查看与编辑', () => busy(null,async () => editDocument(await api('knowledge/'+doc.id)))),
      action('删除', () => ask('删除知识条目？',doc.title,'确认删除',() => busy(null,async () => {
        await api('knowledge/'+doc.id,null,'DELETE');
        await loadDocs();
      })), 'danger'));
    item.append(line,element('h3',doc.title),element('p',doc.summary),actions);
    root.append(item);
  }
  byId('docCount').textContent = root.childElementCount + ' 个条目';
  if (!root.childElementCount) {
    const empty = element('div',undefined,'empty');
    empty.append(element('b',documents.length ? '没有匹配的条目' : '添加第一份业务资料'),
      documents.length ? '试试其他关键词或分类' : '可以从产品价格表、售后政策或常见问题开始');
    root.append(empty);
  }
}
async function loadDocs() {
  const data = await api('knowledge');
  documents = data.items;
  if (!byId('category').options.length) {
    byId('category').add(new Option('全部分类',''));
    for (const title of data.categories) {
      byId('category').add(new Option(title,title));
      byId('docCategory').add(new Option(title,title));
    }
  }
  renderDocs();
}
let editVersion = 0;
function editDocument(doc) {
  editVersion += 1;
  editing = doc;
  byId('editHeading').textContent = doc ? '编辑知识条目' : '新建知识条目';
  byId('docTitle').value = doc?.title || '';
  byId('docBody').value = doc?.body || '';
  byId('docCategory').value = doc?.category || byId('category').value || '常见问题';
  byId('docEditor').showModal();
}
byId('category').onchange = renderDocs;
byId('docFilter').oninput = renderDocs;
byId('addDoc').onclick = () => editDocument(null);
byId('import').onclick = () => { editDocument(null); byId('docFile').click(); };
byId('attach').onclick = () => byId('docFile').click();
byId('docFile').onchange = event => busy(byId('attach'), async () => {
  const file = event.target.files[0];
  event.target.value = '';
  if (!file) return;
  const data = new FormData();
  data.append('file',file);
  const editor = byId('docEditor');
  const edit = editVersion;
  const field = byId('docBody');
  byId('commitDoc').disabled = true;
  try {
    notify('正在提取文字…');
    const {text} = await api('extract',data);
    if (!editor.open || edit !== editVersion) return;
    if (!textOf('docTitle')) byId('docTitle').value = file.name.replace(/\.[^.]+$/, '').slice(0,120);
    field.value = [field.value, text].filter(Boolean).join('\n\n');
    notify('提取完成，请检查正文后保存');
  } finally {
    byId('commitDoc').disabled = false;
  }
});
bind('commitDoc',async () => {
  await api('knowledge',{id:editing?.id, updated:editing?.updated, title:textOf('docTitle'),
    category:byId('docCategory').value,body:textOf('docBody')});
  byId('docEditor').close();
  byId('category').value = '';
  byId('docFilter').value = '';
  await loadDocs();
  notify('知识库已更新');
});

const states = ['待处理','智能接待','排队中','人工接待','已结束'];
const roles = {customer:'客户', media:'客户', human:'接待人员', ai:'AI', rule:'规则', away:'非服务时间',
  greeting:'欢迎语', fallback:'备用回复', notice:'接待提示', transfer:'转接记录'};
const delivery = {skipped:'已跳过',pending:'待处理', sending:'发送中', accepted:'接口已接受', unknown:'结果待核实', failed:'失败', recalled:'已撤回'};
let selected;
let people = [];
let queryVersion = 0;
let logVersion = 0;
async function loadUsers(more=false) {
  const version = ++queryVersion;
  const query = new URLSearchParams({q:textOf('customerSearch')});
  if (more && people.length) {
    const last = people.at(-1);
    query.set('last',last.last);
    query.set('after',last.uid);
  }
  const data = await api('customers?' + query);
  if (version !== queryVersion) return;
  const existing = new Set(people.map(person => person.uid));
  people = more ? people.concat(data.items.filter(person => !existing.has(person.uid))) : data.items;
  byId('moreUsers').hidden = !data.more;
  const list = byId('customersList');
  list.replaceChildren();
  byId('lastCustomer').textContent = people.length ? '最近消息 ' + stamp(people[0].last) : '';
  if (!people.length) list.append(element('div','暂无匹配的客户','empty'));
  for (const person of people) {
    const row = action('',() => busy(null,() => choose(person)),'customerRow');
    row.dataset.uid = person.uid;
    row.append(element('b',person.note || person.uid),element('p',person.summary || states[person.state]));
    list.append(row);
  }
  const match = people.find(person => person.uid === selected?.uid && person.scope === selected?.scope);
  await choose(match || people[0]);
}
async function choose(person) {
  selected = person;
  byId('chooseUser').hidden = !!person;
  byId('chosen').hidden = !person;
  if (!person) { logVersion += 1; return; }
  for (const button of all('.customerRow')) button.classList.toggle('current',button.dataset.uid === person.uid);
  byId('clientTitle').textContent = person.uid;
  byId('clientStatus').textContent = states[person.state] + (person.paused ? ' · AI 已暂停' : '');
  byId('clientNote').value = person.note;
  byId('pause').textContent = person.paused ? '恢复 AI' : '暂停 AI';
  byId('transfer').disabled = person.state > 1;
  byId('log').replaceChildren();
  await showMessages();
}
async function showMessages(before) {
  const version = ++logVersion;
  const params = new URLSearchParams({uid:selected.uid,scope:selected.scope});
  if (before) params.set('before',before);
  const data = await api('conversation?' + params);
  if (version !== logVersion) return;
  const log = byId('log');
  const oldHeight = log.scrollHeight;
  const fragment = document.createDocumentFragment();
  if (data.more) fragment.append(action('加载更早的消息', () => busy(null,() => showMessages(data.items[0].id))));
  for (const row of data.items) {
    const article = element('article',undefined,['customer','media'].includes(row.role) ? 'in':'out');
    const meta = [roles[row.role], stamp(row.ts), delivery[row.status],row.detail].filter(Boolean);
    article.append(element('small',meta.join(' · '),row.detail ? 'issue':''),element('p',row.body));
    fragment.append(article);
  }
  log.querySelector('button')?.remove();
  log.prepend(fragment);
  log.scrollTop = before ? log.scrollHeight - oldHeight : log.scrollHeight;
}
async function manage(action) {
  const person = selected;
  const note = textOf('clientNote');
  const result = await api('customer',{scope:person.scope,uid:person.uid,action,note});
  if (selected !== person) return;
  Object.assign(person, result.customer);
  const row = all('.customerRow').find(item => item.dataset.uid === person.uid);
  if (row) row.querySelector('b').textContent = person.note || person.uid;
  const unsaved = byId('clientNote').value;
  await choose(person);
  if (person === selected && action !== 'note' && byId('clientNote').value === person.note) {
    byId('clientNote').value = unsaved;
  }
  notify('客户状态已更新');
}
byId('lookup').onsubmit = event => { event.preventDefault(); busy(null,() => loadUsers()); };
bind('refreshUsers',() => loadUsers());
bind('moreUsers',() => loadUsers(true));
bind('saveNote',() => manage('note'));
bind('pause',() => manage(selected.paused ? 'resume' : 'pause'));
bind('pullState',() => manage('refresh'));
byId('transfer').onclick = () => ask('将当前客户转人工？','企业微信会把会话交给指定接待人员或接待池，同时暂停 AI 回复。','确认转接',
  () => busy(null,() => manage('transfer')));

let statsVersion = 0;
async function loadStats() {
  const version = ++statsVersion;
  const {counts,usage} = await api('stats?days=' + byId('days').value);
  if (version !== statsVersion) return;
  const metrics = byId('metrics');
  metrics.replaceChildren();
  for (const [name,value] of Object.entries({'咨询客户':counts.people,'客户消息':counts.inbound,
    '回复已提交':counts.replies,'人工转接':counts.transfers,'失败或待核实':counts.failures})) {
    const block = element('div',name,'metric card');
    block.append(element('b',value.toLocaleString()));
    metrics.append(block);
  }
  byId('usage').replaceChildren();
  byId('noUsage').hidden = !!usage.length;
  let total = 0;
  for (const item of usage) {
    const row = element('tr');
    const kind = {test:'连接测试',trial:'AI 试聊',live:'正式回复'}[item.kind];
    for (const part of [item.model,kind,item.calls,item.successes,item.incoming,item.outgoing,'¥ '+item.cost.toFixed(6)]) {
      row.append(element('td',part));
    }
    byId('usage').append(row);
    total += item.cost;
  }
  byId('totalCost').textContent = '预计 ¥ ' + total.toFixed(6);
}
byId('days').onchange = () => busy(null,loadStats);
bind('refreshStats',loadStats);
const pages = {setup:checkStatus, library:loadDocs, customers:loadUsers, stats:() => Promise.all([loadStats(),checkStatus()])};
for (const button of all('[data-page]')) {
  button.onclick = () => {
    const id = button.dataset.page;
    for (const item of all('[data-page]')) item.removeAttribute('aria-current');
    button.setAttribute('aria-current','page');
    for (const key of Object.keys(pages)) byId(key).hidden = key !== id;
    concealKeys();
    window.scrollTo(0, 0);
    busy(null,pages[id]);
  };
}
busy(null,async () => {
  populate(await api('config'));
  startChat(false,true);
  await checkStatus();
});
setInterval(() => {
  if (!document.hidden) {
    checkStatus().catch(() => {
      byId('serviceText').textContent = '服务离线';
      byId('headCapacity').hidden = true;
      byId('queueState').textContent = '服务离线';
      for (const id of ['occupied','waiting','oldest','retrying']) byId(id).textContent = '—';
      byId('loadBar').style.width = '0';
    });
  }
},3000);
