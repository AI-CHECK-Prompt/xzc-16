FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir fastapi 'uvicorn[standard]' sqlalchemy psycopg2-binary
COPY ../common /app/common
ENV PYTHONPATH=/app/common:/app
COPY ingestor.py .
EXPOSE 7011
CMD ["uvicorn", "ingestor:app", "--host", "0.0.0.0", "--port", "7011"]
