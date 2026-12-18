def room_group_name(room_id):
    """Use the immutable database identity, even when a room name is reused."""
    return f'chat_{room_id}'
