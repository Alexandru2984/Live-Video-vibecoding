"""Rules for the in-room games."""

from django.db import transaction

from .models import Game, Message

# columns, rows, pieces in a line, pieces fall to the bottom
LAYOUT = {Game.Kind.XO: (3, 3, 3, False), Game.Kind.FOUR: (7, 6, 4, True)}
DRAW = 3


def winning_line(kind, board):
    columns, rows, length, _ = LAYOUT[kind]
    for row in range(rows):
        for column in range(columns):
            piece = board[row * columns + column]
            if piece == '.':
                continue
            for right, down in ((1, 0), (0, 1), (1, 1), (-1, 1)):
                last_column, last_row = column + right * (length - 1), row + down * (length - 1)
                if not (0 <= last_column < columns and last_row < rows):
                    continue
                line = [(row + down * i) * columns + column + right * i for i in range(length)]
                if all(board[cell] == piece for cell in line):
                    return line
    return []


def serialize_game(game):
    columns, rows, _, _ = LAYOUT[game.kind]
    return {
        'id': game.pk, 'kind': game.kind, 'title': game.get_kind_display(),
        'columns': columns, 'rows': rows, 'board': game.board, 'turn': game.turn,
        'result': game.result, 'line': winning_line(game.kind, game.board),
        'host': game.host.username, 'guest': game.guest.username if game.guest else None,
    }


def create_game(room, user, kind):
    columns, rows, _, _ = LAYOUT[kind]
    with transaction.atomic():
        message = Message.objects.create(
            room=room, user=user, kind=Message.Kind.GAME, content=Game.Kind(kind).label,
        )
        Game.objects.create(message=message, kind=kind, host=user, board='.' * columns * rows)
    return message


def play(room, user, game_id, cell):
    """Apply a move, joining an open game first. Returns the game, or None if not allowed."""
    # The transaction holds SQLite's write lock, so two moves cannot use the same turn.
    with transaction.atomic():
        game = Game.objects.select_related('host', 'guest').filter(
            pk=game_id, message__room=room).first()
        if game is None or game.result:
            return None
        if game.guest is None and user.pk != game.host_id:
            game.guest = user
            if cell is None or game.turn != 2:
                game.save(update_fields=['guest'])
                return game
        player = 1 if user.pk == game.host_id else 2 if user.pk == game.guest_id else 0
        columns, rows, _, gravity = LAYOUT[game.kind]
        if player != game.turn or type(cell) is not int or not 0 <= cell < columns * rows:
            return None
        if gravity:
            column = cell % columns
            cell = next((row * columns + column for row in reversed(range(rows))
                         if game.board[row * columns + column] == '.'), None)
        if cell is None or game.board[cell] != '.':
            return None
        game.board = game.board[:cell] + str(player) + game.board[cell + 1:]
        if winning_line(game.kind, game.board):
            game.result = player
        elif '.' not in game.board:
            game.result = DRAW
        else:
            game.turn = 3 - player
        game.save(update_fields=['guest', 'board', 'result', 'turn'])
        return game
