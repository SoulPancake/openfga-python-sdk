"""Exposes the Python SDK's sync client over the conformance adapter protocol.

Same protocol and operations as ../adapter.py, which serves the async client.
Each call runs on the HTTP server's request thread. The sync client takes no
per-call timeout, so the adapter doesn't offer the `timeout` capability.
Only the SDK's public API is used.
"""

import itertools
import os
import sys
import threading


sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import adapter as shared  # noqa: E402

from openfga_sdk.client import ClientConfiguration  # noqa: E402
from openfga_sdk.client.models import (  # noqa: E402
    ClientCheckRequest,
    ClientListObjectsRequest,
    ClientWriteRequest,
)
from openfga_sdk.configuration import RetryParams  # noqa: E402
from openfga_sdk.credentials import CredentialConfiguration, Credentials  # noqa: E402
from openfga_sdk.models import CreateStoreRequest, ReadRequestTupleKey  # noqa: E402
from openfga_sdk.sync import OpenFgaClient  # noqa: E402


check_keys = shared.check_keys
Unsupported = shared.Unsupported
tuples = shared.tuples
raw_args = shared.raw_args

CAPABILITIES = [c for c in shared.CAPABILITIES if c != "timeout"]


def new_client(cfg):
    check_keys("config", cfg, shared.CONFIG_KEYS)
    credentials = None
    if (creds := cfg.get("credentials")) is not None:
        check_keys("config", creds, shared.CREDENTIALS_KEYS)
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
                **shared.ratio_kwargs(creds),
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
    configuration.is_valid()
    return OpenFgaClient(configuration)


# Each operation checks its args and returns a function that makes the call.


def check(fga, args, opts):
    check_keys("args", args, {"tuple_key"})
    body = ClientCheckRequest(**args["tuple_key"])
    return lambda: fga.check(body, opts)


def write(fga, args, opts):
    check_keys("args", args, {"writes", "deletes"})
    body = ClientWriteRequest(
        writes=tuples(args.get("writes")), deletes=tuples(args.get("deletes"))
    )

    def run():
        fga.write(body, opts)
        return {}

    return run


def read(fga, args, opts):
    check_keys("args", args, {"tuple_key"})
    body = ReadRequestTupleKey(**args.get("tuple_key", {}))
    return lambda: fga.read(body, opts)


def create_store(fga, args, opts):
    check_keys("args", args, {"name"})
    body = CreateStoreRequest(name=args["name"])
    return lambda: fga.create_store(body, opts)


def write_authorization_model(fga, args, opts):
    check_keys("args", args, {"schema_version", "type_definitions", "conditions"})
    return lambda: fga.write_authorization_model(args, opts)


def streamed_list_objects(fga, args, opts):
    check_keys("args", args, {"type", "relation", "user"})
    body = ClientListObjectsRequest(
        user=args["user"], relation=args["relation"], type=args["type"]
    )
    return lambda: {
        "objects": [r.object for r in fga.streamed_list_objects(body, opts)]
    }


def raw_request(fga, args, opts):
    kwargs = raw_args(args)

    def run():
        response = fga.execute_api_request(**kwargs)
        return {"status": response.status, "body": response.body}

    return run


def raw_request_streamed(fga, args, opts):
    kwargs = raw_args(args)
    return lambda: {"results": list(fga.execute_streamed_api_request(**kwargs))}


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


class Adapter:
    def __init__(self):
        self.lock = threading.Lock()
        self.ids = itertools.count(1)
        self.clients = {}
        self.baselines = {}

    def create(self, cfg):
        try:
            fga = new_client(cfg)
        except Unsupported:
            raise
        except Exception as err:
            return {"error": shared.to_error(err)}
        with self.lock:
            client_id = str(next(self.ids))
            self.clients[client_id] = fga
            self.baselines[client_id] = shared.MetricBaseline(cfg)
        return {"id": client_id}

    def call(self, client_id, op_name, request):
        with self.lock:
            fga = self.clients.get(client_id)
        if fga is None:
            raise LookupError(f"unknown client {client_id}")
        if op_name == "read_metric":
            check_keys("request", request, {"args"})
            return {"result": self.baselines[client_id].read(request.get("args") or {})}
        op = OPERATIONS.get(op_name)
        if op is None:
            raise Unsupported(f"unsupported operation {op_name}")
        check_keys("request", request, {"args"})
        args = dict(request.get("args") or {})
        store_id = args.pop("store_id", None)
        opts = None
        if "authorization_model_id" in args:
            opts = {"authorization_model_id": args.pop("authorization_model_id")}
        try:
            call = op(fga, args, opts)
        except (KeyError, TypeError) as err:
            raise Unsupported(f"bad args for {op_name}: {err!r}") from err
        if store_id is not None:
            fga.set_store_id(store_id)
        try:
            return {"result": shared.to_json(call())}
        except Exception as err:
            return {"error": shared.to_error(err)}

    def delete(self, client_id):
        with self.lock:
            fga = self.clients.pop(client_id, None)
            self.baselines.pop(client_id, None)
        if fga is not None:
            fga.close()
        return {}


class Handler(shared.Handler):
    def do_GET(self):
        self.route(
            lambda parts: (
                {"capabilities": CAPABILITIES} if parts == ["capabilities"] else None
            )
        )


def main():
    shared.install_metric_reader()
    Handler.adapter = Adapter()
    shared.Server(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()


if __name__ == "__main__":
    main()
