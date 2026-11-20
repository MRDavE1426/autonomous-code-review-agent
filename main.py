"""Compatibility shim so `uvicorn main:app --reload` (as in the brief) works."""

from app.main import app  # noqa: F401
