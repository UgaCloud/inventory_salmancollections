/*
 * The TV customers look at (sales/customer_screen.html): refreshes the
 * numbers, and flashes and chimes when one becomes ready. Runs all day
 * unattended, so it keeps trying when the connection drops.
 */
(function () {
    const REFRESH_SECONDS = 8;
    const box = document.getElementById('numbers');
    const offline = document.getElementById('offline');
    const start = document.getElementById('start');
    const clock = document.getElementById('clock');
    const ids = () => new Set([...box.querySelectorAll('[data-ready]')].map(el => el.dataset.ready));
    let seen = ids(), audio = null, failures = 0;

    function chime() {
        if (!audio) return;
        [[660, 0], [880, 0.25]].forEach(([pitch, after]) => {
            const tone = audio.createOscillator(), volume = audio.createGain(), at = audio.currentTime + after;
            tone.frequency.value = pitch;
            volume.gain.setValueAtTime(0.4, at);
            volume.gain.exponentialRampToValueAtTime(0.001, at + 0.8);
            tone.connect(volume).connect(audio.destination);
            tone.start(at);
            tone.stop(at + 0.8);
        });
    }

    function trouble(text) {
        offline.textContent = text;
        offline.hidden = !text;
    }

    async function refresh() {
        try {
            // No cookies: the screen is never signed in, even if this browser is
            const r = await fetch(box.dataset.refreshUrl, {credentials: 'omit', cache: 'no-store'});
            if (r.status === 404) {
                box.replaceChildren();
                seen = new Set();
                trouble('This screen was switched off or given a new address. Ask a manager for the new one.');
                return;
            }
            if (!r.ok) throw new Error(r.status);
            const html = await r.text();
            const flashing = new Set([...box.querySelectorAll('.is-new')].map(el => el.dataset.ready));
            // Replace only when something changed, so a flashing number is not restarted
            if (html !== refresh.last) {
                box.innerHTML = html;
                refresh.last = html;
                const now = ids(), added = [...now].filter(id => !seen.has(id));
                [...added, ...flashing].forEach(id => box.querySelector(`[data-ready="${id}"]`)?.classList.add('is-new'));
                if (added.length) chime();
                seen = now;
            }
            failures = 0;
            trouble('');
        } catch (e) {
            // One missed refresh is nothing; say so when the numbers may be old
            if (++failures >= 3) trouble('Connection lost. The numbers may be out of date; trying again.');
        } finally {
            setTimeout(refresh, REFRESH_SECONDS * 1000);
        }
    }
    setTimeout(refresh, REFRESH_SECONDS * 1000);
    box.addEventListener('animationend', e => e.target.classList.remove('is-new'));

    // Browsers allow sound, full screen and staying awake only after a press
    async function stayAwake() {
        try { await navigator.wakeLock?.request('screen'); } catch (e) { /* not supported here */ }
    }
    start.addEventListener('click', () => {
        const Audio = window.AudioContext || window.webkitAudioContext;
        if (Audio) audio = new Audio();
        chime();
        document.documentElement.requestFullscreen?.().catch(() => {});
        stayAwake();
        start.hidden = true;
        document.addEventListener('visibilitychange', () => { if (!document.hidden) stayAwake(); });
    });

    const tick = () => { clock.textContent = new Date().toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'}); };
    tick();
    setInterval(tick, 5000);
})();
