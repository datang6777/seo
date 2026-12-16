FROM python:3.12-slim

# Chrome（渲染/Lighthouse）+ Node/Lighthouse + weasyprint 系统库 + 中文字体
RUN apt-get update && apt-get install -y --no-install-recommends \
      chromium nodejs npm fonts-noto-cjk \
      libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz0b libffi-dev \
      shared-mime-info \
    && npm install -g lighthouse@12 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY run_web.py run_worker.py ./

ENV HOST=0.0.0.0 \
    PORT=8765 \
    DATA_DIR=/data \
    CHROME_PATH=/usr/bin/chromium \
    LIGHTHOUSE_BIN=/usr/local/bin/lighthouse \
    CLAUDE_SEO_ROOT=/opt/claude-seo \
    CLAUDE_SEO_PYTHON=/usr/local/bin/python
VOLUME ["/data"]
EXPOSE 8765
CMD ["python", "run_web.py"]
