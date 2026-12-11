"""weather-tool-service: the HTTP tool that ai-agent-service calls.

All OpenTelemetry settings come from the standard OTEL_* environment variables
(OTEL_SERVICE_NAME, OTEL_EXPORTER_OTLP_ENDPOINT, OTEL_TRACES_SAMPLER, ...).
FastAPIInstrumentor extracts the W3C `traceparent` header, so the SERVER span
created here is a child of the agent's CLIENT span.
"""
import asyncio

import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Status, StatusCode

# Must be longer than the agent's client timeout (1.0 s) so the call times out.
TIMEOUT_FAULT_SLEEP_S = 2.5
WEATHER_LATENCY_S = 0.1


def setup_tracing() -> trace.Tracer:
    # Resource.create() reads OTEL_SERVICE_NAME; TracerProvider() builds the sampler
    # from OTEL_TRACES_SAMPLER (parentbased_always_on); OTLPSpanExporter() reads
    # OTEL_EXPORTER_OTLP_ENDPOINT. Nothing is hard-coded.
    provider = TracerProvider(resource=Resource.create())
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    return trace.get_tracer("weather.tool")


tracer = setup_tracing()
app = FastAPI(title="weather-tool-service")
FastAPIInstrumentor.instrument_app(app, excluded_urls="health", exclude_spans=["receive", "send"])


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/weather")
async def weather(location: str = "Hanoi", fault: str | None = None):
    server_span = trace.get_current_span()  # SERVER span made by FastAPIInstrumentor

    if fault == "tool_error":
        server_span.set_status(Status(StatusCode.ERROR, "weather backend failed"))
        return JSONResponse({"error": "weather backend failed"}, status_code=500)

    if fault == "tool_timeout":
        await asyncio.sleep(TIMEOUT_FAULT_SLEEP_S)

    with tracer.start_as_current_span("tool.execute") as span:
        span.set_attribute("tool.name", "get_weather")
        span.set_attribute("tool.args.location", location)
        await asyncio.sleep(WEATHER_LATENCY_S)  # simulate the upstream weather API
    return {"location": location, "temperature": "28C", "condition": "Sunny"}


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8001)
