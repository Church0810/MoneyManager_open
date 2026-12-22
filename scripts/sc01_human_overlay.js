/* C-16 measurement only. The participant operates the application controls. */
(() => {
  const key = 'sc01-human-clock';
  const read = () => JSON.parse(sessionStorage.getItem(key) || 'null');
  const save = state => sessionStorage.setItem(key, JSON.stringify(state));
  const now = () => performance.timeOrigin + performance.now();
  const manual = location.pathname === '/bills/manual-entry/';
  const ai = location.pathname === '/ai/';
  const seen = new WeakSet();
  let observedId;
  let knownAiReceipt;

  function start(event) {
    if (!event.isTrusted) return;
    const state = read();
    if (!state || state.start !== null || state.failure) return;
    const manualField = manual && state.side === 'manual' &&
      event.target.matches('.entry-form input:not([type="hidden"]), .entry-form select, ' +
        '.entry-form textarea, .entry-form .toggle-btn');
    const aiText = ai && state.side === 'ai' && event.target.id === 'text' && event.type !== 'focusin';
    if (manualField || aiText) {
      state.start = now();
      save(state);
    }
  }

  function button(label, action) {
    const node = document.createElement('button');
    node.type = 'button';
    node.textContent = label;
    node.addEventListener('click', action);
    return node;
  }

  function box(id) {
    const host = document.createElement('aside');
    host.id = id;
    host.style.cssText = 'position:fixed;top:12px;right:12px;width:min(360px,90vw);max-height:80vh;overflow:auto;' +
      'z-index:2147483647;padding:14px;background:#fff;color:#172033;border:2px solid #385b93;' +
      'border-radius:8px;box-shadow:0 3px 12px #0003;font:16px/1.5 system-ui;';
    document.body.append(host);
    return host;
  }

  function draw(state) {
    if ((!manual && !ai) || !state || !document.body) return;
    const host = document.getElementById('sc01-guide') || box('sc01-guide');
    const title = document.createElement('strong');
    title.textContent = `${state.side === 'manual' ? '手工' : 'AI'} ${state.index}/20 · ${state.text}`;
    const progress = document.createElement('p');
    progress.textContent = `应入账 ${state.expected} 笔，已看到 ${state.stops.length} 条成功提示。`;
    const instructions = document.createElement('p');
    instructions.textContent = state.side === 'manual'
      ? `按句意填写表单，今天为 ${state.today}。交易对象填“合成测试”，支付方式选“其他”，商品说明填本句。`
      : '在账单描述中输入本句，按页面提示补充缺失信息，核对或修正卡片后逐张确认。';
    const guidance = document.createElement('p');
    guidance.textContent = state.expected === 1
      ? '直接填写即开始计时；每句只提交一次，看到成功提示会自动跳下一句。'
      : '直接填写即开始计时；本句每笔各提交一次，看到全部成功提示后会自动跳下一句。';
    host.replaceChildren(title, progress, instructions, guidance);
    if (!state.failure && state.stops.length < state.expected) {
      const reason = document.createElement('select');
      reason.setAttribute('aria-label', '失败原因');
      for (const label of ['表单校验或重复提示', '缺失字段无法补全', '服务不可用或超时', '页面无成功提示', '操作失误或其他']) {
        reason.add(new Option(label, label));
      }
      host.append(reason, button('标记失败', () => {
        const current = read();
        current.failure = reason.value;
        save(current);
        draw(current);
      }));
    }
    if (state.failure) {
      guidance.textContent = `已标记失败：${state.failure}。核对账单后自动跳到下一句。`;
    } else if (state.stops.length === state.expected) {
      guidance.textContent = '已看到本句全部成功提示，正在核对账单。';
    }
  }

  function observeReceipts() {
    const state = read();
    if (!state || state.start === null || state.stops.length >= state.expected) return;
    if (observedId !== state.id) {
      observedId = state.id;
      knownAiReceipt = null;
    }
    if (manual && state.side === 'manual') {
      const toast = [...document.querySelectorAll('.qtoast.success.show .qtoast-content')]
        .find(node => !seen.has(node) && node.textContent.trim() === '记账成功！');
      if (!toast) return;
      seen.add(toast);
      state.stops.push({time: now()});
    } else if (ai && state.side === 'ai') {
      const match = document.getElementById('message')?.textContent.match(/^已入账，记录编号 (\d+)$/);
      if (!match || knownAiReceipt === match[1] || state.stops.some(stop => stop.pk === Number(match[1]))) return;
      knownAiReceipt = match[1];
      state.stops.push({time: now(), pk: Number(match[1])});
    } else return;
    save(state);
    draw(state);
  }

  if (manual || ai) {
    for (const event of ['focusin', 'input', 'paste']) document.addEventListener(event, start, true);
    document.addEventListener('DOMContentLoaded', () => draw(read()));
    new MutationObserver(observeReceipts).observe(document, {
      subtree: true, childList: true, characterData: true, attributes: true,
    });
  }

  window.sc01Human = {
    read,
    setCase(state) { save(state); },
    questionnaire(items) {
      document.getElementById('sc01-guide')?.remove();
      const host = box('sc01-questionnaire');
      const title = document.createElement('strong');
      title.textContent = '可用性问卷（1 分最低，5 分最高）';
      const form = document.createElement('form');
      for (const [key, question] of Object.entries(items)) {
        const label = document.createElement('label');
        const select = document.createElement('select');
        select.name = key;
        select.required = true;
        select.add(new Option('请选择分数', ''));
        for (let score = 1; score <= 5; score++) select.add(new Option(score, score));
        label.textContent = question;
        label.append(select);
        form.append(label, document.createElement('br'));
      }
      const submit = document.createElement('button');
      submit.textContent = '提交问卷';
      form.append(submit);
      form.addEventListener('submit', event => {
        event.preventDefault();
        window.sc01Survey = Object.fromEntries(new FormData(form));
        host.textContent = '问卷已记录。';
      });
      host.append(title, form);
    },
  };
})();
