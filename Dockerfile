FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# db_path 通过挂载 openai-cpa 的 data 目录传入
# 例: docker run -v /path/to/openai-cpa/data:/data ...
# 并在 config.yaml 中设置 db_path: /data/data.db

EXPOSE 8888

CMD ["python", "main.py", "--server"]
