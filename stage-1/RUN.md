# Exposure — stage 1

Build and run (from this directory):

```sh
docker build -t exposure-stage1 .
docker run --rm -e PORT=8080 -p 8080:8080 exposure-stage1
```

The service binds `0.0.0.0` on `PORT` (default `8080`) and answers
`GET /health` once ready. State is stored in SQLite under `/app/data/`
inside the container and survives a hard restart of the container.
