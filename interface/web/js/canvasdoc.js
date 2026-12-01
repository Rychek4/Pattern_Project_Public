/**
 * Pattern Project - Canvas Document Pipeline
 *
 * Turns a presented document's content into a DOM tree ready for the canvas
 * pane's shadow root. Split out of canvas.js, which stays what it was: pane
 * state, navigation, and width. This module owns what a *document* is.
 *
 * The pipeline, in order, and the order matters:
 *
 *   markdown/HTML text
 *     -> marked.parse            (markdown still works; raw HTML passes through)
 *     -> DETACHED element        (nothing runs, nothing loads — see below)
 *     -> _sanitize               (allowlist; script, handlers, unsafe URLs gone)
 *     -> _transform              (the component vocabulary, resolved per mode)
 *     -> returned for insertion
 *
 * Everything happens on a DETACHED element on purpose. Assigning innerHTML
 * never executes <script> even in a live document (spec guarantee), but an
 * <img onerror> or a <video autoplay> would fire the moment it entered one.
 * Off-document, nothing loads and nothing fires, so the sanitizer always runs
 * before anything is in a position to act.
 *
 * WHY A SANITIZER EXISTS HERE AT ALL
 * The threat is not the AI. It is laundering: a document assembled from
 * web-fetched content can carry markup the model never really "wrote", and
 * that content reaches the DOM through it. Stripping script and event
 * handlers closes that path while costing nothing expressively, because any
 * interactivity a document needs comes from components rather than from
 * authored JS. Authored <style> is deliberately ALLOWED — the shadow root
 * contains it, and it is the point of letting the AI design at all.
 */

const CanvasDoc = (() => {

    // =====================================================================
    // Sanitizer
    // =====================================================================

    /**
     * Allowlist, not blocklist. A blocklist is a bet that we thought of
     * everything; an allowlist is a bet that we thought of what documents
     * need, which is a far smaller and more checkable claim. Anything not
     * named here is unwrapped (children kept) or dropped (see _DROP_WHOLE).
     */
    const _ALLOWED_TAGS = new Set([
        // Markdown output
        'p', 'br', 'hr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
        'strong', 'em', 'b', 'i', 'u', 's', 'del', 'ins', 'mark', 'small',
        'sub', 'sup', 'code', 'pre', 'kbd', 'samp', 'var',
        'blockquote', 'ul', 'ol', 'li', 'dl', 'dt', 'dd', 'a',
        'table', 'thead', 'tbody', 'tfoot', 'tr', 'th', 'td', 'caption',
        'colgroup', 'col',
        // Structure a designed document may reach for
        'div', 'span', 'section', 'article', 'aside', 'header', 'footer',
        'figure', 'figcaption', 'details', 'summary', 'abbr', 'time', 'q',
        'cite', 'style',
        // The component vocabulary
        'callout', 'stat', 'stat-row',
    ]);

    /**
     * Dropped with their contents, rather than unwrapped. These are elements
     * whose *children* are not document text — keeping the children would
     * spill script source or stylesheet URLs into the reader's view.
     */
    const _DROP_WHOLE = new Set([
        'script', 'iframe', 'object', 'embed', 'applet', 'link', 'meta',
        'base', 'form', 'input', 'button', 'select', 'textarea', 'option',
        'noscript', 'template', 'slot', 'canvas', 'audio', 'video', 'source',
        'track', 'map', 'area', 'frame', 'frameset', 'portal', 'dialog',
        'marquee',
    ]);

    /**
     * Images are deliberately not supported yet. A
     * hotlinked image rots (the archive is meant to be readable in a year)
     * and beacons the reader's IP and viewing time to a third party. Rather
     * than drop them silently, _sanitize swaps an <img> for its alt text so
     * the document says what was meant to be there.
     */
    const _IMAGE_TAGS = new Set(['img', 'picture', 'svg']);

    const _ALLOWED_ATTRS = new Set([
        'class', 'href', 'title', 'colspan', 'rowspan', 'style', 'align',
        'datetime', 'cite', 'lang', 'dir', 'open', 'scope',
        // Component attributes
        'value', 'label', 'note',
    ]);

    /** Schemes a link may use. Everything else — javascript:, data:, blob:,
     *  vbscript: — is removed rather than neutered, so a dead link is
     *  visibly dead instead of silently inert. */
    const _SAFE_URL = /^(?:https?:|mailto:|tel:|#|\/(?!\/)|[^:]*$)/i;

    /** Beacons and remote loads inside authored CSS. Same reasoning as
     *  images: no silent third-party fetch from a document. */
    const _CSS_REMOTE = /@import|url\s*\(/gi;

    function _sanitizeUrl(value) {
        return _SAFE_URL.test(String(value).trim()) ? value : null;
    }

    function _sanitizeCss(text) {
        return String(text).replace(_CSS_REMOTE, '/* removed */');
    }

    /**
     * Walk the tree bottom-up and strip anything not allowed.
     *
     * Bottom-up (a static child list captured before mutating) because the
     * pass rewrites the tree as it goes: unwrapping a node moves its children
     * into the parent, and a live NodeList would either revisit them or skip
     * siblings. Returns the number of removals for the tests to assert on.
     */
    function _sanitize(root) {
        let removed = 0;

        const walk = (node) => {
            // Copy first: the loop mutates node.childNodes.
            Array.from(node.childNodes).forEach(child => {
                if (child.nodeType === Node.COMMENT_NODE) {
                    child.remove();
                    return;
                }
                if (child.nodeType !== Node.ELEMENT_NODE) return;

                const tag = child.tagName.toLowerCase();

                if (_IMAGE_TAGS.has(tag)) {
                    const alt = (child.getAttribute && child.getAttribute('alt')) || '';
                    const note = document.createElement('span');
                    note.className = 'doc-image-omitted';
                    note.textContent = alt || 'image';
                    child.replaceWith(note);
                    removed++;
                    return;
                }

                if (_DROP_WHOLE.has(tag)) {
                    child.remove();
                    removed++;
                    return;
                }

                if (!_ALLOWED_TAGS.has(tag)) {
                    // Unwrap: the element is unknown but its text is still the
                    // author's. Descend first so the children are clean before
                    // they are promoted.
                    walk(child);
                    child.replaceWith(...child.childNodes);
                    removed++;
                    return;
                }

                // Attributes: on* handlers always go, URLs are scheme-checked,
                // and inline styles lose their remote loads.
                Array.from(child.attributes).forEach(attr => {
                    const name = attr.name.toLowerCase();
                    if (name.startsWith('on') || !_ALLOWED_ATTRS.has(name)) {
                        child.removeAttribute(attr.name);
                        removed++;
                        return;
                    }
                    if (name === 'href' || name === 'cite') {
                        if (_sanitizeUrl(attr.value) === null) {
                            child.removeAttribute(attr.name);
                            removed++;
                        }
                    } else if (name === 'style') {
                        child.setAttribute('style', _sanitizeCss(attr.value));
                    }
                });

                if (tag === 'style') {
                    child.textContent = _sanitizeCss(child.textContent);
                }

                walk(child);
            });
        };

        walk(root);
        return removed;
    }

    // =====================================================================
    // Component vocabulary
    //
    // The AI authors <callout>, <stat>/<stat-row>, and <aside>. This pass
    // rewrites them into plain elements with known classes, which is what
    // makes mode degradation possible: the DOM is IDENTICAL in both modes and
    // CSS alone decides whether a stat is a display number in the margin or a
    // labelled line in the text. Nothing is lost by reading a magazine
    // document in book mode, on a phone, or on paper.
    //
    // Rewriting rather than registering custom elements is also what makes
    // attribute-only components safe: <stat value label> has no children, so
    // an unupgraded custom element would render as NOTHING. Materialising the
    // content here means it exists in the DOM regardless.
    // =====================================================================

    const BOOK = 'book';
    const MAGAZINE = 'magazine';
    const NEWSPAPER = 'newspaper';

    /** Book mode gets callouts and nothing else — a document that is read
     *  linearly has one thing worth pulling out, not a dashboard. Stats and
     *  asides authored in book mode are demoted rather than dropped.
     *  Newspaper is an arrangement of entry points like magazine, so it
     *  keeps the rich blocks (the watch ticker is a stat-row's natural
     *  home); its own grammar lives entirely in CSS. */
    function _allowsRichBlocks(mode) {
        return mode === MAGAZINE || mode === NEWSPAPER;
    }

    function _el(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text != null) node.textContent = text;
        return node;
    }

    /**
     * `<callout>` → an aside with a rule and a fill. The one emphasis block
     * available in both modes.
     */
    function _transformCallouts(root) {
        root.querySelectorAll('callout').forEach(src => {
            const box = _el('aside', 'doc-callout');
            box.append(...src.childNodes);
            src.replaceWith(box);
        });
    }

    /**
     * `<stat value label note>` → a value/label/note stack, grouped into a
     * row. In book mode the same DOM sets as a labelled line.
     *
     * marked wraps consecutive void elements in a <p> (with <br> between
     * them, since `breaks: true`), so the stats we find are usually nested
     * inside a paragraph rather than sitting where they were authored. The
     * pass therefore collects stats by descendant search and rebuilds the
     * row, then removes whatever wrapper markdown left behind if it holds
     * nothing else.
     */
    function _buildStat(src) {
        const stat = _el('div', 'doc-stat');
        const value = src.getAttribute('value');
        const label = src.getAttribute('label');
        const note = src.getAttribute('note');
        // Fall back to element content so <stat>30</stat> is not silently
        // empty — a document should never lose text to a malformed component.
        stat.append(_el('span', 'doc-stat-value',
                        value != null ? value : src.textContent.trim()));
        if (label) stat.append(_el('span', 'doc-stat-label', label));
        if (note) stat.append(_el('span', 'doc-stat-note', note));
        return stat;
    }

    /** Drop a wrapper markdown created around components, if the wrapper is
     *  now empty of real content. Guards against eating a paragraph that had
     *  prose in it too. */
    function _dropIfEmpty(node) {
        if (!node || node.nodeType !== Node.ELEMENT_NODE) return;
        if (node.querySelector('stat, callout, aside')) return;
        if (node.textContent.trim()) return;
        node.remove();
    }

    function _transformStats(root) {
        // Explicit rows first, so their stats are consumed before the
        // loose-stat pass sees them.
        root.querySelectorAll('stat-row').forEach(src => {
            const row = _el('div', 'doc-stat-row');
            src.querySelectorAll('stat').forEach(s => row.append(_buildStat(s)));
            if (!row.childNodes.length) { src.remove(); return; }
            src.replaceWith(row);
        });

        // Any remaining stat stands alone: give it a one-item row so the
        // styling has a single anchor, and clear the <p> markdown built
        // around it.
        root.querySelectorAll('stat').forEach(src => {
            const wrapper = src.parentNode;
            const row = _el('div', 'doc-stat-row');
            row.append(_buildStat(src));
            src.remove();
            if (wrapper && wrapper !== root && wrapper.tagName === 'P') {
                wrapper.after(row);
                _dropIfEmpty(wrapper);
            } else if (wrapper) {
                wrapper.insertBefore(row, null);
            }
        });

        // <br>s marked left between hoisted stats.
        root.querySelectorAll('p > br:only-child').forEach(br => _dropIfEmpty(br.parentNode));
    }

    /**
     * `<aside>` → a margin note. Magazine mode floats it into the margin the
     * held measure creates; book mode leaves it in the column as an indented
     * note. Same DOM either way.
     */
    function _transformAsides(root) {
        root.querySelectorAll('aside:not(.doc-callout)').forEach(src => {
            src.classList.add('doc-aside');
        });
    }

    function _transform(root, mode) {
        _transformCallouts(root);
        _transformStats(root);
        _transformAsides(root);
        if (!_allowsRichBlocks(mode)) {
            // Book mode: the rich blocks are demoted, not removed. The class
            // is what the stylesheet keys on; the content is untouched, so
            // nothing an author wrote is lost by choosing the quieter mode.
            root.querySelectorAll('.doc-stat-row, .doc-aside')
                .forEach(el => el.classList.add('doc-demoted'));
        }
    }

    // =====================================================================
    // Markdown niceties
    // =====================================================================

    const _MAX_LEAD_IN_CHARS = 40;   // longer than this is a sentence, not a label

    /** True if `el` starts its visual line: first in the paragraph, or first
     *  after a <br>. Whitespace-only text nodes are skipped on the way back. */
    function _startsLine(el) {
        let prev = el.previousSibling;
        while (prev && prev.nodeType === Node.TEXT_NODE && !prev.nodeValue.trim()) {
            prev = prev.previousSibling;
        }
        if (!prev) return true;
        return prev.nodeType === Node.ELEMENT_NODE && prev.tagName === 'BR';
    }

    /**
     * Tag `**Label:** body text` line openers so the stylesheet can set them
     * as lead-in labels, and drop the now-redundant colon.
     *
     * This shape is everywhere in model-written reports ("Status: two of
     * five done") and it is a large part of why such a document reads as an
     * undifferentiated wall: every line carries identical weight. Done here
     * rather than in CSS because the condition — bold, opening a line,
     * colon-terminated, short enough to be a label — is not expressible as a
     * selector. Keyed on line rather than paragraph because `breaks: true`
     * puts a run of label lines in one <br>-split paragraph, and labelling
     * only the first looks like a bug rather than like restraint.
     */
    function _markLeadIns(root) {
        root.querySelectorAll('p > strong').forEach(el => {
            if (!_startsLine(el)) return;
            const text = el.textContent.trim();
            if (!text || text.length > _MAX_LEAD_IN_CHARS) return;

            if (text.endsWith(':')) {
                el.textContent = text.slice(0, -1);
            } else {
                // `**Form**: …` — the colon leads the following text node.
                const next = el.nextSibling;
                if (!next || next.nodeType !== Node.TEXT_NODE) return;
                if (!next.nodeValue.startsWith(':')) return;
                next.nodeValue = next.nodeValue.slice(1);
            }
            el.classList.add('doc-lead-in');
        });
    }

    /** Tag a quote's closing attribution ("— the author, on the subject") so
     *  it drops out of the quote's display size into apparatus register. */
    function _markAttributions(root) {
        root.querySelectorAll('blockquote').forEach(quote => {
            const paras = quote.querySelectorAll(':scope > p');
            if (paras.length < 2) return;
            const last = paras[paras.length - 1];
            if (/^\s*(—|–|--)\s*\S/.test(last.textContent)) {
                last.classList.add('doc-attribution');
            }
        });
    }

    /** Give wide tables their own scroll box. A table is data, not prose, and
     *  may legitimately need more room than the reading measure allows. */
    function _wrapTables(root) {
        root.querySelectorAll('table').forEach(table => {
            const box = _el('div', 'doc-table-scroll');
            table.parentNode.insertBefore(box, table);
            box.appendChild(table);
        });
    }

    // =====================================================================
    // Entry point
    // =====================================================================

    const MODES = new Set([BOOK, MAGAZINE, NEWSPAPER]);

    function normalizeMode(mode) {
        return MODES.has(mode) ? mode : BOOK;
    }

    /**
     * Build the document element for `data` ({content, mode}).
     *
     * Returns a detached <div class="doc"> ready to go into a shadow root.
     * The caller does the inserting — by then everything dangerous is gone.
     */
    function render(data) {
        const mode = normalizeMode(data && data.mode);
        const doc = _el('div', 'doc doc--' + mode);

        // Detached: see the module comment. Nothing here is live yet.
        doc.innerHTML = Chat.renderMarkdown(String((data && data.content) || ''));

        _sanitize(doc);
        _transform(doc, mode);
        _markLeadIns(doc);
        _markAttributions(doc);
        _wrapTables(doc);

        doc.querySelectorAll('pre code').forEach(block => {
            hljs.highlightElement(block);
        });

        return doc;
    }

    return {
        render,
        normalizeMode,
        // Exposed for tests/web/canvas_check.js, which asserts on the
        // sanitizer directly rather than only through rendered output.
        _sanitize,
        _transform,
    };
})();
