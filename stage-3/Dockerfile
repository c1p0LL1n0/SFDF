FROM python:3.12-alpine

WORKDIR /app
COPY app.py exposure.py ./
RUN mkdir -p /app/data

ENV PORT=8080
EXPOSE 8080

CMD ["python", "app.py"]
