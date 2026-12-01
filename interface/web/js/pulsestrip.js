/*
 * Pulse Today Strip — one line of today's schedule above the status bar.
 *
 * The month overlay (calendar.js) answers "what does this month look like".
 * This answers "what is left today", which is the question you actually have
 * while a conversation is in front of you. Ambient rather than a destination:
 * no navigation, no writes, one row.
 *
 * Reads the same /api/calendar payload the month view does — one endpoint,
 * one source of truth — and filters it down to today client-side. Refreshes
 * when a pulse or reminder actually fires, and at the next local midnight so
 * a session left open overnight doesn't keep showing yesterday.
 *
 * The page never writes; all schedule edits go through the AI's
 * manage_pulse_schedule tool.
 */
(function () {
    "use strict";

    // Enough that a normal day fits without scrolling; beyond this the count
    // takes over rather than letting the row grow a scrollbar nobody expects.
    var MAX_ITEMS = 6;

    var el = null;          // .pulse-strip root
    var itemsEl = null;
    var dayEl = null;
    var nextEl = null;
    var loading = false;
    var midnightTimer = null;

    function pad(n) { return String(n).padStart(2, '0'); }

    function localDateStr(d) {
        return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate());
    }

    /*
     * Collect every item the payload places on `date`, in time order.
     * Mirrors calendar.js's per-day collection so the strip and the grid can't
     * disagree about what a day contains — the difference is presentation
     * (chips on one line) and that this only ever looks at two days.
     */
    function itemsForDate(data, date) {
        var out = [];

        (data.history || []).forEach(function (h) {
            if (h.date !== date) return;
            out.push({
                time: h.time,
                text: h.pulse_type,
                cls: h.pulse_type,
                past: true,
                title: h.detail || ((h.source || '') + ' · ' + (h.status || ''))
            });
        });
        (data.scheduled || []).forEach(function (s) {
            if (s.date !== date) return;
            out.push({
                time: s.time,
                text: s.pulse_type + (s.note ? ' ✎' : ''),
                cls: s.pulse_type,
                past: false,
                title: s.note ? ('Note: ' + s.note) : ('Scheduled ' + s.pulse_type)
            });
        });
        (data.reminders || []).forEach(function (r) {
            if (r.date !== date) return;
            out.push({
                time: r.time, text: r.content, cls: 'reminder',
                past: false, title: r.content
            });
        });
        (data.watch_checks || []).forEach(function (c) {
            if (c.date !== date) return;
            out.push({
                time: c.time, text: 'watch check', cls: 'watch', past: false,
                title: 'Daily watch check — changes surface at the next action pulse'
            });
        });

        // Times are "HH:MM", so lexical sort is chronological.
        out.sort(function (a, b) { return a.time < b.time ? -1 : (a.time > b.time ? 1 : 0); });
        return out;
    }

    function chip(item) {
        var c = document.createElement('span');
        c.className = 'pulse-strip-item ' + item.cls + (item.past ? ' pc-past' : '');
        if (item.time) {
            var t = document.createElement('b');
            t.textContent = item.time;
            c.appendChild(t);
            c.appendChild(document.createTextNode(' '));
        }
        // textContent, never innerHTML — item text is model-authored.
        c.appendChild(document.createTextNode(item.text));
        if (item.title) c.title = item.title;
        return c;
    }

    function render(data) {
        var today = data.today || localDateStr(new Date());
        var tomorrow = localDateStr(new Date(new Date(today + 'T12:00:00').getTime() + 86400000));

        var todayItems = itemsForDate(data, today);
        var tomorrowCount = itemsForDate(data, tomorrow).length;

        // Nothing today and nothing tomorrow: the strip costs nothing on a
        // quiet day rather than sitting there saying so.
        if (!todayItems.length && !tomorrowCount) {
            el.classList.add('hidden');
            return;
        }
        el.classList.remove('hidden');

        itemsEl.innerHTML = '';
        if (todayItems.length) {
            dayEl.textContent = 'Today';
            todayItems.slice(0, MAX_ITEMS).forEach(function (it) {
                itemsEl.appendChild(chip(it));
            });
            var hidden = todayItems.length - MAX_ITEMS;
            if (hidden > 0) {
                var more = document.createElement('span');
                more.className = 'pulse-strip-overflow';
                more.textContent = '+' + hidden;
                more.title = hidden + ' more today — open the month view';
                itemsEl.appendChild(more);
            }
        } else {
            dayEl.textContent = 'Today';
            var none = document.createElement('span');
            none.className = 'pulse-strip-empty';
            none.textContent = 'nothing scheduled';
            itemsEl.appendChild(none);
        }

        nextEl.textContent = tomorrowCount
            ? ('tomorrow · ' + tomorrowCount)
            : 'tomorrow · clear';
    }

    function load() {
        if (loading || !el) return;
        loading = true;
        var now = new Date();
        fetch('/api/calendar?year=' + now.getFullYear() + '&month=' + (now.getMonth() + 1))
            .then(function (r) { return r.json(); })
            .then(render)
            // A schedule readout is not worth a visible error state in the
            // composer's eyeline; leave whatever was last rendered in place.
            .catch(function () {})
            .finally(function () { loading = false; });
    }

    /* Tomorrow's items become today's at midnight. Re-arm each time rather
       than polling, so an idle session costs nothing overnight. */
    function scheduleMidnightRefresh() {
        clearTimeout(midnightTimer);
        var now = new Date();
        var next = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1, 0, 0, 30);
        midnightTimer = setTimeout(function () {
            load();
            scheduleMidnightRefresh();
        }, next - now);
    }

    function init() {
        el = document.getElementById('pulse-strip');
        if (!el) return;
        itemsEl = el.querySelector('.pulse-strip-items');
        dayEl = el.querySelector('.pulse-strip-day');
        nextEl = el.querySelector('.pulse-strip-next');

        var more = el.querySelector('.pulse-strip-more');
        if (more) {
            more.addEventListener('click', function () {
                if (window.App && App.openCalendar) App.openCalendar();
            });
        }

        if (window.Connection) {
            // Something fired — what's left today just changed.
            Connection.on('pulse_fired', load);
            Connection.on('reminder_fired', load);
            // A reconnect may have spanned a schedule edit.
            Connection.on('_connected', load);
        }

        load();
        scheduleMidnightRefresh();
    }

    window.PulseStrip = { init: init, refresh: load };
})();
