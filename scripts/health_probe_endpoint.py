"""Resolve static Health request identity from Registry's reviewed policy."""

from urllib.parse import urlsplit

KORAD_SOURCE = "https://www.data.go.kr/data/15004206/openapi.do"
KORAD_ROOT = "/openapi/service/weatherMoniterSvc"
KORAD_METHOD = KORAD_ROOT + "/getWeatherMoniterDataList"
KORAD_CORRECTION = {
    "source_path": KORAD_ROOT,
    "request_path": KORAD_METHOD,
    "source": KORAD_SOURCE,
    "upstream_operation_seq": "6836",
}

SSIS_RESOURCE_CANARY_ID = "dpr-op-00000004"
SSIS_RESOURCE_DATASET_ID = "15001839"
SSIS_RESOURCE_SOURCE = "https://www.data.go.kr/data/15001839/openapi.do"
SSIS_RESOURCE_V1_PATH = "/B554287/resrceInfoInqireService/getPrvateResrcByProvdServiceInfoInqire"
SSIS_RESOURCE_V2_PATH = "/B554287/resrceInfoInqireService2/getPrvateResrcByProvdServiceInfoInqire2"
SSIS_RESOURCE_V2_CORRECTION = {
    "source_path": SSIS_RESOURCE_V1_PATH,
    "request_path": SSIS_RESOURCE_V2_PATH,
    "scheme": "https",
    "source": SSIS_RESOURCE_SOURCE,
    "upstream_operation_seq": "26193",
}


def ssis_resource_uses_native_v2(dataset_id: str, upstream_seq: str, raw_endpoint: str) -> bool:
    """Distinguish the two reviewed SSIS source identities, not just their request path."""
    if dataset_id == SSIS_RESOURCE_DATASET_ID:
        # The verified catalogue migration now declares the reviewed request
        # directly. The exact route is authoritative even if its sequence changes.
        if raw_endpoint == "https://apis.data.go.kr" + SSIS_RESOURCE_V2_PATH:
            return True
        if (upstream_seq, raw_endpoint) == (
            SSIS_RESOURCE_V2_CORRECTION["upstream_operation_seq"], "http://apis.data.go.kr" + SSIS_RESOURCE_V1_PATH,
        ):
            return False
    raise ValueError("SSIS source operation differs from the reviewed identity")


def validate_operation_sequence_pins(
    selection: dict, upstream_seq: str, *, native_ssis_v2: bool = False,
) -> None:
    """Check each supplied pin; on native SSIS v2 the reviewed v1 fallback is inactive."""
    correction = selection.get("endpoint_correction")
    if correction is not None and not isinstance(correction, dict):
        raise ValueError("Health endpoint correction must be an object")
    field = "upstream_operation_seq"
    for prefix, record in (("", selection), ("endpoint_correction.", correction)):
        if record is None or field not in record:
            continue
        pin = record[field]
        if not isinstance(pin, str) or not pin or any(char.isspace() for char in pin):
            raise ValueError(f"legacy canary {prefix}{field} must be a nonempty sequence string")
        if prefix and native_ssis_v2 and correction == SSIS_RESOURCE_V2_CORRECTION:
            continue
        if pin != upstream_seq:
            raise ValueError(f"legacy canary {prefix}{field} does not match source operation key")


def resolve_endpoint(selection: dict, dataset: dict, operation: dict) -> dict:
    return resolve_source_endpoint(
        selection, dataset["id"], str(operation["source"]["raw"]["operation_seq"]), operation["endpoint"],
    )


def resolve_source_endpoint(selection: dict, dataset_id: str, upstream_seq: str, raw_endpoint: str) -> dict:
    parsed = urlsplit(raw_endpoint)
    correction = selection.get("endpoint_correction")
    # As in the existing catalog projection, source query values are excluded.
    # Only the separately reviewed bounded parameter policy supplies parameters.
    # In particular, never carry source credentials into a Health request.
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.netloc != parsed.hostname
        or not parsed.path.startswith("/")
        or parsed.path.startswith("//")
        or parsed.fragment
        or any(character in raw_endpoint for character in "\\\r\n")
    ):
        raise ValueError("Health source endpoint must have an explicit HTTP(S) authority and pure operation path")
    endpoint = {"scheme": parsed.scheme, "host": parsed.hostname, "path": parsed.path}
    if selection.get("operation_id") == "dpr-op-00000007" and dataset_id == "15004206" and parsed.hostname == "www.korad.or.kr" and parsed.path == KORAD_ROOT and correction is None:
        raise ValueError("KORAD service-root selection requires its reviewed operation correction")
    is_ssis = selection.get("operation_id") == SSIS_RESOURCE_CANARY_ID
    native_v2 = is_ssis and ssis_resource_uses_native_v2(dataset_id, upstream_seq, raw_endpoint)
    validate_operation_sequence_pins(selection, upstream_seq, native_ssis_v2=native_v2)
    if is_ssis:
        if correction is not None and correction != SSIS_RESOURCE_V2_CORRECTION:
            raise ValueError("Health endpoint correction differs from the reviewed identity")
        if native_v2:
            # Preserve the legacy policy for snapshots still carrying v1, but
            # never report an applied correction on a native v2 operation.
            return endpoint
        if correction is None:
            raise ValueError("SSIS resource v1 selection requires its reviewed v2 operation correction")
        return {
            **endpoint,
            "scheme": "https",
            "path": SSIS_RESOURCE_V2_PATH,
            "source_path": SSIS_RESOURCE_V1_PATH,
            "correction_source": SSIS_RESOURCE_SOURCE,
        }
    if correction is not None:
        if (
            correction == KORAD_CORRECTION
            and selection.get("operation_id") == "dpr-op-00000007"
            and dataset_id == "15004206"
            and upstream_seq == "6836"
            and parsed.hostname == "www.korad.or.kr"
            and parsed.path in {KORAD_ROOT, KORAD_METHOD}
        ):
            endpoint.update(path=KORAD_METHOD, source_path=parsed.path, correction_source=KORAD_SOURCE)
            return endpoint
        raise ValueError("Health endpoint correction differs from the reviewed identity")
    return endpoint
