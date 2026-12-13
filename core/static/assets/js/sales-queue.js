/*
 * Cashier and To Dispatch queues (sales/cashier.html, sales/dispatch.html):
 * the cards refresh themselves, payment is taken in a side panel, and
 * "Mark dispatched" works in place. Also works out change on the Take
 * Payment page. The views answer these requests with JSON or fragments
 * (app/views/sale_flow_views.py).
 */
(function () {
    const REFRESH_SECONDS = 20;
    const queue = document.getElementById('sales-queue');
    const flash = document.getElementById('queue-flash');
    const live = document.querySelector('.queue-live');
    const panelEl = document.getElementById('payment-panel');
    const panelBody = document.getElementById('payment-panel-body');
    // Bootstrap loads after this script (end of base.html): make the panel on first use
    const getPanel = () => (panelEl && window.bootstrap ? bootstrap.Offcanvas.getOrCreateInstance(panelEl) : null);
    let seen = new Set(), busy = false;

    const ids = () => new Set([...queue.querySelectorAll('[data-sale-id]')].map(el => el.dataset.saleId));
    const ask = (url, options = {}) => fetch(url, Object.assign({
        credentials: 'same-origin',
        headers: Object.assign({'X-Requested-With': 'XMLHttpRequest'}, options.headers || {}),
    }, options));

    function say(text, kind = 'success') {
        if (!flash) return;
        const box = document.createElement('div');
        box.className = `alert alert-${kind} alert-dismissible fade show`;
        box.textContent = text;
        const close = document.createElement('button');
        close.type = 'button'; close.className = 'btn-close'; close.setAttribute('data-bs-dismiss', 'alert');
        box.appendChild(close);
        flash.prepend(box);
        setTimeout(() => box.remove(), 12000);
    }

    // ── The queue refreshes itself ────────────────────────────────────
    async function refresh() {
        if (!queue || busy || document.hidden) return;
        busy = true;
        try {
            const r = await ask(queue.dataset.refreshUrl, {headers: {'X-Background-Refresh': '1'}});
            // Signed out (session timed out): reload to show the login page
            if (r.redirected || !r.ok) { if (r.redirected) location.reload(); throw new Error(r.status); }
            const html = await r.text();
            queue.innerHTML = html;
            const now = ids();
            now.forEach(id => {
                if (!seen.has(id)) queue.querySelector(`[data-sale-id="${id}"] .queue-card`)?.classList.add('is-new');
            });
            seen = now;
            live?.classList.remove('is-offline');
        } catch (e) {
            live?.classList.add('is-offline');
        } finally {
            busy = false;
        }
    }
    if (queue) {
        seen = ids();
        setInterval(refresh, REFRESH_SECONDS * 1000);
        document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
    }

    function problem(status) {
        if (status === 403) return 'You are not allowed to do that. Ask an admin to check your role.';
        if (status === 404) return 'That sale is no longer in this list. The list has been refreshed.';
        return `Something went wrong (error ${status}). Refresh the page and try again.`;
    }

    // The receipt prints from a hidden frame (it calls print() once loaded)
    function printQuietly(url) {
        document.getElementById('receipt-frame')?.remove();
        const frame = document.createElement('iframe');
        frame.id = 'receipt-frame';
        frame.title = 'Receipt';
        frame.style.cssText = 'position:absolute;width:0;height:0;border:0;left:-9999px;';
        frame.src = url;
        document.body.appendChild(frame);
    }

    function removeCard(id) {
        const col = queue?.querySelector(`[data-sale-id="${id}"]`);
        if (!col) return;
        col.classList.add('queue-leaving');
        setTimeout(refresh, 350);
    }

    // ── Payment side panel ────────────────────────────────────────────
    document.addEventListener('click', async e => {
        const open = e.target.closest('[data-open-panel]');
        const panel = open && getPanel();
        if (!panel) return;
        e.preventDefault();
        panelBody.innerHTML = '<div class="text-center text-muted py-5"><div class="spinner-border spinner-border-sm"></div></div>';
        panel.show();
        const r = await ask(open.dataset.openPanel);
        if (r.redirected) { location.href = open.href; return; }
        if (!r.ok) { panel.hide(); say(problem(r.status), 'danger'); return; }
        const data = await r.json();
        panelBody.innerHTML = data.html;
        updateChange(panelBody.querySelector('[data-pay-total]'));
        panelBody.querySelector('[data-pay-paid]')?.focus();
    });

    document.addEventListener('submit', async e => {
        const form = e.target;
        const inPanel = form.matches('[data-panel-form]') && panelBody && panelBody.contains(form);
        const dispatching = form.matches('[data-dispatch-form]');
        if (!inPanel && !dispatching) return;
        e.preventDefault();
        if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) return;
        // Not form.action: the payment form has a field named "action"
        const url = form.getAttribute('action');
        const button = form.querySelector('[type=submit]');
        if (button) button.disabled = true;
        try {
            const r = await ask(url, {method: 'POST', body: new FormData(form)});
            if (r.redirected) { location.reload(); return; }
            if (!r.ok) { say(problem(r.status), 'danger'); refresh(); return; }
            const data = await r.json();
            if (data.ok) {
                if (inPanel) getPanel().hide();
                say(data.message, 'success');
                if (data.print_url) printQuietly(data.print_url);
                removeCard(url.match(/\/(\d+)\//)[1]);
            } else if (data.html) {
                panelBody.innerHTML = data.html;
                updateChange(panelBody.querySelector('[data-pay-total]'));
            } else {
                say(data.message || 'That did not work. Refresh the page and try again.', 'danger');
                refresh();
            }
        } catch (err) {
            say('Could not reach the server. Check the connection and try again.', 'danger');
        } finally {
            if (button) button.disabled = false;
        }
    });

    // ── Change and balance as the cashier types ───────────────────────
    function updateChange(box) {
        if (!box) return;
        const total = parseFloat(box.dataset.payTotal) || 0;
        const paidInput = box.querySelector('[data-pay-paid]'), receivedInput = box.querySelector('[data-pay-received]');
        if (!paidInput || !receivedInput) return;
        const paid = Math.min(parseFloat(paidInput.value) || 0, total), received = parseFloat(receivedInput.value) || 0;
        const fmt = n => Math.max(0, Math.round(n)).toLocaleString();
        box.querySelector('[data-pay-change]').textContent = fmt(received - paid);
        box.querySelector('[data-pay-balance]').textContent = fmt(total - paid);
    }
    document.addEventListener('input', e => {
        const box = e.target.closest('[data-pay-total]');
        if (!box) return;
        // Until the cashier types the cash received, it follows the amount paid
        if (e.target.matches('[data-pay-received]')) e.target.dataset.touched = '1';
        if (e.target.matches('[data-pay-paid]')) {
            const received = box.querySelector('[data-pay-received]');
            if (received && !received.dataset.touched) received.value = e.target.value;
        }
        updateChange(box);
    });
    document.querySelectorAll('[data-pay-total]').forEach(updateChange);
})();
