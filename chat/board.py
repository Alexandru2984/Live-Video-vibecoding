"""Shared whiteboards, kept in memory like presence (single Daphne process).

A board lasts while someone has it open. All sizes are bounded, because any
participant can draw and the service runs with a fixed memory limit.
"""

import threading
from array import array
from collections import OrderedDict

MAX_BOARDS = 40
MAX_STROKES = 600
MAX_POINTS = 120
COORDINATE_RANGE = 1000
COLORS = ('ink', 'red', 'blue', 'green', 'yellow', 'eraser')
WIDTHS = (2, 5, 12)

_lock = threading.Lock()
_boards = OrderedDict()


def parse_stroke(data):
    """Validate a client stroke; returns (color, width, points) or None."""
    color, width, points = data.get('color'), data.get('width'), data.get('points')
    if color not in COLORS or width not in WIDTHS or not isinstance(points, list):
        return None
    if not 2 <= len(points) <= MAX_POINTS * 2 or len(points) % 2:
        return None
    if any(type(value) is not int or not 0 <= value <= COORDINATE_RANGE for value in points):
        return None
    return color, width, array('H', points)


def add_stroke(room_id, stroke_id, author_id, stroke):
    with _lock:
        strokes = _boards.setdefault(room_id, [])
        _boards.move_to_end(room_id)
        strokes.append((stroke_id, author_id, *stroke))
        del strokes[:-MAX_STROKES]
        while len(_boards) > MAX_BOARDS:
            _boards.popitem(last=False)


def undo_stroke(room_id, author_id):
    """Remove the author's latest stroke; returns its id."""
    with _lock:
        strokes = _boards.get(room_id, [])
        for index in range(len(strokes) - 1, -1, -1):
            if strokes[index][1] == author_id:
                return strokes.pop(index)[0]
    return None


def clear_board(room_id):
    with _lock:
        _boards.pop(room_id, None)


def snapshot(room_id):
    with _lock:
        return [
            {'id': stroke_id, 'color': color, 'width': width, 'points': list(points)}
            for stroke_id, _, color, width, points in _boards.get(room_id, [])
        ]
