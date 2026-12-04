FROM python:3.12-slim-bookworm

WORKDIR /app

RUN pip install --no-cache-dir "aiohttp>=3.11"

COPY app.py /app/app.py

EXPOSE 8090
CMD ["python", "-u", "/app/app.py"]
