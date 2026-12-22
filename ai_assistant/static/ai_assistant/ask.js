(() => {
  const form = document.getElementById('ask-form');
  const status = document.getElementById('ask-message');
  const answers = document.getElementById('answers');
  const csrf = form.querySelector('[name=csrfmiddlewaretoken]').value;
  answers.addEventListener('submit', async event => {
    const feedback = event.target;
    if (!feedback.matches('.answer-feedback')) return;
    event.preventDefault();
    const button = feedback.querySelector('button');
    const notice = feedback.querySelector('[role=status]');
    button.disabled = true;
    try {
      const response = await fetch(feedback.action, {method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf},
        body: JSON.stringify({suggestion_id: Number(feedback.dataset.suggestionId),
          feedback_type: 'not_useful', comment: feedback.elements.comment.value,
          failure_reason: feedback.elements.failure_reason.value})});
      const result = await response.json();
      if (!response.ok) throw new Error(result.error);
      notice.textContent = '反馈已保存。';
    } catch (error) {
      notice.textContent = error.message || '反馈提交失败，请稍后重试。';
      button.disabled = false;
    }
  });
  let conversationId = null;
  form.onsubmit = async event => {
    event.preventDefault(); const button = form.querySelector('button'); button.disabled = true;
    const question = document.getElementById('question').value;
    const controller = new AbortController(); const timer = setTimeout(() => controller.abort(), 16000);
    status.textContent = '正在查询…';
    try {
      const response = await fetch('/ai/ask/', {method: 'POST', signal: controller.signal,
        headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf},
        body: JSON.stringify({question, ...(conversationId ? {conversation_id: conversationId} : {})})});
      const data = await response.json();
      if (response.status === 503) throw new Error('AI 服务暂不可用，请稍后重试。');
      if (!response.ok) throw new Error(data.message || JSON.stringify(data.field_errors) || '查询失败，请稍后重试。');
      answers.insertAdjacentHTML('beforeend', data.answer_html);
      conversationId = data.conversation_id || conversationId;
      status.textContent = '';
    } catch (error) { status.textContent = error.name === 'AbortError' ? '请求超时，请稍后重试。' : error.message; }
    finally { clearTimeout(timer); button.disabled = false; }
  };
})();
