Installed s3-client with its `otel` extra, so the library's own `s3_client.*` spans are a declared feature of the install rather than relying on the SDK pin to bring `opentelemetry-api`.
