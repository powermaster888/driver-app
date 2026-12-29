"""Thin wrapper around Odoo XML-RPC. All Odoo complexity lives here."""
import http.client
import logging
import time
import xmlrpc.client
from datetime import datetime, timedelta, timezone

from app.config import settings

logger = logging.getLogger(__name__)

# Simple in-memory cache with TTL
_cache: dict[str, tuple[float, any]] = {}
CACHE_TTL = 30  # seconds

HKT = timezone(timedelta(hours=8))

# Odoo ORM methods that only read data. Anything else is treated as a write.
READ_ONLY_METHODS = frozenset({
    "search",
    "search_read",
    "search_count",
    "read",
    "fields_get",
    "name_search",
    "name_get",
    "read_group",
    "default_get",
    "check_access_rights",
    "exists",
})

# Transient transport failures that may be retried for read-only calls.
TRANSIENT_ERRORS = (ConnectionError, OSError, xmlrpc.client.ProtocolError)


def _cache_get(key: str):
    if key in _cache:
        ts, val = _cache[key]
        if time.time() - ts < CACHE_TTL:
            return val
        del _cache[key]
    return None


def _cache_set(key: str, val):
    _cache[key] = (time.time(), val)


def classify_rpc(method: str) -> str:
    """Return 'read' for read-only Odoo methods, otherwise 'write'."""
    if method == "authenticate" or method in READ_ONLY_METHODS:
        return "read"
    return "write"


def _hkt_timestamp() -> str:
    return datetime.now(HKT).isoformat(timespec="milliseconds")


def _rpc_status(exc: BaseException | None = None, http_status: int | None = None) -> str:
    """HTTP status on success, otherwise HTTP code or error type. Never includes payloads."""
    if exc is None:
        return str(http_status if http_status is not None else 200)
    if isinstance(exc, xmlrpc.client.ProtocolError):
        return str(exc.errcode)
    return type(exc).__name__


def _log_rpc(*, timestamp_hkt: str, model: str, method: str, kind: str,
             duration_ms: float, retries: int, status: str) -> None:
    # Credentials, domains, and write payloads are intentionally omitted.
    logger.info(
        "odoo_rpc timestamp_hkt=%s model=%s method=%s kind=%s duration_ms=%.1f retries=%s status=%s",
        timestamp_hkt,
        model,
        method,
        kind,
        duration_ms,
        retries,
        status,
    )


class TimeoutTransport(xmlrpc.client.Transport):
    """HTTP XML-RPC transport with an explicit socket timeout and no blind retry."""

    def __init__(self, timeout: float, use_datetime=False, use_builtin_types=False, *, headers=()):
        super().__init__(use_datetime=use_datetime, use_builtin_types=use_builtin_types, headers=headers)
        self.timeout = timeout
        self.last_status: int | None = None

    def make_connection(self, host):
        if self._connection and host == self._connection[0]:
            conn = self._connection[1]
            conn.timeout = self.timeout
            return conn
        chost, self._extra_headers, _x509 = self.get_host_info(host)
        conn = http.client.HTTPConnection(chost, timeout=self.timeout)
        self._connection = host, conn
        return conn

    def request(self, host, handler, request_body, verbose=False):
        # xmlrpc.client retries RemoteDisconnected / reset connections once.
        # That retry is unsafe for writes, so the application layer decides.
        return self.single_request(host, handler, request_body, verbose)

    def single_request(self, host, handler, request_body, verbose=False):
        self.last_status = None
        try:
            http_conn = self.send_request(host, handler, request_body, verbose)
            resp = http_conn.getresponse()
            self.last_status = resp.status
            if resp.status == 200:
                self.verbose = verbose
                return self.parse_response(resp)
        except xmlrpc.client.Fault:
            raise
        except Exception:
            self.close()
            raise

        if resp.getheader("content-length", ""):
            resp.read()
        raise xmlrpc.client.ProtocolError(
            host + handler,
            resp.status,
            resp.reason,
            dict(resp.getheaders()),
        )


class TimeoutSafeTransport(xmlrpc.client.SafeTransport):
    """HTTPS XML-RPC transport with an explicit socket timeout and no blind retry."""

    def __init__(self, timeout: float, use_datetime=False, use_builtin_types=False, *, headers=(), context=None):
        super().__init__(
            use_datetime=use_datetime,
            use_builtin_types=use_builtin_types,
            headers=headers,
            context=context,
        )
        self.timeout = timeout
        self.last_status: int | None = None

    def make_connection(self, host):
        if self._connection and host == self._connection[0]:
            conn = self._connection[1]
            conn.timeout = self.timeout
            return conn
        if not hasattr(http.client, "HTTPSConnection"):
            raise NotImplementedError("your version of http.client doesn't support HTTPS")
        chost, self._extra_headers, x509 = self.get_host_info(host)
        conn = http.client.HTTPSConnection(
            chost, timeout=self.timeout, context=self.context, **(x509 or {})
        )
        self._connection = host, conn
        return conn

    def request(self, host, handler, request_body, verbose=False):
        # xmlrpc.client retries RemoteDisconnected / reset connections once.
        # That retry is unsafe for writes, so the application layer decides.
        return self.single_request(host, handler, request_body, verbose)

    def single_request(self, host, handler, request_body, verbose=False):
        self.last_status = None
        try:
            http_conn = self.send_request(host, handler, request_body, verbose)
            resp = http_conn.getresponse()
            self.last_status = resp.status
            if resp.status == 200:
                self.verbose = verbose
                return self.parse_response(resp)
        except xmlrpc.client.Fault:
            raise
        except Exception:
            self.close()
            raise

        if resp.getheader("content-length", ""):
            resp.read()
        raise xmlrpc.client.ProtocolError(
            host + handler,
            resp.status,
            resp.reason,
            dict(resp.getheaders()),
        )


def make_transport(url: str, timeout: float):
    """Build an HTTP or HTTPS transport that enforces the given timeout."""
    if url.lower().startswith("https://"):
        return TimeoutSafeTransport(timeout)
    return TimeoutTransport(timeout)


DELIVERY_PICKING_TYPES = [2, 8, 13, 50]
COD_PAYMENT_TERMS = {11: "cash", 12: "cheque"}
WAREHOUSE_NAMES = {2: "HQ", 8: "KT", 13: "YL", 50: "TP"}


class OdooClient:
    def __init__(self):
        self.url = settings.odoo_url
        self.db = settings.odoo_db
        self.username = settings.odoo_username
        self.api_key = settings.odoo_api_key
        self.timeout = float(settings.odoo_timeout)
        self._uid = None
        self._models = None
        self._common_transport = None
        self._object_transport = None

    def _proxy(self, path: str, transport_attr: str):
        transport = make_transport(self.url, self.timeout)
        setattr(self, transport_attr, transport)
        return xmlrpc.client.ServerProxy(f"{self.url}{path}", transport=transport)

    @property
    def uid(self):
        if self._uid is None:
            self._uid = self._authenticate()
        return self._uid

    @property
    def models(self):
        if self._models is None:
            self._models = self._proxy("/xmlrpc/2/object", "_object_transport")
        return self._models

    def _reset_connection(self):
        """Reset cached connection on failure."""
        self._uid = None
        self._models = None
        self._common_transport = None
        self._object_transport = None

    def _authenticate(self):
        def invoke():
            common = self._proxy("/xmlrpc/2/common", "_common_transport")
            return common.authenticate(self.db, self.username, self.api_key, {})

        return self._rpc_call("common", "authenticate", invoke, transport_attr="_common_transport")

    def _rpc_call(self, model, method, invoke, transport_attr: str):
        """Run one XML-RPC call with timeout, latency logging, and read-only retry."""
        kind = classify_rpc(method)
        retries_allowed = 1 if kind == "read" else 0
        attempt = 0

        while True:
            timestamp_hkt = _hkt_timestamp()
            started = time.perf_counter()
            try:
                result = invoke()
                duration_ms = (time.perf_counter() - started) * 1000
                transport = getattr(self, transport_attr, None)
                http_status = getattr(transport, "last_status", None) if transport is not None else None
                _log_rpc(
                    timestamp_hkt=timestamp_hkt,
                    model=model,
                    method=method,
                    kind=kind,
                    duration_ms=duration_ms,
                    retries=attempt,
                    status=_rpc_status(http_status=http_status),
                )
                return result
            except TRANSIENT_ERRORS as exc:
                duration_ms = (time.perf_counter() - started) * 1000
                _log_rpc(
                    timestamp_hkt=timestamp_hkt,
                    model=model,
                    method=method,
                    kind=kind,
                    duration_ms=duration_ms,
                    retries=attempt,
                    status=_rpc_status(exc),
                )
                # Drop the stale connection whether or not we retry.
                self._reset_connection()
                if attempt >= retries_allowed:
                    raise
                attempt += 1
            except Exception as exc:
                duration_ms = (time.perf_counter() - started) * 1000
                _log_rpc(
                    timestamp_hkt=timestamp_hkt,
                    model=model,
                    method=method,
                    kind=kind,
                    duration_ms=duration_ms,
                    retries=attempt,
                    status=_rpc_status(exc),
                )
                raise

    def execute(self, model, method, *args, **kwargs):
        """Execute an Odoo model method.

        Read-only methods retry once on transient connection / protocol errors.
        Write methods are never retried automatically: a 502/504 or dropped
        connection can arrive after Odoo has already committed the write.
        """
        def invoke():
            return self.models.execute_kw(
                self.db, self.uid, self.api_key, model, method, list(args), kwargs
            )

        return self._rpc_call(model, method, invoke, transport_attr="_object_transport")

    def search_read(self, model, domain, fields, **kwargs):
        return self.execute(model, "search_read", domain, fields=fields, **kwargs)

    def read(self, model, ids, fields):
        """Read with cache — partners and SOs rarely change."""
        if model in ("res.partner", "sale.order"):
            cache_key = f"read:{model}:{sorted(ids)}:{sorted(fields)}"
            cached = _cache_get(cache_key)
            if cached is not None:
                return cached
            result = self.execute(model, "read", ids, fields=fields)
            _cache_set(cache_key, result)
            return result
        return self.execute(model, "read", ids, fields=fields)

    def write(self, model, ids, vals):
        return self.execute(model, "write", ids, vals)

    def create(self, model, vals):
        return self.execute(model, "create", [vals])

    def get_driver_jobs(self, shipper_value, scope, use_cache=True):
        from datetime import datetime, timedelta, timezone
        domain = [
            ("picking_type_id", "in", DELIVERY_PICKING_TYPES),
            ("x_studio_shipper", "=", shipper_value),
        ]
        if scope == "today":
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d 00:00:00")
            tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d 00:00:00")
            domain += [("scheduled_date", ">=", today), ("scheduled_date", "<", tomorrow), ("state", "in", ["confirmed", "assigned"])]
        elif scope == "pending":
            domain += [("state", "in", ["confirmed", "assigned"])]
        elif scope == "recent":
            week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d 00:00:00")
            domain += [("state", "=", "done"), ("date_done", ">=", week_ago)]
        elif scope == "upcoming":
            tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d 00:00:00")
            week_ahead = (datetime.now(timezone.utc) + timedelta(days=8)).strftime("%Y-%m-%d 00:00:00")
            domain += [
                ("scheduled_date", ">=", tomorrow),
                ("scheduled_date", "<", week_ahead),
                ("state", "in", ["confirmed", "assigned"]),
            ]
        elif scope == "all":
            domain += [("state", "=", "done")]
            # No date filter — fetch all completed, limited to 100
        fields = ["name", "origin", "state", "partner_id", "scheduled_date", "sale_id", "x_studio_shipper", "x_studio_do_note", "note", "x_studio_actual_delivery_date", "x_studio_hapo", "x_studio_account_no", "x_studio_driver_status", "picking_type_id", "move_ids"]
        cache_key = f"jobs:{shipper_value}:{scope}"
        if use_cache:
            cached = _cache_get(cache_key)
            if cached is not None:
                return cached
        limit = 100 if scope == "all" else 0
        kwargs = {"order": "scheduled_date asc"}
        if limit:
            kwargs["limit"] = limit
        result = self.search_read("stock.picking", domain, fields, **kwargs)
        _cache_set(cache_key, result)
        return result

    def get_job_detail(self, picking_id, shipper_value):
        results = self.search_read("stock.picking", [("id", "=", picking_id), ("x_studio_shipper", "=", shipper_value)],
            ["name", "origin", "state", "partner_id", "scheduled_date", "sale_id", "x_studio_shipper", "x_studio_do_note", "note", "x_studio_actual_delivery_date", "x_studio_hapo", "x_studio_account_no", "x_studio_driver_status", "picking_type_id", "move_ids"])
        return results[0] if results else None

    def get_partner(self, partner_id):
        results = self.read("res.partner", [partner_id], ["display_name", "phone", "street", "street2", "partner_latitude", "partner_longitude"])
        return results[0] if results else {}

    def get_sale_order(self, sale_id):
        results = self.read("sale.order", [sale_id], ["name", "amount_total", "payment_term_id"])
        return results[0] if results else {}

    def get_move_lines(self, move_ids):
        moves = self.read("stock.move", move_ids, ["product_id", "product_uom_qty"])
        # Batch-fetch product barcodes
        product_ids = list({m["product_id"][0] for m in moves if m.get("product_id")})
        barcode_map: dict[int, str | None] = {}
        if product_ids:
            try:
                products = self.execute("product.product", "read", product_ids, fields=["barcode"])
                barcode_map = {p["id"]: p.get("barcode") or None for p in products}
            except Exception:
                pass
        for m in moves:
            pid = m["product_id"][0] if m.get("product_id") else None
            m["barcode"] = barcode_map.get(pid) if pid else None
        return moves

    def resolve_collection(self, sale_id):
        if not sale_id:
            return False, None, None
        so = self.get_sale_order(sale_id)
        if not so or not so.get("payment_term_id"):
            return False, None, None
        term_id = so["payment_term_id"][0]
        if term_id in COD_PAYMENT_TERMS:
            return True, COD_PAYMENT_TERMS[term_id], so.get("amount_total", 0)
        return False, None, None

    def mark_delivered(self, picking_id):
        from datetime import date

        # Read current state — reserve stock if not yet assigned
        picking = self.read("stock.picking", [picking_id], ["state"])
        if picking and picking[0].get("state") == "confirmed":
            self.execute("stock.picking", "action_assign", [picking_id])

        # Validate the picking
        result = self.execute("stock.picking", "button_validate", [picking_id])

        # Handle wizard response (Odoo may return an action dict for immediate transfer)
        if isinstance(result, dict) and result.get("res_model"):
            wizard_model = result["res_model"]
            wizard_id = result.get("res_id")
            if wizard_id:
                self.execute(wizard_model, "process", [wizard_id])
            else:
                # Create and process the wizard.
                # execute() already packs *args into the execute_kw argument list,
                # so create takes {} and process takes [wizard_id]. That restores
                # the original execute_kw payloads: [{}] and [[wizard_id]].
                context = result.get("context", {})
                wizard_id = self.execute(
                    wizard_model, "create", {}, context=context
                )
                self.execute(
                    wizard_model, "process", [wizard_id], context=context
                )

        # Set delivery date and status
        self.write("stock.picking", [picking_id], {
            "x_studio_actual_delivery_date": date.today().isoformat(),
            "x_studio_driver_status": "delivered",
        })

    def update_driver_status(self, picking_id, status, note=None):
        vals = {"x_studio_driver_status": status}
        if note:
            existing = self.read("stock.picking", [picking_id], ["x_studio_do_note"])
            existing_note = existing[0].get("x_studio_do_note") or "" if existing else ""
            vals["x_studio_do_note"] = f"{existing_note} | {note}" if existing_note else note
        self.write("stock.picking", [picking_id], vals)

    def save_cash_collection(self, picking_id, amount, method, reference):
        from datetime import datetime, timezone
        self.write("stock.picking", [picking_id], {
            "x_studio_cash_amount": amount, "x_studio_cash_method": method,
            "x_studio_cash_reference": reference,
            "x_studio_cash_collected_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        })

    def create_attachment(self, picking_id, filename, data_b64, mimetype):
        return self.create("ir.attachment", {"name": filename, "res_model": "stock.picking", "res_id": picking_id, "datas": data_b64, "mimetype": mimetype})

    def save_signature(self, picking_id, signature_b64):
        self.write("stock.picking", [picking_id], {"signature": signature_b64})


odoo = OdooClient()
