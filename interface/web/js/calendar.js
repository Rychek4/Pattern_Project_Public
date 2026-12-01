/*
 * Pulse Calendar — shared renderer (read-only).
 *
 * Builds the whole month view (nav + grid) into a given container and fetches
 * /api/calendar. Used by BOTH the in-page overlay (index.html) and the
 * standalone /calendar fallback page (calendar.html), so the rendering lives
 * in exactly one place and the two views can't drift.
 *
 * The page never writes — all schedule edits go through the AI's
 * manage_pulse_schedule tool. Past tiles come from history (ghosted), future
 * tiles are projected from the schedule rules (solid), reminders are amber.
 */
(function () {
    "use strict";

    var DOW = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];

    function pad(n) { return String(n).padStart(2, '0'); }

    function bucket(items) {
        var map = {};
        (items || []).forEach(function (it) {
            (map[it.date] = map[it.date] || []).push(it);
        });
        return map;
    }

    function makeItem(text, classes, title) {
        var el = document.createElement('div');
        el.className = 'pc-item ' + classes;
        el.textContent = text;
        if (title) el.title = title;
        return el;
    }

    function Controller(container) {
        var now = new Date();
        this.el = container;
        this.viewYear = now.getFullYear();
        this.viewMonth = now.getMonth() + 1; // 1-12
        this._build();
        this.load();
    }

    Controller.prototype._build = function () {
        var self = this;
        this.el.innerHTML =
            '<div class="pc-head">' +
              '<button class="pc-btn pc-prev">&#8249; Prev</button>' +
              '<span class="pc-month">—</span>' +
              '<button class="pc-btn pc-next">Next &#8250;</button>' +
              '<button class="pc-btn pc-today">Today</button>' +
            '</div>' +
            '<div class="pc-paused hidden">Pulses are globally PAUSED. Scheduled pulses won\'t fire until resumed.</div>' +
            '<div class="pc-legend">' +
              '<span><span class="pc-swatch pc-action"></span>Action</span>' +
              '<span><span class="pc-swatch pc-reflective"></span>Reflective</span>' +
              '<span><span class="pc-swatch pc-reminder"></span>Reminder</span>' +
              '<span><span class="pc-swatch pc-watch"></span>Watch check</span>' +
              '<span class="pc-dim">Solid = planned · Ghosted = fired · &#9998; = has a note</span>' +
            '</div>' +
            '<div class="pc-grid pc-dow"></div>' +
            '<div class="pc-grid pc-cells"></div>' +
            '<div class="pc-tznote pc-dim"></div>' +
            '<div class="pc-watches"></div>';

        this.monthEl = this.el.querySelector('.pc-month');
        this.cellsEl = this.el.querySelector('.pc-cells');
        this.pausedEl = this.el.querySelector('.pc-paused');
        this.tzEl = this.el.querySelector('.pc-tznote');
        this.watchesEl = this.el.querySelector('.pc-watches');

        var dowEl = this.el.querySelector('.pc-dow');
        DOW.forEach(function (d) {
            var e = document.createElement('div');
            e.className = 'pc-dow-cell';
            e.textContent = d;
            dowEl.appendChild(e);
        });

        this.el.querySelector('.pc-prev').addEventListener('click', function () {
            self.viewMonth--; if (self.viewMonth < 1) { self.viewMonth = 12; self.viewYear--; } self.load();
        });
        this.el.querySelector('.pc-next').addEventListener('click', function () {
            self.viewMonth++; if (self.viewMonth > 12) { self.viewMonth = 1; self.viewYear++; } self.load();
        });
        this.el.querySelector('.pc-today').addEventListener('click', function () {
            var n = new Date(); self.viewYear = n.getFullYear(); self.viewMonth = n.getMonth() + 1; self.load();
        });
    };

    Controller.prototype.load = function () {
        var self = this;
        this.cellsEl.classList.add('pc-loading');
        fetch('/api/calendar?year=' + this.viewYear + '&month=' + this.viewMonth)
            .then(function (r) { return r.json(); })
            .then(function (data) { self.render(data); })
            .catch(function () {
                self.cellsEl.innerHTML = '<div class="pc-error">Failed to load calendar.</div>';
            })
            .finally(function () { self.cellsEl.classList.remove('pc-loading'); });
    };

    Controller.prototype.render = function (data) {
        this.cellsEl.innerHTML = '';
        var label = new Date(data.year, data.month - 1, 1)
            .toLocaleString(undefined, { month: 'long', year: 'numeric' });
        this.monthEl.textContent = label;
        this.tzEl.textContent = 'Times in ' + data.timezone +
            '. Future = projected from the schedule; past = actual firings.';
        this.pausedEl.classList.toggle('hidden', !!data.globally_on);

        var scheduled = bucket(data.scheduled);
        var reminders = bucket(data.reminders);
        var history = bucket(data.history);
        var watchChecks = bucket(data.watch_checks);

        var first = new Date(data.year, data.month - 1, 1);
        var daysInMonth = new Date(data.year, data.month, 0).getDate();
        var startOffset = (first.getDay() + 6) % 7; // Monday-first
        var totalCells = Math.ceil((startOffset + daysInMonth) / 7) * 7;

        for (var i = 0; i < totalCells; i++) {
            var dayNum = i - startOffset + 1;
            var cell = document.createElement('div');
            cell.className = 'pc-cell';
            if (dayNum < 1 || dayNum > daysInMonth) {
                cell.classList.add('pc-other');
                this.cellsEl.appendChild(cell);
                continue;
            }
            var dateStr = data.year + '-' + pad(data.month) + '-' + pad(dayNum);
            if (dateStr === data.today) cell.classList.add('pc-today');

            var head = document.createElement('div');
            head.className = 'pc-daynum';
            head.textContent = dayNum;
            cell.appendChild(head);

            // Collect every item for the day, then render in time order so the
            // 05:00 watch check slots between the 03:00 reflective and 10:00
            // action rather than being appended last. Past firings are ghosted;
            // future pulses solid. Times are "HH:MM", so lexical sort == chrono.
            var items = [];
            (history[dateStr] || []).forEach(function (h) {
                var extra = h.source === 'catchup' ? ' pc-catchup' : '';
                items.push({ time: h.time, el: makeItem(
                    h.time + ' ' + h.pulse_type,
                    h.pulse_type + ' pc-past' + extra,
                    h.detail || (h.source + ' · ' + h.status)
                )});
            });
            (scheduled[dateStr] || []).forEach(function (s) {
                var mark = s.note ? ' ✎' : '';
                items.push({ time: s.time, el: makeItem(
                    s.time + ' ' + s.pulse_type + mark,
                    s.pulse_type,
                    s.note ? ('Note: ' + s.note) : ('Scheduled ' + s.pulse_type + ' (S-' + s.pulse_id + ')')
                )});
            });
            (reminders[dateStr] || []).forEach(function (r) {
                items.push({ time: r.time, el: makeItem(r.time + ' ⏰ ' + r.content, 'reminder', r.content) });
            });
            (watchChecks[dateStr] || []).forEach(function (c) {
                items.push({ time: c.time, el: makeItem(
                    c.time + ' 👁 watch check', 'watch',
                    'Daily watch check — any changes surface at the next action pulse'
                )});
            });
            items.sort(function (a, b) { return a.time < b.time ? -1 : (a.time > b.time ? 1 : 0); });
            items.forEach(function (it) { cell.appendChild(it.el); });

            this.cellsEl.appendChild(cell);
        }

        this._renderWatches(data.watches || []);
    };

    Controller.prototype._renderWatches = function (watches) {
        var el = this.watchesEl;
        if (!el) return;
        el.innerHTML = '';
        var activeCount = watches.filter(function (w) { return w.status === 'active'; }).length;

        var head = document.createElement('div');
        head.className = 'pc-watches-head';
        head.textContent = 'Watches (' + activeCount + ' active)';
        el.appendChild(head);

        if (!watches.length) {
            var none = document.createElement('div');
            none.className = 'pc-dim';
            none.textContent = 'Nothing being watched. Watches are set with the create_watch tool.';
            el.appendChild(none);
            return;
        }

        watches.forEach(function (w) {
            var row = document.createElement('div');
            row.className = 'pc-watch-row' + (w.status !== 'active' ? ' pc-dim' : '');
            var last = (w.last_answer !== null && w.last_answer !== undefined) ? w.last_answer : '—';
            var paused = w.status !== 'active' ? ' [paused]' : '';
            row.textContent = 'W-' + w.id + paused + ' · ' + w.cadence + '/' + w.answer_shape +
                ' · ' + w.question + ' → ' + last;
            if (w.last_checked_at) row.title = 'Last checked ' + w.last_checked_at;
            el.appendChild(row);
        });
    };

    window.PulseCalendar = {
        mount: function (container) { return new Controller(container); }
    };
})();
