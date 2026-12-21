"""Run the app on this computer for testing: python run.py, then open http://localhost:5000"""
import os

from timetracker.app import create_app  # noqa: E402

if __name__ == "__main__":
    app = create_app()
    app.start_background()  # nightly backup
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 5000)), debug=False)
