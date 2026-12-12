
'use strict';
const byId = id => document.getElementById(id);
const all = selector => Array.from(document.querySelectorAll(selector));
const settings = byId('settings');
const tabs = all('.tab');
const active = byId('enabled');
const statusText = byId('state');
const guide = byId('guide');
const dialog = byId('confirm');
const chat = document.querySelector('.conversation');
const message = byId('message');
const providerDefaults = {
  openai: ['https://api.openai.com/v1', 'gpt-4o-mini'],
  deepseek: ['https://api.deepseek.com', 'deepseek-v4-flash'],
  qwen: ['https://dashscope.aliyuncs.com/compatible-mode/v1', 'qwen-plus'],
  custom: ['', '']
};
function timeLabel(date) {
  return date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false });
}
let toastTimer;
function notify(text) {
  clearTimeout(toastTimer);
  const toast = byId('toast');
  const host = document.querySelector('dialog[open]') || document.body;
  host.append(toast);
  toast.textContent = text;
  toast.hidden = false;
  toastTimer = setTimeout(() => { toast.hidden = true; }, 2700);
}
function ask(title, body, action, onConfirm) {
  byId('confirmTitle').textContent = title;
  byId('confirmBody').textContent = body;
  byId('confirmOK').textContent = action;
  dialog.onsubmit = event => {
    event.preventDefault();
    dialog.close();
    if (event.submitter?.value === 'ok') onConfirm();
  };
  dialog.showModal();
}
const tabNotes = {
  'tab-wecom': byId('note').textContent,
  'tab-ai': '更换接口地址后，请重新填写 API Key。',
  'tab-company': '营业时间用于回答客户问题。自动接待时段在「回复规则」中设置。',
  'tab-rules': '同一客户按顺序回复，超出并发人数时自动排队。'
};
function selectTab(tab) {
  for (const item of tabs) {
    const selected = item === tab;
    item.setAttribute('aria-selected', String(selected));
    item.tabIndex = selected ? 0 : -1;
    byId(item.getAttribute('aria-controls')).hidden = !selected;
  }
  byId('aiActions').hidden = tab.id !== 'tab-ai';
  byId('getQR').hidden = tab.id !== 'tab-wecom';
  byId('ruleActions').hidden = tab.id !== 'tab-rules';
  byId('note').textContent = tabNotes[tab.id];
  document.querySelector('.note use').setAttribute('href',
    tab.id === 'tab-wecom' ? '#i-shield-check' : '#i-circle-help');
  hideTip();
  concealKeys();
}
tabs.forEach((tab, index) => {
  tab.onclick = () => selectTab(tab);
  tab.onkeydown = event => {
    const destinations = {
      ArrowRight: (index + 1) % tabs.length,
      ArrowLeft: (index + tabs.length - 1) % tabs.length,
      Home: 0,
      End: tabs.length - 1
    };
    if (!(event.key in destinations)) return;
    event.preventDefault();
    const destination = tabs[destinations[event.key]];
    selectTab(destination);
    destination.focus();
  };
});

const headings = {intro: '接入指南', credentials: '获取企业微信凭证', models: 'AI 配置说明'};
for (const button of all('[data-guide]')) {
  button.onclick = () => {
    const topic = button.dataset.guide;
    byId('guideTitle').textContent = headings[topic];
    for (const id of Object.keys(headings)) byId(id).hidden = id !== topic;
    guide.showModal();
    guide.scrollTop = 0;
  };
}
for (const button of all('[data-close]')) button.onclick = () => button.closest('dialog').close();
const tooltip = byId('tooltip');
function hideTip() { tooltip.hidden = true; }
function showTip(button) {
  const box = button.getBoundingClientRect();
  tooltip.textContent = button.dataset.tip;
  tooltip.hidden = false;
  const left = Math.max(10, Math.min(box.left - 10, innerWidth - tooltip.offsetWidth - 12));
  tooltip.style.left = left + 'px';
  const above = box.top - tooltip.offsetHeight - 8;
  tooltip.style.top = (above > 8 ? above : box.bottom + 8) + 'px';
}
for (const button of all('.tip')) {
  button.setAttribute('aria-describedby', 'tooltip');
  button.onmouseenter = button.onfocus = button.onclick = () => showTip(button);
  button.onmouseleave = button.onblur = hideTip;
}
document.addEventListener('keydown', event => { if (event.key === 'Escape') hideTip(); });
document.addEventListener('pointerdown', event => { if (!event.target.closest('.tip')) hideTip(); });
window.addEventListener('scroll', hideTip, true);
window.addEventListener('resize', hideTip);

function setVisibility(button, visible) {
  const input = button.previousElementSibling;
  input.type = visible ? 'text' : 'password';
  button.querySelector('use').setAttribute('href', visible ? '#i-eye-off' : '#i-eye');
  const label = button.getAttribute('aria-label').slice(2);
  button.setAttribute('aria-label', (visible ? '隐藏' : '显示') + label);
}
function concealKeys() {
  for (const button of all('.reveal')) setVisibility(button, false);
}
for (const button of all('.reveal')) {
  button.onclick = () => setVisibility(button, button.previousElementSibling.type === 'password');
}
const keyFields = all('.reveal').map(button => button.previousElementSibling);
window.addEventListener('pagehide', () => {
  for (const input of keyFields) input.value = '';
  concealKeys();
});
document.addEventListener('visibilitychange', () => {
  if (document.hidden) concealKeys();
});
byId('copyUrl').onclick = async () => {
  const url = byId('callback');
  if (!url.value.trim()) {
    url.focus();
    notify('请先填写回调地址');
    return;
  }
  try {
    await navigator.clipboard.writeText(url.value.trim());
    notify('回调地址已复制');
  } catch {
    url.select();
    notify('已选中回调地址，请手动复制');
  }
};
function randomToken(length) {
  const chars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789';
  let result = '';
  while (result.length < length) {
    const bytes = crypto.getRandomValues(new Uint8Array(64));
    for (const byte of bytes) {
      if (byte < 248) result += chars[byte % 62];
      if (result.length === length) return result;
    }
  }
  return result;
}
function generateKeys() {
  // 32 字节密钥采用无填充 Base64，结果为 43 位。
  let key;
  do {
    const bytes = crypto.getRandomValues(new Uint8Array(32));
    key = btoa(String.fromCharCode(...bytes)).slice(0, 43);
  } while (/[+/]/.test(key));
  byId('token').value = randomToken(32);
  byId('aesKey').value = key;
  updateSecrets();
  concealKeys();
  clearError(byId('token'));
  clearError(byId('aesKey'));
  markEdit();
  notify('已生成密钥，请在保存前复制到企业微信后台');
}
byId('generate').onclick = () => {
  if (byId('token').value || byId('aesKey').value || loaded?.saved.aesKey) {
    ask('重新生成回调密钥？', '本页已填的 Token 和 EncodingAESKey 将被替换。', '重新生成', generateKeys);
  } else {
    generateKeys();
  }
};

byId('provider').onchange = event => {
  const [url, model] = providerDefaults[event.target.value];
  byId('baseUrl').value = url;
  byId('model').value = model;
  byId('apiKey').value = '';
  updateSecrets();
  clearError(byId('baseUrl'));
  concealKeys();
};
byId('resetPrompt').onclick = () => {
  const prompt = byId('prompt');
  if (prompt.value === prompt.defaultValue) return notify('当前使用默认提示词');
  ask('恢复默认提示词？', '将替换当前编辑的提示词。', '恢复默认', () => {
    prompt.value = prompt.defaultValue;
    markEdit();
  });
};

function clearError(input) {
  input.removeAttribute('aria-invalid');
  input.removeAttribute('aria-describedby');
  byId(input.id + 'Error')?.remove();
}
function showError(input, text) {
  clearError(input);
  const hint = document.createElement('p');
  hint.className = 'error';
  hint.id = input.id + 'Error';
  hint.textContent = text;
  input.setAttribute('aria-invalid', 'true');
  input.setAttribute('aria-describedby', hint.id);
  (input.closest('.control') || input).after(hint);
}
const token = byId('token');
const aesKey = byId('aesKey');
token.onblur = () => {
  if (token.value && !/^[a-zA-Z0-9]{3,32}$/.test(token.value)) {
    showError(token, 'Token 应为 3 至 32 位英文字母或数字');
  }
};
aesKey.onblur = () => {
  if (aesKey.value && !/^[a-zA-Z0-9+/]{43}$/.test(aesKey.value)) {
    showError(aesKey, '请检查 43 位加密密钥');
  }
};
function textOf(id) { return byId(id).value.trim(); }
function reply(question) {
  const input = question.toLowerCase();
  const keywords = textOf('keywords').toLowerCase().split(/[,，、；;\n]/).map(word => word.trim()).filter(Boolean);
  const fallback = textOf('fallback') || '暂时没有相关信息。';
  if (keywords.some(word => input.includes(word))) return '【模拟转人工】' + (textOf('handoff') || fallback);
  if (/时间|几点|营业|周末|上班|下班|开门/.test(input)) {
    const hours = textOf('hours');
    return hours ? '我们的营业时间是' + hours + '。' : '周一至周五 09:00–18:00，\n其他时间也欢迎您留言。';
  }
  if (/联系|电话|微信|邮箱|邮件|手机|热线/.test(input)) {
    const contact = textOf('contact');
    return contact ? '您可以通过以下方式联系我们：\n' + contact : fallback;
  }
  if (/地址|位置|在哪|怎么去|怎么走/.test(input)) {
    const address = textOf('address');
    return address ? '我们的地址是' + address + '。' : fallback;
  }
  if (/行业/.test(input)) return textOf('industry') || fallback;
  if (/公司|你们是谁|哪家/.test(input)) {
    const name = textOf('companyName');
    return [name && '这里是' + name + '。', textOf('business')].filter(Boolean).join('\n') || fallback;
  }
  if (/产品|业务|服务|做什么|介绍|主营/.test(input)) return textOf('business') || fallback;
  if (/你好|您好|在吗|hello|^hi/.test(input)) return textOf('welcome') || '您好！';
  return fallback;
}
function bubble(who, text) {
  const row = document.createElement('div');
  row.className = 'message ' + who;
  row.setAttribute('aria-label', who === 'customer' ? '客户' : '智能客服');
  const avatar = document.createElement('span');
  avatar.className = 'avatar';
  const content = document.createElement('p');
  content.className = 'bubble';
  content.textContent = text;
  row.append(avatar, content);
  chat.append(row);
  return row;
}
