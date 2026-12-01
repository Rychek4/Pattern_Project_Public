/* The Dispatch: runs in <head> before first paint, so the page never
   flashes the wrong theme. Dark unless the reader chose light ('pattern-theme',
   the same key as the chat UI and the old blog). Also marks <html> as having
   JavaScript, which reveals the reading line and the theme toggle. */
(function () {
    var root = document.documentElement;
    var theme = 'dark';
    try { theme = localStorage.getItem('pattern-theme') || 'dark'; } catch (e) { /* storage blocked */ }
    root.setAttribute('data-theme', theme === 'light' ? 'light' : 'dark');
    root.classList.add('js');
})();
