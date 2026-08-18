web: python -m src.pipeline build && gunicorn --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 120 app.server:app
