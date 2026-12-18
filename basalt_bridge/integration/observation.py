"""Interpret the Basalt read contract without inventing missing state."""

import secrets
import time
from dataclasses import dataclass
from functools import partial

from ..types import BasaltError, Capabilities, ErrorCode, ModelPhase, ModelState
from .http import BasaltClient, ReadRoute
from .models import input_modalities


@dataclass(frozen=True)
class Observation:
    models: tuple[ModelState, ...]
    selected: str | None
    external_sleep: bool | None = None
    capabilities: Capabilities | None = None
    registering: bool = False
    in_flight: int | None = None
    queued: int | None = None
    transitioning: bool | None = None


def _invalid(route: ReadRoute):
    return BasaltError(ErrorCode.RESPONSE, f"Missing or invalid fields in {route.value}.")


def _inconsistent(message):
    return BasaltError(ErrorCode.INCONSISTENT, message)


def _boolean(data, name, route, *, required=False):
    if name not in data and not required:
        return None
    value = data.get(name)
    if type(value) is not bool:
        raise _invalid(route)
    return value


def _startup(data, route, *, required=False):
    if "startup" not in data and not required:
        return None, ()
    value = data.get("startup")
    if not isinstance(value, dict) or value.get("state") not in ("starting", "ready"):
        raise _invalid(route)
    failed = value.get("failed")
    if not isinstance(failed, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("model"), str) or not row["model"]
        for row in failed
    ):
        raise _invalid(route)
    if any(name in value for name in ("checked", "total")):
        checked, total = value.get("checked"), value.get("total")
        if type(total) is not int or type(checked) is not int or not 0 <= len(failed) <= checked <= total:
            raise _invalid(route)
        if value["state"] == "ready" and checked != total and not failed:
            raise _inconsistent("Startup reports ready before registration has finished.")
    return value["state"], tuple(row["model"] for row in failed)


def _rows(value, route):
    if not isinstance(value, list):
        raise _invalid(route)
    rows = {}
    for row in value:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
            raise _invalid(route)
        if row["id"] in rows:
            raise _inconsistent("Model list has duplicate IDs.")
        rows[row["id"]] = row
    return rows


def _model_status(row, route):
    status = row.get("status")
    if status is None and "status" not in row:
        return None
    if not isinstance(status, dict) or not isinstance(status.get("value"), str):
        raise _invalid(route)
    return status["value"]


def _model(row, flags=None):
    route = ReadRoute.MODELS
    reported = _model_status(row, route)
    asleep = _boolean(row, "asleep", route)
    loaded = _boolean(row, "loaded", route)
    loading = _boolean(row, "loading", route)
    if flags is not None:
        row_flags = loaded, loading, asleep
        if any(observed is not None and observed != actual for observed, actual in zip(row_flags, flags)):
            raise _inconsistent("Model flags disagree between status and model list.")
        loaded, loading, asleep = flags
    if ((reported in ("unloaded", "failed") and (loaded or loading or asleep))
            or (reported == "loaded" and (loaded is False or loading is True))
            or (reported == "loading" and loading is False)):
        raise _inconsistent("Model state and flags disagree.")
    phase = {
        "starting": ModelPhase.REGISTERING,
        "failed": ModelPhase.ERROR,
        "unloaded": ModelPhase.UNLOADED if asleep is False else ModelPhase.UNKNOWN,
        "loading": ModelPhase.LOADING,
        "loaded": {True: ModelPhase.ASLEEP, False: ModelPhase.AWAKE}.get(asleep, ModelPhase.UNKNOWN),
    }.get(reported, ModelPhase.UNKNOWN)
    return ModelState(row["id"], phase, loaded, loading, asleep)


def _required(code, route):
    if code in (401, 403):
        raise BasaltError(ErrorCode.AUTH, f"Authentication rejected by {route.value}. Check the key.")
    if code in (404, 405, 501):
        raise BasaltError(ErrorCode.UNSUPPORTED, f"Required Basalt route {route.value} is unavailable.")
    if code not in (200, 503):
        raise _invalid(route)


def _string_list(value):
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(value)
    return None


def _section(data, name):
    value = data.get(name)
    return value if isinstance(value, dict) else {}


def _capabilities(get, row, deadline):
    extras = []
    for route in (ReadRoute.OPENAPI, ReadRoute.PROPS):
        try:
            code, body = get(route, min(deadline, time.monotonic() + 0.5))
            extras.append(body if code == 200 else {})
        except BasaltError:
            extras.append({})
    openapi, props = extras
    paths = openapi.get("paths")
    advertised = None
    if isinstance(openapi.get("openapi"), str) and isinstance(paths, dict):
        advertised = tuple(sorted(path for path, methods in paths.items()
                                  if path.startswith("/") and isinstance(methods, dict)))
    return Capabilities(
        openapi_routes=advertised,
        props_features=_string_list(_section(props, "basalt").get("capabilities")),
        input_modalities=input_modalities(row),
        reasoning_efforts=_string_list(_section(row, "reasoning").get("supported_efforts")),
        kv_formats=_string_list(_section(row, "kv").get("supported")),
    )


def observe(client: BasaltClient, deadline: float, *, managed_model: str | None = None,
            managed_vision="off", lazy=True, check=None, capabilities=True) -> Observation:
    get = client.get if check is None else partial(client.get, check=check)
    health, status, models = ReadRoute.HEALTH, ReadRoute.STATUS, ReadRoute.MODELS
    health_code, health_data = get(health, deadline, authenticated=False)
    _required(health_code, health)
    if health_data.get("service") != "basalt":
        raise BasaltError(ErrorCode.UNSUPPORTED, "The health endpoint does not identify Basalt.")
    health_phase = health_data.get("status")
    if (health_code, health_phase) not in ((200, "ok"), (503, "starting"), (503, "loading")):
        raise _invalid(health)

    if managed_model is not None:
        if _boolean(health_data, "api_key", health, required=True) is not True:
            raise BasaltError(ErrorCode.AUTH, "The managed endpoint does not advertise authentication.")
        bad_key = secrets.token_urlsafe(32)
        for route in (status, models):
            code, _ = get(route, deadline, authenticated=False, status_only=True)
            if code != 401:
                if code in (404, 405, 501):
                    _required(code, route)
                raise BasaltError(ErrorCode.AUTH, f"{route.value} must reject an unauthenticated read with 401.")
            code, _ = get(route, deadline, challenge=bad_key, status_only=True)
            if code != 401:
                raise BasaltError(ErrorCode.AUTH, f"{route.value} must reject an incorrect key with 401.")

    status_code, status_data = get(status, deadline)
    _required(status_code, status)
    list_code, list_data = get(models, deadline)
    _required(list_code, models)

    health_start, health_failed = _startup(health_data, health)
    status_start, status_failed = _startup(status_data, status, required=managed_model is not None and status_code == 200)
    failed = set(health_failed) | set(status_failed)
    if managed_model is not None and managed_model in failed:
        raise BasaltError(ErrorCode.REGISTRATION, "Basalt rejected the selected model during registration.")
    if health_phase == "starting" or health_start == "starting" or status_start == "starting":
        if list_code == 200:
            if list_data.get("object") != "list":
                raise _invalid(models)
            rows = _rows(list_data.get("data"), models)
            if managed_model in rows and _model_status(rows[managed_model], models) == "failed":
                raise BasaltError(ErrorCode.REGISTRATION, "Basalt rejected the selected model during registration.")
        return Observation(
            (ModelState(managed_model, ModelPhase.REGISTERING),) if managed_model is not None else (),
            managed_model, registering=True,
        )
    if status_code != 200 or list_code != 200:
        raise BasaltError(ErrorCode.UNREACHABLE, "A required Basalt read returned HTTP 503.")
    if status_data.get("service") != "basalt":
        raise _invalid(status)
    if list_data.get("object") != "list":
        raise _invalid(models)
    rows = _rows(list_data.get("data"), models)
    status_rows = _rows(status_data.get("models"), status)
    if rows.keys() != status_rows.keys():
        raise _inconsistent("Status and model list disagree on registered model IDs.")
    if "models" in list_data and _rows(list_data["models"], models) != rows:
        raise _inconsistent("The model list's two representations disagree.")

    selected = status_data.get("model")
    if not isinstance(selected, str) or selected not in rows:
        if managed_model is not None and managed_model not in rows:
            raise BasaltError(ErrorCode.REGISTRATION, "The selected model is missing after registration.")
        raise _invalid(status)
    if managed_model is not None and (selected != managed_model or len(rows) != 1):
        raise _inconsistent("The managed endpoints disagree with the configured single model.")
    flags = tuple(_boolean(status_data, name, status, required=True) for name in ("loaded", "loading", "asleep"))
    external_sleep = _boolean(status_data, "external_sleep", status)
    selected_state = _model(rows[selected], flags)
    status_state = _model(status_rows[selected], flags)
    if selected_state.phase is not status_state.phase:
        raise _inconsistent("Status and model list disagree on the selected model state.")
    if selected_state.phase in (ModelPhase.UNKNOWN, ModelPhase.REGISTERING):
        raise _invalid(models)
    if managed_model is not None:
        if selected_state.phase is ModelPhase.ERROR:
            raise BasaltError(ErrorCode.REGISTRATION, "The selected model has failed.")
        if lazy and (selected_state.phase is not ModelPhase.UNLOADED or flags != (False, False, False)):
            raise _inconsistent("Managed lazy registration did not leave the selected model unloaded.")
        if health_data.get("model") != selected:
            raise _inconsistent("Health reports a different model.")
        if (_boolean(health_data, "loaded", health, required=True) != flags[0]
                or _boolean(health_data, "loading", health, required=True) != flags[1]):
            raise _inconsistent("Health disagrees with the model status.")
        images = _boolean(health_data, "images", health)
        if managed_vision == "dynamic":
            if images is not True or "image" not in (input_modalities(rows[selected]) or ()):
                raise BasaltError(ErrorCode.UNSUPPORTED, "The selected Managed model did not advertise enabled dynamic Vision.")
        elif images or "image" in (input_modalities(rows[selected]) or ()):
            raise _inconsistent("Managed Basalt advertises images with Vision set to off.")
        if lazy and external_sleep is True:
            raise _inconsistent("Managed lazy registration unexpectedly has an external GPU hold.")
    states = []
    for name, row in rows.items():
        if name == selected:
            states.append(selected_state)
            continue
        state = _model(row)
        if state != _model(status_rows[name]):
            raise _inconsistent("Status and model list disagree on a registered model.")
        states.append(state)
    activity = _section(status_data, "activity").get("in_flight")
    concurrency = _section(status_data, "concurrency")
    queued_parts = tuple(concurrency.get(name) for name in ("running", "queued", "preempted"))
    in_flight = activity if type(activity) is int and activity >= 0 else None
    queued = max(queued_parts) if all(type(n) is int and n >= 0 for n in queued_parts) else None
    if "swap" in status_data and "swap" in health_data:
        transitioning = flags[1] or any(part["swap"] is not None for part in (status_data, health_data))
    else:
        transitioning = None
    caps = _capabilities(get, rows[selected], deadline) if capabilities else None
    return Observation(tuple(states), selected, external_sleep, caps, in_flight=in_flight,
                       queued=queued, transitioning=transitioning)


def external_activity(client, model_id, deadline):
    """Read diagnostic activity without treating it as the outcome of our request."""
    try:
        code, status = client.get(ReadRoute.STATUS, deadline)
    except BasaltError:
        return "Basalt status unavailable."
    if code != 200 or status.get("service") != "basalt":
        return "Basalt status unavailable."
    if status.get("model") != model_id:
        return "Basalt status covers another model."
    activity, concurrency = status.get("activity"), status.get("concurrency")
    if isinstance(activity, dict) and isinstance(concurrency, dict):
        active, queued = activity.get("in_flight"), concurrency.get("queued")
        if all(type(count) is int and 0 <= count <= 2**31 - 1 for count in (active, queued)):
            return f"Basalt aggregate status in_flight={active}, queued={queued}."
    return "Basalt aggregate activity unavailable."
