'use strict';
window.ReviewLedger = (() => {
  const el = id => document.getElementById('review-' + id);
  const orderNames = {ENTRY:'進場', TP:'停利', STOP_ROD:'停損', IOC:'停損 IOC',
    MARKET_ROD:'保護出場', TIMED_ROD:'限定時間一檔出場', EXTREME:'停板限價出場'};
  const orderStatuses = {FILLED:'全數成交', CANCELLED:'已撤銷', REJECTED:'遭拒絕',
    NOT_SENT:'本機撤回', ENDED:'原單已了結，終態待核對', Submitted:'委託中', PendingSubmit:'送單待確認',
    PartFilled:'部分成交', PartFilled_Cancelled:'部分成交後撤銷'};
  const reportNames = {I:'新增', M:'改價', C:'減量', D:'撤單', F:'成交'};
  const actions = {cancel:'撤單', reprice:'改價'};
  const controlStatuses = {pending:'已記錄要求', submitted:'已送出，等待確認', confirmed:'已確認',
    not_sent:'未送出', unknown:'結果未明', ended_before_confirmation:'原單已了結，操作結果未確認'};
  const number = new Intl.NumberFormat('zh-TW', {maximumFractionDigits:2});
  const moment = new Intl.DateTimeFormat('zh-TW', {
    timeZone:'Asia/Taipei', hour:'2-digit', minute:'2-digit', second:'2-digit', hourCycle:'h23'
  });
  const safe = value => String(value ?? '—').replace(/[&<>"']/g, ch => (
    {'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[ch]
  ));
  const format = value => value !== '' && value != null && Number.isFinite(Number(value)) ? number.format(value) : '—';
  const time = value => Number.isFinite(Date.parse(value)) ? moment.format(Date.parse(value)) : value || '—';
  const side = value => ({LONG:'買', SHORT:'賣', B:'買', S:'賣', Buy:'買', Sell:'賣'})[value] || '—';
  const after = (rows, row, limit = 1000) => [...rows.slice(1 - limit), row];
  const empty = () => ({orders:{}, controls:{}, activity:[], callbacks:{orders:[], fills:[]},
    working:null, reports:null, fees:{}, model:null});
  const table = (body, data, columns, message) => {
    body.innerHTML = data.length
      ? data.map(row => '<tr>' + row.map(cell => '<td>' + safe(cell) + '</td>').join('') + '</tr>').join('')
      : '<tr><td colspan="' + columns + '" class="empty-cell">' + safe(message) + '</td></tr>';
  };

  function apply(book, event) {
    const {kind, order:id} = event;
    if (kind === 'segment') return {...book, model:event.model, fees:event.fees || {}};
    if (kind === 'working_review') return {...book, working:event};
    if (kind === 'report_review') return {...book, reports:event};
    if (kind === 'activity' || kind === 'alert') return {...book, activity:after(book.activity, event, 120)};
    if (kind === 'callback' || (event.source === '券商回報' && (kind === 'fill' || kind === 'terminal'))) {
      const tab = kind === 'fill' || (kind === 'callback' && /deal|fill|exec/i.test(event.task)) ? 'fills' : 'orders';
      book = {...book, callbacks:{...book.callbacks, [tab]:after(book.callbacks[tab], event)}};
    }

    if (event.control_id && (kind === 'reprice' || kind === 'cancel')) {
      book = {...book, controls:{...book.controls, [event.control_id]:{...event, status:'pending'}}};
      if (kind === 'cancel' && Object.hasOwn(book.orders, id)) {
        return {...book, orders:{...book.orders, [id]:{...book.orders[id], cancel_control:event.control_id}}};
      }
      return book;
    }
    if (kind === 'control_result') {
      const prior = Object.hasOwn(book.controls, event.control_id) ? book.controls[event.control_id] : null;
      if (!prior) return book;
      const control = {...prior, status:event.status, updated_at:event.at, message:event.message, monitoring_stopped:event.monitoring_stopped};
      book = {...book, controls:{...book.controls, [event.control_id]:control}};
      const row = Object.hasOwn(book.orders, prior.order) ? book.orders[prior.order] : null;
      if (!row) return book;
      if (prior.kind === 'reprice' && event.status === 'confirmed') {
        return {...book, orders:{...book.orders, [prior.order]:{...row, price:prior.price, price_type:'LMT'}}};
      }
      if (prior.kind === 'cancel' && row.cancel_control === event.control_id) {
        const terminal = (event.status === 'confirmed' ? 'CANCELLED'
          : event.status === 'ended_before_confirmation' ? 'ENDED' : undefined);
        const cancel_control = terminal || event.status === 'not_sent' ? null : row.cancel_control;
        return {...book, orders:{...book.orders, [prior.order]:{...row,
          terminal:row.terminal || terminal, cancel_control}}};
      }
      return book;
    }

    if (typeof id !== 'string' || !id) return book;
    if (kind === 'send') return {...book, orders:{...book.orders, [id]:{...event, filled:0, executions:{},
      exit_value:0, priced:true}}};
    if (!Object.hasOwn(book.orders, id)) return book;
    const row = book.orders[id];
    let change;
    if (kind === 'ack') change = {order_id:event.order_id};
    else if (kind === 'cancel') change = {order_id:event.order_id || row.order_id, cancel:true};
    else if (kind === 'withdraw') change = {terminal:'NOT_SENT'};
    else if (kind === 'terminal') change = {terminal:event.status, watermark:event.cumulative_filled};
    else if (kind === 'fill') {
      const seen = event.execution_id && Object.hasOwn(row.executions, event.execution_id);
      const qty = Number(event.shares), price = Number(event.price);
      if (seen || !Number.isInteger(qty) || qty <= 0) return book;
      const priced = row.priced && price > 0 && Number.isFinite(price);
      change = {filled:row.filled + qty, priced, exit_value:priced ? row.exit_value + qty * price : row.exit_value,
        executions:event.execution_id ? {...row.executions, [event.execution_id]:true} : row.executions};
    }
    return change ? {...book, orders:{...book.orders, [id]:{...row, ...change}}} : book;
  }

  function status(row) {
    if (row.filled > row.shares) return '成交量待核對';
    if (row.terminal && row.watermark != null && row.watermark !== row.filled) return '已知終態，等待成交明細';
    if (row.terminal) return orderStatuses[row.terminal] || row.terminal;
    if (row.filled >= row.shares) return '全數成交';
    if (row.cancel || row.cancel_control) return '撤單待確認';
    if (row.filled) return '部分成交';
    return row.order_id ? '已掛未成交' : '待取得單號';
  }

  function price(row) {
    return (row.price_type === 'MKT' ? '市價' : format(row.price)) + ' / ' + (row.tif || '—');
  }

  function drawWorking(book) {
    const snapshot = book.working;
    const orders = Object.values(book.orders);
    const known = new Map(orders.filter(row => row.order_id).map(row => [String(row.order_id) + '/' + row.symbol, row]));
    el('working-source').textContent = snapshot
      ? '已錄製全帳戶快照 · 讀取時間 ' + time(snapshot.at)
      : book.model === 'local_simplified' ? '依本機模擬帳本紀錄重建'
        : '依工作台委託紀錄重建 · 此時點缺少全帳戶在途快照';
    const rows = snapshot ? (snapshot.orders || []).map(row => {
      const own = known.get(String(row.broker_id) + '/' + row.symbol);
      const origin = {bubble_exit:'雷達・自動出場', bubble_entry:'雷達・手動進場', other:'其他平台', unverified:'來源待核對'}[row.origin]
          || (own && side(own.side) === side(row.side) ? '工作台' : '券商快照');
      return [(row.broker_id || '—') + ' · ' + origin, row.symbol + ' / ' + side(row.side),
        [row.quantity, row.filled, row.remaining].map(format).join(' / '), price(row),
        row.issue || orderStatuses[row.status] || row.status];
    }) : orders.filter(row => !row.terminal && row.filled < row.shares).map(row => [
      row.order_id || row.order, row.symbol + ' / ' + side(row.side),
      [row.shares, row.filled, row.shares - row.filled].map(format).join(' / '), price(row), status(row)
    ]);
    table(el('working-rows'), rows, 5, snapshot ? '快照沒有在途委託。' : '此時點沒有可重建的在途委託。');
    const controls = Object.values(book.controls).slice(-12).reverse();
    table(el('control-rows'), controls.map(row => [
      time(row.updated_at || row.at), row.symbol, row.order_id, row.manual_intervention ? '手動撤單' : actions[row.kind], (controlStatuses[row.status] || row.status) + (row.monitoring_stopped ? ' · 已停止自動出場' : '')
    ]), 5, '此時點沒有已錄製的改撤單操作。');
  }

  function closedRows(book, units) {
    const exits = new Map();
    for (const order of Object.values(book.orders)) {
      if (!order.ticket || order.purpose === 'ENTRY') continue;
      const sum = exits.get(order.ticket) || {qty:0, value:0, priced:true};
      sum.qty += order.filled;
      sum.value += order.exit_value;
      sum.priced &&= order.priced;
      exits.set(order.ticket, sum);
    }
    return units.filter(unit => unit.state === 'CLOSED' && unit.opened > 0).map(unit => {
      const exit = exits.get(unit.ticket) || {qty:0, value:0, priced:true};
      const qty = Number(unit.closed), allocated = Number(unit.closed_basis ?? unit.notional);
      const value = exit.value + Number(unit.external_exit_value || 0);
      const complete = exit.priced && qty > 0 && exit.qty + Number(unit.external_closed || 0) === qty && value > 0;
      const fees = [book.fees.fee, unit.sell_tax ?? book.fees.tax, book.fees.borrow].map(v => v == null ? NaN : Number(v));
      const [fee, tax, borrow] = fees, long = unit.side === 'LONG';
      const net = complete && fees.every(Number.isFinite) && Number.isFinite(allocated)
        ? (long ? 1 : -1) * (value - allocated) - (value + allocated) * fee
          - (long ? value : allocated) * tax - (long ? 0 : allocated * borrow)
        : null;
      return [unit.symbol + ' ' + (long ? '多' : '空'), format(qty), format(allocated / qty),
        complete ? format(value / qty) : '—', format(net), complete ? '已確認了結' : '已了結 · 成交明細不足'];
    });
  }

  function drawLedger(book, units, tab, selectOrders = rows => rows) {
    if (tab === 'orders') {
      const orders = Object.values(book.orders).reverse();
      const rows = selectOrders(orders).map(row => [
        row.symbol, row.order_id || row.order, row.paper_fill ? '指定價建倉' : row.exit_stage === 'CLOSING' ? '最後一盤' : orderNames[row.purpose] || row.purpose, side(row.side),
        format(row.shares) + ' / ' + format(row.filled), price(row), status(row)
      ]);
      table(el('ledger-orders'), rows, 7, orders.length ? '此時點沒有符合篩選條件的委託，請調整勾選或按「重設」。' : '此時點沒有已記錄的委託。');
    } else if (tab === 'closed') {
      table(el('ledger-closed'), closedRows(book, units), 6, '此時點沒有已記錄的了結部位。');
    } else {
      table(el('ledger-activity'), book.activity.slice().reverse().map(event => [
        time(event.at), event.symbol, event.message
      ]), 3, '此時點沒有已記錄的系統訊息。');
    }
  }

  function drawReports(book) {
    const type = el('report-kind').value;
    const filter = el('report-symbol').value.trim();
    const snapshot = book.reports;
    const raw = snapshot ? (snapshot[type] || []) : book.callbacks[type];
    const rows = raw.filter(row => !filter || String(row.symbol || '').includes(filter));
    const total = snapshot && snapshot[type === 'orders' ? 'order_count' : 'fill_count'];
    el('report-source').textContent = snapshot
      ? '已錄製券商查詢快照 · 讀取時間 ' + time(snapshot.at)
        + (total > raw.length ? ' · 已保存最近 ' + raw.length + ' / ' + total + ' 筆' : '')
      : '依已錄製的券商通知與確認結果顯示 · 此時點缺少查詢快照'
        + (raw.length >= 1000 ? ' · 顯示最近 1,000 筆' : '');
    el('report-count').textContent = rows.length + ' 筆';
    table(el('report-rows'), rows.slice().reverse().map(row => {
      const recorded = !snapshot && row.kind !== 'callback';
      const qty = snapshot ? [row.quantity, row.unit].filter(Boolean).join(' ')
        : recorded && row.shares != null ? row.shares + ' 股'
          : row.quantity !== '' && row.quantity != null ? row.quantity + '（原始單位）' : '—';
      return [snapshot ? [row.day, row.at].filter(Boolean).join(' ') : time(row.at),
        row.order_id || row.order, (row.symbol || '—') + ' / ' + side(row.side || row.action),
        format(row.price), qty, [row.condition || row.order_cond, row.tif].filter(Boolean).join(' / '),
        snapshot ? [reportNames[row.kind] || row.kind, row.code, row.message, row.sequence && '序號 ' + row.sequence].filter(Boolean).join(' · ')
          : [row.task || (row.kind === 'fill' ? '已確認成交' : '已確認委託終態'), orderStatuses[row.status] || row.status,
              row.seqno && '序號 ' + row.seqno].filter(Boolean).join(' · ')];
    }), 7, '此時點沒有符合條件的回報。');
  }

  return {empty, apply, drawWorking, drawLedger, drawReports};
})();
