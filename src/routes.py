import logging
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from time import time

import rgb_lib
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import SecretStr
from rgb_lib import AssetSchema, Assignment, BitcoinNetwork, Wallet

from src.constant import RGB_INVOICE_DURATION_SECONDS
from src.dependencies import create_wallet, get_wallet
from src.refresh_queue import enqueue_refresh_job, get_job_status, get_watcher_status
from src.rgb_model import (
    AbortPendingVanillaTxRequestModel,
    AssetBalanceRequest,
    AssetIfa,
    AssetNia,
    Backup,
    Balance,
    BtcBalance,
    CreateUtxosBegin,
    CreateUtxosEnd,
    CreateUtxosWithSign,
    DecodeRgbInvoiceRequestModel,
    FailTransferRequestModel,
    GetAssetResponseModel,
    GetFeeEstimateRequestModel,
    InflateAssetIfaRequestModel,
    InflateEndRequestModel,
    IssueAssetIfaRequestModel,
    IssueAssetNiaRequestModel,
    ListTransfersRequestModel,
    OperationResult,
    ReceiveData,
    Recipient,
    RegisterModel,
    RgbInvoiceRequestModel,
    SendAssetBeginRequestModel,
    SendAssetEndRequestModel,
    SendBatchBeginRequestModel,
    SendBatchWithSignRequestModel,
    SendBtcBeginRequestModel,
    SendBtcEndRequestModel,
    SendResult,
    SignPSBT,
)
from src.rgb_wire import decoded_invoice, ifa_asset, plain, refresh_result, send_amount, transfer
from src.wallet_utils import (
    BACKUP_PATH,
    NETWORK,
    SUPPORTED_SCHEMAS,
    VANILLA_SYNC_LOOKBACK,
    WalletStateExistsError,
    get_backup_path,
    restore_wallet_instance,
    sign_psbt,
)


logger = logging.getLogger(__name__)
router = APIRouter()
PROXY_URL = os.getenv("PROXY_ENDPOINT")
DEFAULT_CONFIRMATIONS = 3 if NETWORK == BitcoinNetwork.MAINNET else 1
# Proxy 1.0 requires an ACK-based send to expire 10 minutes before its invoices.
PROXY_INVOICE_EXPIRATION_MARGIN_SECONDS = 600
# rgb-lib 0.3.0b8 holds the inputs of a vanilla *_begin (create UTXOs, send BTC)
# until the matching *_end or abort_pending_vanilla_tx, with no expiry. Callers
# such as Moon's UTXO refill may refuse a PSBT and never call *_end, which would
# hold those coins for ever. Build vanilla PSBTs without the hold, as the
# 0.3.0b10 node did; *_end still records the transaction and its type.
VANILLA_BEGIN_DRY_RUN = True


@router.post("/wallet/generate_keys", status_code=410)
def generate_keys():
    raise HTTPException(status_code=410, detail="Generate wallet keys offline")

@router.post("/wallet/register", response_model=RegisterModel)
def register_wallet(wallet_dep: tuple[Wallet, object,str,str]=Depends(create_wallet)):
    wallet, online ,xpub_van, xpub_col= wallet_dep
    btc_balance = wallet.get_btc_balance(online, False)
    address = wallet.get_address()
    return {"address": address, "btc_balance": plain(btc_balance)}
@router.post("/wallet/get_fee_estimation")
def get_fee_estimation(req:GetFeeEstimateRequestModel, wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet)):
    wallet, online,xpub_van, xpub_col = wallet_dep
    # fee_estimation = wallet.get_fee_estimation(online,req.blocks)
    # return fee_estimation
    return 5
@router.post("/wallet/sendbtcbegin")
def send_btc_begin(req: SendBtcBeginRequestModel, wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet)):
    wallet, online,xpub_van, xpub_col = wallet_dep
    psbt = wallet.send_btc_begin(
        online, req.address, req.amount, req.fee_rate, req.skip_sync, VANILLA_BEGIN_DRY_RUN,
    )
    return psbt
@router.post("/wallet/sendbtcend")
def send_btc_end(req: SendBtcEndRequestModel, wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet)):
    wallet, online,xpub_van, xpub_col = wallet_dep
    result = wallet.send_btc_end(online, req.signed_psbt.get_secret_value())
    return plain(result)
# response_model=List[Unspent]
@router.post("/wallet/listunspents")
def list_unspents(wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet)):
    wallet, online,xpub_van, xpub_col = wallet_dep
    unspents = wallet.list_unspents(online, False, False)
    return plain(unspents)

@router.post("/wallet/createutxosbegin",response_model=str)
def create_utxos_begin(req: CreateUtxosBegin, wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet)):
    wallet, online,xpub_van, xpub_col = wallet_dep
    psbt = wallet.create_utxos_begin(
        online, req.up_to, req.num, req.size, req.fee_rate, False, VANILLA_BEGIN_DRY_RUN,
    )
    return psbt

@router.post("/wallet/createutxosend",response_model=int)
def create_utxos_end(req: CreateUtxosEnd, wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet)):
    wallet, online,xpub_van, xpub_col = wallet_dep
    result = wallet.create_utxos_end(online, req.signed_psbt.get_secret_value())
    return result


@router.post("/wallet/createutxos", response_model=int)
def create_utxos_with_sign(
    req: CreateUtxosWithSign,
    wallet_dep: tuple[Wallet, object, str, str] = Depends(get_wallet),
    master_fingerprint: str = Header(..., alias="master-fingerprint"),
):
    """Create UTXOs: begin via load_wallet, sign via offline_wallet + mnemonic, then end."""
    wallet, online, xpub_van, xpub_col = wallet_dep
    psbt = wallet.create_utxos_begin(
        online, req.up_to, req.num, req.size, req.fee_rate, False, VANILLA_BEGIN_DRY_RUN,
    )
    signed_psbt = sign_psbt(xpub_van, xpub_col, master_fingerprint, req.mnemonic.get_secret_value(), psbt)
    result = wallet.create_utxos_end(online, signed_psbt)
    return result


@router.post("/wallet/listassets",response_model=GetAssetResponseModel)
def list_assets(wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet)):
    wallet, online,xpub_van, xpub_col = wallet_dep
    schemas = [AssetSchema.NIA]
    schemas.extend(schema for schema in (AssetSchema.IFA, AssetSchema.BFA) if schema in SUPPORTED_SCHEMAS)
    assets = wallet.list_assets(schemas)
    return {
        "nia": plain(assets.nia),
        "uda": plain(assets.uda),
        "cfa": plain(assets.cfa),
        "ifa": None if assets.ifa is None else [ifa_asset(asset) for asset in assets.ifa],
        "bfa": plain(assets.bfa),
    }

@router.post("/wallet/btcbalance",response_model=BtcBalance)
def get_btc_balance(wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet)):
    wallet, online,xpub_van, xpub_col = wallet_dep
    btc_balance = wallet.get_btc_balance(online, True)
    return plain(btc_balance)

@router.post("/wallet/address",response_model=str)
def get_address(wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet)):
    wallet,online, xpub_van, xpub_col= wallet_dep
    address = wallet.get_address()
    return address

@router.post("/wallet/issueassetnia",response_model=AssetNia)
def issue_asset_nia(req: IssueAssetNiaRequestModel, wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet)):
    wallet, online,xpub_van, xpub_col = wallet_dep
    asset = wallet.issue_asset_nia(req.ticker, req.name, req.precision, req.amounts)
    return plain(asset)

@router.post("/wallet/issueassetifa",response_model=AssetIfa)
def issue_asset_ifa(req: IssueAssetIfaRequestModel, wallet_dep: tuple[Wallet, object, str, str] = Depends(get_wallet)):
    wallet, _, _, _ = wallet_dep
    if req.replace_rights_num:
        raise HTTPException(status_code=400, detail="IFA replacement rights are no longer supported")
    asset = wallet.issue_asset_ifa(
        req.ticker, req.name, req.precision, req.amounts, req.inflation_amounts,
        req.reject_list_url, False, None, False,
    )
    return ifa_asset(asset)

@router.post('/wallet/inflatebegin',response_model=str)
def inflate_begin(req: InflateAssetIfaRequestModel, wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet)):
    wallet, online,xpub_van, xpub_col = wallet_dep
    psbt = wallet.inflate_begin(online, req.asset_id, req.inflation_amounts, req.fee_rate, req.min_confirmations, False).psbt
    return psbt

@router.post('/wallet/inflateend',response_model=OperationResult)
def inflate_end(req: InflateEndRequestModel, wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet)):
    wallet, online,xpub_van, xpub_col = wallet_dep
    result = wallet.inflate_end(online,req.signed_psbt.get_secret_value())
    return plain(result)

@router.post("/wallet/assetbalance",response_model=Balance)
def get_asset_balance(req: AssetBalanceRequest, wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet)):
    wallet, _,xpub_van, xpub_col = wallet_dep
    balance = wallet.get_asset_balance(req.asset_id)
    return plain(balance)

@router.post("/wallet/decodergbinvoice")
def decode_rgb_invoice(req: DecodeRgbInvoiceRequestModel, wallet_dep=Depends(get_wallet)):
    return decoded_invoice(rgb_lib.Invoice(req.invoice).invoice_data())


def _witness_data(witness):
    if witness is None:
        return None
    if witness.amount_sat <= 0:
        raise HTTPException(status_code=400, detail="witness_data.amount_sat must be a positive number")
    return rgb_lib.WitnessData(amount_sat=witness.amount_sat, blinding=witness.blinding)


def _send_psbt(wallet, online, recipients, donation, fee_rate, min_confirmations):
    deadline = int(time()) + RGB_INVOICE_DURATION_SECONDS
    uses_proxy = False
    for asset_recipients in recipients.values():
        for recipient in asset_recipients:
            if recipient.transport_endpoints:
                uses_proxy = True
                if not donation and recipient.expiration_timestamp is not None:
                    deadline = min(
                        deadline,
                        recipient.expiration_timestamp - PROXY_INVOICE_EXPIRATION_MARGIN_SECONDS,
                    )
    if deadline <= 0:
        raise rgb_lib.RgbLibError.InvalidExpiration()

    return wallet.send_begin(
        online, recipients, donation, fee_rate, min_confirmations,
        deadline, PROXY_URL if uses_proxy else None, False,
    ).psbt


@router.post("/wallet/sendbegin", response_model=str)
def send_begin(req: SendAssetBeginRequestModel, wallet_dep=Depends(get_wallet)):
    wallet, online, _, _ = wallet_dep
    if req.invoice is None:
        raise HTTPException(status_code=400, detail="Invoice is required")
    invoice = rgb_lib.Invoice(req.invoice).invoice_data()
    amount = send_amount(req.amount, invoice.assignment)
    if amount is None or amount < 0 or amount >= 2**64:
        raise HTTPException(status_code=400, detail="A valid fungible amount is required")
    asset_id = invoice.asset_id or req.asset_id
    if asset_id is None:
        raise HTTPException(status_code=400, detail="Missing asset_id: must be provided in invoice or request")

    witness = None
    if "wvout:" in invoice.recipient_id:
        if req.witness_data is None:
            raise HTTPException(status_code=400, detail="witness_data is required for witness sends")
        witness = _witness_data(req.witness_data)
    recipient = rgb_lib.Recipient(
        recipient_id=invoice.recipient_id,
        witness_data=witness,
        assignment=Assignment.FUNGIBLE(amount),
        transport_endpoints=invoice.transport_endpoints,
        public_key=invoice.public_key,
        encryption=invoice.encryption,
        expiration_timestamp=invoice.expiration_timestamp,
    )
    confirmations = DEFAULT_CONFIRMATIONS if req.min_confirmations is None else req.min_confirmations
    return _send_psbt(wallet, online, {asset_id: [recipient]}, req.donation, req.fee_rate or 5, confirmations)


@router.post("/wallet/sign", response_model=str)
@router.post("/wallet/offlinesign", response_model=str)
def offlinesign_psbt(req: SignPSBT):
    return sign_psbt(
        req.xpub_van, req.xpub_col, req.master_fingerprint,
        req.mnemonic.get_secret_value(), req.psbt.get_secret_value(),
    )


@router.post("/wallet/sendend", response_model=SendResult)
def send_end(
    req: SendAssetEndRequestModel, 
    wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet),
    master_fingerprint: str = Header(..., alias="master-fingerprint")
):
    wallet, online,xpub_van, xpub_col = wallet_dep
    result = wallet.send_end(online, req.signed_psbt.get_secret_value())
    
    try:
        job_id = enqueue_refresh_job(
            xpub_van=xpub_van,
            xpub_col=xpub_col,
            master_fingerprint=master_fingerprint,
            trigger="asset_sent"
        )
        logger.info(f"Enqueued refresh job {job_id} for asset send")
    except Exception as e:
        logger.error("Failed to enqueue refresh job: %s", type(e).__name__)
    
    return plain(result)


def _normalize_recipient_map(recipient_map: dict[str, list[Recipient]]) -> dict:
    return {
        asset_id: [
            rgb_lib.Recipient(
                recipient_id=recipient.recipient_id,
                witness_data=_witness_data(recipient.witness_data),
                assignment=Assignment.FUNGIBLE(recipient.assignment),
                transport_endpoints=recipient.transport_endpoints,
                public_key=recipient.public_key,
                encryption=rgb_lib.Encryption[recipient.encryption.upper()],
                expiration_timestamp=recipient.expiration_timestamp,
            )
            for recipient in recipients
        ]
        for asset_id, recipients in recipient_map.items()
    }


@router.post("/wallet/sendbatchbegin", response_model=str)
def send_batch_begin(req: SendBatchBeginRequestModel, wallet_dep: tuple[Wallet, object, str, str] = Depends(get_wallet)):
    """Build PSBT for batch send; params passed directly to wallet.send_begin."""
    wallet, online, xpub_van, xpub_col = wallet_dep
    recipient_map = _normalize_recipient_map(req.recipient_map)
    psbt = _send_psbt(wallet, online, recipient_map, req.donation, req.fee_rate, req.min_confirmations)
    return psbt


@router.post("/wallet/sendbatchend", response_model=SendResult)
def send_batch_end(req: SendAssetEndRequestModel, wallet_dep: tuple[Wallet, object, str, str] = Depends(get_wallet)):
    """Finalize batch send with signed PSBT (like createutxosend)."""
    wallet, online, xpub_van, xpub_col = wallet_dep
    result = wallet.send_end(online, req.signed_psbt.get_secret_value())
    return plain(result)


@router.post("/wallet/sendbatch", response_model=SendResult)
def send_batch_with_sign(
    req: SendBatchWithSignRequestModel,
    wallet_dep: tuple[Wallet, object, str, str] = Depends(get_wallet),
    master_fingerprint: str = Header(..., alias="master-fingerprint"),
):
    """Send batch in one call: begin → sign → end (like createutxos)."""
    wallet, online, xpub_van, xpub_col = wallet_dep
    recipient_map = _normalize_recipient_map(req.recipient_map)
    psbt = _send_psbt(wallet, online, recipient_map, req.donation, req.fee_rate, req.min_confirmations)
    signed_psbt = sign_psbt(xpub_van, xpub_col, master_fingerprint, req.mnemonic.get_secret_value(), psbt)
    result = wallet.send_end(online, signed_psbt)
    return plain(result)


def _receive(req: RgbInvoiceRequestModel, wallet_dep, master_fingerprint: str, witness: bool):
    wallet, online, xpub_van, xpub_col = wallet_dep
    assignment = Assignment.ANY() if req.amount is None else Assignment.FUNGIBLE(req.amount)
    options = dict(
        online=online,
        asset_id=req.asset_id,
        assignment=assignment,
        receive_amount_policy=rgb_lib.ReceiveAmountPolicy.WHATEVER,
        expiration_timestamp=int(time()) + req.duration_seconds,
        transport_endpoints=[PROXY_URL] if PROXY_URL else [],
        min_confirmations=DEFAULT_CONFIRMATIONS,
        encryption=None,
        quota=1,
    )
    receive = wallet.witness_receive(**options, address=None) if witness else wallet.blind_receive(**options)

    try:
        job_id = enqueue_refresh_job(
            xpub_van=xpub_van,
            xpub_col=xpub_col,
            master_fingerprint=master_fingerprint,
            trigger="invoice_created",
            recipient_id=receive.recipient_id,
            asset_id=req.asset_id,
        )
        logger.info("Enqueued refresh job %s for invoice", job_id)
    except Exception as exc:
        logger.error("Failed to enqueue refresh job: %s", type(exc).__name__)

    return plain(receive)


@router.post("/wallet/blindreceive", response_model=ReceiveData)
@router.post("/blindreceive", response_model=ReceiveData)
def blind_receive(
    req: RgbInvoiceRequestModel,
    wallet_dep=Depends(get_wallet),
    master_fingerprint: str = Header(..., alias="master-fingerprint"),
):
    return _receive(req, wallet_dep, master_fingerprint, witness=False)


@router.post("/wallet/witnessreceive", response_model=ReceiveData)
def witness_receive(
    req: RgbInvoiceRequestModel,
    wallet_dep=Depends(get_wallet),
    master_fingerprint: str = Header(..., alias="master-fingerprint"),
):
    return _receive(req, wallet_dep, master_fingerprint, witness=True)


@router.post("/wallet/failtransfers")
def failtransfers(req: FailTransferRequestModel, wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet)):
    wallet, online,xpub_van, xpub_col = wallet_dep
    failed = wallet.fail_transfers(online, req.batch_transfer_idx, req.no_asset_only, req.skip_sync)
    return {'failed': failed}

@router.post("/wallet/listpendingvanillatxs")
def list_pending_vanilla_txs(wallet_dep: tuple[Wallet, object, str, str] = Depends(get_wallet)):
    """Vanilla PSBTs whose inputs rgb-lib still holds (begun, never ended)."""
    wallet, _, _, _ = wallet_dep
    return plain(wallet.list_pending_vanilla_txs())


@router.post("/wallet/abortpendingvanillatx")
def abort_pending_vanilla_tx(req: AbortPendingVanillaTxRequestModel, wallet_dep: tuple[Wallet, object, str, str] = Depends(get_wallet)):
    """Release the inputs a begun, never-ended vanilla PSBT holds."""
    wallet, _, _, _ = wallet_dep
    wallet.abort_pending_vanilla_tx(req.txid)
    return {"aborted": req.txid}


@router.post("/wallet/listtransactions")
def list_transaction(wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet)):
    wallet, online ,xpub_van, xpub_col= wallet_dep
    list_transactions = wallet.list_transactions(online, False)
    return plain(list_transactions)

@router.post("/wallet/listtransfers")
def list_transfers(req:ListTransfersRequestModel, wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet)):
    wallet, online,xpub_van, xpub_col = wallet_dep
    
    asset_filter = rgb_lib.AssetFilter.NONE() if req.asset_id is None else rgb_lib.AssetFilter.ID(req.asset_id)
    return [transfer(item) for item in wallet.list_transfers(asset_filter, rgb_lib.TransferScope.ALL())]

@router.post("/wallet/refresh")
def refresh_wallet(wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet)):
    wallet, online,xpub_van, xpub_col = wallet_dep
    refreshed_transfers = wallet.refresh(online,None, [], False)
    return refresh_result(refreshed_transfers)

@router.post("/wallet/sync")
def wallet_sync(
    wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet)
):
    wallet, online, xpub_van, xpub_col = wallet_dep
    for keychain in (rgb_lib.SyncKeychain.VANILLA(VANILLA_SYNC_LOOKBACK), rgb_lib.SyncKeychain.COLORED()):
        wallet.sync(online, rgb_lib.SyncOptions(keychain=keychain, strategy=rgb_lib.SyncStrategy.FULL_SYNC))
    return {"message": "Wallet synced successfully"}


@router.post("/wallet/sync-job")
def trigger_sync_job(
    wallet_dep: tuple[Wallet, object, str, str] = Depends(get_wallet),
    master_fingerprint: str = Header(..., alias="master-fingerprint")
):
    """
    Trigger a sync job without performing the actual sync.
    
    This endpoint only enqueues a refresh job with trigger="sync".
    The actual wallet sync and transfer processing will be handled
    by the background worker.
    
    Returns:
        dict: Response with job_id and message
    """
    wallet, online, xpub_van, xpub_col = wallet_dep
    
    try:
        job_id = enqueue_refresh_job(
            xpub_van=xpub_van,
            xpub_col=xpub_col,
            master_fingerprint=master_fingerprint,
            trigger="sync"
        )
        logger.info("Enqueued wallet sync job %s", job_id)
        return {
            "message": "Sync job enqueued successfully",
            "job_id": job_id
        }
    except Exception as e:
        logger.error("Failed to enqueue sync job: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Failed to enqueue sync job")

@router.post("/wallet/backup")
def create_backup(req:Backup, wallet_dep: tuple[Wallet, object,str,str]=Depends(get_wallet)):
    wallet, online, xpub_van, xpub_col = wallet_dep
    backup_path = get_backup_path(xpub_van)
    with TemporaryDirectory(dir=BACKUP_PATH) as temp_dir:
        new_backup = Path(temp_dir) / "wallet.backup"
        wallet.backup(str(new_backup), req.password.get_secret_value())
        new_backup.replace(backup_path)

    return {
        "message": "Backup created successfully",
        "download_url": f"/wallet/backup/{xpub_van}"
    }
@router.get("/wallet/backup/{backup_id}")
def get_backup(backup_id):
    backup_path = get_backup_path(backup_id)
    if not os.path.isfile(backup_path):
        raise HTTPException(status_code=404, detail="Backup file not found")
    
    return FileResponse(
        path=backup_path,
        media_type="application/octet-stream",
        filename=f"{backup_id}.backup"
    )
@router.post("/wallet/restore")
def restore_wallet(
    file: UploadFile = File(...),
    password: SecretStr = Form(...),
    xpub_van: str = Form(...),
    xpub_col: str = Form(...),
    master_fingerprint: str = Form(...),
):
    BACKUP_PATH.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=BACKUP_PATH) as temp_dir:
        backup_path = Path(temp_dir) / "wallet.backup"
        with backup_path.open("wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
        try:
            restore_wallet_instance(xpub_van, xpub_col, master_fingerprint, password.get_secret_value(), backup_path)
        except WalletStateExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        except Exception as exc:
            logger.warning("Wallet restore failed: %s", type(exc).__name__)
            raise HTTPException(status_code=400, detail="Failed to restore wallet") from None
    return {"message": "Wallet restored successfully"}


@router.get("/wallet/refresh/status/{job_id}")
def get_refresh_job_status(job_id: str):
    """Get status of a refresh job."""
    status = get_job_status(job_id)
    if not status:
        raise HTTPException(status_code=404, detail="Job not found")
    return status

@router.get("/wallet/refresh/watcher/{xpub_van}/{recipient_id}")
def get_refresh_watcher_status(xpub_van: str, recipient_id: str):
    """Get status of a refresh watcher for a specific recipient."""
    status = get_watcher_status(xpub_van, recipient_id)
    if not status:
        raise HTTPException(status_code=404, detail="Watcher not found")
    return status
