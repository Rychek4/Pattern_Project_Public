/**
 * Pattern Project - View Registry
 *
 * The single registry for typed tool-display views. A view is a named,
 * versioned payload shape (each renderer's comment states its shape)
 * with one renderer per surface: 'card' (inline in chat, cards.js) and/or
 * 'canvas' (side workspace pane, canvas.js). Cards and canvas never define
 * their own payload formats — they both resolve renderers here.
 *
 * Renderers are functions (data) => HTMLElement|null and MUST build DOM via
 * createElement/textContent. innerHTML is banned for any string that
 * originated in a tool result — the app has no HTML sanitizer.
 */

const Views = (() => {
    // view name -> {card?, canvas?, minVersion, maxVersion}
    const _registry = {};

    /**
     * Register a view. spec: {card?: fn, canvas?: fn, minVersion?, maxVersion?}
     * Version bounds default to exactly version 1.
     */
    function register(view, spec) {
        if (_registry[view]) {
            console.warn(`Views: duplicate registration for '${view}' ignored`);
            return;
        }
        _registry[view] = {
            minVersion: spec.minVersion || 1,
            maxVersion: spec.maxVersion || 1,
            card: spec.card || null,
            canvas: spec.canvas || null,
        };
    }

    /**
     * Resolve the renderer for (view, version, surface), or null.
     * Null means "drop the payload silently" — the server may ship
     * presenters ahead of renderers, and the model's prose already
     * carries the content, so unknown views are never an error state.
     */
    function resolve(view, version, surface) {
        const spec = _registry[view];
        if (!spec) return null;
        const v = version || 1;
        if (v < spec.minVersion || v > spec.maxVersion) return null;
        return spec[surface] || null;
    }

    return { register, resolve };
})();
