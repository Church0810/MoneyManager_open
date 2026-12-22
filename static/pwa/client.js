(() => {
    const script = document.currentScript;
    if ('serviceWorker' in navigator) {
        navigator.serviceWorker.register(script.dataset.worker).catch(() => {
            // Online features remain available if a browser cannot register the optional shell.
        });
    }
    const banner = document.getElementById('pwa-offline-banner');
    const showConnectivity = () => { banner.hidden = navigator.onLine; };
    for (const event of ['online', 'offline', 'pageshow']) window.addEventListener(event, showConnectivity);
    document.addEventListener('submit', event => {
        if (!navigator.onLine && event.target.method.toLowerCase() !== 'get') {
            event.preventDefault();
            event.stopImmediatePropagation();
        }
    }, true);
    showConnectivity();
})();
