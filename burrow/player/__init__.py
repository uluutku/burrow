"""Plays videos out of the vault without downloading them first.

mpv -> server.py, a local address with a random key -> stream.py -> only the needed parts -> Drive

Parts are fetched ahead of the picture over several connections and lie in a buffer on disk, still
locked with restic's key. The opened video exists only in memory. If the line is slower than the
video, player.py works out how much has to be there before it can play through.
"""
