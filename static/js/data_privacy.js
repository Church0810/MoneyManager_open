(() => {
  const open = document.getElementById('privacy-prepare');
  const dialog = document.getElementById('privacy-dialog');
  const form = document.getElementById('privacy-confirm-form');
  const phrase = document.getElementById('privacy-confirm-text');
  const status = document.getElementById('privacy-dialog-status');
  const result = document.getElementById('privacy-result');
  const cancel = document.getElementById('privacy-cancel');
  const submit = form.querySelector('[type=submit]');
  const csrf = form.elements.csrfmiddlewaretoken.value;
  let token;

  async function request(data) {
    const response = await fetch(form.action, {method: 'POST', cache: 'no-store',
      headers: {'X-CSRFToken': csrf}, body: new URLSearchParams(data)});
    if (response.redirected || response.status === 403) throw new Error('登录可能已失效，请重新登录后操作。');
    if (!response.headers.get('content-type')?.includes('application/json')) throw new Error('无法核实操作结果，请刷新后查看。');
    const body = await response.json();
    if (!response.ok) throw new Error(body.message || '操作未完成，请稍后重试。');
    return body;
  }

  open.addEventListener('click', async () => {
    if (typeof dialog.showModal !== 'function') {
      result.textContent = '当前浏览器不支持安全确认窗口，请更换浏览器后操作。';
      return;
    }
    open.disabled = true;
    result.textContent = '正在准备确认，请稍候。';
    try {
      const body = await request({action: 'prepare'});
      token = body.confirmation_token;
      form.reset();
      status.textContent = '';
      result.textContent = '';
      open.disabled = false;
      dialog.showModal();
    } catch (error) {
      result.textContent = error instanceof TypeError ? '网络连接失败，请重试。' : error.message;
    } finally { open.disabled = false; }
  });

  cancel.addEventListener('click', () => dialog.close());
  dialog.addEventListener('cancel', event => { if (submit.disabled) event.preventDefault(); });
  dialog.addEventListener('close', () => { token = undefined; form.reset(); open.focus(); });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (phrase.value !== '彻底删除') {
      status.textContent = '请输入「彻底删除」，或选择取消。';
      phrase.focus();
      return;
    }
    submit.disabled = cancel.disabled = true;
    status.textContent = '正在删除，请稍候。';
    try {
      const body = await request({action: 'confirm', confirm: phrase.value, confirmation_token: token});
      dialog.close();
      result.textContent = `${body.message} 审计编号：${body.audit_id}。`;
    } catch (error) {
      status.textContent = error instanceof TypeError ? '网络中断，无法核实结果；请关闭窗口并刷新后查看。' : error.message;
    } finally { submit.disabled = cancel.disabled = false; }
  });
})();
