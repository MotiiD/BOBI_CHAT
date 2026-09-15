/* Which transport is serving this page. Loaded before app.js.
 *
 * This file is the marker itself. The copy on disk -- the one the desktop
 * window loads -- says false. app/remote_server.py never reads it: it answers
 * GET /transport.js with a generated `true` instead, so a browser coming in
 * over the network gets the opposite answer from the same URL.
 *
 * It exists because every *inferred* answer to this question is wrong in some
 * real configuration:
 *
 *   - Looking for `window.pywebview` fails inside the app, where the bridge is
 *     injected AFTER page scripts run.
 *   - Looking at `location.protocol` fails too: pywebview serves a local path
 *     from its own HTTP server (webview/__init__.py, create_window -- a local
 *     url starts a BottleServer), so the desktop window is on http://, not
 *     file://, and on a random port each launch.
 *
 * Both of those shipped, and both failed silently in opposite directions. A
 * marker served by whoever is actually serving the page cannot be fooled by
 * either.
 *
 * The same answer is also stamped on <html> as data-transport, because CSS
 * needs it too and cannot read a JS variable -- web mode renders at 110%.
 * It is set HERE rather than in app.js so it lands one script earlier, before
 * the first paint of anything with content in it.
 */
window.BOBI_REMOTE = false;
document.documentElement.dataset.transport = "window";
