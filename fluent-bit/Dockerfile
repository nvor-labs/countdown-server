FROM fluent/fluent-bit:5.2.2
LABEL org.opencontainers.image.source="https://github.com/nvor-labs/countdown-server"

COPY fluent-bit.yaml otlp.yaml parsers.yaml /fluent-bit/etc/

CMD ["--config=/fluent-bit/etc/fluent-bit.yaml"]
