import hashlib


def room_group_name(room_name):
    """Keep both room and per-peer group names below Channels' 100-byte limit."""
    return 'chat_' + hashlib.sha256(room_name.encode('utf-8')).hexdigest()
