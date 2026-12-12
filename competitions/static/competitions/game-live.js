(() => {
    let panel = document.getElementById("game-live");
    let received = performance.now();

    function countdown() {
        const timer = panel.querySelector("[data-deadline]");
        if (!timer) return;
        const elapsed = Math.floor((performance.now() - received) / 1000);
        const left = Math.max(0, timer.dataset.deadline - panel.dataset.now - elapsed);
        timer.textContent = Math.floor(left / 60) + ":" + String(left % 60).padStart(2, "0");
        if (!left) {
            const button = panel.querySelector("#flag")?.form.querySelector("button");
            if (button) button.disabled = true;
        }
    }

    async function refresh() {
        try {
            if (document.hidden) return;
            const response = await fetch(location.href, {cache: "no-store", redirect: "error"});
            if (!response.ok) return;
            const page = new DOMParser().parseFromString(await response.text(), "text/html");
            const next = page.getElementById("game-live");
            if (!next) return;
            const input = panel.querySelector("#flag");
            const focused = document.activeElement;
            const replacement = next.querySelector("#flag");
            if (input && replacement && panel.querySelector("[data-deadline]")?.dataset.deadline ===
                next.querySelector("[data-deadline]")?.dataset.deadline) {
                replacement.form.replaceWith(input.form);
            }
            panel.replaceWith(next);
            panel = next;
            if (focused && panel.contains(focused)) focused.focus({preventScroll: true});
            received = performance.now();
            countdown();
        } catch {
            // A temporary network failure leaves the last snapshot on screen.
        } finally {
            if (panel.dataset.running === "running") setTimeout(refresh, 5000);
        }
    }
    countdown();
    setInterval(countdown, 1000);
    setTimeout(refresh, 5000);
})();
