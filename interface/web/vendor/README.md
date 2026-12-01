# Bundled third-party scripts

These are served from this folder so that the chat page loads without
contacting any outside server.

| File | Library | Version | Licence |
|---|---|---|---|
| `marked.min.js` | marked (Markdown parser) | 12.0.1 | MIT, see `marked.LICENSE.md` |
| `highlight.min.js` | highlight.js (code highlighting) | 11.9.0 | BSD-3-Clause, see `highlight.LICENSE` |

Both files are unmodified copies from the libraries' npm packages
(`marked` and `@highlightjs/cdn-assets`). To update one, replace the file
and its licence with the copies from the new package version.
