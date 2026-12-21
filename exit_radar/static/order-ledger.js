/* A read-only list. Never feed display rows back into the order engine. */
'use strict';
const OrderLedger = (() => {
  const states = {
    working:'已掛未成交', partial:'部分成交', pending:'待確認',
    filled:'已成交', cancelled:'已撤單', failed:'拒單或未送出', signal:'模擬訊號'
  };
  const purposes = {entry:'進場', profit:'停利', stop:'停損／停板保護', time:'限時／尾盤', other:'其他'};
  const sources = {paper:'本機模擬單', direct:'指定價建倉', bubble:'雷達', other:'其他平台', unverified:'來源待核對', signal:'模擬出場'};
  const sideCode = s => ({LONG:'B', SHORT:'S', B:'B', S:'S'})[s];
  const nativeKey = o => o.broker_id && o.symbol && sideCode(o.side)
    ? JSON.stringify([String(o.broker_id), o.symbol, sideCode(o.side)]) : null;

  function category(o) {
    if (o.purpose === 'ENTRY') return 'entry';
    if (o.purpose === 'TP' || o.reason === 'TP') return 'profit';
    if (o.purpose === 'TIMED_ROD' || o.exit_stage === 'CLOSING' || o.reason === 'TIME') return 'time';
    if (o.reason === 'STOP' || o.reason === 'LIMIT_GUARD' || ['STOP_ROD','IOC','MARKET_ROD','EXTREME'].includes(o.purpose)) return 'stop';
    return 'other';
  }

  function statusGroup(o) {
    if (o.send_state === 'not_sent') return 'failed';
    if (o.issue) return 'pending';
    switch (o.status) {
      case 'SIGNAL': return 'signal';
      case 'WORKING': return 'working';
      case 'PARTIAL': return 'partial';
      case 'FILLED': return 'filled';
      case 'CANCELLED': return 'cancelled';
      case 'REJECTED': return 'failed';
      default: return 'pending';
    }
  }

  function activeView(state) {
    const b = state.broker, view = b?.working_view;
    const today = state.clock?.slice(0,10).replaceAll('-', '');
    const day = String(state.ledger_day || today || '').replaceAll('-', '');
    if (!view || !b.account_key || !b.environment || b.generation == null ||
        b.account_key !== view.account_key || b.environment !== view.environment ||
        b.generation !== view.generation || !/^\d{8}$/.test(day) || view.day !== day || (today && day !== today)) return null;
    return view.orders.filter(o => o.day === day);
  }

  function reported(row, entry) {
    const {origin, broker_id, symbol, side, price, price_type, tif, terminal, filled} = row;
    const qty = row.quantity_unconfirmed ? null : row.quantity;
    const source = origin === 'other' ? 'other' : 'unverified';
    const status = ({Cancelled:'CANCELLED',PartFilled_Cancelled:'CANCELLED',Failed:'REJECTED',Filled:'FILLED'})[row.status]
      || (qty && filled >= qty ? 'FILLED' : terminal ? 'WAIT_ACK' : filled ? 'PARTIAL' : 'WORKING');
    const issue = row.issue || (row.status === 'PendingSubmit' ? '券商尚未確認送出' :
      source === 'unverified' ? '委託來源待核對' :
      !qty || filled > qty || (status === 'FILLED' && filled !== qty) || (entry && entry.filled > filled)
        ? '委託與成交股數待核對' : '');
    return {broker_id, symbol, side, qty, filled, price, price_type, tif, terminal, source, status, issue,
            average_fill:issue ? null : row.average_fill,
      purpose:entry ? 'ENTRY' : '', label:entry ? '含進場成交' : '券商委託'};
  }

  // The engine allocates external fills to positions. Its synthetic ENTRY qty is
  // the allocated amount, not necessarily the original order size or execution total.
  function accountRows(orders, native) {
    const own = new Map(), entries = new Map(), rows = [];
    for (const o of orders) {
      const key = nativeKey(o);
      if (!o.external) {
        const row = {...o, source:'bubble'};
        rows.push(row);
        if (key) own.set(key, row);
      } else {
        const id = key || o.id, previous = entries.get(id);
        entries.set(id, {broker_id:o.broker_id, symbol:o.symbol, side:o.side, purpose:'ENTRY',
          status:'ALLOCATION', source:'other', label:'進場分配', filled:(previous?.filled || 0) + o.filled});
      }
    }
    for (const row of native) {
      const key = nativeKey(row), local = own.get(key);
      if (local) {
        // A cancel or reconciliation in progress must not look like a fresh order.
        if (row.origin === 'unverified' || row.issue && !local.cancel_pending ||
            row.logical_order !== local.id || row.filled !== local.filled || row.quantity !== local.qty) {
          local.issue = row.issue || '原單與成交待核對';
          local.average_fill = null;
        } else if (row.filled > 0) {
          // A current broker row supersedes the cached local price, including
          // when its executions disagree or the breakdown is incomplete.
          local.average_fill = row.average_fill || null;
          if (!local.average_fill) local.issue = row.issue || '成交明細待核對';
        }
      } else {
        rows.push(reported(row, entries.get(key)));
      }
      entries.delete(key);
    }
    return rows.concat([...entries.values()]);
  }

  function snapshot(state) {
    const b = state.broker || {}, mode = b.startup_mode;
    const account = mode === 'broker' || mode === 'hybrid', hybrid = mode === 'hybrid';
    const scope = JSON.stringify([mode, state.run_id, state.ledger_day, account && b.account_key]);
    const result = {scope, account, hybrid, rows:[], notice:''};
    if (account) {
      if (state.mode !== mode || b.status !== 'connected' || !b.account_key || !b.settings_book_ready) {
        return {...result, notice:'等待連線並核對目前帳號的帳本。'};
      }
      const native = activeView(state);
      if (!native) result.notice = '目前僅顯示帳本紀錄，券商原單待核對。';
      result.rows = accountRows(state.orders, native || []);
      if (hybrid) {
        const signals = state.simulation_exits || [];
        for (const s of signals) {
          result.rows.push({symbol:s.symbol, side:s.side === 'LONG' ? 'S' : 'B', status:'SIGNAL',
            reason:s.reason, label:s.label, source:'signal', signalQty:s.shares,
            price:s.reference_price, created_at:s.at});
        }
        if (state.simulation_exit_count > signals.length) result.notice += '模擬訊號僅列最近 ' + signals.length + ' 筆。';
      }
    } else if (mode === 'paper' && ['offline','paper'].includes(state.mode)) {
      result.rows = state.orders.map(o => ({...o, source:o.paper_fill ? 'direct' : 'paper'}));
    }
    if (!result.notice && !hybrid) {
      const waiting = (state.units || []).filter(u => u.state === 'TIMED_ROD_WAIT_DEPTH' && u.position > 0);
      if (waiting.length) result.notice = waiting.map(u => u.symbol).join('、')+
        ' 等待有效的最佳一檔。尚未取得報價前不掛新單，原有掛單保留。';
    }
    for (const o of result.rows) {
      if (o.status === 'PARTIAL' && o.qty > 0 && o.filled >= o.qty) {
        o.issue = '成交量已達委託量，等候原單最終回報';
      }
      o.group = statusGroup(o);
      o.category = category(o);
    }
    const priority = o => ['working','partial','pending'].includes(o.group) ? 0 : 1;
    result.rows.reverse().sort((a,b) => priority(a) - priority(b) || (b.created_at || '').localeCompare(a.created_at || ''));
    return result;
  }

  function recorded(rows) {
    return rows.map(o => {
      let status = o.terminal;
      if (o.filled > o.shares || (o.terminal && o.watermark != null && o.watermark !== o.filled)) status = 'WAIT_FILL_DETAILS';
      else if (status === 'NOT_SENT') status = 'REJECTED';
      else if (!status && o.shares > 0 && o.filled === o.shares) status = 'FILLED';
      else if (!status && (o.cancel || o.cancel_control)) status = 'CANCEL_PENDING';
      else if (!status) status = o.filled ? 'PARTIAL' : o.order_id ? 'WORKING' : 'WAIT_ACK';
      return {...o, broker_id:o.order_id, id:o.order, group:statusGroup({status}), category:category(o)};
    });
  }

  // Controls stay mounted across quote updates, including when their count drops to zero.
  function filters(host, onChange) {
    let scope, groups, fields, boxes, textInput;
    function reset() {
      for (const box of boxes) box.checked = true;
      if (textInput) textInput.value = '';
    }
    function changed() {
      onChange();
    }
    function setup(key, hybrid, account, replay) {
      if (key === scope) return;
      scope = key;
      groups = {
        group:Object.keys(states).filter(k => k !== 'signal' || hybrid),
        category:Object.keys(purposes),
        source:replay ? [] : account ? ['bubble','other','unverified',...(hybrid ? ['signal'] : [])] : ['paper','direct']
      };
      const checks = (group, labels) => groups[group].map(k =>
        '<label><input type="checkbox" data-group="'+group+'" value="'+k+'" checked><span>'+labels[k]+
        '</span>'+(group === 'group' ? '<small></small>' : '')+'</label>').join('');
      const extraId = host.id + '-more';
      host.innerHTML = '<div class="ledger-primary"><div class="ledger-states" role="group" aria-label="委託狀態">'+
        '<label><input type="checkbox" data-all checked aria-label="全部狀態">全部</label>'+checks('group',states)+
        '</div><div class="ledger-options"><button type="button" data-only title="只顯示已掛未成交和部分成交的委託">只看掛單</button>'+
        '<button type="button" data-more aria-expanded="false" aria-controls="'+extraId+'">'+(replay ? '篩選用途' : '更多篩選')+
        '<svg width="12" height="12" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="m2 4 4 4 4-4"/></svg></button>'+
        '<button type="button" data-reset hidden>重設</button><span class="ledger-result" role="status"></span></div></div>'+
        '<div class="ledger-extra" id="'+extraId+'" hidden>'+
        '<div role="group" aria-label="用途"><strong>用途</strong>'+checks('category',purposes)+'</div>'+
        (groups.source.length ? '<div role="group" aria-label="來源"><strong>來源</strong>'+checks('source',sources)+'</div>' : '')+
        '<input type="search" aria-label="搜尋代號或單號" placeholder="搜尋代號或單號" autocomplete="off"></div>';
      boxes = [...host.querySelectorAll('[data-group]')];
      fields = Object.fromEntries(Object.keys(groups).map(g => [g, boxes.filter(box => box.dataset.group === g)]));
      textInput = host.querySelector('input[type=search]');
      const all = host.querySelector('[data-all]'), more = host.querySelector('[data-more]');
      all.onchange = () => { for (const box of fields.group) box.checked = all.checked; changed(); };
      for (const box of boxes) box.onchange = changed;
      textInput.oninput = changed;
      host.querySelector('[data-only]').onclick = () => {
        for (const box of fields.group) box.checked = ['working','partial'].includes(box.value);
        changed();
      };
      host.querySelector('[data-reset]').onclick = () => { reset(); changed(); all.focus(); };
      more.onclick = () => {
        const extra = host.querySelector('.ledger-extra');
        extra.hidden = !extra.hidden;
        more.setAttribute('aria-expanded', String(!extra.hidden));
      };
    }
    function select(data) {
      setup(data.scope, data.hybrid, data.account, data.replay);
      const rows = data.rows;
      const chosen = key => fields[key].filter(b => b.checked).map(b => b.value);
      const all = host.querySelector('[data-all]'), statuses = chosen('group');
      all.checked = statuses.length === fields.group.length;
      all.indeterminate = !!statuses.length && !all.checked;
      const q = textInput.value.trim().toUpperCase();
      const source = chosen('source'), category = chosen('category');
      const narrowed = q.length > 0 || category.length < fields.category.length || source.length < fields.source.length;
      const filtered = rows.filter(o => category.includes(o.category) && (!fields.source.length || source.includes(o.source))
        && (!q || [o.symbol,o.broker_id,o.id].some(value => value && String(value).toUpperCase().includes(q))));
      for (const box of fields.group) {
        const count = String(filtered.filter(o => o.group === box.value).length), el = box.parentElement.querySelector('small');
        if (el.textContent !== count) el.textContent = count;
      }
      const visible = filtered.filter(o => statuses.includes(o.group));
      host.querySelector('[data-reset]').hidden = !narrowed && all.checked;
      host.querySelector('[data-more]').classList.toggle('is-filtered', narrowed);
      const el = host.querySelector('.ledger-result'), result = visible.length+' / '+rows.length+' 筆';
      if (el.textContent !== result) el.textContent = result;
      return visible;
    }
    return {select};
  }

  function mount({host, body, count, note, esc, fmt, purposeText, orderStatus, paperMode, afterFilter}) {
    let last, markup;
    const control = filters(host, () => {
      render(last);
      body.closest('.table-scroll').scrollTop = 0;
      afterFilter();
    });
    function text(o) {
      if (o.issue) {
        if (o.issue === '等待撤單確認') return '撤單待確認';
        if (o.issue === '券商尚未確認送出') return '送單待確認';
        if (o.status === 'WAIT_FILL_DETAILS') return orderStatus(o);
        return '待核對';
      }
      if (o.status === 'SIGNAL') return '模擬訊號';
      if (o.status === 'ALLOCATION') return '原單待核對';
      if (o.status === 'WORKING') return states.working;
      if (o.status === 'CANCELLED' && o.send_state !== 'not_sent') return o.filled ? '餘單已撤' : '已撤單';
      if (o.want_cancel && !o.terminal) return '待取得單號後撤單';
      return orderStatus(o);
    }
    function line(value) {
      return value ? '<small class="ledger-sub">'+esc(value)+'</small>' : '';
    }
    function draw(o) {
      const signal = o.group === 'signal', allocation = o.status === 'ALLOCATION';
      const pending = o.group === 'pending', working = ['working','partial'].includes(o.group);
      const qty = o.qty == null ? '—' : fmt(o.qty);
      const shares = signal ? '訊號 '+fmt(o.signalQty) : allocation ? '分配 '+fmt(o.filled) :
        qty+' / '+(o.filled == null ? '—' : fmt(o.filled));
      const remaining = working ? line('未成交 '+fmt(o.qty-o.filled)+' 股') : '';
      const price = signal ? (o.price ? '參考 '+fmt(o.price,2) : '—') :
        o.price_type === 'MKT' ? '市價' : Number(o.price)>0 ? fmt(o.price,2) : '—';
      const average = !o.issue && o.filled > 0 && Number(o.average_fill)>0 &&
        o.status !== 'WAIT_FILL_DETAILS' ? Number(o.average_fill).toLocaleString('zh-TW',
          {minimumFractionDigits:2, maximumFractionDigits:4}) : '—';
      const title = o.issue || o.rejection_message || o.not_sent_reason || '';
      const purpose = o.label || purposeText(o);
      const source = o.source === 'direct' ? '本機建倉' : sources[o.source];
      const origin = o.source === 'bubble' ? (o.purpose === 'ENTRY' ? 'bubble_entry' : 'bubble_exit') : o.source;
      const label = ['bubble','other','unverified'].includes(o.source) ?
        '<br><span class="order-origin '+origin+'">'+esc(source)+'</span>' : line(source);
      const id = String(o.broker_id || '');
      const local = paperMode() && o.source === 'paper' && !o.terminal;
      const action = local ? (working ? '<button data-cancel="'+esc(o.id)+'">撤餘單</button>' : '')+
        (o.status === 'PARTIAL' ? ' <button data-finish="'+esc(o.id)+'">補成交回報</button>' : '') : '';
      return '<tr data-state="'+o.group+'"><td><strong>'+esc(o.symbol || '—')+'</strong>'+
        line(o.created_at?.slice(11,19))+'</td><td class="ledger-purpose">'+esc(purpose)+label+line(({SHORT_SELLING:'融券賣出',MARGIN:'融資買進'})[o.sdk_condition])+'</td>'+
        '<td>'+({B:'買',S:'賣'}[sideCode(o.side)] || '—')+'</td><td class="ledger-shares">'+shares+remaining+'</td>'+
        '<td>'+esc(price)+(o.tif && !signal && !o.paper_fill ? ' <small>'+esc(o.tif)+'</small>' : '')+'</td>'+
        '<td class="ledger-average">'+esc(average)+'</td>'+
        '<td><span title="'+esc(title)+'" class="order-state '+(pending ? 'warning' : '')+'">'+esc(text(o))+'</span>'+
        (signal ? line('未送券商') : id ? '<small class="ledger-sub ledger-id" title="'+esc(id)+'">'+esc(id)+'</small>' : '')+
        (!id && o.sequence ? line('請求序號 '+o.sequence) : '')+
        '</td><td>'+action+'</td></tr>';
    }
    function render(data) {
      last = data;
      const selected = control.select(data), total = String(data.rows.length);
      if (count.textContent !== total) count.textContent = total;
      const hint = data.notice || (data.hybrid ? '券商原單唯讀。模擬訊號只記錄觸發，不會送單。' :
        data.account ? '券商原單與本程式委託合併顯示。撤單請至「在途委託」。' :
        '停利與停損觸發後才會掛單。尚未觸發的條件請看「部位監控」。');
      if (note.textContent !== hint) note.textContent = hint;
      const empty = data.rows.length ? '沒有符合篩選條件的紀錄，請調整勾選或按「重設」。' :
        data.notice || (data.hybrid ? '目前沒有委託或模擬訊號' : '目前沒有委託');
      const next = selected.length ? selected.map(draw).join('') : '<tr><td colspan="8" class="empty-cell">'+esc(empty)+'</td></tr>';
      if (next !== markup) {
        body.innerHTML = next;
        markup = next;
      }
    }
    // Price packets also refresh the desk. Preserve the current controls,
    // table selection and row focus unless the order data itself changed.
    let signature;
    return state => {
      const data = snapshot(state);
      const next = JSON.stringify([paperMode(),data]);
      if (next === signature) return;
      render(data);
      signature = next;
    };
  }

  return {snapshot, filters, recorded, statusGroup, category, mount};
})();
if (typeof module === 'object' && module.exports) module.exports = OrderLedger;
