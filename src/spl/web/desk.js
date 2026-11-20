(() => {
    const root = document.documentElement;
    const themeKey = 'spl-desk-theme';
    try {
        if (localStorage.getItem(themeKey) === 'light') root.dataset.theme = 'light';
    } catch { /* The default remains usable when storage is disabled. */ }

    document.addEventListener('DOMContentLoaded', () => {
        const toggle = document.querySelector('[data-theme-toggle]');
        if (toggle) {
            const reflectTheme = () => {
                toggle.setAttribute('aria-pressed', String(root.dataset.theme === 'light'));
            };
            reflectTheme();
            toggle.addEventListener('click', () => {
                root.dataset.theme = root.dataset.theme === 'light' ? 'dark' : 'light';
                reflectTheme();
                try { localStorage.setItem(themeKey, root.dataset.theme); } catch { /* Session-only appearance. */ }
            });
        }

        const language = document.querySelector('[data-language]');
        if (language) {
            const url = new URL(location.href);
            url.searchParams.set('lang', language.hreflang);
            language.href = url.href;
        }

        const deadlines = new WeakMap();
        function tick() {
            for (const timer of document.querySelectorAll('time[data-remaining]')) {
                if (!deadlines.has(timer)) {
                    deadlines.set(timer, performance.now() + Number(timer.dataset.remaining) * 1000);
                }
                const left = Math.max(0, Math.ceil((deadlines.get(timer) - performance.now()) / 1000));
                const two = n => String(n).padStart(2, '0');
                timer.textContent = left ? two(Math.floor(left / 60)) + ':' + two(left % 60) : timer.dataset.expired;
            }
        }
        tick();
        if (document.querySelector('[data-live],time[data-remaining]')) window.setInterval(tick, 1000);

        // Refresh the read-only overview, never a form with an operator's unsaved decision.
        const live = document.querySelector('[data-live]');
        if (live) {
            live.hidden = false;
            const main = document.querySelector('#content');
            async function refresh() {
                try {
                    if (document.hidden || main.matches(':focus-within') || main.querySelector('details[open]')) return;
                    const response = await fetch(location.href, {redirect: 'error', signal: AbortSignal.timeout(10000)});
                    if (!response.ok) throw new Error();
                    const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
                    const fresh = doc.querySelector('.page-overview #content');
                    if (!fresh) throw new Error();
                    if (main.matches(':focus-within') || main.querySelector('details[open]')) return;
                    fresh.querySelector('[data-live]').hidden = false;
                    main.replaceChildren(...fresh.childNodes);
                    document.querySelector('.alert-link').replaceChildren(...doc.querySelector('.alert-link').childNodes);
                    document.querySelector('.sdk-link').replaceChildren(...doc.querySelector('.sdk-link').childNodes);
                    tick();
                } catch {
                    main.querySelector('[data-live]').hidden = true;
                } finally {
                    window.setTimeout(refresh, 15000);
                }
            }
            window.setTimeout(refresh, 15000);
        }
        const form = document.querySelector('[data-review-form]');
        if (!form) return;
        const buttons = form.querySelectorAll('button[name="outcome"]');
        const remaining = Number(form.dataset.remaining) * 1000;
        const expires = performance.now() + remaining;
        const update = () => {
            const ready = performance.now() < expires && form.checkValidity();
            for (const button of buttons) button.disabled = !ready;
        };
        form.addEventListener('change', update);
        window.addEventListener('pageshow', update);
        window.setTimeout(update, remaining);
        update();
    });
})();
