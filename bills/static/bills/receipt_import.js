(() => {
  const form = document.getElementById('receipt-form');
  const input = document.getElementById('receipt-file');
  const preview = document.getElementById('receipt-preview');
  const status = document.getElementById('receipt-status');
  const panel = document.getElementById('receipt-card');
  const details = document.getElementById('receipt-card-details');
  const submit = form.querySelector('[type=submit]');
  const confirm = document.getElementById('receipt-confirm');
  const cancel = document.getElementById('receipt-cancel');
  const csrf = form.elements.csrfmiddlewaretoken.value;
  let previewUrl;
  let card;

  function busy(value) {
    [input, submit, confirm, cancel].forEach(control => { control.disabled = value; });
    if (!value && card) { submit.disabled = true; input.disabled = true; }
  }

  async function post(url, options) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 18000);
    try {
      const response = await fetch(url, {method: 'POST', signal: controller.signal, ...options});
      const data = await response.json().catch(() => ({}));
      if (!response.ok || response.redirected) {
        throw new Error(data.message || data.field_errors?.confirmation || '票据操作失败，请刷新后重试。');
      }
      return data;
    } catch (error) {
      if (error.name === 'AbortError') throw new Error('操作超时，请稍后重试。');
      if (error instanceof TypeError) throw new Error('网络连接异常，请稍后重试。');
      throw error;
    } finally {
      clearTimeout(timeout);
    }
  }

  input.addEventListener('change', () => {
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    preview.removeAttribute('src');
    preview.hidden = true;
    status.textContent = '';
    const file = input.files[0];
    if (!file) return;
    if (!/\.jpe?g$|\.png$/i.test(file.name) || file.size === 0 || file.size > 5 * 1024 * 1024) {
      status.textContent = '请上传单张不超过 5 MB 的 JPG 或 PNG 图片。';
      input.value = '';
      return;
    }
    previewUrl = URL.createObjectURL(file);
    preview.src = previewUrl;
    preview.hidden = false;
  });

  form.addEventListener('submit', async event => {
    event.preventDefault();
    const body = new FormData(form);
    busy(true);
    status.textContent = '正在识别票据…';
    try {
      const result = await post(form.action, {body});
      if (result.duplicate) { status.textContent = result.message; return; }
      card = result.cards[0];
      details.innerHTML = result.cards_html;
      panel.hidden = false;
      status.textContent = '请核对识别结果。信息有误时可取消并手工录入。';
    } catch (error) {
      status.textContent = error.message;
    } finally {
      busy(false);
    }
  });

  async function finish(action) {
    busy(true);
    const body = JSON.stringify({card_id: card.card_id, client_token: card.card_id});
    try {
      const result = await post(form.dataset[action], {body, headers: {
        'Content-Type': 'application/json', 'X-CSRFToken': csrf,
      }});
      status.textContent = action === 'cancel' ? '已取消，未新增账单。' : result.duplicate
        ? '疑似重复账单（同日、同商户、同金额、同方向），本次新增 0 条。' : '票据已入账。';
      panel.hidden = true;
      details.replaceChildren();
      card = null;
    } catch (error) {
      status.textContent = error.message;
    } finally {
      busy(false);
    }
  }
  confirm.addEventListener('click', () => finish('confirm'));
  cancel.addEventListener('click', () => finish('cancel'));
})();
