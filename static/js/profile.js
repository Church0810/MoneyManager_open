(() => {
    const tabs = [...document.querySelectorAll('.profile-tabs [role="tab"]')];
    const activeTab = () => {
        const tab = tabs.find(item => item.dataset.bsTarget === location.hash);
        if (tab) bootstrap.Tab.getOrCreateInstance(tab).show();
    };

    tabs.forEach((tab, index) => {
        tab.addEventListener('shown.bs.tab', () => {
            tabs.forEach(item => { item.tabIndex = item === tab ? 0 : -1; });
        });
        tab.addEventListener('keydown', event => {
            const destinations = {
                ArrowLeft: (index + tabs.length - 1) % tabs.length,
                ArrowRight: (index + 1) % tabs.length,
                Home: 0,
                End: tabs.length - 1,
            };
            if (!Object.hasOwn(destinations, event.key)) return;
            event.preventDefault();
            const next = tabs[destinations[event.key]];
            bootstrap.Tab.getOrCreateInstance(next).show();
            next.focus();
        });
    });
    activeTab();
    window.addEventListener('hashchange', activeTab);

    const modal = document.getElementById('avatarModal');
    const input = document.getElementById('avatarInput');
    const preview = document.getElementById('avatarPreview');
    const placeholder = document.getElementById('avatarPreviewPlaceholder');
    const original = preview.getAttribute('src');
    let objectUrl;

    function resetPreview() {
        if (objectUrl) URL.revokeObjectURL(objectUrl);
        objectUrl = undefined;
        if (original) preview.src = original;
        else preview.removeAttribute('src');
        preview.hidden = !original;
        if (placeholder) placeholder.hidden = false;
    }

    input.addEventListener('change', () => {
        resetPreview();
        input.setCustomValidity('');
        const file = input.files[0];
        if (!file) return;
        if (file.size > 2 * 1024 * 1024) {
            input.value = '';
            input.setCustomValidity('头像不能超过 2 MB，请重新选择。');
            input.reportValidity();
            return;
        }
        objectUrl = URL.createObjectURL(file);
        preview.src = objectUrl;
        preview.hidden = false;
        if (placeholder) placeholder.hidden = true;
    });
    modal.addEventListener('hidden.bs.modal', () => {
        input.value = '';
        input.setCustomValidity('');
        resetPreview();
    });
})();
