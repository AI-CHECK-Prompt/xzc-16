FROM python:3.11-slim
WORKDIR /app
COPY ../common /common
RUN pip install --no-cache-dir /common
COPY . .
EXPOSE 8080
CMD ["python", "sim.py"]
