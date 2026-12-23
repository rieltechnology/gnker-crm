# App image: code only, on top of the prebuilt base (see Dockerfile.base).
# Daily deploys build in seconds and download nothing.
FROM gnker-crm-base:latest

WORKDIR /app

COPY . .

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
