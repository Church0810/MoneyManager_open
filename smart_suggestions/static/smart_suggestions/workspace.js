'use strict';

(() => {
    const root = document.querySelector('[data-suggestions-workspace]');
    if (!root) return;
    const compose = root.querySelector('#sw-compose');
    const question = compose.elements.question;
    const topic = compose.elements.topic;
    const period = compose.elements.time_range;
    const status = document.querySelector('#sw-status');
    const presets = [...compose.querySelectorAll('[data-topic]')];
    const confirmation = root.querySelector('#sw-manage');
    let processing = false;

    function updateFilter(changed) {
        const custom = period.value === 'custom';
        compose.querySelectorAll('[data-date]').forEach(label => { label.hidden = !custom; });
        const { start_date: start, end_date: end } = compose.elements;
        [start, end].forEach(field => { field.required = custom; field.disabled = !custom; });
        document.querySelector('#sw-range-label').textContent = custom && start.value && end.value
            ? `${start.value} 至 ${end.value}` : period.options[period.selectedIndex].text;
        if (changed && compose.dataset.hasReport === 'true') {
            status.textContent = '筛选已更新。下方仍显示原报告，重新生成后才会应用新条件。';
        }
    }
    function updatePreset() {
        const active = presets.find(button => button.dataset.question === question.value.trim());
        topic.value = active?.dataset.topic || '';
        presets.forEach(button => button.setAttribute('aria-pressed', String(button === active)));
    }
    presets.forEach(button => button.addEventListener('click', () => {
        question.value = button.dataset.question;
        if (button.dataset.topic === 'anomaly' && period.value === 'this_month') {
            period.value = 'last_month';
            updateFilter(true);
        }
        updatePreset();
        if (['max_expense', 'income_total', 'balance_total', 'budget_remaining', 'expense_ranking'].includes(button.dataset.topic)) {
            if (button.dataset.topic !== 'expense_ranking') {
                period.value = 'this_month';
                updateFilter(false);
            }
            compose.requestSubmit();
            return;
        }
        question.focus();
    }));
    question.addEventListener('input', updatePreset);
    compose.querySelector('.sw-filters').addEventListener('change', () => updateFilter(true));
    document.querySelector('#sw-reset').addEventListener('click', () => {
        period.value = 'this_month';
        ['start_date', 'end_date', 'income_category', 'expense_category', 'budget_period'].forEach(name => {
            compose.elements[name].value = '';
        });
        updateFilter(true);
    });
    compose.addEventListener('submit', event => {
        if (processing || !question.value.trim()) {
            event.preventDefault();
            if (!processing) { status.textContent = '请填写财务问题。'; question.focus(); }
            return;
        }
        processing = true;
        compose.querySelector('[type="submit"]').disabled = true;
        status.textContent = '正在查询账单，请稍候…';
    });
    window.addEventListener('pageshow', event => {
        if (event.persisted && processing) {
            processing = false;
            compose.querySelector('[type="submit"]').disabled = false;
            status.textContent = '';
        }
    });
    updateFilter(false);
    updatePreset();

    const evidence = root.querySelector('#sw-evidence');
    const evidenceSlot = evidence.querySelector('[data-evidence-slot]');
    const evidenceStatus = evidence.querySelector('[data-evidence-status]');
    let evidenceUrl = window.location.href;
    let pendingEvidence;
    root.addEventListener('click', async event => {
        const link = event.target.closest('[data-evidence-link]');
        if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        const target = new URL(link.getAttribute('href'), evidenceSlot.contains(link) ? evidenceUrl : window.location.href);
        if (target.origin !== window.location.origin) return;
        event.preventDefault();
        if (pendingEvidence) pendingEvidence.abort();
        const request = new AbortController();
        pendingEvidence = request;
        const panelUrl = new URL(target);
        panelUrl.searchParams.set('panel', '1');
        evidence.setAttribute('aria-busy', 'true');
        evidenceStatus.textContent = '正在加载关联账单…';
        try {
            const response = await fetch(panelUrl, { signal: request.signal });
            if (response.redirected || !response.ok) throw new Error();
            const page = new DOMParser().parseFromString(await response.text(), 'text/html');
            const fragment = page.querySelector('[data-evidence-fragment]');
            if (!fragment) throw new Error();
            if (request.signal.aborted) return;
            // Keep fragment links valid for opening in a new tab as well as inline.
            fragment.querySelectorAll('[data-evidence-link]').forEach(entry => {
                entry.href = new URL(entry.getAttribute('href'), target).href;
            });
            evidenceUrl = target;
            evidenceSlot.replaceChildren(fragment);
            evidenceStatus.textContent = '关联账单已更新。';
            evidence.querySelector('h2').focus();
        } catch (error) {
            if (!request.signal.aborted) {
                evidenceSlot.replaceChildren();
                const fallback = document.createElement('a');
                fallback.className = 'sw-link';
                fallback.href = target;
                fallback.textContent = '单独打开关联账单';
                evidenceSlot.append(fallback);
                evidenceStatus.textContent = '暂时无法在这里载入关联账单，可以单独打开。';
                evidence.querySelector('h2').focus();
            }
        } finally {
            if (pendingEvidence === request) evidence.removeAttribute('aria-busy');
        }
    });

    async function send(url, payload) {
        const response = await fetch(url, {
            method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRFToken': compose.elements.csrfmiddlewaretoken.value },
            body: JSON.stringify(payload)
        });
        if (response.redirected || response.status === 403) throw new Error('登录状态或页面已失效，请刷新后重试。');
        if (response.status === 404) throw new Error('这份建议不存在或已被删除。');
        const data = await response.json().catch(() => null);
        if (!response.ok || !data?.success) throw new Error(data?.error || '操作暂未完成，请稍后重试。');
        return data;
    }
    async function submit(form, callback, payload) {
        const result = form.querySelector('[data-result]');
        const buttons = [...form.querySelectorAll('button')];
        buttons.forEach(button => { button.disabled = true; });
        result.textContent = '提交中…';
        try {
            const data = await send(form.dataset.url, payload);
            callback(data);
            return true;
        } catch (error) {
            result.textContent = error instanceof TypeError ? '网络连接失败，请稍后重试。' : error.message;
            return false;
        } finally {
            buttons.forEach(button => { button.disabled = false; });
        }
    }
    if (confirmation) {
        const form = confirmation.querySelector('form');
        const field = form.querySelector('[data-title-field]');
        let action = '';
        root.querySelectorAll('[data-manage]').forEach(button => button.addEventListener('click', () => {
            action = button.dataset.manage;
            const editing = action === 'edit';
            confirmation.querySelector('h2').textContent = editing ? '重命名报告' : '删除报告';
            field.hidden = !editing;
            form.elements.title.required = editing;
            form.elements.title.value = form.elements.title.defaultValue;
            form.querySelector('[data-delete-warning]').hidden = editing;
            form.querySelector('[data-result]').textContent = '';
            confirmation.showModal();
        }));
        form.querySelector('[data-close]').addEventListener('click', () => confirmation.close());
        form.addEventListener('submit', event => {
            event.preventDefault();
            submit(form, () => {
                if (action === 'delete') window.location.assign(root.dataset.home);
                else window.location.reload();
            }, { action, title: form.elements.title.value.trim() });
        });
    }
    root.querySelectorAll('[data-feedback-form]').forEach(form => {
        const fields = form.querySelector('[data-feedback-fields]');
        const button = form.querySelector('[data-not-helpful]');
        const result = form.querySelector('[data-result]');
        const controls = form.querySelector('.sw-actions');
        async function feedback(type) {
            const ok = await submit(form, () => { result.textContent = '反馈已提交，谢谢。'; }, {
                suggestion_id: Number(form.dataset.suggestion), feedback_type: type,
                comment: type === 'not_useful' ? form.elements.comment.value.trim() : '',
                failure_reason: type === 'not_useful' ? form.elements.failure_reason.value : ''
            });
            if (ok) { fields.hidden = true; controls.hidden = true; }
        }
        form.querySelector('[data-helpful]').addEventListener('click', () => feedback('useful'));
        button.addEventListener('click', () => {
            fields.hidden = !fields.hidden;
            button.setAttribute('aria-expanded', String(!fields.hidden));
            if (!fields.hidden) form.elements.failure_reason.focus();
        });
        form.addEventListener('submit', event => {
            event.preventDefault();
            if (!fields.hidden) feedback('not_useful');
        });
    });
})();
