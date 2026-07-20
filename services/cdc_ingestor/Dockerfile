FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir requests
COPY ../common /common
RUN pip install --no-cache-dir /common
COPY . .
CMD ["python", "ingestor.py"]
