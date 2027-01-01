(function () {
  'use strict';

  const catalogue = document.querySelector('[data-connector-catalogue]');
  const search = catalogue.querySelector('[data-connector-search]');
  const groups = Array.from(catalogue.querySelectorAll('[data-connector-group]'), (section) => ({
    section,
    tiles: Array.from(section.querySelectorAll('[data-connector]'), (link) => ({
      link,
      match: `${link.textContent} ${link.dataset.connector} ${link.dataset.connectorKeywords}`.toLowerCase(),
      url: new URL(link.href),
    })),
  }));
  const empty = catalogue.querySelector('[data-connector-no-results]');
  const custom = catalogue.querySelector('[data-custom-connector]');

  function updateSearch(url, query) {
    if (query) url.searchParams.set('q', query);
    else url.searchParams.delete('q');
    return url.href;
  }

  function filter(rememberSearch) {
    const query = search.value.trim();
    const tokens = query.toLowerCase().split(/\s+/);
    let found = false;
    for (const {section, tiles} of groups) {
      let groupHasMatches = false;
      for (const {link, match, url} of tiles) {
        link.hidden = !tokens.every((token) => match.includes(token));
        if (link.hidden) continue;
        groupHasMatches = true;
        link.href = updateSearch(url, query);
      }
      section.hidden = !groupHasMatches;
      found ||= groupHasMatches;
    }
    empty.hidden = found;
    custom.href = updateSearch(new URL(custom.href), query);
    if (rememberSearch) history.replaceState(history.state, '', updateSearch(new URL(location.href), query));
  }

  search.addEventListener('input', () => filter(true));
  window.addEventListener('pageshow', () => filter(false));
  filter(false);
})();
