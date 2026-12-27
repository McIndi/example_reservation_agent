FROM python:3.14-slim

WORKDIR /app

COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt

COPY src ./src

ENV PORT=8000
EXPOSE 8000

CMD ["python", "-m", "src.server"]
