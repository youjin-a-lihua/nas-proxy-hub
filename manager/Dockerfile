FROM python:3.12-alpine
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . /app/manager
ENV PYTHONPATH=/app
CMD ["python", "-u", "-m", "manager.main"]
