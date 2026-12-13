"""Separate bounded UI context from authorization of an actual write."""

# A display cache never authorizes transmission. Writes renew their evidence and
# retain this shorter deadline, including the final check at dispatch.
WRITE_PERMISSION_MAX_AGE = 30
DISPLAY_PERMISSION_MAX_AGE = 300
