(() => {
  const form = document.getElementById('extract-form');
  const message = document.getElementById('message');
  const description = document.getElementById('text');
  const supplement = document.getElementById('supplement');
  const cancelSupplement = document.getElementById('cancel-supplement');
  const categories = JSON.parse(document.getElementById('category-choices').textContent);
  const directions = JSON.parse(document.getElementById('direction-choices').textContent);
  const cards = document.getElementById('cards');
  const modes = [...document.querySelectorAll('[data-assistant-mode]')];
  const next = document.getElementById('record-next');
  const detail = document.getElementById('record-detail');
  const again = document.getElementById('record-again');
  const manual = document.getElementById('record-manual');
  const extractButtons = [...form.querySelectorAll('button')];
  function showMode() {
    const selected = location.hash === '#ask-mode' ? 'ask-mode' : 'record-mode';
    for (const link of modes) {
      const active = link.dataset.assistantMode === selected;
      document.getElementById(link.dataset.assistantMode).hidden = !active;
      if (active) link.setAttribute('aria-current', 'true');
      else link.removeAttribute('aria-current');
    }
  }
  window.addEventListener('hashchange', showMode);
  showMode();
  function showNext(billId, fallback = false) {
    next.hidden = !billId && !fallback;
    detail.hidden = !billId;
    again.hidden = !billId || cards.children.length > 0;
    manual.hidden = !fallback;
    if (billId) {
      const url = new URL(form.closest('.assistant-page').dataset.billList, location.origin);
      url.searchParams.set('bill_id', billId);
      url.hash = `bill-row-${billId}`;
      detail.href = url;
    }
  }
  again.onclick = () => {
    description.value = '';
    description.focus();
    showNext();
    message.textContent = '可以输入下一笔账单。';
  };
  const csrf = form.querySelector('[name=csrfmiddlewaretoken]').value;
  async function post(action, body) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 16000);
    try {
    const response = await fetch(`/ai/${action}/`, {method: 'POST',
      signal: controller.signal, headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf}, body: JSON.stringify(body)});
    const data = await response.json();
    if (response.status === 503) throw new Error('AI 服务暂不可用，请稍后重试。');
    if (!response.ok) throw new Error(data.message || JSON.stringify(data.field_errors) || '请稍后重试');
    return data;
    } catch (error) { if (error.name === 'AbortError') throw new Error('请求超时，请稍后重试。');
      if (error instanceof TypeError || error instanceof SyntaxError) throw new Error('暂时无法连接服务，请稍后重试。');
      throw error; }
    finally { clearTimeout(timer); }
  }
  function showSupplement(show) {
    supplement.hidden = !show;
    cancelSupplement.hidden = !show;
  }
  function showCard(card) {
    const section = document.createElement('article');
    const title = document.createElement('h2'); title.textContent = '请核对后确认'; section.append(title);
    section.className = 'ui-panel';
    const inputs = {};
    for (const [key, label] of Object.entries({amount: '金额', bill_type: '收支方向',
      category_code: '类目', trade_time: '交易时间', note: '备注'})) {
      const field = document.createElement('label'); field.textContent = label;
      const isChoice = key === 'bill_type' || key === 'category_code';
      const input = document.createElement(isChoice ? 'select' : 'input');
      input.name = key;
      if (key === 'amount') input.inputMode = 'decimal';
      if (!isChoice) input.value = card.fields[key] || '';
      field.append(input); section.append(field); inputs[key] = input;
    }
    const reason = document.createElement('p'); reason.textContent = card.reason; section.append(reason);
    const neutral = document.createElement('strong'); neutral.textContent = '不计入本月支出';
    function setChoices(select, choices, value) {
      select.replaceChildren(new Option('请选择', ''));
      for (const [code, label] of Object.entries(choices)) select.add(new Option(label, code));
      if (Object.hasOwn(choices, value)) select.value = value;
    }
    const syncDirection = category => {
      const direction = inputs.bill_type.value;
      neutral.hidden = direction !== 'neutral';
      setChoices(inputs.category_code, categories[direction] || {}, category);
    };
    setChoices(inputs.bill_type, directions, card.fields.bill_type);
    syncDirection(card.fields.category_code);
    inputs.bill_type.addEventListener('change', () => syncDirection(''));
    section.append(neutral);
    const confidence = document.createElement('p'); confidence.textContent = `置信度：${card.fields.confidence ?? ''}`; section.append(confidence);
    if (card.missing_fields.length) { const followup = document.createElement('p');
      followup.textContent = card.followup; section.append(followup); cards.append(section); return; }
    if (!card.card_id) { cards.append(section); return; }
    const token = crypto.randomUUID();
    const confirm = document.createElement('button'); confirm.textContent = '确认入账';
    const cancel = document.createElement('button'); cancel.textContent = '取消';
    confirm.onclick = async () => {
      confirm.disabled = true; cancel.disabled = true;
      try { const modifications = Object.fromEntries(Object.entries(inputs).map(([key, input]) => [key, input.value]));
        const data = await post('confirm', {card_id: card.card_id, client_token: token, modifications});
        showSupplement(false);
        message.textContent = `已入账，记录编号 ${data.bill_id}`; section.remove();
        showNext(data.bill_id);
        if (!cards.children.length) detail.focus();
      } catch (error) { message.textContent = error.message; confirm.disabled = false; cancel.disabled = false; }
    };
    cancel.onclick = async () => { try { await post('cancel', {card_id: card.card_id}); section.remove();
      showSupplement(false);
      message.textContent = '已取消，可继续输入。'; } catch (error) { message.textContent = error.message; } };
    section.append(confirm, cancel); cards.append(section);
  }
  form.onsubmit = async event => {
    event.preventDefault();
    const followup = event.submitter === supplement;
    showNext();
    extractButtons.forEach(button => { button.disabled = true; });
    if (!followup) {
      showSupplement(false);
      cards.replaceChildren();
    }
    try {
      const data = await post('extract', {text: description.value, followup});
      const pending = data.cards.find(card => card.missing_fields.length);
      message.textContent = data.message || (pending
        ? `${pending.followup}填写后点「补充上一句」，新账单请点「生成确认卡片」。`
        : '请核对确认卡片。');
      showSupplement(Boolean(pending));
      cards.replaceChildren();
      for (const card of data.cards) showCard(card);
    } catch (error) { message.textContent = error.message; showNext(null, true); }
    finally { extractButtons.forEach(button => { button.disabled = false; }); }
  };
  cancelSupplement.onclick = async () => {
    try {
      await post('cancel', {});
      showSupplement(false);
      cards.replaceChildren();
      message.textContent = '已取消，可继续输入。';
    } catch (error) { message.textContent = error.message; }
  };
})();
