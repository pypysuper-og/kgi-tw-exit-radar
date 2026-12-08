"""Taipei market time for persisted events and broker observations."""
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=8))


def stamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError('時間須包含時區')
    return parsed.astimezone(TZ)
