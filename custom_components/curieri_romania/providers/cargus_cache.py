"""Cache local, per cont, pentru snapshoturile Cargus confirmate."""
from __future__ import annotations

from datetime import datetime
import hashlib
import logging
import time
from typing import Any

from homeassistant.helpers.storage import Store

from ..const import DOMAIN
from ..models import Parcel, ParcelDirection, ParcelEvent
from ..status import NormalizedStatus

_LOGGER = logging.getLogger(__name__)
CACHE_MAX_AGE = 7 * 86400
CACHE_MAX_PARCELS = 500
CACHE_MAX_EVENTS = 100

# Doar campurile normalizate utilizate de panel. Nu pastram raspunsuri
# brute, credentiale, telefoane de curier sau coduri de ridicare.
_TEXT_FIELDS = ("original_status", "sender", "recipient", "current_location",
                "locker_name", "delivery_time_window", "delivery_point_address")
_DATE_FIELDS = ("last_update", "estimated_delivery", "delivered_at", "pin_expiration_at")
_BOOL_FIELDS = ("is_locker", "is_pickup_point", "is_return")


def _date(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _serialize(parcel: Parcel) -> dict[str, Any]:
    debug = parcel.raw.get("debug_source", {})
    return {
        "awb": parcel.awb,
        "direction": parcel.direction.value,
        "status": parcel.normalized_status.value,
        **{name: getattr(parcel, name) for name in _TEXT_FIELDS + _BOOL_FIELDS},
        **{name: getattr(parcel, name).isoformat() if getattr(parcel, name) else None for name in _DATE_FIELDS},
        "cash_on_delivery": parcel.cash_on_delivery,
        "details_present": bool(debug.get("details_present")) if isinstance(debug, dict) else False,
        "summary_key": debug.get("summary_key") if isinstance(debug, dict) else None,
        "events": [{
            "status": event.status,
            "normalized_status": event.normalized_status.value,
            "status_id": event.status_id,
            "location": event.location,
            "event_time": event.event_time.isoformat() if event.event_time else None,
        } for event in parcel.events[-CACHE_MAX_EVENTS:]],
    }


def _deserialize(item: Any) -> Parcel | None:
    if not isinstance(item, dict) or not isinstance(item.get("awb"), str) or not item["awb"]:
        return None
    try:
        events = []
        raw_events = item.get("events")
        for event in raw_events[-CACHE_MAX_EVENTS:] if isinstance(raw_events, list) else []:
            if not isinstance(event, dict):
                continue
            events.append(ParcelEvent(
                status=_text(event.get("status")),
                normalized_status=NormalizedStatus(event.get("normalized_status", "necunoscut")),
                status_id=event.get("status_id") if isinstance(event.get("status_id"), int) else None,
                location=_text(event.get("location")),
                event_time=_date(event.get("event_time")),
            ))
        amount = item.get("cash_on_delivery")
        return Parcel(
            awb=item["awb"], courier="Cargus",
            direction=ParcelDirection(item.get("direction", "unknown")),
            normalized_status=NormalizedStatus(item.get("status", "necunoscut")),
            **{name: _text(item.get(name)) for name in _TEXT_FIELDS},
            **{name: _date(item.get(name)) for name in _DATE_FIELDS},
            **{name: item.get(name) is True for name in _BOOL_FIELDS},
            cash_on_delivery=amount if isinstance(amount, (int, float)) else None,
            events=tuple(events),
            raw={"debug_source": {
                "provider": "cargus", "details_present": item.get("details_present") is True,
                "cached": True, "summary_key": _text(item.get("summary_key")),
            }},
        )
    except (TypeError, ValueError):
        return None


def _store(hass, entry_id):
    return Store(hass, 1, f"{DOMAIN}_cargus_cache_{entry_id}", private=True)


class CargusParcelCache:
    """Snapshot limitat ca dimensiune si varsta, separat pe cont."""

    def __init__(self, hass, entry_id: str, phone: str):
        self._store = _store(hass, entry_id)
        self._identity = hashlib.sha256(f"{entry_id}|{phone}".encode()).hexdigest()

    async def async_load(self) -> tuple[list[Parcel] | None, float | None]:
        try:
            data = await self._store.async_load()
            if not isinstance(data, dict) or data.get("identity") != self._identity:
                return None, None
            saved = data.get("saved_at")
            if not isinstance(saved, (int, float)) or not 0 <= time.time() - saved <= CACHE_MAX_AGE:
                return None, None
            items = data.get("parcels")
            if not isinstance(items, list):
                return None, None
            parcels = [parcel for item in items[:CACHE_MAX_PARCELS] if (parcel := _deserialize(item)) is not None]
            return parcels, float(saved)
        except Exception as err:
            _LOGGER.debug("Cache Cargus indisponibil (%s).", type(err).__name__)
            return None, None

    async def async_save(self, parcels: list[Parcel], saved_at: float) -> None:
        try:
            # Coletele active au prioritate daca snapshotul depaseste limita.
            ordered = sorted(parcels, key=lambda p: p.is_final)
            await self._store.async_save({
                "identity": self._identity, "saved_at": saved_at,
                "parcels": [_serialize(p) for p in ordered[:CACHE_MAX_PARCELS]],
            })
        except Exception as err:
            _LOGGER.debug("Cache Cargus nu a putut fi salvat (%s).", type(err).__name__)


async def async_remove_cargus_cache(hass, entry_id: str) -> None:
    await _store(hass, entry_id).async_remove()
