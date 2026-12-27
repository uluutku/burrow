"""Burrow: a private archive on Google Drive behind two independent locks.

restic encrypts first, rclone crypt encrypts the result, and nothing counts as stored until Google
has reported the hash that the encrypted piece must have. See docs/ARCHITECTURE.md for the map.
"""
