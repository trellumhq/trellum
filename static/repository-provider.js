(() => {
  let region = document.querySelector("[data-provider-pending]");
  if (!region) return;
  let timer;
  let request;

  function stop() {
    clearTimeout(timer);
    request?.abort();
  }

  function schedule() {
    if (!document.hidden && region.matches("[data-provider-pending]")) {
      timer = setTimeout(poll, 1800);
    }
  }

  async function poll() {
    const current = new AbortController();
    request = current;
    try {
      const response = await fetch(window.location.pathname, {
        signal: current.signal,
        cache: "no-store",
        credentials: "same-origin",
      });
      if (current.signal.aborted) return;
      if (response.redirected || [401, 403, 404].includes(response.status)) {
        region.removeAttribute("data-provider-pending");
        region.querySelector("[role=status]").textContent = "This repository setup session ended. Return to Repository settings to start again.";
        return;
      }
      if (!response.ok) throw new Error();
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      if (current.signal.aborted) return;
      const next = page.getElementById(region.id);
      if (!next) throw new Error();
      if (next.textContent.trim() !== region.textContent.trim()) {
        region.replaceWith(next);
        region = next;
        window.TrellumChoices?.init(region);
      }
    } catch (error) {
      if (!current.signal.aborted) {
        region.querySelector("[role=status]").textContent = "Waiting to confirm the repository operation…";
      }
    } finally {
      if (!current.signal.aborted) schedule();
      if (request === current) request = undefined;
    }
  }

  document.addEventListener("visibilitychange", () => {
    stop();
    schedule();
  });
  window.addEventListener("pagehide", stop);
  window.addEventListener("pageshow", () => {
    stop();
    schedule();
  });
  schedule();
})();
