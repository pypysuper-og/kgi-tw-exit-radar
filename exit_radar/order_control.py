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
            if record['action'] == 'cancel' and order['purpose'] != 'ENTRY':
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
        logical = record.get('logical_order')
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
