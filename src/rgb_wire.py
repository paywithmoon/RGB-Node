"""Adapt rgb-lib records to the HTTP fields consumed by Moon and the worker.

rgb-lib 0.3.0b8 generates its records as ``@dataclass`` classes with no
declared fields, so FastAPI's encoder turns every one of them into ``{}``.
Every route therefore returns ``plain(...)`` output, which rebuilds the JSON
the 0.3.0b10 node sent (the record's attributes, recursively).

Enums whose numbers changed between rgb-lib versions are mapped by NAME to the
numbers the 0.3.0b10 node sent. Never send a raw rgb-lib enum number for them:
in 0.3.0b8 ``TransferStatus`` value 2 is ``WAITING_SAFE_HEIGHT``, and Moon
credits a payment when it reads status 2.
"""

import enum

from rgb_lib import (
    Assignment,
    RgbRejectListInfo,
    TransactionType,
    TransferKind,
    TransferStatus,
    WalletTransactionType,
)


# Legacy (0.3.0b10) wire codes: 0 WaitingCounterparty, 1 WaitingConfirmations,
# 2 Settled, 3 Failed. Only SETTLED may map to 2.
TRANSFER_STATUS = {
    TransferStatus.INITIATED: 0,
    TransferStatus.WAITING_COUNTERPARTY: 0,
    TransferStatus.WAITING_SAFE_HEIGHT: 1,
    TransferStatus.WAITING_BROADCAST: 1,
    TransferStatus.WAITING_CONFIRMATIONS: 1,
    TransferStatus.SETTLED: 2,
    TransferStatus.FAILED: 3,
}
LEGACY_SETTLED = 2

TRANSFER_KIND = {
    TransferKind.ISSUANCE: 0,
    TransferKind.RECEIVE_BLIND: 1,
    TransferKind.RECEIVE_WITNESS: 2,
    TransferKind.SEND: 3,
    TransferKind.INFLATION: 4,
    TransferKind.BURN: 5,
    TransferKind.LINK: 6,
    TransferKind.MINT: 7,
}

# 0.3.0b10 sent RgbSend 0, Drain 1, CreateUtxos 2, User 3. 0.3.0b8 split User
# into SendBtc and Incoming. Moon's UTXO refill matches CreateUtxos = 2.
TRANSACTION_TYPE = {
    TransactionType.RGB_SEND: 0,
    TransactionType.DRAIN: 1,
    TransactionType.CREATE_UTXOS: 2,
    TransactionType.SEND_BTC: 3,
    TransactionType.INCOMING: 4,
}

# Pending vanilla PSBTs carry rgb-lib's WalletTransactionType, whose raw
# CREATE_UTXOS is 0 (RgbSend's number above). Send the listtransactions numbers.
WALLET_TRANSACTION_TYPE = {
    WalletTransactionType.CREATE_UTXOS: TRANSACTION_TYPE[TransactionType.CREATE_UTXOS],
    WalletTransactionType.DRAIN: TRANSACTION_TYPE[TransactionType.DRAIN],
    WalletTransactionType.SEND_BTC: TRANSACTION_TYPE[TransactionType.SEND_BTC],
}

# Name-mapped enums: plain() never falls back to their raw value.
_NAMED_ENUMS = {
    TransferStatus: TRANSFER_STATUS,
    TransferKind: TRANSFER_KIND,
    TransactionType: TRANSACTION_TYPE,
    WalletTransactionType: WALLET_TRANSACTION_TYPE,
}

# Fungible keeps the 0.3.0b10 shape {"amount": n} with no "type"; Moon counts
# an assignment without a type as fungible. Every other kind carries a type,
# so Moon never credits it.
_ASSIGNMENT_TYPES = (
    ("is_non_fungible", "NonFungible"),
    ("is_inflation_right", "InflationRight"),
    ("is_link_right", "LinkRight"),
    ("is_mint_right", "MintRight"),
    ("is_any", "Any"),
)


def assignment(value):
    if value is None:
        return None
    if value.is_fungible():
        return {"amount": value.amount}
    for check, name in _ASSIGNMENT_TYPES:
        if getattr(value, check)():
            result = {"type": name}
            if hasattr(value, "amount"):
                result["amount"] = value.amount
            return result
    raise TypeError("Unknown assignment variant")


def send_amount(requested, invoice_assignment):
    """Units to send for /wallet/sendbegin.

    The request's amount wins. With no amount (Moon's sweep sends only the
    invoice), use the invoice's own fungible amount. Return None when neither
    gives one; the route then refuses the send.
    """
    if requested is not None:
        return requested
    if invoice_assignment is not None and invoice_assignment.is_fungible():
        return invoice_assignment.amount
    return None


def plain(value):
    """Turn an rgb-lib value into JSON-ready data, as the 0.3.0b10 node did."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, Assignment):
        return assignment(value)
    if isinstance(value, enum.Enum):
        named = _NAMED_ENUMS.get(type(value))
        if named is not None:
            return named[value]
        return value.value
    if getattr(type(value), "__module__", "") == "rgb_lib.rgb_lib" and hasattr(value, "__dict__"):
        return {key: plain(item) for key, item in vars(value).items() if not key.startswith("_")}
    raise TypeError(f"Cannot serialize {type(value).__name__}")


def transfer(record):
    return {
        "idx": record.idx,
        "batch_transfer_idx": record.batch_transfer_idx,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "status": TRANSFER_STATUS[record.status],
        "requested_assignment": assignment(record.requested_assignment),
        "assignments": [assignment(item) for item in record.assignments],
        "kind": TRANSFER_KIND[record.kind],
        "txid": record.txid,
        "recipient_id": record.recipient_id,
        "receive_utxo": plain(record.receive_utxo),
        "change_utxo": plain(next(iter(record.change_utxos), None)),
        "expiration": record.expiration_timestamp,
        "transport_endpoints": plain(record.transport_endpoints),
        "invoice_string": record.invoice_string,
        "consignment_path": record.consignment_path,
    }


def refresh_result(refreshed):
    return {
        idx: {
            "updated_status": TRANSFER_STATUS.get(record.updated_status),
            "failure": {"error": type(record.failure).__name__} if record.failure else None,
        }
        for idx, record in refreshed.items()
    }


def decoded_invoice(invoice):
    return {
        "recipient_id": invoice.recipient_id,
        "asset_schema": plain(invoice.asset_schema),
        "asset_id": invoice.asset_id,
        "assignment": assignment(invoice.assignment),
        "assignment_name": invoice.assignment_name,
        "amount": invoice.assignment.amount if invoice.assignment.is_fungible() else None,
        "network": plain(invoice.network),
        "expiration_timestamp": invoice.expiration_timestamp,
        "transport_endpoints": plain(invoice.transport_endpoints),
    }


def ifa_asset(asset):
    reject_list = asset.reject_list
    return {
        **plain(asset),
        "reject_list_url": reject_list.url if isinstance(reject_list, RgbRejectListInfo.URL) else None,
    }
