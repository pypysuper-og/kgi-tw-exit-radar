"""Durable manual control intent; method return is not an exchange acknowledgement."""
from copy import deepcopy
from decimal import Decimal as D


def apply_control(state, event):
    s = deepcopy(state)
    controls = s.setdefault('order_controls', {})
    key = event['control_id']
    if event['type'] == 'ORDER_CONTROL_REQUEST':
        if key in controls:
            return s, []
        record = dict(event['request'], id=key, at=event['at'], status='pending')
        logical = record.get('logical_order')
        if logical:
            order = s['orders'][logical]
            unit = s['units'][order['unit']]
            record['entry_revision'] = unit['opened']
            if record.get('manual_intervention'):
                if (record['action'] != 'cancel' or record['ticket'] != order['unit']
                        or order.get('external') or order['cancel_pending'] or order['terminal']):
                    raise ValueError('原單已變更或待確認')
                record['previous_since'] = order['since']
                order.update(manual_cancel_id=key, cancel_pending=True, since=event['at'])
            elif record['action'] == 'cancel' and order['purpose'] != 'ENTRY':
                # Historical requests paired cancellation with an immediate handoff.
                record['previous_intent'], record['previous_state'] = unit['intent'], unit['state']
                record['previous_cancel_pending'] = order['cancel_pending']
                order['cancel_pending'] = True
                unit.update(intent='MANUAL', state='MANUAL_REVIEW', control_hold_id=key)
            elif record['action'] == 'reprice' and order['purpose'] == 'ENTRY':
                required = D(record['price']) * order['qty']
                extra = max(D(0), required - D(order.get('reserved', unit['reserved'])))
                if D(s['used']) + extra > D(s['config']['daily_limit']):
                    raise ValueError('改價超過每日累計開倉額度，沒有送出要求')
                unit['reserved'] = str(D(unit['reserved']) + extra)
                order['reserved'] = str(D(order.get('reserved', '0')) + extra)
                s['used'] = str(D(s['used']) + extra)
        controls[key] = record
    else:
        record = controls[key]
        record.update(status=event['status'], message=event.get('message', ''), updated_at=event['at'])
        if event['status'] == 'not_sent' and event.get('time_deferred'):
            record['time_deferred'] = True
        logical = record.get('logical_order')
        if logical and event['status'] == 'not_sent' and record.get('manual_intervention'):
            order = s['orders'][logical]
            if order.get('manual_cancel_id') == key:
                order.update(cancel_pending=False, since=record['previous_since'])
                order.pop('manual_cancel_id')
        if logical and event['status'] == 'not_sent' and 'previous_intent' in record:
            unit = s['units'][s['orders'][logical]['unit']]
            if unit.get('control_hold_id') == key:
                unit.update(intent=record['previous_intent'], state=record['previous_state'])
                s['orders'][logical]['cancel_pending'] = record['previous_cancel_pending']
                unit.pop('control_hold_id', None)
        if logical and event['status'] == 'confirmed' and record['action'] == 'reprice':
            order = s['orders'][logical]
            order['manual_price'] = record['price']
            if order['purpose'] == 'TP':
                unit = s['units'][order['unit']]
                if unit['opened'] == record.get('entry_revision', unit['opened']) and unit['exit'] == logical and not order['terminal'] and not order['cancel_pending']:
                    unit['manual_take_profit'] = record['price']
    return s, []


def finish_manual_cancel(state, order, at):
    """Called only after terminal quantity and all executions agree, including recovery."""
    key = order.pop('manual_cancel_id', None)
    if not key:
        return
    control = state['order_controls'][key]
    if order['terminal'] != 'CANCELLED':
        control.update(status='ended_before_confirmation', updated_at=at,
                       message='原單已了結，未執行停止監控')
        return
    unit = state['units'][order['unit']]
    # Exit fills can shrink the confirmed residual. An entry changes its scope,
    # even if an offsetting fill kept the net quantity unchanged.
    changed = (control['stop_monitoring'] and unit['opened'] > unit['closed']
               and unit['opened'] != control.get('entry_revision'))
    stop = (control['stop_monitoring'] and not changed and unit['opened'] > unit['closed']
            and unit['exit'] in (None, control['logical_order']))
    message = '撤單已確認' + ('，已停止此部位自動出場' if stop else '')
    if changed:
        control['stop_scope_changed'] = True
        message += '，有新增進場成交，未停止監控。如需停止請重新確認'
    control.update(status='confirmed', updated_at=at, monitoring_stopped=stop, message=message)
    unit['last_intervention'] = dict(control_id=key, at=at, order=control['logical_order'],
                                     stopped=stop)
    if stop:
        unit.update(intent='MANUAL', state='MANUAL_REVIEW', control_hold_id=key)
    elif order['purpose'] == 'TP':
        # A retained pre-cancel trade must not immediately recreate the same TP.
        unit.pop('take_profit_trigger', None)
        unit['take_profit_after'] = at
