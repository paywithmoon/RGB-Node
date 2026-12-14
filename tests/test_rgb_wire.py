"""Pin the JSON the node sends to Moon.

Moon credits an RGB invoice when a transfer's ``status`` is 2 and counts an
assignment without a ``type`` as fungible units. These tests keep both true
with rgb-lib 0.3.0b8, whose own enum numbers differ from the 0.3.0b10 node.
"""

import pytest
import rgb_lib
from rgb_lib import Assignment, TransactionType, TransferKind, TransferStatus

from src.rgb_wire import (
    LEGACY_SETTLED,
    TRANSACTION_TYPE,
    TRANSFER_STATUS,
    assignment,
    plain,
    refresh_result,
    send_amount,
    transfer,
)


def _transfer(status, assignments=(), requested=None, kind=TransferKind.RECEIVE_BLIND):
    return rgb_lib.Transfer(
        idx=7,
        batch_transfer_idx=3,
        created_at=1,
        updated_at=2,
        status=status,
        requested_assignment=requested,
        receive_amount_policy=rgb_lib.ReceiveAmountPolicy.WHATEVER,
        assignments=list(assignments),
        kind=kind,
        txid="ab" * 32,
        recipient_id="bcrt:utxob:example",
        receive_utxo=rgb_lib.Outpoint(txid="cd" * 32, vout=1),
        change_utxos=[],
        expiration_timestamp=1_800_000_000,
        transport_endpoints=[
            rgb_lib.TransferTransportEndpoint(
                endpoint="rpc://proxy/json-rpc",
                transport_type=rgb_lib.TransportType.JSON_RPC,
                used=True,
            )
        ],
        sender_transport_endpoint=None,
        invoice_string="rgb:example",
        consignment_path=None,
        psbt_path=None,
    )


def test_only_settled_maps_to_legacy_settled():
    assert TRANSFER_STATUS[TransferStatus.SETTLED] == LEGACY_SETTLED == 2
    others = [status for status in TransferStatus if status is not TransferStatus.SETTLED]
    assert others, "rgb-lib has more statuses than Settled"
    for status in others:
        assert TRANSFER_STATUS[status] != LEGACY_SETTLED, status


def test_every_transfer_status_is_mapped_by_name():
    # A new rgb-lib status must fail here, so someone decides its wire code.
    assert set(TRANSFER_STATUS) == set(TransferStatus)


def test_raw_rgb_lib_status_number_is_never_sent():
    # The trap: in 0.3.0b8 the raw value 2 is not Settled.
    trap = TransferStatus(2)
    assert trap is not TransferStatus.SETTLED
    record = _transfer(trap, [Assignment.FUNGIBLE(500)])
    assert transfer(record)["status"] == TRANSFER_STATUS[trap] != LEGACY_SETTLED
    assert plain(trap) == TRANSFER_STATUS[trap]


@pytest.mark.parametrize(
    "status, code",
    [
        (TransferStatus.INITIATED, 0),
        (TransferStatus.WAITING_COUNTERPARTY, 0),
        (TransferStatus.WAITING_SAFE_HEIGHT, 1),
        (TransferStatus.WAITING_BROADCAST, 1),
        (TransferStatus.WAITING_CONFIRMATIONS, 1),
        (TransferStatus.SETTLED, 2),
        (TransferStatus.FAILED, 3),
    ],
)
def test_transfer_status_codes(status, code):
    assert transfer(_transfer(status))["status"] == code


def test_refresh_result_uses_the_same_codes():
    refreshed = {
        7: rgb_lib.RefreshedTransfer(updated_status=TransferStatus.WAITING_SAFE_HEIGHT, failure=None),
        8: rgb_lib.RefreshedTransfer(updated_status=TransferStatus.SETTLED, failure=None),
    }
    assert refresh_result(refreshed) == {
        7: {"updated_status": 1, "failure": None},
        8: {"updated_status": 2, "failure": None},
    }


def test_create_utxos_transaction_type_is_2():
    assert TRANSACTION_TYPE[TransactionType.CREATE_UTXOS] == 2
    assert set(TRANSACTION_TYPE) == set(TransactionType)
    tx = rgb_lib.Transaction(
        transaction_type=TransactionType.CREATE_UTXOS,
        txid="ef" * 32,
        received=1000,
        sent=2000,
        fee=150,
        confirmation_time=rgb_lib.BlockTime(height=120, timestamp=1_700_000_000),
    )
    assert plain([tx]) == [
        {
            "transaction_type": 2,
            "txid": "ef" * 32,
            "received": 1000,
            "sent": 2000,
            "fee": 150,
            "confirmation_time": {"height": 120, "timestamp": 1_700_000_000},
        }
    ]
    others = [kind for kind in TransactionType if kind is not TransactionType.CREATE_UTXOS]
    assert all(TRANSACTION_TYPE[kind] != 2 for kind in others)


def test_settled_transfer_keeps_the_received_amount_separate_from_the_request():
    record = _transfer(
        TransferStatus.SETTLED,
        [Assignment.FUNGIBLE(500)],
        requested=Assignment.FUNGIBLE(600),
    )
    wire = transfer(record)
    assert wire["status"] == 2
    assert wire["assignments"] == [{"amount": 500}]
    assert wire["requested_assignment"] == {"amount": 600}
    assert wire["receive_utxo"] == {"txid": "cd" * 32, "vout": 1}
    assert wire["change_utxo"] is None
    assert wire["transport_endpoints"] == [
        {"endpoint": "rpc://proxy/json-rpc", "transport_type": 0, "used": True}
    ]
    assert wire["kind"] == 1


def test_only_fungible_assignments_have_no_type():
    assert assignment(Assignment.FUNGIBLE(5)) == {"amount": 5}
    assert assignment(Assignment.INFLATION_RIGHT(9)) == {"type": "InflationRight", "amount": 9}
    assert assignment(Assignment.MINT_RIGHT()) == {"type": "MintRight"}
    assert assignment(Assignment.NON_FUNGIBLE()) == {"type": "NonFungible"}
    assert assignment(Assignment.LINK_RIGHT()) == {"type": "LinkRight"}
    assert assignment(Assignment.ANY()) == {"type": "Any"}
    assert assignment(None) is None


def test_unspent_keeps_the_b10_shape():
    unspent = rgb_lib.Unspent(
        utxo=rgb_lib.Utxo(
            outpoint=rgb_lib.Outpoint(txid="aa" * 32, vout=0),
            btc_amount=1000,
            colorable=True,
            exists=True,
            derivation_index=4,
        ),
        rgb_allocations=[
            rgb_lib.RgbAllocation(asset_id="rgb:asset", assignment=Assignment.FUNGIBLE(42), settled=True)
        ],
        pending_blinded=1,
    )
    wire = plain([unspent])
    assert wire == [
        {
            "utxo": {
                "outpoint": {"txid": "aa" * 32, "vout": 0},
                "btc_amount": 1000,
                "colorable": True,
                "exists": True,
                "derivation_index": 4,
            },
            "rgb_allocations": [{"asset_id": "rgb:asset", "assignment": {"amount": 42}, "settled": True}],
            "pending_blinded": 1,
        }
    ]


def test_balances_and_receive_data_are_not_empty():
    balance = rgb_lib.Balance(settled=3, future=4, spendable=2)
    assert plain(balance) == {"settled": 3, "future": 4, "spendable": 2}
    btc = rgb_lib.BtcBalance(vanilla=balance, colored=balance)
    assert plain(btc)["colored"] == {"settled": 3, "future": 4, "spendable": 2}
    receive = rgb_lib.ReceiveData(
        invoice="rgb:inv",
        recipient_id="bcrt:utxob:x",
        expiration_timestamp=10,
        batch_transfer_idx=1,
        public_key="pk",
        address=None,
    )
    wire = plain(receive)
    assert {key: wire[key] for key in ("invoice", "recipient_id", "expiration_timestamp", "batch_transfer_idx")} == {
        "invoice": "rgb:inv",
        "recipient_id": "bcrt:utxob:x",
        "expiration_timestamp": 10,
        "batch_transfer_idx": 1,
    }


def test_plain_refuses_unknown_objects():
    with pytest.raises(TypeError):
        plain(object())


def test_send_amount_prefers_the_request_then_the_invoice():
    assert send_amount(7, Assignment.FUNGIBLE(9)) == 7
    assert send_amount(None, Assignment.FUNGIBLE(9)) == 9
    assert send_amount(None, Assignment.ANY()) is None
    assert send_amount(None, None) is None
    assert send_amount(0, Assignment.FUNGIBLE(9)) == 0


def test_pending_vanilla_tx_types_use_the_listtransactions_numbers():
    pending = rgb_lib.PendingVanillaTx(txid="ab" * 32, type=rgb_lib.WalletTransactionType.CREATE_UTXOS)
    assert plain([pending]) == [{"txid": "ab" * 32, "type": 2}]
    assert plain(rgb_lib.WalletTransactionType.DRAIN) == 1
    assert plain(rgb_lib.WalletTransactionType.SEND_BTC) == 3
