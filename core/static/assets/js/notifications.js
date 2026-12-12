/*
 * The header bell: live alerts and stored notifications from
 * /notifications/feed/ (app/services/notifications.py), refreshed every
 * minute while the page is open and visible.
 */
(function () {
    const bell = document.getElementById('notif-bell');
    if (!bell) return;
    const list = document.getElementById('notif-list');
    const badge = document.getElementById('notif-count');
    const readAll = document.getElementById('notif-read-all');
    const REFRESH_MS = 60000;
    const ICONS = { Stock: 'ti-package', Transfers: 'ti-truck', Purchases: 'ti-shopping-cart',
                    Customers: 'ti-users', Products: 'ti-tag' };
    const COLOURS = { danger: 'text-danger', warning: 'text-warning', info: 'text-info' };

    const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g,
        c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

    function ago(iso) {
        const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
        if (s < 60) return 'just now';
        if (s < 3600) return `${Math.floor(s / 60)} min ago`;
        if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
        const d = Math.floor(s / 86400);
        return d === 1 ? 'yesterday' : `${d} days ago`;
    }

    function item(url, icon, colour, title, text, when, unread) {
        return `<li class="notification-message${unread ? ' bg-light' : ''}">
            <a href="${esc(url)}">
              <div class="media d-flex align-items-start">
                <span class="flex-shrink-0 me-2 fs-18 ${colour}"><i class="ti ${icon}"></i></span>
                <div class="flex-grow-1">
                  <p class="noti-details mb-0"><span class="noti-title">${esc(title)}</span></p>
                  <p class="mb-0 fs-12 text-muted">${esc(text)}</p>
                  ${when ? `<p class="noti-time mb-0">${esc(when)}</p>` : ''}
                </div>
                ${unread ? '<span class="badge bg-primary ms-2">New</span>' : ''}
              </div>
            </a>
          </li>`;
    }

    function render(data) {
        badge.textContent = data.count > 99 ? '99+' : data.count;
        badge.classList.toggle('d-none', !data.count);
        readAll.classList.toggle('d-none', !data.unread);
        let html = '';
        for (const a of data.alerts) {
            html += item(a.url, ICONS[a.group] || 'ti-alert-circle', COLOURS[a.level] || '', a.title, a.text, '', false);
        }
        if (data.events.length) {
            html += '<li class="px-3 pt-2 pb-1 fs-12 text-muted fw-semibold">Updates</li>';
            for (const e of data.events) {
                html += item(e.url, 'ti-bell', 'text-primary', e.title, e.message, ago(e.when), !e.read);
            }
        }
        list.innerHTML = html || '<li class="notification-message text-muted p-3 text-center">Nothing needs your attention.</li>';
    }

    let timer = null;
    async function load() {
        try {
            const response = await fetch(bell.dataset.feed, { headers: { 'X-Requested-With': 'XMLHttpRequest' } });
            if (response.ok && (response.headers.get('content-type') || '').includes('json')) render(await response.json());
        } catch (e) { /* offline or signed out: try again later */ }
    }
    function schedule() {
        clearInterval(timer);
        timer = setInterval(() => { if (!document.hidden) load(); }, REFRESH_MS);
    }
    document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
    bell.addEventListener('show.bs.dropdown', load);

    readAll.addEventListener('click', async () => {
        await fetch(bell.dataset.readAll, { method: 'POST',
            headers: { 'X-CSRFToken': bell.dataset.csrf, 'X-Requested-With': 'XMLHttpRequest' } });
        load();
    });

    load();
    schedule();
})();
