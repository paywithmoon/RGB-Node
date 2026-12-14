"""Adapt rgb-lib records to the HTTP fields consumed by Moon and the worker."""

from rgb_lib import Assignment, RgbRejectListInfo, TransferKind, TransferStatus


TRANSFER_STATUS = {
    TransferStatus.INITIATED: 0,
    TransferStatus.WAITING_COUNTERPARTY: 0,
    TransferStatus.WAITING_SAFE_HEIGHT: 1,
    TransferStatus.WAITING_BROADCAST: 1,
    TransferStatus.WAITING_CONFIRMATIONS: 1,
    TransferStatus.SETTLED: 2,
    TransferStatus.FAILED: 3,
}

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


def _assignment(assignment):
    if assignment is None:
        return None
    if isinstance(assignment, Assignment.FUNGIBLE):
        return {"amount": assignment.amount}
    if isinstance(assignment, Assignment.INFLATION_RIGHT):
        return {"type": "InflationRight", "amount": assignment.amount}
    return {"type": type(assignment).__name__}


def transfer(record):
    return {
        "idx": record.idx,
        "batch_transfer_idx": record.batch_transfer_idx,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "status": TRANSFER_STATUS[record.status],
        "requested_assignment": _assignment(record.requested_assignment),
        "assignments": [_assignment(assignment) for assignment in record.assignments],
        "kind": TRANSFER_KIND[record.kind],
        "txid": record.txid,
        "recipient_id": record.recipient_id,
        "receive_utxo": record.receive_utxo,
        "change_utxo": next(iter(record.change_utxos), None),
        "expiration": record.expiration_timestamp,
        "transport_endpoints": record.transport_endpoints,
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
        "asset_schema": invoice.asset_schema,
        "asset_id": invoice.asset_id,
        "assignment": _assignment(invoice.assignment),
        "assignment_name": invoice.assignment_name,
        "amount": invoice.assignment.amount if isinstance(invoice.assignment, Assignment.FUNGIBLE) else None,
        "network": invoice.network,
        "expiration_timestamp": invoice.expiration_timestamp,
        "transport_endpoints": invoice.transport_endpoints,
    }


def ifa_asset(asset):
    reject_list = asset.reject_list
    return {
        **vars(asset),
        "reject_list_url": reject_list.url if isinstance(reject_list, RgbRejectListInfo.URL) else None,
    }
