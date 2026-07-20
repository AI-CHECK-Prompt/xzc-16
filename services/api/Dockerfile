FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir fastapi uvicorn[standard] pillow
COPY ../common /common
RUN pip install --no-cache-dir /common
COPY . .
EXPOSE 8000
CMD ["python", "main.py"]
