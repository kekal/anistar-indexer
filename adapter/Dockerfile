FROM python:3.12-alpine
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY server.py /app/server.py
EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=10s --start-period=5s CMD ["wget", "-qO-", "http://127.0.0.1:8000/health"]
CMD ["python", "/app/server.py"]
