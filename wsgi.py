"""WSGI entry point for hosting (PythonAnywhere, gunicorn, Render, Railway...).
gunicorn:  gunicorn wsgi:app --workers 2 --threads 8
"""
from app import create_app

app = create_app()
app.init_db()
