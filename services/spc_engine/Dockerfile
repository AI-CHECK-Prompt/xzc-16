FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir sqlalchemy psycopg2-binary
COPY engine.py .
CMD ["python", "engine.py"]
