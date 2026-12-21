"""WSGI entry point for hosting (gunicorn wsgi:app, PythonAnywhere, etc.)."""
from timetracker.app import create_app

app = create_app()
app.start_background()  # nightly backup
