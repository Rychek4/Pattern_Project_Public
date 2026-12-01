"""
Pattern Project - Chat Engine Package

UI-agnostic message processing engine shared by the web interface, Telegram
and scheduled pulses.
"""

from engine.chat_engine import ChatEngine
from engine.events import EngineEvent, EngineEventType

__all__ = ["ChatEngine", "EngineEvent", "EngineEventType"]
