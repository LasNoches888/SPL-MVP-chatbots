"""Geometry for the desk's UTC clock and chronological, per-action series."""

from math import cos, radians, sin


def _position(angle, radius):
    angle = radians(angle)
    return round(160 + radius * sin(angle), 2), round(160 - radius * cos(angle), 2)


def dial(trend):
    daily = trend['minutes'] == 15
    end = trend['end']
    offset = (end.hour * 60 + end.minute) / 1440
    if not daily:
        offset = (end.weekday() + offset) / 7
    series = trend['series']
    peak = max(count for _, count in series) or 1
    bars = []
    for i, (start, count) in enumerate(series):
        angle = 360 * (offset + (i + 0.5) / len(series))
        height = 50 * count / peak
        bars.append((*_position(angle, 68), *_position(angle, 68 + height),
                     start, count, start.date() == end.date()))
    divisions = 96 if daily else 168
    stride = 4 if daily else 24
    ticks = [(*_position(i * 360 / divisions, 125),
              *_position(i * 360 / divisions, 133 if i % stride == 0 else 128))
             for i in range(divisions)]
    labels = ('00', '06', '12', '18') if daily else ('1', '2', '3', '4', '5', '6', '7')
    return {'ticks': ticks, 'bars': bars, 'pointer': _position(360 * offset, 122),
            'labels': [(*_position(i * 360 / len(labels), 147), v) for i, v in enumerate(labels)]}


def sparkline(values):
    # Straight segments preserve genuine zeroes and single-bucket peaks.
    peak = max(values) or 1
    return ' '.join(f'{i * 400 / (len(values)-1):.2f},{48 - count * 43 / peak:.2f}'
                    for i, count in enumerate(values))
