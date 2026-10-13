FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8077

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8077

# gunicorn binds 0.0.0.0:$PORT (see gunicorn.conf.py) so Docker, docker-compose
# and Cloudflare Containers can all proxy requests into the process.
CMD ["gunicorn", "--config", "gunicorn.conf.py", "app:app"]
