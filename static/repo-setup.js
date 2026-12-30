(() => {
  if (document.documentElement.hasAttribute("data-repo-setup-initialized")) return;
  document.documentElement.setAttribute("data-repo-setup-initialized", "");
  const trails = new WeakMap();

  // Keep the return action available when hosted sign-in returns to this path.
  const chatReturn = document.querySelector("[data-chat-repository-return]");
  if (chatReturn) {
    const key = "trellum-chat-repository-return:" + location.pathname;
    const fromChat = new URLSearchParams(location.search).get("from") === "chat";
    let showReturn = fromChat;
    try {
      if (fromChat) sessionStorage.setItem(key, "1");
      showReturn = showReturn || sessionStorage.getItem(key) === "1";
    } catch (error) {
      // Storage can be disabled. The initial setup page can still return.
    }
    chatReturn.hidden = !showReturn;
    chatReturn.querySelector("button").addEventListener("click", () => {
      chatReturn.querySelector("[role=status]").hidden = false;
      window.close();
    });
  }

  function show(setup, step) {
    setup.dataset.repoStep = step;
    let current;
    for (const panel of setup.querySelectorAll("[data-repo-panel]")) {
      panel.hidden = panel.dataset.repoPanel !== step;
      if (!panel.hidden) current = panel;
    }
    return current;
  }

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-repo-next], [data-repo-back]");
    const setup = button?.closest("[data-repo-setup]");
    if (!setup) return;

    const trail = trails.get(setup) || [];
    if (button.hasAttribute("data-repo-back")) {
      const previous = trail.pop();
      show(setup, previous?.step || "choice");
      (previous?.button || setup.querySelector("[data-repo-panel=choice] button")).focus();
    } else {
      trail.push({ step: setup.dataset.repoStep || "choice", button });
      show(setup, button.dataset.repoNext).querySelector("h2").focus();
    }
    trails.set(setup, trail);
  });

  document.addEventListener("settings:error", (event) => {
    const form = event.target.closest("#repoConnectionForm");
    const options = form?.querySelector("[data-preserve-key=repo-connection-options]");
    const field = form?.querySelector("[aria-invalid=true]");
    if (options && (options.contains(field) || (!field && form.querySelector("[data-settings-error]")))) {
      options.open = true;
    }
  });

  document.addEventListener("invalid", (event) => {
    const options = event.target.closest("[data-preserve-key=repo-connection-options]");
    if (options) options.open = true;
  }, true);

  function updateToken(form) {
    const field = form?.querySelector("[data-repo-token]");
    if (!field) return;
    field.hidden = form.elements.auth_method.value !== "https_token";
    form.elements.token.disabled = field.hidden;
  }

  document.addEventListener("change", (event) => {
    if (event.target.name === "auth_method") updateToken(event.target.form);
  });
  document.addEventListener("reset", (event) => {
    if (event.target.id === "repoConnectionForm") setTimeout(() => updateToken(event.target), 0);
  });

  function openAudienceLink() {
    if (location.hash !== "#default-audiences") return;
    const heading = document.getElementById("default-audiences");
    const setup = heading?.closest("[data-repo-setup]");
    if (!setup) return;
    show(setup, "url");
    heading.closest("details").open = true;
    heading.scrollIntoView();
  }

  window.addEventListener("hashchange", openAudienceLink);
  function setupResults() {
    updateToken(document.getElementById("repoConnectionForm"));
    openAudienceLink();
  }

  document.addEventListener("repository:refreshed", setupResults);
  setupResults();
})();
