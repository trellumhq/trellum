(function () {
    var el = document.getElementById('portal-ctx');
    if (!el) return;
    window.PORTAL_CTX = JSON.parse(el.textContent);
})();
