(() => {
  'use strict';
  const one = selector => document.querySelector(selector);
  const all = selector => [...document.querySelectorAll(selector)];
  const toggle = one('.toggle');
  const nav = one('#navigation');
  const mobile = matchMedia('(max-width: 850px)');

  function setMenu(open) {
    nav.classList.toggle('is-open', open);
    toggle.setAttribute('aria-expanded', String(open));
    toggle.setAttribute('aria-label', open ? '收起導覽' : '開啟導覽');
  }
  toggle.hidden = false;
  document.documentElement.classList.add('enhanced');
  toggle.addEventListener('click', event => {
    const open = !nav.classList.contains('is-open');
    setMenu(open);
    if (open && event.detail === 0) one('#nav-sections a').focus();
  });
  mobile.addEventListener('change', () => setMenu(false));
  document.addEventListener('click', event => {
    if (!toggle.contains(event.target)) setMenu(false);
  });
  document.addEventListener('focusin', event => {
    if (!event.target.closest('.nav-inner')) setMenu(false);
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && nav.classList.contains('is-open')) {
      setMenu(false);
      toggle.focus();
    }
  });
  const sections = all('#navigation a[href^="#"]').map(link => [link, one(link.hash)]);
  function highlight() {
    const current = sections.filter(([,section]) => section.getBoundingClientRect().top <= innerHeight * 0.36).at(-1);
    for (const [link] of sections) {
      if (link === current?.[0]) link.setAttribute('aria-current','location');
      else link.removeAttribute('aria-current');
    }
  }
  document.addEventListener('scroll',highlight,{passive:true});
  highlight();

  // Illustrative quotes in tenths of a dollar. No account, data feed, or broker connection.
  const sim = one('.sim');
  const range = one('#price');
  const next = one('.next');
  const reset = one('#reset');
  const stages = ['watch','trigger','sent','filled'];
  const money = n => (n / 10).toFixed(2);
  const entry = 800, stop = 784, target = 816;
  let price = entry;
  function render(stage, moveFocus = false) {
    const watch = stage === 'watch', filled = stage === 'filled';
    const reason = price >= target ? '停利' : '停損';
    const change = (price - entry) / entry * 100;
    const value = money(price);
    const fill = money(price >= target ? target : stop);
    const copy = {
      watch: ['正在監控這筆多單', '拖曳上方滑桿，或選一個情境，觀察何時觸發出場。'],
      trigger: [reason + '條件觸發', '示意成交價來到 ' + value + ' 元，已達' + reason + '條件。這時還沒有成交回報，部位仍在。', '模擬送出委託'],
      sent: ['已送出模擬委託', '賣出一張的委託還在等待回報。未成交前，這筆部位仍在監控中。', '模擬收到成交回報'],
      filled: ['收到模擬成交回報', '假設一張全數以 ' + fill + ' 元成交，剩餘 0 股，這筆部位才結案。實際成交價和數量依券商回報而定。', '再試一次']
    }[stage];
    sim.dataset.stage = stage;
    sim.dataset.direction = change < 0 ? 'loss' : change > 0 ? 'gain' : 'even';
    sim.style.setProperty('--scale', (1 + change * .046).toFixed(3));
    range.value = String(price);
    range.setAttribute('aria-valuetext', value + ' 元');
    range.disabled = !watch;
    one('#quote').textContent = value;
    one('#return').textContent = (change > 0 ? '上漲 ' : change < 0 ? '下跌 ' : '持平 ') + Math.abs(change).toFixed(2) + '%';
    one('.closed').hidden = !filled;
    one('.purse').setAttribute('aria-hidden', String(filled));
    one('#closed-price').textContent = reason + ' · 模擬成交 ' + fill + ' 元';
    one('#state-title').textContent = copy[0];
    one('#explain').textContent = copy[1];
    one('#scenarios').hidden = !watch;
    next.hidden = watch;
    if (!watch) next.querySelector('span').textContent = copy[2];
    all('.steps li').forEach((el,index) => {
      const current = stages.indexOf(stage);
      el.classList.toggle('past',index < current);
      if (index === current) el.setAttribute('aria-current','step');
      else el.removeAttribute('aria-current');
    });
    if (moveFocus) (watch ? range : next).focus({preventScroll:true});
  }
  function quote(ticks) {
    if (sim.dataset.stage !== 'watch') return;
    price = ticks;
    const hit = price <= stop || price >= target;
    render(hit ? 'trigger' : 'watch',hit);
  }
  function restart() { price = entry; render('watch',true); }
  range.addEventListener('input', () => quote(Number(range.value)));
  for (const button of all('#scenarios button')) button.addEventListener('click', () => quote(Number(button.dataset.quote)));
  reset.addEventListener('click',restart);
  next.addEventListener('click', () => {
    if (sim.dataset.stage === 'filled') restart();
    else render(sim.dataset.stage === 'trigger' ? 'sent' : 'filled',true);
  });
  render('watch');
  reset.hidden = false;
  one('.play-controls').hidden = false;

  const video = one('#video');
  const play = one('.movie-play');
  const chapters = all('.chapters button');
  function updateChapter() {
    for (const [i, button] of chapters.entries()) {
      if (video.currentTime >= Number(button.dataset.time) && video.currentTime < Number(chapters[i+1]?.dataset.time ?? Infinity)) {
        button.setAttribute('aria-current','true');
      } else button.removeAttribute('aria-current');
    }
  }
  const start = async (t, focus) => {
    try {
      video.currentTime = t;
      await video.play();
      if (focus) video.focus({preventScroll:true});
    } catch {
      play.hidden = true;
      video.controls = true;
      video.focus({preventScroll:true});
    }
  };
  if (video.canPlayType('video/mp4')) {
    play.hidden = false;
    play.addEventListener('click',() => start(0,true));
    video.addEventListener('play',() => {play.hidden = true;});
    video.addEventListener('ended',() => {play.hidden = false;});
    video.addEventListener('timeupdate',updateChapter);
    chapters.forEach(button => button.addEventListener('click',() => {
      start(Number(button.dataset.time),false);
      if (mobile.matches && video.getBoundingClientRect().top < 68) video.scrollIntoView({block:'center'});
    }));
    updateChapter();
  } else for (const button of chapters) button.disabled = true;

  function openAnswer() {
    const answer = document.getElementById(location.hash.slice(1));
    if (!answer?.matches('.answers details')) return;
    answer.open = true;
    requestAnimationFrame(() => answer.scrollIntoView({block:'start'}));
  }
  addEventListener('hashchange',openAnswer);
  openAnswer();
})();
