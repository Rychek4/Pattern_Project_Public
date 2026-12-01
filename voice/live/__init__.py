"""Live voice — one persistent Gemini Live session per phone.

The rule this package implements: the prompt is the identity, the
conversation table is the continuity, the provider is the CPU, audio is a
surface.

Layout (pure modules first; nothing here imports the engine or the SDK):

    events.py     ServerEvent — the one neutral shape every server message
                  is converted to, plus the duck-typed adapter from the SDK.
    ledger.py     TurnLedger — turns transcript fragments into closed turns.
    lifecycle.py  LifecyclePolicy — reconnect / close decisions.
    prompt.py     prompt_fingerprint, live_system_instruction.
    settings.py   connect_config — the LiveConnectConfig as a plain dict.

The session that wires these to a socket (session.py) is the only module
allowed to import google.genai. A crash there closes that one
socket; the engine never awaits it.
"""
