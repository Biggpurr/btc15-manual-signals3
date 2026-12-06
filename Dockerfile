FROM python:3.12-slim
WORKDIR /app
COPY bot.py index.html ./
RUN useradd --create-home app && mkdir -p /data && chown app:app /data
USER app
ENV PYTHONUNBUFFERED=1 PORT=10000 BOT_DB=/tmp/paper.sqlite3
EXPOSE 10000
CMD ["python", "bot.py"]
