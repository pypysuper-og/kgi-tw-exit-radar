'use strict';
(() => {
  const el = id => document.getElementById('review-' + id);
  const safe = value => String(value ?? '').replace(/[&<>"']/g, ch => (
    {'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[ch]
  ));
  const formatTime = new Intl.DateTimeFormat('zh-TW', {
    timeZone:'Asia/Taipei', year:'numeric', month:'2-digit', day:'2-digit',
    hour:'2-digit', minute:'2-digit', second:'2-digit', hourCycle:'h23'
  });
  const states = {
    CLOSED:'已了結', EXIT_WATCH:'等待停利／停損觸價', TP_PENDING:'停利限價已掛單',
    STOP_ROD_PENDING:'停損限價已掛單', IOC_PENDING:'限價 IOC 出場中',
    WAIT_EXIT_QUOTE:'等待有效行情', WAIT_MARKET_EXIT:'等待可用委託',
    MARKET_EXIT_PENDING:'市價 IOC 出場中', MARKET_ROD_PENDING:'市價 ROD 出場中',
    TIMED_ROD_PENDING:'限定時間最佳一檔待成交', TIMED_ROD_WAIT_DEPTH:'限定時間出場等待一檔',
    CLOSING_RECONCILE:'最後一盤交接待核對', CLOSING_ROD_PENDING:'最後一盤停板限價待成交',
    EXTREME_PENDING:'停板限價委託待成交', MANUAL_REVIEW:'人工接手',
    ENTRY_PENDING:'進場待確認', WAIT_ENTRY:'等待進場', CLOSE_REMAINDER:'收盤未平倉'
  };
  const purposes = {ENTRY:'進場', TP:'停利', STOP_ROD:'停損', IOC:'停損 IOC',
    MARKET_ROD:'保護出場', TIMED_ROD:'限定時間一檔出場', EXTREME:'停板限價出場'};
  const statusNames = {FILLED:'全數成交', CANCELLED:'已撤銷', REJECTED:'遭拒絕'};
  const step = 200;
  const emptyView = (run = null) => ({run, quotes:{}, units:[], gap:false, ledger:ReviewLedger.empty()});
  const scene = el('aquarium'), field = Aquarium.install(scene);
  const residents = new Map();
  const number = new Intl.NumberFormat('zh-TW', {maximumFractionDigits:2});
  const cash = value => value === null ? '—' : (value < 0 ? '−' : value > 0 ? '+' : '') + '$' + number.format(Math.abs(value));
  const write = (node, value) => { if (node.textContent !== value) node.textContent = value; };
  const disabled = (id, value) => { if (el(id).disabled !== value) el(id).disabled = value; };
  let index = -1, timer = null, loading = false, controller, generation = 0;
  let events = [], times = [], checkpoints = [], positionsByKind = new Map(), latest = emptyView();
  let positionMarks = [], positionSignature = '';
  let catalog = {today:'', books:[]};
  let shownUnits, shownQuotes, shownRun, selectedTicket, presented = [];
  const tabs = ['positions', 'working', 'ledger', 'reports'];
  let tab = 'positions', recordTab = 'orders', frameView = emptyView(), renderKey;

  function pause() {
    const playing = timer !== null;
    clearInterval(timer);
    timer = null;
    write(el('play'), '播放');
    el('dialog').classList.add('review-paused');
    if (playing) {
      for (const animation of scene.getAnimations({subtree:true})) {
        if (!(animation instanceof CSSAnimation) && !(animation instanceof CSSTransition)) animation.finish();
      }
    }
  }

  function clearScene() {
    for (const node of residents.values()) node.remove();
    residents.clear();
    Aquarium.schedule(scene);
  }

  function reset() {
    pause();
    index = -1;
    events = [];
    times = [];
    checkpoints = [];
    positionsByKind = new Map();
    positionMarks = [];
    positionSignature = '';
    latest = emptyView();
    frameView = emptyView();
    renderKey = undefined;
    shownUnits = shownQuotes = shownRun = selectedTicket = undefined;
    presented = [];
    clearScene();
    el('empty').hidden = false;
    el('detail').hidden = true;
    el('gap').hidden = true;
    write(el('empty').querySelector('h3'), '此時尚無已記錄部位');
    write(el('count'), '—');
    write(el('pnl'), '—');
    el('pnl').className = '';
    el('slider').value = 0;
    el('slider').max = 0;
    el('slider').disabled = true;
    el('at').textContent = '—';
    el('at').removeAttribute('datetime');
    el('event').textContent = '';
    el('quotes').textContent = '';
    el('units').innerHTML = '';
    updateControls();
    renderTab();
  }

  function readView(view, event) {
    if (event.run !== view.run) {
      view = emptyView(event.run);
      if (event.model) view.ledger = {...view.ledger, model:event.model, fees:event.fees || {}};
    }
    if (event.kind === 'quote') view.quotes = {...view.quotes, [event.symbol]:event};
    if (event.kind === 'positions') view.units = event.units;
    if (event.kind === 'gap') view.gap = true;
    view.ledger = ReviewLedger.apply(view.ledger, event);
    return view;
  }

  function append(event) {
    const next = events.length, lastTime = times.at(-1) ?? 0;
    events.push(event);
    times.push(Math.max(lastTime, Date.parse(event.received) || lastTime));
    if (event.run !== latest.run) positionSignature = '';
    latest = readView(latest, event);
    if (event.kind === 'positions') {
      const signature = event.units.filter(u => Number(u.opened) > Number(u.closed))
        .map(u => [u.ticket, u.opened, u.closed, u.cost_basis, u.state].join(':')).join('|');
      if (signature !== positionSignature) {
        positionMarks.push(next);
        positionSignature = signature;
      }
    }
    if (next % step === 0) checkpoints.push({...latest});
    if (!positionsByKind.has(event.kind)) positionsByKind.set(event.kind, []);
    positionsByKind.get(event.kind).push(next);
    if (event.kind === 'ack' || event.kind === 'terminal' || event.kind === 'callback') {
      if (!positionsByKind.has('report')) positionsByKind.set('report', []);
      positionsByKind.get('report').push(next);
    }
  }

  function upperBound(numbers, value) {
    let low = 0, high = numbers.length;
    while (low < high) {
      const mid = Math.floor((low + high) / 2);
      if (numbers[mid] <= value) low = mid + 1;
      else high = mid;
    }
    return low;
  }

  function destination(direction) {
    const filter = el('filter').value;
    if (filter === 'all') return index + direction;
    const hits = positionsByKind.get(filter) || [];
    return hits[upperBound(hits, index - (direction < 0 ? 1 : 0)) - (direction < 0 ? 1 : 0)];
  }

  function updateControls() {
    const previous = destination(-1), next = destination(1);
    disabled('prev', previous === undefined || previous < 0);
    disabled('next', next === undefined || next >= events.length);
    disabled('play', events.length < 2);
  }

  function position(u, quote) {
    const shares = Number(u.opened) - Number(u.closed);
    const basis = shares > 0 ? Number(u.cost_basis ?? Number(u.notional) * shares / u.opened) : Number(u.notional);
    const average = basis / (shares > 0 ? shares : Number(u.opened));
    const last = Number(quote?.last);
    const sign = u.side === 'LONG' ? 1 : -1;
    const priced = Number.isFinite(last) && last > 0 && Number.isFinite(average) && average > 0;
    const gain = priced ? sign * (last - average) * shares : null;
    const percent = priced ? sign * (last / average - 1) * 100 : null;
    return {...u, shares, average, quote, gain, percent, status:states[u.state] || u.state,
      label:u.symbol + ' ' + (u.side === 'LONG' ? '多' : '空')};
  }

  function showDetail() {
    const u = presented.find(item => item.ticket === selectedTicket);
    const detail = el('detail');
    detail.hidden = !u;
    if (!u) return;
    const price = u.quote ? number.format(Number(u.quote.last)) : '尚無行情';
    const parts = [u.status, '剩餘 ' + number.format(u.shares) + ' 股',
      '均價 ' + (Number.isFinite(u.average) ? u.average.toFixed(2) : '—'), '當時成交 ' + price,
      u.tp != null ? '停利 ' + u.tp : '', u.sl != null ? '停損 ' + u.sl : ''];
    write(detail.querySelector('strong'), u.label);
    write(detail.querySelector('span'), parts.filter(Boolean).join(' · '));
  }

  function setView(view) {
    el('aquarium').hidden = view !== 'bubbles';
    el('table').hidden = view !== 'table';
    for (const name of ['bubbles', 'table']) {
      el('view-' + name).setAttribute('aria-pressed', String(view === name));
      el('view-' + name).classList.toggle('selected', view === name);
    }
    if (view === 'bubbles') Aquarium.schedule(scene);
  }

  const orderFilters = OrderLedger.filters(el('order-filters'), () => {
    renderKey = undefined;
    renderTab();
  });
  function selectOrders(orders) {
    return orderFilters.select({rows:OrderLedger.recorded(orders), replay:true,
      scope:JSON.stringify([generation,frameView.run])});
  }
  function renderTab() {
    const book = frameView.ledger;
    const key = [tab, book, frameView.units, recordTab, el('report-kind').value, el('report-symbol').value];
    if (renderKey && key.every((value, index) => value === renderKey[index])) return;
    renderKey = key;
    if (tab === 'working') ReviewLedger.drawWorking(book);
    if (tab === 'ledger') ReviewLedger.drawLedger(book, frameView.units, recordTab, selectOrders);
    if (tab === 'reports') ReviewLedger.drawReports(book);
  }

  function setTab(next, focus = false) {
    tab = next;
    for (const name of tabs) {
      const selected = name === tab, button = el('tab-' + name);
      button.setAttribute('aria-selected', String(selected));
      button.classList.toggle('selected', selected);
      button.tabIndex = selected ? 0 : -1;
      el('panel-' + name).hidden = !selected;
    }
    if (focus) el('tab-' + tab).focus();
    if (tab === 'positions') Aquarium.schedule(scene);
    renderTab();
  }

  function renderScene(view, animate) {
    if (view.run !== shownRun) {
      clearScene();
      selectedTicket = undefined;
      shownRun = view.run;
    }
    presented = view.units.map(u => position(u, view.quotes[u.symbol]));
    const active = presented.filter(u => u.shares > 0);
    const byTicket = new Map(presented.map(u => [u.ticket, u]));
    for (const [ticket, node] of residents) {
      const u = byTicket.get(ticket);
      if (u?.shares > 0) continue;
      if (animate && u?.state === 'CLOSED' && Number(u.closed) > 0) {
        if (!node.dataset.departing) {
          write(node.querySelector('.bubble-status'), '出場成交');
          Aquarium.depart(node, () => {
            if (residents.get(ticket) !== node) return;
            node.remove();
            residents.delete(ticket);
            Aquarium.schedule(scene);
          });
        }
      } else {
        node.remove();
        residents.delete(ticket);
      }
    }
    for (const u of active) {
      let node = residents.get(u.ticket);
      if (node?.dataset.departing) {
        node.remove();
        node = null;
      }
      if (!node) {
        node = Aquarium.createBubble(u.ticket, () => {
          selectedTicket = u.ticket;
          showDetail();
        });
        field.append(node);
        residents.set(u.ticket, node);
        if (animate) Aquarium.arrive(node);
      }
      const exiting = ['STOP_ROD_PENDING', 'IOC_PENDING', 'MARKET_EXIT_PENDING', 'MARKET_ROD_PENDING', 'EXTREME_PENDING'].includes(u.state);
      node.className = 'bubble ' + (u.gain > 0 ? 'gain' : u.gain < 0 ? 'loss' : '')
        + (exiting ? ' exiting' : '') + (u.state === 'MANUAL_REVIEW' ? ' attention' : '');
      node.style.setProperty('--diameter', Math.round(Math.max(162, Math.min(224, 176 + (u.percent ?? 0) * 16))) + 'px');
      Aquarium.updatePrice(node, u.quote?.last, {at:u.quote?.at, label:'當時成交', animate});
      write(node.querySelector('strong'), u.label);
      write(node.querySelector('.bubble-name'), number.format(u.shares) + ' 股');
      write(node.querySelector('.bubble-pnl-value'), cash(u.gain));
      write(node.querySelector('.bubble-pct'), u.percent === null ? '等待歷史行情' : number.format(u.percent) + '% 價差');
      write(node.querySelector('.bubble-status'), u.status || '狀態未記錄');
      node.setAttribute('aria-label', u.label + ' ' + number.format(u.shares) + ' 股 · ' + (u.status || '狀態未記錄') + ' · 查看歷史部位');
    }
    Aquarium.schedule(scene);
    el('gap').hidden = !view.gap;
    el('empty').hidden = active.length > 0;
    write(el('empty').querySelector('h3'), presented.length && !view.gap ? '此時沒有持有部位' : '此時尚無已記錄部位');
    write(el('count'), presented.length ? String(active.length) : '—');
    const gain = presented.length && active.every(u => u.gain !== null)
      ? active.reduce((total, u) => total + u.gain, 0) : null;
    write(el('pnl'), cash(gain));
    el('pnl').className = gain > 0 ? 'positive' : gain < 0 ? 'negative' : '';
    showDetail();
  }

  function eventText(event) {
    const kind = event.kind;
    if (kind === 'segment') {
      const status = {closed:'已結束', writing:'寫入中', unfinished:'缺少結束標記'}[event.status];
      return '紀錄第 ' + event.number + ' 段 · ' + status;
    }
    if (kind === 'gap') return '偵測到紀錄缺口，這段的行情或部位變化可能不完整。';
    if (kind === 'quote') return event.symbol + ' · 成交行情 ' + event.last;
    if (kind === 'positions') return '更新已確認部位';
    if (kind === 'working_review') return '保存全帳戶在途委託快照';
    if (kind === 'report_review') return '保存券商查詢快照';
    if (kind === 'callback') return [event.source, event.task, event.status, event.symbol,
      event.order_id].filter(Boolean).join(' · ');
    const labels = {trigger:'出場觸價', send:'送單', cancel:'撤單', ack:'取得委託單號',
      fill:'成交', terminal:'委託終態', alert:'狀態提醒', withdraw:'本機撤回',
      reprice:'改價要求', control_result:'改撤單結果'};
    const purpose = purposes[event.purpose] || event.purpose;
    const side = {LONG:'買進', SHORT:'賣出', B:'買進', S:'賣出'}[event.side];
    const price = event.price_type === 'MKT' ? '市價' : event.price != null ? '價格 ' + event.price : '';
    const shares = event.shares == null ? '' : event.shares + ' 股';
    const cumulative = event.cumulative_filled == null ? '' : '累計成交 ' + event.cumulative_filled + ' 股';
    const status = statusNames[event.status] || event.status;
    const order = event.order_id ? '原單 ' + event.order_id : event.order;
    return [event.source, labels[kind], event.symbol, purpose, side, price, shares, event.tif,
      status, cumulative, order, event.message].filter(Boolean).join(' · ');
  }

  function show(value, animate = false) {
    if (!events.length) return;
    index = Math.min(events.length - 1, Math.max(0, value));
    const event = events[index], captured = times[index], occurred = Date.parse(event.at);
    el('at').dateTime = new Date(captured).toISOString();
    write(el('at'), formatTime.format(captured));
    const eventTime = Number.isFinite(occurred) && Math.floor(occurred / 1000) !== Math.floor(captured / 1000)
      ? ' · 事件時間 ' + formatTime.format(occurred) : '';
    write(el('event'), eventText(event) + eventTime);
    el('slider').value = index;
    const checkpoint = Math.floor(index / step);
    let view = {...checkpoints[checkpoint]};
    for (let i = checkpoint * step + 1; i <= index; i++) view = readView(view, events[i]);
    if (event.kind === 'fill' || event.kind === 'terminal') {
      const snapshots = positionsByKind.get('positions') || [];
      const after = events[snapshots[upperBound(snapshots, index)]];
      if (after?.run === event.run && after.at === (event.state_at || event.at)) {
        view.units = after.units; // The recorder writes the result of the same input just after that input.
      }
    }
    frameView = view;
    renderTab();
    if (shownQuotes !== view.quotes) {
      shownQuotes = view.quotes;
      el('quotes').textContent = Object.values(view.quotes).map(quote => quote.symbol + ' 成交 ' + quote.last).join('　');
    }
    renderScene(view, animate);
    if (shownUnits !== view.units) {
      shownUnits = view.units;
      el('units').innerHTML = presented.map(u => {
        const cells = [u.label, Number.isFinite(u.average) ? u.average.toFixed(2) : '—',
          u.opened + ' / ' + u.closed, u.shares, u.status];
        return '<tr>' + cells.map(cell => '<td>' + safe(cell) + '</td>').join('') + '</tr>';
      }).join('') || '<tr><td colspan="5">此時尚無已記錄部位。</td></tr>';
    }
    updateControls();
    if (index === events.length - 1 && !loading) pause();
  }

  function loadOptions(day, book) {
    const days = [...new Set([catalog.today, ...catalog.books.flatMap(item => item.days)])].sort().reverse();
    el('day').replaceChildren(...days.map(item => new Option(item === catalog.today ? '今天 · ' + item : item, item)));
    el('day').value = days.includes(day) ? day : catalog.today;
    const books = catalog.books.filter(item => item.days.includes(el('day').value));
    el('book').replaceChildren(...books.map(item => new Option(item.label, item.id)));
    if (!books.length) el('book').add(new Option('當天沒有本機紀錄', ''));
    el('book').disabled = !books.length;
    if (books.some(item => item.id === book)) el('book').value = book;
  }

  function beginLoad() {
    controller?.abort();
    controller = new AbortController();
    loading = true;
    reset();
    return ++generation;
  }

  async function* lines(body) {
    const reader = body.pipeThrough(new TextDecoderStream()).getReader();
    let partial = '';
    try {
      while (true) {
        const {value, done} = await reader.read();
        if (done) break;
        const data = (partial + value).split('\n');
        partial = data.pop();
        yield* data;
      }
      if (partial.trim()) yield partial;
    } finally { reader.releaseLock(); }
  }

  async function loadLocal({refresh = false, reopen = false} = {}) {
    const day = reopen ? '' : el('day').value, book = reopen ? '' : el('book').value;
    const resumeAt = refresh && index >= 0 ? times[index] : null;
    const followEnd = resumeAt !== null && index === events.length - 1;
    const current = beginLoad(), signal = controller.signal;
    let complete = false, count = 0, segments = 0, gaps = 0, writing = false, unfinished = false;
    el('file').value = '';
    el('summary').textContent = '正在讀取本機紀錄…';
    try {
      if (refresh || reopen) {
        const data = await request('/api/review/catalog');
        if (current !== generation) return;
        catalog = data;
      }
      loadOptions(day, book);
      const selected = catalog.books.find(item => item.id === el('book').value);
      if (!selected) {
        el('summary').textContent = '這天沒有可回看的本機紀錄。';
        return;
      }
      const query = new URLSearchParams({book:selected.id, day:el('day').value});
      const response = await fetch('/api/review/events?' + query, {
        signal, cache:'no-store', headers:{'X-App-Token':token, 'X-App-Instance':instance}
      });
      if (!response.ok) throw Error((await response.json()).detail);
      for await (const line of lines(response.body)) {
        if (current !== generation) return;
        const event = JSON.parse(line);
        if (event.kind === 'end') { complete = true; break; }
        if (event.kind === 'progress') continue;
        if (event.kind === 'segment') {
          segments++;
          writing ||= event.status === 'writing';
          unfinished ||= event.status === 'unfinished';
        } else if (event.kind === 'gap') gaps++;
        else count++;
        append(event);
        el('slider').max = events.length - 1;
        el('slider').disabled = false;
        if (index < 0) show(0);
        else updateControls();
      }
      if (current !== generation) return;
      if (resumeAt !== null) show(followEnd ? events.length - 1 : upperBound(times, resumeAt) - 1);
      else if (index >= 0) show(index);
      el('summary').textContent = selected.label + ' · ' + segments + ' 段 · ' + count + ' 筆可回看事件'
        + (writing ? ' · 寫入中，已載入當下落盤的紀錄' : '')
        + (unfinished ? ' · 部分片段缺少結束標記' : '')
        + (gaps ? ' · ' + gaps + ' 段有紀錄缺口' : '')
        + (!complete ? ' · 讀取中斷，請按「更新紀錄」' : '');
    } catch (error) {
      if (signal.aborted || current !== generation) return;
      el('summary').textContent = '無法載入本機紀錄 · ' + error.message;
    } finally {
      if (current === generation) {
        loading = false;
        if (index === events.length - 1) pause();
      }
    }
  }

  function importEvent(row, context) {
    const p = row.payload, base = {at:p.at || row.received_at, received:row.received_at, run:row.session,
      model:context.execution_model, fees:context.config};
    if (row.topic === 'accepted_trade') return {...base, kind:'quote', symbol:p.symbol, last:p.last};
    if (row.topic === 'position_review') {
      return {...base, kind:'positions', units:Object.entries(p.units).map(([ticket, unit]) => ({...unit, ticket}))};
    }
    if (['working_review', 'report_review', 'activity', 'control_result'].includes(row.topic)) return {...p, ...base, kind:row.topic};
    if (row.topic === 'broker_order_event' && p.report) {
      return {...p.report, ...base, kind:'callback', source:'券商事件通知'};
    }
    if (row.topic === 'command') {
      const kind = {CREATE:'send', CANCEL:'cancel', ALERT:'alert'}[p.kind];
      return kind ? {...p, ...base, kind, order:kind === 'send' ? p.id : p.order, ticket:p.unit, source:'程式紀錄'} : null;
    }
    if (row.topic !== 'input') return null;
    const source = context.execution_model === 'broker' ? '券商回報' : '本機撮合';
    if (p.type === 'EXTERNAL_FILL' && p.fill) {
      return {...p.fill, ...base, kind:'fill', source, order_id:p.fill.broker_id};
    }
    if (p.type === 'ORDER_CONTROL_REQUEST' && p.request) {
      return {...p.request, ...base, kind:p.request.action, order:p.request.logical_order,
        order_id:p.request.broker_id, control_id:p.control_id, source:'程式紀錄'};
    }
    const kind = {ACK:'ack', FILL:'fill', TERMINAL:'terminal', LOCAL_WITHDRAW:'withdraw',
      ORDER_CONTROL_RESULT:'control_result'}[p.type];
    return kind ? {...p, ...base, kind, source:kind === 'ack' && source === '券商回報' ? '券商介面' : source} : null;
  }

  el('open').onclick = () => {
    el('dialog').showModal();
    el('filter').value = 'all';
    setTab('positions');
    setView('bubbles');
    loadLocal({reopen:true});
  };
  el('dialog').addEventListener('close', () => {
    ++generation;
    controller?.abort();
    loading = false;
    reset();
  });
  el('refresh').onclick = () => loadLocal({refresh:true});
  el('day').onchange = () => loadLocal();
  el('book').onchange = () => loadLocal();
  el('filter').onchange = updateControls;
  el('view-bubbles').onclick = () => setView('bubbles');
  el('view-table').onclick = () => setView('table');
  const tabKeys = {ArrowRight:1, ArrowLeft:-1};
  tabs.forEach((name, index) => {
    const button = el('tab-' + name);
    button.onclick = () => setTab(name);
    button.onkeydown = event => {
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1
        : Object.hasOwn(tabKeys, event.key) ? (index + tabKeys[event.key] + tabs.length) % tabs.length : null;
      if (next === null) return;
      event.preventDefault();
      setTab(tabs[next], true);
    };
  });
  const recordTabs = el('panel-ledger').querySelectorAll('[data-review-record]');
  for (const button of recordTabs) {
    button.onclick = () => {
      recordTab = button.dataset.reviewRecord;
      for (const item of recordTabs) {
        const name = item.dataset.reviewRecord, selected = name === recordTab;
        item.classList.toggle('selected', selected);
        item.setAttribute('aria-pressed', String(selected));
        el('ledger-panel-' + name).hidden = !selected;
      }
      renderTab();
    };
  }
  el('report-kind').onchange = renderTab;
  el('report-symbol').oninput = renderTab;
  el('slider').oninput = e => { pause(); show(Number(e.target.value)); };
  el('prev').onclick = () => { pause(); show(destination(-1)); };
  el('next').onclick = () => { pause(); show(destination(1)); };
  el('speed').onchange = pause;
  el('play').onclick = () => {
    if (timer) { pause(); return; }
    if (events.length < 2) return;
    if (index === events.length - 1) show(0);
    const started = performance.now(), recorded = times[index], speed = Number(el('speed').value);
    write(el('play'), '暫停');
    el('dialog').classList.remove('review-paused');
    timer = setInterval(() => {
      const target = recorded + (performance.now() - started) * speed;
      const mark = positionMarks[upperBound(positionMarks, index)];
      const next = Math.min(upperBound(times, target) - 1, mark ?? Infinity);
      if (index !== next) show(next, true);
      else if (!loading && next === events.length - 1) pause();
    }, 100);
  };
  el('file').onchange = async () => {
    const file = el('file').files[0];
    if (!file) return;
    const current = beginLoad();
    el('summary').textContent = '正在讀取所選檔案…';
    try {
      if (file.size > 100_000_000) throw Error('外部檔案單次限 100 MB。');
      let session, lastTopic, context = {}, previous = 0, gap = false;
      for await (const line of lines(file.stream())) {
        if (current !== generation) return;
        if (!line.trim()) continue;
        const row = JSON.parse(line);
        if (!session) {
          if (row.topic !== 'session_start') throw Error('缺少紀錄起點。');
          session = row.session;
          context = row.payload;
        }
        if (row.schema !== 1 || row.session !== session) throw Error('格式或會話不一致。');
        gap ||= row.seq !== previous + 1 || !!row.dropped_before;
        previous = row.seq;
        lastTopic = row.topic;
        if (lastTopic === 'environment') context = {...context, ...row.payload};
        const event = importEvent(row, context);
        if (event) append(event);
      }
      if (current !== generation) return;
      if (!events.length) throw Error('找不到可回看的事件。');
      const model = context.execution_model === 'broker' ? '券商帳本'
        : context.execution_model === 'local_simplified' ? '本機模擬' : '執行方式未記錄';
      const environment = context.execution_model === 'broker'
        ? ({production:' · 正式環境', test:' · 測試環境'}[context.trade_environment] || ' · 環境未記錄') : '';
      el('summary').textContent = '匯入檔案 · ' + model + environment + ' · ' + events.length + ' 筆事件'
        + (context.source ? ' · 行情來源 ' + context.source : '')
        + (gap ? ' · 偵測到紀錄缺口' : '') + (lastTopic !== 'session_end' ? ' · 缺少結束標記' : '');
      el('slider').max = events.length - 1;
      el('slider').disabled = false;
      show(0);
    } catch (error) {
      if (current !== generation) return;
      reset();
      el('summary').textContent = '無法匯入 · ' + error.message;
    } finally {
      if (current === generation) loading = false;
    }
  };
})();
