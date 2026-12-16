(() => {
    const clock = document.getElementById("remaining");
    const start = performance.now();
    function tick() {
        const elapsed = Math.floor((performance.now() - start) / 1000);
        const left = Math.max(0, clock.dataset.end - clock.dataset.seconds - elapsed);
        clock.textContent = Math.floor(left / 60) + ":" + String(left % 60).padStart(2, "0");
        if (!left) document.getElementById("submit-case").disabled = true;
    }
    tick();
    setInterval(tick, 1000);

    const hash = document.getElementById("hash");
    if (hash) hash.addEventListener("click", async () => {
        const output = document.getElementById("digest");
        const bytes = new TextEncoder().encode(document.getElementById("payload").value);
        const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
        const hex = Array.from(digest, byte => byte.toString(16).padStart(2, "0")).join("");
        output.textContent = hex.slice(0, 16) + " · " + hex.slice(16);
    });
})();
