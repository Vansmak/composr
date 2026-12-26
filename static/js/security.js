// Shared output-escaping and request-hardening helpers. Loaded before every
// other Composr script, so the functions below are global for all of them.
//
// Container logs, inspect output, image labels, compose files and error
// messages can all carry text an outside party controls (a logged User-Agent,
// a label baked into a public image). None of it may reach innerHTML unescaped.

// Escape a value for use in HTML text or inside a quoted attribute value.
function escapeHtml(value) {
    return String(value == null ? '' : value)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

// Short alias used throughout the HTML templates.
const esc = escapeHtml;

// Turn a value into a quoted JS string literal that is safe inside an inline
// handler attribute, e.g. onclick="viewContainerLogs(${jsArg(id)}, ${jsArg(host)})".
// JSON.stringify makes it a valid JS string; escaping the result keeps it from
// closing the surrounding double-quoted HTML attribute (the browser decodes
// &quot; back to " before the handler runs).
function jsArg(value) {
    return escapeHtml(JSON.stringify(value == null ? '' : String(value)));
}

// Only allow http(s) links for user-supplied URLs that end up in window.open,
// so a stored "javascript:" URL can't run script in Composr's origin.
function safeHttpUrl(url) {
    try {
        const parsed = new URL(String(url), window.location.href);
        return (parsed.protocol === 'http:' || parsed.protocol === 'https:') ? parsed.href : null;
    } catch (e) {
        return null;
    }
}

window.escapeHtml = escapeHtml;
window.esc = esc;
window.jsArg = jsArg;
window.safeHttpUrl = safeHttpUrl;

// CSRF: the server rejects state-changing /api requests that lack this header.
// A cross-site page can't add a custom header without a CORS preflight, which
// Composr never approves, so only Composr's own pages can make these calls.
(function () {
    const CSRF_HEADER = 'X-Composr-Request';
    const originalFetch = window.fetch.bind(window);

    window.fetch = function (input, init) {
        init = init || {};
        let url;
        try {
            url = new URL(typeof input === 'string' ? input : input.url, window.location.href);
        } catch (e) {
            return originalFetch(input, init);
        }
        if (url.origin !== window.location.origin) {
            return originalFetch(input, init);
        }

        const headers = new Headers(init.headers || (typeof Request !== "undefined" && input instanceof Request ? input.headers : undefined));
        headers.set(CSRF_HEADER, '1');
        return originalFetch(input, Object.assign({}, init, { headers }));
    };
})();
