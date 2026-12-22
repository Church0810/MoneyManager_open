(() => {
    const status = document.getElementById('import-classification-status');
    if (!status || !['queued', 'running'].includes(status.dataset.status)) return;

    const labels = {
        queued: '关键词分类完成，剩余账单正在排队',
        running: '正在对剩余账单分类',
        completed: '分类已完成',
        completed_errors: '分类已完成，部分账单需手动选择类目',
        halted: '分类已停止，剩余账单需手动选择类目',
    };
    const poll = async () => {
        try {
            const response = await fetch(status.dataset.url, {cache: 'no-store'});
            if (!response.ok || response.redirected) {
                status.textContent = '暂时无法查询分类状态，请在账单明细中查看。';
                return;
            }
            const report = await response.json();
            document.getElementById('import-other-summary').textContent =
                `其他类目 ${report.other_count} 条，占新增 ${report.other_percentage}%`;
            status.textContent = labels[report.status] || '暂时无法查询分类状态，请在账单明细中查看。';
            if (report.failure_count) status.textContent += `（${report.failure_count} 笔）`;
            if (report.status === 'queued' || report.status === 'running') setTimeout(poll, 2000);
        } catch {
            status.textContent = '暂时无法查询分类状态，正在重试。';
            setTimeout(poll, 5000);
        }
    };
    setTimeout(poll, 1000);
})();
