/* The Dispatch — the theme toggle and the reading line.
 *
 * The reading line is the sticky bar above an article: a track that fills as
 * you read, a "train" at your position, and one stop per ## heading in the
 * article (click a stop to jump there). Without this script the article reads
 * exactly the same; the bar simply stays hidden (html:not(.js) .js-only).
 */
(function () {
    'use strict';

    // ── Theme toggle ────────────────────────────────────────────────────
    var root = document.documentElement;
    var toggle = document.getElementById('theme-toggle');
    if (toggle) {
        var icon = function () {
            toggle.textContent = root.getAttribute('data-theme') === 'light' ? '☀' : '☾';
        };
        toggle.addEventListener('click', function () {
            var next = root.getAttribute('data-theme') === 'light' ? 'dark' : 'light';
            root.setAttribute('data-theme', next);
            try { localStorage.setItem('pattern-theme', next); } catch (e) { /* storage blocked */ }
            icon();
        });
        icon();
    }

    // ── Reading line ────────────────────────────────────────────────────
    var route = document.getElementById('route');
    var body = document.getElementById('art-body');
    if (!route || !body) return;

    var rail = document.getElementById('route-rail');
    var fill = document.getElementById('route-fill');
    var train = document.getElementById('route-train');
    var endDot = document.getElementById('route-end');
    var text = document.getElementById('route-text');
    var left = document.getElementById('route-left');
    var minutes = parseInt(route.getAttribute('data-minutes'), 10) || 1;
    var lineName = route.getAttribute('data-line') || '';

    var heads = Array.prototype.slice.call(body.querySelectorAll('h2'));
    var dots = heads.map(function (h) {
        var b = document.createElement('button');
        b.type = 'button';
        b.className = 'stop-dot';
        b.title = h.textContent;
        b.setAttribute('aria-label', 'Jump to: ' + h.textContent);
        b.addEventListener('click', function () {
            h.scrollIntoView({ behavior: 'smooth', block: 'start' });
        });
        rail.insertBefore(b, train);
        return b;
    });

    function span(tag, cls, content) {
        var s = document.createElement(tag);
        if (cls) s.className = cls;
        s.textContent = content;
        return s;
    }

    function setText(parts) {
        while (text.firstChild) text.removeChild(text.firstChild);
        parts.forEach(function (p) { text.appendChild(p); });
    }

    var lastKey = '';
    function update() {
        var r = body.getBoundingClientRect();
        var vh = window.innerHeight || document.documentElement.clientHeight;
        var length = Math.max(r.height - vh * 0.5, 1);
        var progress = Math.max(0, Math.min(1, (vh * 0.35 - r.top) / length));
        var pct = (progress * 100) + '%';
        fill.style.width = pct;
        train.style.left = pct;
        endDot.classList.toggle('passed', progress >= 1);

        var next = null;
        heads.forEach(function (h, i) {
            var at = Math.max(0, Math.min(1, (h.getBoundingClientRect().top - r.top) / length));
            dots[i].style.left = (at * 100) + '%';
            var passed = at <= progress + 0.001;
            dots[i].classList.toggle('passed', passed);
            dots[i].classList.toggle('next', !passed && next === null);
            if (!passed && next === null) next = h;
        });

        var parts = [span('span', '', lineName + ' line'), span('span', '', '·')];
        var key;
        if (progress >= 1) {
            parts.push(span('span', 'stop', 'Arrived'));
            key = 'arrived';
        } else if (next) {
            parts.push(span('span', '', progress <= 0 ? 'First stop' : 'Next stop'));
            parts.push(span('span', 'stop', next.textContent));
            key = (progress <= 0 ? 'first:' : 'next:') + heads.indexOf(next);
        } else {
            parts.push(span('span', 'stop', heads.length ? 'Last stretch' : 'Reading'));
            key = 'last';
        }
        if (key !== lastKey) { setText(parts); lastKey = key; }
        left.textContent = progress >= 1 ? 'arrived' : Math.max(1, Math.ceil(minutes * (1 - progress))) + ' min left';
    }

    var queued = false;
    function schedule() {
        if (queued) return;
        queued = true;
        window.requestAnimationFrame(function () { queued = false; update(); });
    }

    window.addEventListener('scroll', schedule, { passive: true });
    window.addEventListener('resize', schedule);
    window.addEventListener('load', schedule);
    update();
})();
