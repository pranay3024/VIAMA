/*
 * Instant feedback: the screen reacts the moment the user acts, before the
 * server answers.
 *
 *  1. A thin progress bar at the top appears as soon as a link to another
 *     page of the portal is clicked.
 *  2. A form that is about to submit disables its own buttons and shows the
 *     busy state at once, so nothing is clicked twice.
 *  3. A filter (a GET form with a control that submits on change) dims the
 *     table immediately, so the old rows are not mistaken for the new result.
 *
 * Nothing here changes what the server does. Each piece steps aside when the
 * page itself has already handled the event (a confirm() that was cancelled,
 * a script that called preventDefault, a link that opens a new tab).
 */
(function () {
    "use strict";

    if (window.__instantUi) return;
    window.__instantUi = true;

    var bar = document.createElement("div");
    bar.setAttribute("aria-hidden", "true");
    bar.style.cssText =
        "position:fixed;top:0;left:0;height:3px;width:0;background:#2563eb;" +
        "z-index:10000;transition:width .4s ease;pointer-events:none;";

    function showProgress() {
        if (!bar.parentNode && document.body) document.body.appendChild(bar);
        bar.style.width = "15%";
        requestAnimationFrame(function () {
            bar.style.width = "80%";
        });
    }

    function hideProgress() {
        bar.style.width = "0";
    }

    function markBusy(form) {
        var controls = form.querySelectorAll(
            'button[type="submit"], input[type="submit"], button:not([type])'
        );
        controls.forEach(function (control) {
            if (control.disabled) return;
            control.dataset.instantDisabled = "1";
            control.disabled = true;
            control.style.opacity = "0.6";
            control.style.cursor = "progress";
        });
        form.setAttribute("aria-busy", "true");
        // Safety net: if the page did not leave (download, error), restore it.
        setTimeout(function () {
            resetBusy(form);
        }, 30000);
    }

    function resetBusy(form) {
        form.querySelectorAll("[data-instant-disabled]").forEach(function (control) {
            control.disabled = false;
            control.style.opacity = "";
            control.style.cursor = "";
            delete control.dataset.instantDisabled;
        });
        form.removeAttribute("aria-busy");
    }

    // 1. Links to other pages.
    document.addEventListener(
        "click",
        function (event) {
            if (event.defaultPrevented || event.button !== 0) return;
            if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
            var link = event.target.closest && event.target.closest("a[href]");
            if (!link) return;
            if (link.target && link.target !== "_self") return;
            if (link.hasAttribute("download")) return;
            var href = link.getAttribute("href") || "";
            if (href.charAt(0) === "#" || href.indexOf("javascript:") === 0) return;
            var url;
            try {
                url = new URL(link.href, window.location.href);
            } catch (err) {
                return;
            }
            if (url.origin !== window.location.origin) return;
            showProgress();
        },
        true
    );

    // 2. Forms that are about to submit. The submit event fires first; the
    // check runs after the page's own handlers, so a cancelled submit is skipped.
    document.addEventListener(
        "submit",
        function (event) {
            var form = event.target;
            if (!(form instanceof HTMLFormElement)) return;
            if (form.target && form.target !== "_self") return;
            if (form.dataset.instant === "off") return;
            setTimeout(function () {
                if (event.defaultPrevented) return;
                showProgress();
                markBusy(form);
            }, 0);
        },
        true
    );

    // 3. Filters: a GET form whose control submits on change dims its table.
    document.addEventListener(
        "change",
        function (event) {
            var control = event.target;
            var form = control && control.form;
            if (!form || (form.method || "get").toLowerCase() !== "get") return;
            var submitsOnChange =
                (control.getAttribute("onchange") || "").indexOf("submit") !== -1 ||
                form.dataset.instantFilter === "1";
            if (!submitsOnChange) return;
            var table = document.querySelector(".survey-table, table");
            if (table) {
                table.style.transition = "opacity .15s ease";
                table.style.opacity = "0.45";
            }
        },
        true
    );

    // Coming back with the browser's back button must not leave anything stuck.
    window.addEventListener("pageshow", function (event) {
        if (!event.persisted) return;
        hideProgress();
        document.querySelectorAll("form[aria-busy]").forEach(resetBusy);
        var table = document.querySelector(".survey-table, table");
        if (table) table.style.opacity = "";
    });
})();
