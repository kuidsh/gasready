"""ASGI entry point: ``uvicorn gasready.main:app``. Configuration comes from env vars."""

from gasready.api import create_app

app = create_app()
