"""claude_relay — let Claude sessions on different accounts hand work to each other through a small relay.

Pieces: an app-embedded SSH server (identity = SSH key, no shell), a relay API that runs inside it without a TCP port,
a receiver daemon that runs approved work through a handler (claude -p, local LLM, local A2A agent), and a CLI.
Design: ../DESIGN.md.
"""
__version__ = "0.1.0"
