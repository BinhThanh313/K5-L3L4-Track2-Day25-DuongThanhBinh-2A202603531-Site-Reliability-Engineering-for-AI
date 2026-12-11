"""ai-agent-service: calls weather-tool-service over HTTP, then a mock LLM.

OpenTelemetry is configured only through the standard OTEL_* environment
variables. The user's query is never written to any span attribute, event or
name (it can contain PII).
"""
import asyncio
import os
import random
from contextlib import asynccontextmanager

import httpx
import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.propagate import inject
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, Status, StatusCode
from pydantic import BaseModel

TOOL_URL = os.getenv("TOOL_URL", "http://weather-tool:8001")
TOOL_TIMEOUT_S = float(os.getenv("TOOL_TIMEOUT_S", "1.0"))

MAX_ATTEMPTS = 3          # 1 first call + 2 retries
BACKOFF_BASE_S = 0.1
BACKOFF_CAP_S = 0.5       # ceiling on any single wait

LLM_MODEL = "demo-model"
LLM_PROVIDER = "anthropic"
LLM_LATENCY_S = 0.3


def setup_tracing() -> trace.Tracer:
    # Resource.create() reads OTEL_SERVICE_NAME; TracerProvider() builds the sampler
    # from OTEL_TRACES_SAMPLER (parentbased_always_on); OTLPSpanExporter() reads
    # OTEL_EXPORTER_OTLP_ENDPOINT. Nothing is hard-coded.
    provider = TracerProvider(resource=Resource.create())
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    return trace.get_tracer("ai.agent")


tracer = setup_tracing()


class ToolTimeout(Exception):
    """The tool did not answer within TOOL_TIMEOUT_S (not retried)."""


class ToolUnavailable(Exception):
    """The tool kept failing with 5xx after every attempt."""


class LLMError(Exception):
    """The (mock) LLM call failed."""


# ---------------------------------------------------------------- retry policy
def backoff_delay(retry: int, rng: random.Random = random) -> float:
    """Exponential backoff with full jitter and a ceiling.

    retry = 1 for the first retry: U(0, min(cap, base * 2^(retry-1))).
    """
    window = min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** (retry - 1)))
    return rng.uniform(0.0, window)


# ------------------------------------------------------------------ tool call
async def call_tool_once(client: httpx.AsyncClient, params: dict, attempt: int) -> httpx.Response:
    """One HTTP call to the tool, wrapped in its own CLIENT span."""
    headers: dict[str, str] = {}
    with tracer.start_as_current_span(
        "GET", kind=SpanKind.CLIENT, record_exception=False, set_status_on_exception=False
    ) as span:
        inject(headers)  # W3C `traceparent` of this CLIENT span
        request = client.build_request("GET", f"{TOOL_URL}/weather", params=params, headers=headers)
        span.set_attribute("http.request.method", "GET")
        span.set_attribute("url.full", str(request.url))
        span.set_attribute("server.address", request.url.host)
        if request.url.port:
            span.set_attribute("server.port", request.url.port)
        if attempt > 1:
            span.set_attribute("http.request.resend_count", attempt - 1)
        try:
            response = await client.send(request)
        except httpx.TimeoutException as exc:
            span.record_exception(exc)
            span.set_attribute("error.type", type(exc).__name__)
            span.set_status(Status(StatusCode.ERROR, "tool timeout"))
            raise ToolTimeout from exc
        except httpx.HTTPError as exc:
            span.record_exception(exc)
            span.set_attribute("error.type", type(exc).__name__)
            span.set_status(Status(StatusCode.ERROR, "tool unreachable"))
            raise ToolUnavailable from exc
        span.set_attribute("http.response.status_code", response.status_code)
        if response.status_code >= 500:
            span.set_attribute("error.type", str(response.status_code))
            span.set_status(Status(StatusCode.ERROR))
        return response


async def call_weather_tool(client: httpx.AsyncClient, location: str, fault: str | None) -> dict:
    """Call the tool; retry only 5xx, up to MAX_ATTEMPTS calls in total."""
    params = {"location": location}
    if fault in ("tool_error", "tool_timeout"):
        params["fault"] = fault
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if attempt > 1:
            await asyncio.sleep(backoff_delay(attempt - 1))
        response = await call_tool_once(client, params, attempt)
        if response.status_code < 500:
            return response.json()
    raise ToolUnavailable(f"tool still failing after {MAX_ATTEMPTS} attempts")


# ------------------------------------------------------------------- LLM call
async def call_llm(prompt: str, fault: str | None) -> str:
    """Mock LLM call. The prompt is used to estimate tokens but is never recorded."""
    with tracer.start_as_current_span(
        f"chat {LLM_MODEL}", kind=SpanKind.CLIENT, record_exception=False, set_status_on_exception=False
    ) as span:
        span.set_attribute("gen_ai.operation.name", "chat")
        span.set_attribute("gen_ai.provider.name", LLM_PROVIDER)
        span.set_attribute("gen_ai.request.model", LLM_MODEL)
        span.set_attribute("gen_ai.usage.input_tokens", max(1, len(prompt) // 4))
        try:
            await asyncio.sleep(LLM_LATENCY_S)
            if fault == "llm_error":
                raise LLMError("mock LLM failure")
        except Exception as exc:
            span.record_exception(exc)
            span.set_attribute("error.type", type(exc).__name__)
            span.set_attribute("gen_ai.usage.output_tokens", 0)
            span.set_status(Status(StatusCode.ERROR, "llm call failed"))
            raise
        answer = "Hôm nay trời nắng, khoảng 28°C."
        span.set_attribute("gen_ai.usage.output_tokens", max(1, len(answer) // 4))
        return answer


# ------------------------------------------------------------------------ app
@asynccontextmanager
async def lifespan(app: FastAPI):
    async with httpx.AsyncClient(timeout=httpx.Timeout(TOOL_TIMEOUT_S)) as client:
        app.state.http = client
        yield


app = FastAPI(title="ai-agent-service", lifespan=lifespan)
FastAPIInstrumentor.instrument_app(app, excluded_urls="health", exclude_spans=["receive", "send"])


class ChatRequest(BaseModel):
    query: str = ""
    fault: str | None = None


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/chat")
async def chat(body: ChatRequest):
    try:
        weather = await call_weather_tool(app.state.http, "Hanoi", body.fault)
    except ToolTimeout:
        return JSONResponse({"error": "weather tool timed out"}, status_code=504)
    except ToolUnavailable:
        return JSONResponse({"error": "weather tool unavailable"}, status_code=503)

    prompt = f"User query: {body.query}. Context: {weather}"
    try:
        answer = await call_llm(prompt, body.fault)
    except LLMError:
        return JSONResponse({"error": "llm failed"}, status_code=502)
    return {"status": "success", "response": answer}


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
