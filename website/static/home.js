(() => {
  'use strict';
  const $ = (s) => document.querySelector(s),
    all = (s) => [...document.querySelectorAll(s)];
  const icon = (id) => '<svg class="icon" aria-hidden="true"><use href="#' + id + '"/></svg>';
  function fabric(node, n) {
    const ns = 'http://www.w3.org/2000/svg';
    const add = (parent, tag, attrs) => {
      const a = document.createElementNS(ns, tag);
      for (const k in attrs) a.setAttribute(k, attrs[k]);
      parent.append(a);
      return a;
    };
    const svg = add(node, 'svg', { viewBox: '0 0 1600 720', preserveAspectRatio: 'none' }),
      defs = add(svg, 'defs', {});
    for (let side = 0; side < 2; side++) {
      const color = side ? '#a493ff' : '#37ddc2',
        id = 'edge' + n + side;
      const g = add(defs, 'linearGradient', { id, x1: 0, x2: 1 });
      for (const [offset, strength] of [
        [0, 0.95],
        [0.34, 0.73],
        [0.7, 0.25],
        [1, 0],
      ])
        add(g, 'stop', { offset, 'stop-color': color, 'stop-opacity': strength });
      const group = add(svg, 'g', { transform: side ? 'translate(1600 0) scale(-1 1)' : '' });
      for (let i = 0; i < 38; i++) {
        const k = i / 37,
          a = side ? 0 : 1;
        let d =
          'M-10 ' +
          (138 + 250 * k + a * 90) +
          ' C 115 ' +
          (350 - 135 * k + a * 22) +
          ' 198 ' +
          (178 + 162 * k + a * 21) +
          ' 350 ' +
          (327 + 42 * k) +
          ' S 586 ' +
          (372 + k * 105) +
          ' 717 382';
        const path = add(group, 'path', {
          d,
          fill: 'none',
          stroke: 'url(#' + id + ')',
          'stroke-width': i % 9 === 1 ? 1.15 : 0.72,
          'stroke-opacity': 0.26 + 0.26 * Math.cos(i * 0.17),
          'vector-effect': 'non-scaling-stroke',
        });
        for (let j = 0; j < 3; j++) {
          const p = path.getPointAtLength(8 + ((71 * i + 97 * j) % 304));
          if ((i + j) % 3 === 1)
            add(group, 'circle', {
              cx: p.x,
              cy: p.y,
              r: i % 6 === 1 ? 2.45 : 1.55,
              fill: color,
              opacity: 0.8 - p.x / 460,
            });
        }
      }
    }
  }
  all('.fabric').forEach(fabric);
  const toggle = $('#nav-toggle');
  function closeNav() {
    $('#site-nav').classList.remove('open');
    toggle.setAttribute('aria-expanded', 'false');
  }
  all('nav a').forEach((a) => a.addEventListener('click', closeNav));
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && toggle.getAttribute('aria-expanded') === 'true') {
      closeNav();
      toggle.focus();
    }
  });

  function press(selector, button) {
    all(selector).forEach((b) => b.setAttribute('aria-pressed', String(b === button)));
  }
  const dialog = $('#viewer'),
    video = $('#walkthrough-video'),
    big = $('#big');
  const crop = $('#zoomBox');
  let focusPoint = [0.5, 0.5];
  function sizeImage(on) {
    crop.classList.toggle('enlarged', on);
    $('#zoom').textContent = on ? 'Fit' : 'Zoom';
    $('#zoom').setAttribute('aria-pressed', String(on));
    big.style.width =
      on && !$('#flip').hidden ? Math.min(2880, Math.max(1200, crop.clientWidth * 4.25)) + 'px' : '';
    if (!on) return;
    const src = big.src;
    big
      .decode()
      .then(() => {
        if (!crop.classList.contains('enlarged') || src !== big.src) return;
        crop.scrollLeft = big.offsetWidth * focusPoint[0] - crop.clientWidth / 2;
        crop.scrollTop = big.offsetHeight * focusPoint[1] - crop.clientHeight / 2;
      })
      .catch(() => {});
  }
  $('#zoom').onclick = big.onclick = () => sizeImage(!crop.classList.contains('enlarged'));
  function modal(title, url, review = false) {
    $('#modalHeading').textContent = title;
    $('#separate').href = url;

    $('#flip').hidden = !review;
    video.pause();
    big.hidden = false;
    if (!dialog.open) dialog.showModal();
    sizeImage(false);
  }
  function reportView(next, maintain) {
    const keep = maintain && crop.classList.contains('enlarged');

    focusPoint = next ? [0.86, 0.34] : [0.681, 0.51];
    const url = media + 'report-review-' + (next ? 'after' : 'before') + '.png';
    big.src = url;
    big.alt = next
      ? 'The rebuilt chart with Partner and Direct orders.'
      : 'The request attached to the North bar.';
    modal(next ? 'Revised report' : 'Review request', url, true);
    press('#flip button', all('#flip button')[Number(next)]);
    if (keep) sizeImage(true);
  }
  all('#flip button').forEach((b, i) => (b.onclick = () => reportView(!!i, true)));
  $('.shot').onclick = () => {
    const el = $('#featureImg');
    focusPoint = selectedPreview.point;
    big.src = el.currentSrc;
    big.alt = el.alt;
    modal(selectedPreview.label || $('.features [aria-pressed=true]').textContent, el.currentSrc);
  };
  $('#dismiss').onclick = () => dialog.close();
  dialog.onclose = () => video.pause();
  dialog.onclick = (e) => {
    if (e.target === dialog && e.clientX !== 0) {
      const box = dialog.getBoundingClientRect();
      if (e.clientX < box.left || e.clientX > box.right || e.clientY < box.top || e.clientY > box.bottom)
        dialog.close();
    }
  };
  const media = '/static/media/';
  const movie = media + 'report-walkthrough';
  const player = $('#cinema'),
    scenes = $('#scenes'),
    cover = $('#cover');
  const dashboard = video.poster;
  const frames = [
    'chat',
    'review',
    'publish',
    'analyses',
    'metrics',
    'annotations',
    'deliveries',
    'operations',
    'alerts',
  ].map((name) => media + 'home/chapter-' + name + '.jpg');
  const films = [
    {
      title: 'Product tour',
      duration: '2:01',
      url: movie + '.mp4',
      chapters: [
        [0, 'AI chat'],
        [18, 'Refine live'],
        [30, 'Publish'],
        [44, 'Analyses'],
        [57, 'Metrics'],
        [68, 'Annotations'],
        [75, 'Deliveries'],
        [86, 'Operations'],
        [100, 'AI alerts'],
      ],
    },
    {
      title: 'Portal tour',
      duration: '3:00',
      url: media + 'portal-tour.mp4',
      chapters: [
        [0, 'Library', 'overview'],
        [10, 'Sources', 'datasources'],
        [24, 'Reports', 'player-report'],
        [40, 'Metrics', 'metrics'],
        [52, 'Git', 'repository'],
        [66, 'Events', 'annotations'],
        [78, 'Experiments', 'experiments'],
        [90, 'Builds', 'operations'],
        [102, 'Sharing', 'sharing'],
        [114, 'Analytics', 'analytics'],
        [124, 'Live queries', 'live-queries'],
        [134, 'Alerts', 'alerts'],
        [148, 'Assistant', 'assistant'],
        [162, 'Store Health', 'store-health-dark'],
      ],
    },
  ];
  const portalFrame = (slug) =>
    media + 'tour/' + (slug === 'store-health-dark' ? '' : 'portal-') + slug + '.png';
  let tour = -1,
    active = -1;
  const captions = [
    [
      'Ask Trellum Chat a question about late deliveries.',
      'Select a chart and ask for a breakdown by channel.',
      'Publish a reviewed report to the portal.',
      'Save the evidence behind a finding.',
      'Trace a shared metric to the reports that use it.',
      'See releases and campaigns alongside the numbers.',
      'Schedule a report for delivery by email.',
      'Inspect a report build and its schedule.',
      'Describe a change you want to hear about.',
    ],
    [
      'Browse the reports available to your team.',
      'See a studio’s saved sources and the reports that use them.',
      'Explore revenue and retention in a report.',
      'Share metric definitions across reports.',
      'Connect a Git repository for publishing.',
      'See product events on the calendar.',
      'Inspect experiments and their results.',
      'Check scheduled builds and validation.',
      'Explore sharing settings for a report.',
      'See which reports people open.',
      'Review live query limits.',
      'Draft an alert for a drop in retention.',
      'Explore the optional assistant settings.',
      'Explore the Store Health retail report.',
    ],
  ];
  function setPoster() {
    video.poster = tour ? portalFrame('player-report') : dashboard;
  }
  function revealScene() {
    if (active < 0) return;
    const box = scenes.getBoundingClientRect(),
      r = scenes.children[active].getBoundingClientRect();
    if (r.right > box.right || r.left < box.left) scenes.scrollLeft += r.left - box.left - 9;
    if (r.bottom > box.bottom || r.top < box.top) scenes.scrollTop += r.top - box.top - 5;
  }
  function mark(t) {
    const list = films[tour].chapters;
    const index = list.findLastIndex(([sec]) => t >= sec - 0.02);
    if (index < 0 || index === active) return;
    active = index;
    [...scenes.children].forEach((b, i) => b.setAttribute('aria-current', String(i === index)));
    $('#position').textContent =
      String(index + 1).padStart(2, '0') + ' / ' + String(list.length).padStart(2, '0');
    $('#topic').textContent = captions[tour][index];
    revealScene();
  }
  // Keep ordinary screens on the smaller file. Fullscreen needs the highest resolution.
  function productSource() {
    const width = video.getBoundingClientRect().width * (window.devicePixelRatio || 1);
    const full = document.fullscreenElement === video || video.webkitDisplayingFullscreen;
    const suffix = full || width > 2100 ? '-2560' : width > 1720 ? '-1920' : width > 1360 ? '-1600' : '';
    return movie + suffix + '.mp4';
  }
  function adjustResolution() {
    if (tour !== 0) return;
    const src = productSource();
    if (src === video.getAttribute('src')) return;
    const time = video.currentTime;
    const resume = !video.paused;
    video.src = src;
    if (time > 0) video.currentTime = time;
    if (resume)
      video.play().catch((e) => {
        if (e.name !== 'AbortError') failed();
      });
  }
  document.addEventListener('fullscreenchange', adjustResolution);
  video.addEventListener('webkitbeginfullscreen', adjustResolution);
  video.addEventListener('webkitendfullscreen', adjustResolution);
  window.addEventListener('resize', () => {
    if (!cover.hidden) adjustResolution();
  });

  function chooseTour(id) {
    if (tour === id) return;
    video.pause();
    video.controls = false;
    video.replaceChildren();
    tour = id;
    active = -1;
    const f = films[id];
    press('[data-tour]', $('[data-tour="' + id + '"]'));
    player.classList.toggle('portal', Boolean(id));
    $('#screen').classList.remove('started');
    $('.notice').hidden = true;
    cover.hidden = false;
    cover.setAttribute('aria-label', 'Play the ' + f.title.toLowerCase());
    $('#cover time').textContent = f.duration;
    $('#outside').href = f.url;
    video.setAttribute('aria-label', 'Trellum ' + f.title);
    setPoster();
    video.src = id ? f.url : productSource();
    if (id) {
      const cc = document.createElement('track');
      cc.kind = 'captions';
      cc.label = 'English';
      cc.srclang = 'en';
      cc.src = media + 'portal-tour.vtt';
      video.append(cc);
    }
    scenes.replaceChildren();
    f.chapters.forEach(([s, title, slug], index) => {
      const b = document.createElement('button'),
        stamp = Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
      b.className = 'scene';
      b.title = title + ' · ' + stamp;
      b.setAttribute('aria-label', b.title);
      b.innerHTML = '<img alt=""><b>' + title + '</b><time>' + stamp + '</time>';
      b.firstChild.src = slug ? portalFrame(slug) : frames[index];
      b.onclick = () => playAt(s);
      b.onkeydown = (e) => {
        const delta = { ArrowLeft: -1, ArrowUp: -1, ArrowDown: 1, ArrowRight: 1 }[e.key];
        if (!delta) return;
        e.preventDefault();
        scenes.children[(index + delta + f.chapters.length) % f.chapters.length].focus();
      };
      scenes.append(b);
    });
    $('#count').textContent = f.chapters.length + ' chapters';
    mark(0);
  }
  function failed() {
    const notice = $('.notice');
    notice.hidden = false;
    notice.innerHTML =
      'Playback is unavailable here. <a target="_blank" rel="noopener" href="' +
      films[tour].url +
      '">Open the video directly ↗</a>';
  }
  function playAt(sec) {
    video.currentTime = sec;
    mark(sec);
    video.play().catch((e) => {
      if (e.name !== 'AbortError') failed();
    });
  }
  video.onerror = failed;
  video.onplay = () => {
    const first = !cover.hidden;
    video.controls = true;
    cover.hidden = true;
    $('#screen').classList.add('started');
    $('.notice').hidden = true;
    const box = $('#screen').getBoundingClientRect();
    if (first && (box.bottom > innerHeight || box.top < 70))
      $('#screen').scrollIntoView({ block: 'start' });
  };
  video.ontimeupdate = video.onseeked = () => mark(video.currentTime);
  cover.onclick = () => playAt(0);
  function jump(direction) {
    const list = films[tour].chapters;
    playAt(list[(active + direction + list.length) % list.length][0]);
  }
  $('#back').onclick = () => jump(-1);
  $('#next').onclick = () => jump(1);
  all('[data-tour]').forEach((b) => (b.onclick = () => chooseTour(Number(b.dataset.tour))));
  all('[data-film]').forEach(
    (b) =>
      (b.onclick = () => {
        chooseTour(0);
        playAt(Number(b.dataset.film));
        player.scrollIntoView({ block: 'start' });
        video.focus({ preventScroll: true });
      }),
  );
  chooseTour(0);
  const docs = '/docs/latest/';
  const paths = [
    [
      $('#pathTitle').textContent,
      $('#recipe').textContent,
      $('#pathNote').textContent,
      $('#pathLink span').textContent,
      'workflow/working-with-ai-agents/',
    ],
    [
      'CI pipeline',
      '# Build portable assets\npython -m trellum.run reports/store-health --no-serve --portable\n\n# Check the output\npython -m trellum validate output/store-health',
      'Run in a prepared checkout with Trellum installed and the report sources available. Review the diff before publishing.',
      'Validate in CI',
      'workflow/validate-in-ci/',
    ],
    [
      'Portal Chat',
      'Which region had the most late deliveries in September? Show the counts by channel and include the query so I can check the calculation.',
      'Try this with an authorized fulfilment source. With authoring access and a connected repository, you can turn eligible results into a private draft.',
      'Configure Chat',
      'portal/ai-assistant/',
    ],
    [
      'generator.py',
      'from trellum.components import DataSource, FilterBar, LineChart\n\nctx.add_section("Delivery trends", [\n    DataSource("daily", daily),\n    FilterBar("daily", daily, filters=[\n        {"column": "region", "label": "Region"}\n    ]),\n    LineChart(daily, x="day", y="late",\n              title="Late orders", dataset_id="daily"),\n])',
      'Inside your generator, use a daily DataFrame with day, region and late columns. The filter and chart share the daily dataset.',
      'Explore components',
      'framework/capabilities/',
    ],
  ];
  // Stack each field in a single grid cell. The tallest option sets its height
  // at the current width, even when the visible recipe is shorter.
  const pathFields = [$('#pathTitle'), $('#recipe'), $('#pathNote')];
  paths.slice(1).forEach((path) => {
    pathFields.forEach((field, index) => {
      const item = field.firstElementChild.cloneNode(false);
      item.textContent = path[index];
      field.append(item);
    });
  });
  function recipe(el) {
    const index = Number(el.dataset.path);
    press('[data-path]', el);
    for (const field of pathFields) {
      [...field.children].forEach((item, i) => (item.inert = i !== index));
    }
    $('#pathLink span').textContent = paths[index][3];
    $('#pathLink').href = docs + paths[index][4];
  }
  all('[data-path]').forEach((b) => (b.onclick = () => recipe(b)));
  recipe($('[data-path]'));
  let timer;
  async function copyText(str) {
    let copied = false;
    try {
      await navigator.clipboard.writeText(str);
      copied = true;
    } catch {
      const focus = document.activeElement;
      const area = document.createElement('textarea');
      area.value = str;
      area.style.cssText = 'position:fixed;left:0;top:0;opacity:0';
      document.body.append(area);
      area.select();
      try {
        copied = document.execCommand('copy');
      } catch {
        copied = false;
      } finally {
        area.remove();
        focus?.focus({ preventScroll: true });
      }
    }
    clearTimeout(timer);
    $('#toast').textContent = copied ? 'Copied to clipboard' : 'Select the text to copy it manually';
    timer = setTimeout(() => ($('#toast').textContent = ''), 1900);
  }
  $('.install').onclick = () => copyText($('.install').dataset.copy);
  $('#copyRecipe').onclick = () => copyText($('#recipe pre:not([inert])').textContent);
  const readers = [
    [
      'Built-in connection',
      'from trellum import query\n\nsql = ("SELECT order_id, "\n       "region, channel "\n       "FROM orders")\norders = query("warehouse", sql)',
      'Start with the orders.',
      'Use a named database connection and keep credentials out of the report. The query returns a pandas DataFrame.',
    ],
    [
      'Built-in reader',
      'targets = ctx.read_source(\n    "delivery_targets",\n    sheet_name="Service levels"\n)',
      'Add the promised delivery times.',
      'Read a configured Excel workbook in your report generator. Match the service level for each region to the orders.',
    ],
    [
      'Python adapter',
      'import pandas as pd\n\nevents = pd.json_normalize(\n    carrier_response["deliveries"]\n)',
      'Bring in actual delivery times.',
      'Fetch events with your carrier’s API client. Turn its JSON response into rows and match them to orders by ID.',
    ],
    [
      'Custom reader',
      'import pandas as pd\n\nrows = parse_manifest(document)\nmanifest = pd.DataFrame(rows)',
      'Use the reader your data needs.',
      'For a custom file or document, write a parser such as parse_manifest. Extract rows first, then pass the resulting table to your report.',
    ],
  ];
  all('[data-source]').forEach((b, i) => {
    b.onclick = () => {
      press('[data-source]', b);
      const [kind, code, title, body] = readers[i];
      $('.sourcekind').textContent = kind;
      $('#reader').textContent = code;
      $('#readTitle').textContent = title;
      $('#readBody').textContent = body;
      all('.stream path').forEach((line, n) => line.classList.toggle('on', i === n || n === 4));
    };
    if (!i) b.click();
  });
  const reviewSteps = [
    [
      'Try the example',
      'This chart shows regions. Ask your agent for a breakdown by channel.',
      'Select North',
    ],
    [
      'Reviewer · North / 577',
      '“Split late deliveries by channel so I can compare Partner and Direct.”',
      'See the revision',
    ],
    [
      'Rebuilt report · North',
      'Partners handled 74% of the North’s late deliveries. That gives the team a place to investigate next.',
      'Start again',
    ],
  ];
  let step = 0;
  function reviewStep(n) {
    step = n;
    $('#investigation').dataset.step = n;
    const [speaker, message, cta] = reviewSteps[n];
    $('#speaker').textContent = speaker;
    $('#message').textContent = message;
    $('#advance').innerHTML = cta + icon('arrow');
    $('#measure').innerHTML = n === 2 ? '<i></i>Partner 74% <i></i>Direct 26%' : 'Late orders';
    if (
      n > 0 &&
      ($('#investigation').getBoundingClientRect().bottom > innerHeight ||
        $('#investigation').getBoundingClientRect().top < 70)
    )
      $('#investigation').scrollIntoView({ block: 'center' });
    $('#north').setAttribute(
      'aria-label',
      n === 2
        ? 'North, Partner 74 percent and Direct 26 percent. Restart example.'
        : n === 1
          ? 'Show a breakdown by channel'
          : 'Select North, 577 late deliveries',
    );
    $('#evidence span').textContent = n === 2 ? 'Revised capture' : 'Original capture';
  }
  $('#advance').onclick = $('#north').onclick = () => reviewStep((step + 1) % 3);
  reviewStep(0);
  $('#evidence').onclick = () => reportView(step === 2, false);
  // Frozen September 2026 counts in the Northwind demo analysis.
  const devices = [
    [99072, 53407, 8851, 3657, 1782],
    [44967, 25962, 5994, 3434, 2358],
  ];
  const fmt = (n) => n.toLocaleString('en-US');
  all('[data-device]').forEach((b, i) => {
    b.onclick = () => {
      press('[data-device]', b);
      const totals = devices[i],
        rate = ((100 * totals[4]) / totals[0]).toFixed(2) + '%';
      $('#rate').textContent = rate;
      $('#lost').textContent = fmt(totals[3] - totals[4]);
      $('#funnelRows').innerHTML = totals
        .map(
          (v, k) =>
            '<div><span>' +
            ['Sessions', 'Product views', 'Carts', 'Checkout starts', 'Purchases'][k] +
            '</span><div><i style="width:' +
            (100 * v) / totals[0] +
            '%"></i></div><b>' +
            fmt(v) +
            '</b></div>',
        )
        .join('');
      $('#math').textContent =
        fmt(totals[4]) +
        ' purchases ÷ ' +
        fmt(totals[0]) +
        ' sessions = ' +
        rate +
        '. Calculate the ratio on the filtered totals to give each session equal weight.';
    };
    if (!i) b.click();
  });
  $('#calc').onclick = () => {
    const open = $('#math').hidden;
    $('#math').hidden = !open;
    $('#calc').setAttribute('aria-expanded', String(open));
    $('#calc').innerHTML = (open ? 'Hide' : 'Show') + ' calculation' + icon('arrow');
  };
  const joinButton = $('#joinButton');
  joinButton.onclick = () => {
    const open = $('#joined').hidden;
    $('#joined').hidden = !open;
    joinButton.setAttribute('aria-expanded', String(open));
    $('#joinButton span').textContent = open ? 'Hide Python' : 'See the join';
  };
  const sourceView = $('#showCode');
  sourceView.onclick = () => {
    const on = $('#sourcePreview').hidden;
    $('#sourcePreview').hidden = !on;
    $('#funnelView').hidden = on;
    $('#funnel .switch').hidden = on;
    sourceView.setAttribute('aria-pressed', String(on));
    sourceView.innerHTML = icon(on ? 'metric' : 'terminal') + (on ? 'View chart' : 'View Python');
    $('#calc').hidden = on;
    $('#math').hidden = on || $('#calc').getAttribute('aria-expanded') !== 'true';
    $('#generatorLink').hidden = !on;
  };

  const examples = [
    {
      glyph: 'mail',
      label: 'Email & PDF delivery',
      headline: 'Monday’s report, straight to your inbox',
      guide: 'portal/email-delivery/',
      tour: 0,
      start: 75,
      views: [
        {
          label: 'Email',
          slug: 'delivery',
          facts: ['Cart abandonment', '71.6%', 'Purchases', '4.7k'],
          alt: 'Scheduled Cart Funnel email with a snapshot of sales and abandoned carts.',
          caption: 'Read the latest successful build right in the email. Here, 71.6% of carts were abandoned. Open the report to see where shoppers dropped out.',
          point: [0.32, 0.84],
        },
        {
          label: 'PDF attachment',
          slug: 'delivery-pdf',
          facts: ['Checkout starts', '8.0k', 'Purchases', '4.7k'],
          alt: 'Page two of the Cart Funnel PDF with a purchase funnel, channel trends and a device breakdown.',
          caption: 'Add a PDF to the schedule for readers who want a copy offline. Page two shows how many shoppers reached each step, from the first visit to purchase.',
          point: [0.44, 0.19],
        },
      ],
    },
    {
      glyph: 'terminal',
      label: 'Live queries',
      headline: 'Did the customer’s upgrade go through?',
      guide: 'portal/live-queries/',
      tour: 1,
      start: 124,
      views: [
        {
          label: 'Live query',
          panel: 'supportDemo',
          facts: ['Sample dashboard', 'Customer support', 'Account activity', 'Queried at 09:15'],
          caption: 'Try a sample ID. In the portal, each lookup asks your data source for that customer’s latest activity. This demo uses fictional accounts.',
        },
        {
          label: 'Generated report',
          panel: 'supportDemo',
          snapshot: true,
          facts: ['Sample dashboard', 'Customer support', 'Account activity', 'Saved at 09:00'],
          caption: 'At 09:00, Maya’s upgrade was still pending. This report saved her activity at build time, so it works offline. Switch to Live query and try 1042 to see what happened next.',
        },
      ],
    },
    {
      glyph: 'bell',
      label: 'AI alerts',
      slug: 'alerts',
      guide: 'portal/alerts/',
      headline: 'Know when a region crosses the limit',
      facts: ['Alert threshold', '10%', 'North', '13.7%'],
      alt: 'Example alert email with the North’s late delivery rate, supporting figures and a suggested follow-up.',
      caption: 'When a build crosses your threshold, an AI alert can email the figures and suggest what to check next. Here, the team can compare Partner and Direct orders.',
      point: [0.46, 0.49],
      tour: 0,
      start: 100,
    },
    {
      glyph: 'shield',
      label: 'Share links',
      guide: 'portal/share-links/',
      headline: 'Send a client one report without a portal login',
      tour: 1,
      start: 102,
      views: [
        {
          label: 'Your message',
          panel: 'shareMessage',
          facts: ['What you share', 'Cart Funnel only', 'Who can open it', 'Anyone with the link'],
          caption: 'Once an admin enables sharing, choose Options → Share on a report. Set an expiry, add a password if needed and paste the link into a message. Open the sample link to see Alex’s view.',
        },
        {
          label: 'Client view',
          slug: 'shared',
          mobile: media + 'home/shared-mobile.jpg',
          facts: ['What Alex can explore', 'Cart Funnel only', 'Portal account', 'Not required'],
          alt: 'Cart Funnel with device and channel filters, shown without the studio navigation.',
          caption: 'Alex can filter the latest report by device or channel. Other reports, studio settings and live queries stay private. Anyone with this link can open it until Friday at 5 PM.',
          point: [0.39, 0.4],
        },
        {
          label: 'After expiry',
          panel: 'shareExpired',
          facts: ['Friday at 5 PM', 'Link expired', 'What Alex sees', 'Access ended'],
          caption: 'The same URL now shows a notice instead of the report. You can also revoke a link early. To share the report again, send a new link.',
        },
      ],
    },
    {
      glyph: 'report',
      label: 'Report analytics',
      slug: 'analytics',
      guide: 'portal/report-analytics/',
      headline: 'See which reports people use',
      facts: ['Cart Funnel views', '184', 'Via share links', '26'],
      alt: 'Sample readership table led by Cart Funnel with 184 views. Holiday orders is marked unseen.',
      caption: 'Cart Funnel had 184 views in 30 days, including 26 through share links. Holiday orders had none. Check whether the right team knows it’s available.',
      point: [0.44, 0.48],
      tour: 1,
      start: 114,
    },
    {
      glyph: 'metric',
      label: 'Metrics',
      slug: 'metrics',
      guide: 'portal/metrics/',
      headline: 'See when late deliveries spiked',
      facts: ['Late delivery rate', '8.1%', 'Metric used in', '2 reports'],
      alt: 'Late delivery rate over time with September events marked on the trend.',
      caption: 'Two reports use the same definition of late delivery. Compare September’s spike with the events marked on the trend line.',
      point: [0.64, 0.73],
      tour: 0,
      start: 57,
    },
    {
      glyph: 'flask',
      label: 'Experiments',
      slug: 'experiments',
      image: portalFrame('experiments'),
      guide: 'portal/experiments/',
      headline: 'Spot overlapping experiments',
      facts: ['Running', '3 tests', 'Concluded', '1 test'],
      alt: 'Experiment dates and status for four Nova Play tests.',
      caption: 'Check which tests were running at the same time before attributing a change to one experiment. Open its report to inspect the results.',
      point: [0.55, 0.46],
      tour: 1,
      start: 78,
    },
    {
      glyph: 'time',
      label: 'Builds & schedules',
      slug: 'operations',
      guide: 'operations/logs-and-monitoring/',
      headline: 'Find the run that timed out',
      facts: ['Weekly Carrier SLA', 'Failed', 'Success rate', '75%'],
      alt: 'Build history showing a failed Weekly Carrier SLA run and upcoming schedules.',
      caption: 'The weekly carrier report missed its update. Open the failed run to check the logs and see when the next build is due.',
      point: [0.24, 0.47],
      tour: 0,
      start: 86,
    },
    {
      glyph: 'stack',
      label: 'Annotations',
      slug: 'annotations',
      guide: 'portal/annotations-calendar/',
      headline: 'Put a spike in context',
      facts: ['Campaigns', '2', 'Releases', '4'],
      alt: 'Bramble Goods calendar with campaigns and releases.',
      caption: 'Mark a release once in Git. Readers can see it on the calendar and on report charts when they investigate a change in the numbers.',
      point: [0.59, 0.48],
      tour: 0,
      start: 68,
    },
  ];

  // The static site illustrates the same lookup before and after the report was built.
  const savedUser = {
    name: 'Maya Chen', plan: 'Basic', state: 'Pending',
    events: [['08:59', 'Payment processing'], ['08:58', 'Requested Pro upgrade'], ['08:55', 'Signed in']],
  };
  const customers = new Map([
    ['1042', {
      name: 'Maya Chen', plan: 'Pro', state: 'Complete',
      events: [['09:04', 'Pro plan activated'], ['09:03', 'Payment received'], ['08:58', 'Requested Pro upgrade']],
    }],
    ['2086', {
      name: 'Leo Park', plan: 'Basic', state: 'Failed',
      events: [['09:11', 'Payment declined'], ['09:10', 'Requested Pro upgrade'], ['09:08', 'Signed in']],
    }],
    ['3190', {
      name: 'Sam Rivera', plan: 'Pro', state: 'Pending',
      events: [['09:14', 'Waiting for approval'], ['09:12', 'Requested Team upgrade'], ['09:10', 'Signed in']],
    }],
  ]);
  const userId = $('#supportId');
  let liveId = userId.value;
  function showCustomer() {
    const id = userId.value.trim();
    const customer = userId.disabled ? savedUser : customers.get(id);
    all('[data-user]').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.user === id)));
    $('#userDetails').hidden = !customer;
    $('#noUser').hidden = !!customer;
    if (!customer) {
      $('#noUser').textContent = id ? 'No matching user. Try a sample ID above.' : 'Enter a sample user ID.';
      return;
    }
    $('#customerName').textContent = customer.name;
    $('#customerPlan').textContent = customer.plan;
    $('#upgradeState').textContent = customer.state;
    $('#upgradeState').dataset.state = customer.state;
    $('#userEvents').replaceChildren(...customer.events.map(([time, event]) => {
      const row = document.createElement('li');
      const stamp = document.createElement('time');
      stamp.textContent = time;
      row.append(stamp, event);
      return row;
    }));
  }
  userId.oninput = () => {
    liveId = userId.value;
    showCustomer();
  };
  all('[data-user]').forEach((button) => {
    button.onclick = () => {
      userId.value = liveId = button.dataset.user;
      showCustomer();
    };
  });

  const variants = $('#featureVariants');
  const screenshot = $('#featureImg');
  let selectedPreview;
  function showPreview(view) {
    selectedPreview = view;
    all('.feature-demo').forEach((panel) => (panel.hidden = panel.id !== view.panel));
    $('.shot').hidden = !!view.panel;
    if (view.panel === 'supportDemo') {
      userId.disabled = !!view.snapshot;
      userId.value = view.snapshot ? '1042' : liveId;
      $('.sample-users').hidden = userId.disabled;
      $('#savedUser').hidden = !userId.disabled;
      showCustomer();
    } else if (!view.panel) {
      const mobile = $('.shot source');
      if (view.mobile) mobile.srcset = view.mobile;
      else mobile.removeAttribute('srcset');
      screenshot.src = view.image || media + 'home/' + view.slug + '.jpg';
      screenshot.alt = view.alt;
      $('.shot').dataset.view = view.slug;
      $('.shot').setAttribute('aria-label', 'Expand ' + view.alt);
    }
    all('#lens small, #lens b').forEach((el, i) => (el.textContent = view.facts[i]));
    $('#featureCaption').textContent = view.caption;
  }

  $('#openShare').onclick = () => {
    const clientView = variants.querySelector('[data-view="shared"]');
    clientView.click();
    clientView.focus({ preventScroll: true });
  };

  examples.forEach((feature, i) => {
    const { glyph, label, headline, guide, views, tour, start } = feature;
    const b = document.createElement('button');
    b.innerHTML = icon(glyph) + label + icon('arrow');
    b.onclick = () => {
      if (b.getAttribute('aria-pressed') === 'true') return;
      press('.features button', b);
      $('#featureFocus b').textContent = headline;
      $('#featureFocus .mono').textContent =
        String(i + 1).padStart(2, '0') + ' / ' + String(examples.length).padStart(2, '0');
      $('.feature-tools').hidden = !views;
      $('#samplePdf').hidden = views?.[0].slug !== 'delivery';
      variants.replaceChildren();
      views?.forEach((view, index) => {
        const option = document.createElement('button');
        option.textContent = view.label;
        if (view.slug) option.dataset.view = view.slug;
        option.setAttribute('aria-pressed', String(index === 0));
        option.onclick = () => {
          press('#featureVariants button', option);
          showPreview(view);
        };
        variants.append(option);
      });
      showPreview(views ? views[0] : feature);
      const timestamp = Math.floor(start / 60) + ':' + String(start % 60).padStart(2, '0');
      $('#featureClip span').textContent = 'Watch tour at ' + timestamp;
      $('#featureClip').onclick = () => {
        chooseTour(tour);
        playAt(start);
        player.scrollIntoView({ block: 'start' });
        video.focus({ preventScroll: true });
      };
      $('#featureLink').href = docs + guide;
    };
    $('.features').append(b);
    if (i === 0) b.click();
  });
})();
