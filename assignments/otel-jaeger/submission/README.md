# Observability cho AI Agent: OpenTelemetry + Collector + Prometheus + Jaeger v2

Hệ thống gồm hai service Python (`ai-agent-service`, `weather-tool-service`), OTel Collector, Prometheus và Jaeger v2. Một request `/chat` tạo **một trace** đi qua cả hai service, và tab **Monitor** của Jaeger hiện biểu đồ RED (Rate, Errors, Duration).

## Chạy

```bash
cd assignments/otel-jaeger/submission
docker compose up -d --build
```

| Thành phần | Địa chỉ |
|---|---|
| Agent | http://localhost:8000 (`GET /health`, `POST /chat`) |
| Jaeger UI | http://localhost:16686 |
| Prometheus | http://localhost:9090 |

Gửi thử (mỗi request `/chat` trả về trong dưới 10 giây):

```bash
curl -s -X POST localhost:8000/chat -H 'content-type: application/json' -d '{"query":"Thời tiết Hà Nội?","fault":null}'           # 200
curl -s -X POST localhost:8000/chat -H 'content-type: application/json' -d '{"query":"x","fault":"tool_error"}'    -o /dev/null -w '%{http_code}\n'   # 503
curl -s -X POST localhost:8000/chat -H 'content-type: application/json' -d '{"query":"x","fault":"tool_timeout"}'  -o /dev/null -w '%{http_code}\n'   # 504
curl -s -X POST localhost:8000/chat -H 'content-type: application/json' -d '{"query":"x","fault":"llm_error"}'     -o /dev/null -w '%{http_code}\n'   # 502
```

Tự kiểm tra (từ thư mục `assignments/otel-jaeger/`): `python3 check_assignment.py`. Tắt hệ thống: `docker compose down -v`.

## Kiến trúc

```
LUỒNG REQUEST
                      traceparent (W3C)
  client ──POST /chat──▶ ai-agent-service ──GET /weather (+ fault)──▶ weather-tool-service
  :8000                  :8000   │                                    :8001
                                 │ (sau khi có kết quả tool)
                                 └──▶ mock LLM  (span `chat demo-model`, trong process agent)

LUỒNG TELEMETRY
  ai-agent-service ───OTLP gRPC───┐
                                   ├──▶ otel-collector :4317 ──traces──▶ jaeger :4317 (lưu trong bộ nhớ)
  weather-tool-service ─OTLP gRPC─┘          │
                                             └─ connector span_metrics ──▶ exporter prometheus :8889
                                                                                   ▲ scrape mỗi 5 s
  Jaeger UI :16686 ──tab Monitor──▶ Prometheus :9090 ─────────────────────────────┘
                     └─tab Search/Trace──▶ bộ nhớ của Jaeger
```

Cổng mở ra máy host chỉ gồm `8000`, `9090`, `16686`. Collector, tool và Jaeger OTLP chỉ nằm trong mạng của compose.

## Các quyết định chính

| Chủ đề | Cách làm |
|---|---|
| Propagation | `FastAPIInstrumentor` ở cả hai service tự đọc `traceparent`. Agent dùng `opentelemetry.propagate.inject` trong span CLIENT; không có header tự chế. Span SERVER của tool là con của span CLIENT bên agent. |
| Cấu hình | Chỉ dùng `OTEL_SERVICE_NAME`, `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_INSECURE`, `OTEL_TRACES_SAMPLER=parentbased_always_on` (đặt trong `docker-compose.yml`). Code không ghi cứng tên service hay endpoint; SDK tự đọc biến môi trường. |
| Span gọi tool | Mỗi lần gọi là một span CLIENT riêng, có `http.request.method`, `url.full`, `http.response.status_code`. Hai lần retry có `http.request.resend_count` = `1`, `2`; lần đầu không có. |
| Retry | Chỉ retry 5xx, tối đa 3 lần gọi. Chờ theo exponential backoff với full jitter: `U(0, min(0.5 s, 0.1 s × 2^(n−1)))`. Hết 3 lần vẫn lỗi thì agent trả `503`. |
| Timeout | Client timeout 1.0 s; với `tool_timeout` tool ngủ 2.5 s. Không retry; span CLIENT có exception event và status ERROR; agent trả `504`. |
| Lỗi LLM | Span `chat demo-model` có exception event và status ERROR; agent trả `502`. |
| GenAI semconv | Span LLM có `gen_ai.operation.name`, `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`. Không dùng `gen_ai.prompt` / `gen_ai.completion`. |
| PII | Câu hỏi của người dùng **không bao giờ** được ghi vào attribute, event hay tên span (đã bỏ `user.query`). Chỉ dùng nó để ước lượng số token. |
| RED metrics | Connector `span_metrics` trong Collector sinh `calls_total` và `duration_milliseconds_bucket`, xuất ở `:8889`. Prometheus scrape mỗi 5 s. Jaeger (`metric_backends`, `normalize_calls`, `normalize_duration`) đọc các metric này cho tab Monitor. |
| Version | Mọi image đều pin tag cụ thể (Collector contrib `0.166.0`, Prometheus `v3.14.0`, Jaeger `2.23.0`, Python `3.12.8-slim`); package Python pin bằng `==`. |

## Ảnh chụp

Sau khi chạy các `fault` ở trên vài lần (đợi khoảng 1 phút để Monitor có dữ liệu), chụp và lưu vào `screenshots/`:

1. `screenshots/01-trace-normal.png`: một trace bình thường, thấy cả hai service.
2. `screenshots/02-trace-error.png`: một trace lỗi (ví dụ `tool_error`), thấy span ERROR và các lần retry.
3. `screenshots/03-monitor.png`: tab Monitor của `ai-agent-service`, error rate lớn hơn 0.

![Trace bình thường](screenshots/01-trace-normal.png)
![Trace lỗi](screenshots/02-trace-error.png)
![Tab Monitor](screenshots/03-monitor.png)
