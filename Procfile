web: gunicorn origo.wsgi --worker-class gthread --workers 4 --threads 6 --timeout 60
release: python manage.py release
worker: python manage.py db_worker
