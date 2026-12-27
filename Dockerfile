FROM python:3.12-slim

WORKDIR /app

# Create writable non-root workspace required by Hugging Face Spaces
RUN useradd -m -u 1000 user
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=user:user . .
RUN mkdir -p /app/sessions /app/data /app/logs && chown -R user:user /app

USER user
ENV HOME=/home/user \
    PATH=/home/user/.local/bin:$PATH \
    LOCAL_MODE=false \
    PORT=7860

EXPOSE 7860
CMD ["uvicorn", "web_app:app", "--host", "0.0.0.0", "--port", "7860"]
