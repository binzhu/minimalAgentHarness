"""The transport and chat-service layer: HTTP, sessions, users, storage.

These modules own the server's lifetime and its records. The loop itself lives
in `miniagent.agent`; this package calls into it, never the reverse.
"""
