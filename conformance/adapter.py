"""Exposes the Python SDK's async client over the conformance adapter protocol.

Requests are served by a threading HTTP server; every SDK call runs on one
asyncio event loop in a background thread, and each client is created on
that loop. Only the SDK's public API is used.
"""

import asyncio
import inspect
import itertools
import json
import os
import threading

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from openfga_sdk.client import ClientConfiguration, OpenFgaClient
from openfga_sdk.client.models import (
    ClientCheckRequest,
    ClientListObjectsRequest,
    ClientTuple,
    ClientWriteRequest,
)
from openfga_sdk.configuration import RetryParams
from openfga_sdk.credentials import CredentialConfiguration, Credentials
from openfga_sdk.models import CreateStoreRequest, ReadRequestTupleKey


CAPABILITIES = [
    "check",
    "write",
    "read",
    "create_store",
    "write_authorization_model",
    "streamed_list_objects",
    "raw_request",
    "raw_request_streamed",
    "read_metric",
    "timeout",
]

CONFIG_KEYS = {
    "api_url",
    "store_id",
    "authorization_model_id",
    "credentials",
    "max_retry",
    "min_wait_ms",
    "default_headers",
}
CREDENTIALS_KEYS = {
    "method",
    "api_token",
    "token_issuer",
    "audience",
    "client_id",
    "client_secret",
    "scopes",
    "token_refresh_ratio",
}
# Per-call overrides every operation accepts.
TARGET_KEYS = {"store_id", "authorization_model_id"}


# The SDK records metrics through the process-wide OpenTelemetry meter. The
# only attribute that tells clients apart is the OAuth client id, so
# read_metric counts the points for the client's id, as the change since the
# client was created. Scenarios that share a client id and run at the same
# time count each other's exchanges.
_metric_reader = None


def install_metric_reader():
    global _metric_reader
    from opentelemetry import metrics
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    _metric_reader = InMemoryMetricReader()
    metrics.set_meter_provider(MeterProvider(metric_readers=[_metric_reader]))


CLIENT_ID_ATTRIBUTE = "fga-client.request.client_id"


def counter_total(name, client_id):
    """The sum of a counter for one OAuth client id, 0 if never recorded."""
    data = _metric_reader.get_metrics_data() if _metric_reader else None
    total = 0
    for resource in getattr(data, "resource_metrics", None) or []:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                if metric.name == name:
                    total += sum(
                        p.value
                        for p in metric.data.data_points
                        if p.attributes.get(CLIENT_ID_ATTRIBUTE) == client_id
                    )
    return total


class MetricBaseline:
    """Counter totals for a client's OAuth client id when it was created."""

    def __init__(self, cfg):
        self.client_id = (cfg.get("credentials") or {}).get("client_id")
        self.snapshot = {
            name: counter_total(name, self.client_id)
            for name in (
                "fga-client.credentials.request",
                "fga-client.credentials.request.failed",
            )
        }

    def read(self, args):
        check_keys("args", args, {"name"})
        name = args["name"]
        if name not in self.snapshot:
            raise Unsupported(f"unsupported metric {name}")
        return {"value": counter_total(name, self.client_id) - self.snapshot[name]}


class Unsupported(Exception):
    """Something the adapter cannot pass to the SDK: a harness problem."""


def check_keys(what, given, allowed):
    unknown = sorted(set(given) - allowed)
    if unknown:
        raise Unsupported(f"unsupported {what}: {', '.join(unknown)}")


def ratio_kwargs(creds):
    """token_refresh_ratio, passed only when set. JSON can't hold NaN, so the
    harness sends it as the string "NaN"."""
    if "token_refresh_ratio" not in creds:
        return {}
    params = inspect.signature(CredentialConfiguration.__init__).parameters
    if "token_refresh_ratio" not in params:
        raise Unsupported("this SDK version has no token_refresh_ratio")
    value = creds["token_refresh_ratio"]
    return {"token_refresh_ratio": float("nan") if value == "NaN" else value}


async def new_client(cfg):
    check_keys("config", cfg, CONFIG_KEYS)
    credentials = None
    if (creds := cfg.get("credentials")) is not None:
        check_keys("config", creds, CREDENTIALS_KEYS)
        method = creds.get("method") or "none"
        if method not in ("none", "api_token", "client_credentials"):
            raise Unsupported(f"unsupported credentials method {method}")
        credentials = Credentials(
            method=method,
            configuration=CredentialConfiguration(
                api_token=creds.get("api_token"),
                api_issuer=creds.get("token_issuer"),
                api_audience=creds.get("audience"),
                client_id=creds.get("client_id"),
                client_secret=creds.get("client_secret"),
                scopes=creds.get("scopes"),
                **ratio_kwargs(creds),
            ),
        )
    retry_params = None
    if "max_retry" in cfg or "min_wait_ms" in cfg:
        retry_params = RetryParams()
        if "max_retry" in cfg:
            retry_params.max_retry = cfg["max_retry"]
        if "min_wait_ms" in cfg:
            retry_params.min_wait_in_ms = cfg["min_wait_ms"]
    configuration = ClientConfiguration(
        api_url=cfg.get("api_url"),
        store_id=cfg.get("store_id"),
        authorization_model_id=cfg.get("authorization_model_id"),
        credentials=credentials,
        retry_params=retry_params,
        headers=cfg.get("default_headers"),
    )
    # The SDK validates its configuration on each call; validate here too so
    # a rejected configuration fails client creation, as in the other SDKs.
    configuration.is_valid()
    return OpenFgaClient(configuration)


def tuples(group):
    if group is None:
        return None
    check_keys("args", group, {"tuple_keys"})
    return [ClientTuple(**key) for key in group.get("tuple_keys") or []]


async def collect(stream, key):
    return {key: [item async for item in stream]}


async def no_result(call):
    await call
    return {}


# Each operation reads its args and returns the SDK call, not yet awaited, so
# args the adapter cannot read fail before anything is sent. `opts` carries
# the per-call model override.


def check(fga, args, opts):
    check_keys("args", args, {"tuple_key"})
    return fga.check(ClientCheckRequest(**args["tuple_key"]), opts)


def write(fga, args, opts):
    check_keys("args", args, {"writes", "deletes"})
    body = ClientWriteRequest(
        writes=tuples(args.get("writes")), deletes=tuples(args.get("deletes"))
    )
    return no_result(fga.write(body, opts))


def read(fga, args, opts):
    check_keys("args", args, {"tuple_key"})
    return fga.read(ReadRequestTupleKey(**args.get("tuple_key", {})), opts)


def create_store(fga, args, opts):
    check_keys("args", args, {"name"})
    return fga.create_store(CreateStoreRequest(name=args["name"]), opts)


def write_authorization_model(fga, args, opts):
    check_keys("args", args, {"schema_version", "type_definitions", "conditions"})
    return fga.write_authorization_model(args, opts)


def streamed_list_objects(fga, args, opts):
    check_keys("args", args, {"type", "relation", "user"})
    body = ClientListObjectsRequest(
        user=args["user"], relation=args["relation"], type=args["type"]
    )
    objects = (r.object async for r in fga.streamed_list_objects(body, opts))
    return collect(objects, "objects")


def raw_args(args):
    check_keys("args", args, {"method", "path", "body"})
    return {
        "operation_name": "RawRequest",
        "method": args["method"],
        "path": args["path"],
        "body": args.get("body"),
    }


async def raw_result(call):
    response = await call
    return {"status": response.status, "body": response.body}


def raw_request(fga, args, opts):
    return raw_result(fga.execute_api_request(**raw_args(args)))


def raw_request_streamed(fga, args, opts):
    stream = fga.execute_streamed_api_request(**raw_args(args))
    return collect(stream, "results")


OPERATIONS = {
    op.__name__: op
    for op in (
        check,
        write,
        read,
        create_store,
        write_authorization_model,
        streamed_list_objects,
        raw_request,
        raw_request_streamed,
    )
}


def to_json(value):
    """Response models serialized with the API's JSON field names."""
    if hasattr(value, "to_dict"):
        value = value.to_dict(serialize=True)
    return json.loads(json.dumps(value, default=str))


def to_error(err):
    """An SDK error with its HTTP status, 0 when there is none."""
    status = getattr(err, "status", None)
    message = str(err) or type(err).__name__
    return {"status": status if isinstance(status, int) else 0, "message": message}


class Adapter:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.lock = threading.Lock()
        self.ids = itertools.count(1)
        self.clients = {}
        self.baselines = {}

    def submit(self, coro):
        """Runs a coroutine on the event loop and waits for its result."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result()

    def create(self, cfg):
        try:
            fga = self.submit(new_client(cfg))
        except Unsupported:
            raise
        except Exception as err:
            return {"error": to_error(err)}
        with self.lock:
            client_id = str(next(self.ids))
            self.clients[client_id] = fga
            self.baselines[client_id] = MetricBaseline(cfg)
        return {"id": client_id}

    def call(self, client_id, op_name, request):
        with self.lock:
            fga = self.clients.get(client_id)
        if fga is None:
            raise LookupError(f"unknown client {client_id}")
        if op_name == "read_metric":
            check_keys("request", request, {"args", "timeout_ms"})
            return {"result": self.baselines[client_id].read(request.get("args") or {})}
        op = OPERATIONS.get(op_name)
        if op is None:
            raise Unsupported(f"unsupported operation {op_name}")
        check_keys("request", request, {"args", "timeout_ms"})
        args = dict(request.get("args") or {})
        store_id = args.pop("store_id", None)
        opts = None
        if "authorization_model_id" in args:
            opts = {"authorization_model_id": args.pop("authorization_model_id")}
        try:
            call = op(fga, args, opts)
        except (KeyError, TypeError) as err:
            raise Unsupported(f"bad args for {op_name}: {err!r}") from err

        async def run():
            if store_id is not None:
                # The client has no per-call store option. It reads the store
                # when a call starts, so setting it just before is enough.
                fga.set_store_id(store_id)
            return await asyncio.wait_for(call, timeout)

        timeout_ms = request.get("timeout_ms")
        timeout = timeout_ms / 1000 if timeout_ms else None
        try:
            return {"result": to_json(self.submit(run()))}
        except Exception as err:
            return {"error": to_error(err)}

    def delete(self, client_id):
        with self.lock:
            fga = self.clients.pop(client_id, None)
            self.baselines.pop(client_id, None)
        if fga is not None:
            self.submit(fga.close())
        return {}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    adapter: Adapter

    def do_GET(self):
        self.route(
            lambda parts: (
                {"capabilities": CAPABILITIES} if parts == ["capabilities"] else None
            )
        )

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError as err:
            return self.fail(400, f"bad json: {err}")

        def post(parts):
            if parts == ["clients"]:
                return self.adapter.create(body)
            if len(parts) == 3 and parts[0] == "clients":
                return self.adapter.call(parts[1], parts[2], body)
            return None

        self.route(post)

    def do_DELETE(self):
        self.route(
            lambda parts: (
                self.adapter.delete(parts[1])
                if len(parts) == 2 and parts[0] == "clients"
                else None
            )
        )

    def route(self, handle):
        try:
            result = handle(self.path.strip("/").split("/"))
        except Unsupported as err:
            self.fail(400, str(err))
        except LookupError as err:
            self.fail(404, str(err))
        else:
            if result is None:
                self.fail(404, "not found")
            else:
                self.reply(200, result)

    def reply(self, status, value):
        self.send(status, "application/json", json.dumps(value))

    def fail(self, status, message):
        self.send(status, "text/plain", message)

    def send(self, status, content_type, text):
        data = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        pass


class Server(ThreadingHTTPServer):
    # Room for every scenario's connection at once.
    request_queue_size = 256
    daemon_threads = True


def main():
    install_metric_reader()
    Handler.adapter = Adapter()
    Server(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()


if __name__ == "__main__":
    main()
