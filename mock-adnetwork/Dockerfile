FROM python:3.12-slim
WORKDIR /app
COPY server.py .
# No third-party deps — stdlib only.
EXPOSE 8080
CMD ["python", "server.py"]
