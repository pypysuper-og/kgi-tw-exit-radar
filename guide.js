(() => {
  'use strict';
  const one = selector => document.querySelector(selector);
  const all = selector => [...document.querySelectorAll(selector)];
  const themes = all('input[name="theme"]');
  const gold = one('#caishen');
  const pages = all('main > section');
  const tabs = all('nav a, .practice-steps a').map(tab => [tab, tab.hash.slice(1)]);
  const links = all('main a[href^="#"]').map(link => [link, link.hash.slice(1)]);
  const recovery = one('#recovery');
  const cases = all('.book-case');
  const choices = links.filter(([link]) => link.closest('.book-choices'));
  const options = one('.book-options');
  const resume = one('#resume-exit');
  const frames = all('[data-frame]');
  const modal = one('#viewer');
  const stage = one('.stage');
  const large = new Image();
  const overview = one('#overview');
  const small = new Image();
  const windowBox = overview.querySelector('span');
  const zoom = one('#zoom-photo');
  const file = location.protocol === 'file:';
  let current, route, album = [], index = 0;

  // A file can change its fragment even in browsers that restrict file URL queries.
  function address(id) {
    if (file) {
      const suffix = gold.checked ? '-caishen' : (location.search ? '-default' : '');
      return '#' + id + suffix;
    }
    const url = new URL(location.href);
    if (gold.checked) url.searchParams.set('theme', 'caishen');
    else url.searchParams.delete('theme');
    url.hash = id;
    return url.pathname + url.search + url.hash;
  }
  function updateTheme() {
    one('meta[name="theme-color"]').content = gold.checked ? '#782316' : '#0b284d';
    links.forEach(([link, id]) => link.setAttribute('href', address(id)));
    if (modal.open) showImage(index, true);
  }
  function changeTheme() {
    history.replaceState(null, '', address(route));
    updateTheme();
  }
  function select(id) {
    // FAQ links can target one decision inside the live-mode guide.
    const selected = cases.find(panel => panel.id === id);
    current = (selected || id === resume.id) ? recovery : pages.find(page => page.id === id) || pages[0];
    route = current === recovery ? id : current.id;
    // A reload must not replace the chosen scenario with the scroll offset of the theme switch.
    history.scrollRestoration = route !== current.id ? 'manual' : 'auto';
    pages.forEach(page => { page.hidden = page !== current; });
    const visible = selected || cases[0];
    cases.forEach(panel => { panel.hidden = panel !== visible; });
    resume.hidden = visible.id === 'manual-position';
    choices.forEach(([link, target]) => {
      if (visible.id === target) link.setAttribute('aria-current', 'location');
      else link.removeAttribute('aria-current');
    });
    tabs.forEach(([tab, target]) => {
      if (target === current.id || tab.dataset.also === current.id) tab.setAttribute('aria-current', 'page');
      else tab.removeAttribute('aria-current');
    });
    document.title = current.querySelector('h2').textContent + '｜日內出場雷達 feat. SuperPy 快速上手圖解';
    return selected ? options : id === resume.id ? resume : current;
  }
  function restore() {
    const hash = location.hash.slice(1);
    const caishen = hash.endsWith('-caishen') ||
      (!hash.endsWith('-default') && new URLSearchParams(location.search).get('theme') === 'caishen');
    (caishen ? gold : one('#default')).checked = true;
    if (modal.open) modal.close();
    const target = select(hash.replace(/-(caishen|default)$/, ''));
    updateTheme();
    if (target !== current) target.scrollIntoView({block: 'start'});
  }
  themes.forEach(input => input.addEventListener('change', changeTheme));
  links.forEach(([link, id]) => link.addEventListener('click', event => {
    if (event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (route !== id) history.pushState(null, '', address(id));
    const target = select(id);
    if (!link.closest('nav, .practice-steps, .book-choices')) target.focus({preventScroll: true});
    if (target === current) window.scrollTo(0, 0);
    else target.scrollIntoView({block: 'start'});
  }));
  window.addEventListener('popstate', restore);
  window.addEventListener('hashchange', restore);
  restore();

  function compare(name) {
    frames.forEach(button => {
      const active = button.dataset.frame === name;
      button.setAttribute('aria-pressed', String(active));
      one('.frames .' + button.dataset.frame).hidden = !active;
    });
  }
  frames.forEach(button => button.addEventListener('click', () => compare(button.dataset.frame)));
  compare('show');
  one('.timeline').hidden = false;

  // Without scripting every chapter and both moments of the demonstration stay readable.
  if (typeof modal.showModal !== 'function') return;
  large.id = 'large';
  large.alt = small.alt = '';
  const phone = matchMedia('(max-width: 690px) and (min-height: 660px)');
  function trackView() {
    if (overview.hidden) return;
    const { scrollLeft, scrollTop, scrollWidth, scrollHeight, clientWidth, clientHeight } = stage;
    if (!scrollWidth || !scrollHeight) return;
    Object.assign(windowBox.style, {
      left: 100 * scrollLeft / scrollWidth + '%',
      top: 100 * scrollTop / scrollHeight + '%',
      width: 100 * clientWidth / scrollWidth + '%',
      height: 100 * clientHeight / scrollHeight + '%'
    });
  }
  function updateOverview() {
    overview.hidden = !modal.open || !phone.matches || !stage.classList.contains('zoomed') ||
      !large.naturalWidth || large.naturalWidth / large.naturalHeight < 1.7 || stage.scrollWidth <= stage.clientWidth;
    if (overview.hidden) return;
    if (small.src !== large.src) {
      small.src = large.src;
      small.style.aspectRatio = large.naturalWidth + ' / ' + large.naturalHeight;
      overview.prepend(small);
    }
    trackView();
  }
  stage.addEventListener('scroll', trackView, {passive: true});
  large.addEventListener('load', updateOverview);
  window.addEventListener('resize', updateOverview);
  overview.addEventListener('click', event => {
    if (!event.detail) {
      setZoom(false);
      zoom.focus();
      return;
    }
    const box = overview.getBoundingClientRect();
    stage.scrollTo((event.clientX - box.left) / box.width * stage.scrollWidth - stage.clientWidth / 2,
                   (event.clientY - box.top) / box.height * stage.scrollHeight - stage.clientHeight / 2);
  });
  overview.addEventListener('keydown', event => {
    const delta = {ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1]}[event.key];
    if (!delta) return;
    event.preventDefault();
    stage.scrollBy(delta[0] * stage.clientWidth / 2, delta[1] * stage.clientHeight / 2);
  });
  function setZoom(active, width = 0) {
    zoom.setAttribute('aria-pressed', String(active));
    const label = active ? '看全圖' : '再放大';
    zoom.setAttribute('aria-label', label);
    zoom.title = label;
    stage.classList.toggle('zoomed', active);
    large.style.width = active ? (width || Math.max(large.naturalWidth, large.clientWidth * 1.6)) + 'px' : '';
    stage.scrollTo(0, 0);
    updateOverview();
  }
  function showImage(i, keepView = false) {
    if (i < 0 || i >= album.length) return;
    index = i;
    const image = album[i].querySelector(gold.checked ? '.festive' : '.plain');
    const preserve = keepView && stage.classList.contains('zoomed');
    const offset = [stage.scrollLeft, stage.scrollTop];
    const width = large.clientWidth;
    large.src = image.src;
    if (!large.isConnected) stage.append(large);
    one('#caption').textContent = image.alt;
    one('#count').textContent = (i + 1) + ' / ' + album.length;
    one('#prev-photo').disabled = i === 0;
    one('#next-photo').disabled = i === album.length - 1;
    if (preserve) {
      setZoom(true, width);
      stage.scrollTo(...offset);
    } else if (!keepView && stage.clientWidth < 690 && photoWidth(image) > stage.clientWidth * 1.25) {
      // Large desktop captures open at their original CSS size on a phone.
      setZoom(true, photoWidth(image));
      const focus = Number(album[i].dataset.focusX || 0);
      stage.scrollLeft = focus * stage.scrollWidth - stage.clientWidth / 2;
    } else {
      setZoom(false);
    }
  }
  // The book dialogs were captured at 1x. Earlier guide images use 2x.
  function photoWidth(image) {
    return (image.naturalWidth || Number(image.getAttribute('width'))) / (image.closest('.book-shot') ? 1 : 2);
  }
  all('.shot').forEach(figure => {
    const button = document.createElement('button');
    button.type = 'button';
    button.setAttribute('aria-haspopup', 'dialog');
    button.append(...figure.children);
    figure.append(button);
    button.addEventListener('click', () => {
      album = [...current.querySelectorAll('.shot')];
      // Only the recovery choices are mutually exclusive. The demo keeps both frames.
      if (current === recovery) album = album.filter(shot => !shot.closest('[hidden]'));
      modal.showModal();
      showImage(album.indexOf(figure));
    });
  });
  one('.key .enhanced').hidden = false;
  one('#toggle-skin').addEventListener('click', () => {
    (gold.checked ? one('#default') : gold).checked = true;
    changeTheme();
  });
  one('#prev-photo').addEventListener('click', () => showImage(index - 1));
  one('#next-photo').addEventListener('click', () => showImage(index + 1));
  one('#close-photo').addEventListener('click', () => modal.close());
  modal.addEventListener('click', event => {
    if (event.target === modal || event.target === stage) modal.close();
  });
  modal.addEventListener('keydown', event => {
    if (event.altKey || event.metaKey || event.ctrlKey || stage.classList.contains('zoomed')) return;
    if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
      event.preventDefault();
      showImage(index + (event.key === 'ArrowRight' ? 1 : -1));
    }
  });
  zoom.addEventListener('click', () => setZoom(!stage.classList.contains('zoomed')));
  large.addEventListener('click', event => {
    const bounds = large.getBoundingClientRect();
    const x = (event.clientX - bounds.left) / bounds.width;
    const y = (event.clientY - bounds.top) / bounds.height;
    const active = !stage.classList.contains('zoomed');
    setZoom(active);
    if (active) stage.scrollTo(large.width * x - stage.clientWidth / 2, large.height * y - stage.clientHeight / 2);
  });
})();
