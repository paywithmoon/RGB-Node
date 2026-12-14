import gc
import json
import os
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
from urllib.parse import urlsplit

from rgb_lib import (
    AssetSchema,
    BitcoinNetwork,
    DatabaseType,
    EvmChain,
    IndexerConfig,
    OnlineOptions,
    RgbLibError,
    SinglesigKeys,
    Wallet,
    WalletData,
    WitnessVersion,
    restore_backup,
)

# Preserve the deployed numerical network settings independently of UniFFI.
NETWORKS = {
    "0": BitcoinNetwork.MAINNET,
    "1": BitcoinNetwork.TESTNET,
    "2": BitcoinNetwork.TESTNET4,
    "3": BitcoinNetwork.SIGNET,
    "4": BitcoinNetwork.REGTEST,
}
try:
    NETWORK = NETWORKS[os.getenv("NETWORK", "3")]
except KeyError:
    raise ValueError("NETWORK must be 0 (mainnet), 1 (testnet), 2 (testnet4), 3 (signet), or 4 (regtest)") from None

BASE_PATH = Path("./data")
BACKUP_PATH = Path("./backup")
VANILLA_KEYCHAIN = 1
WITNESS_VERSION = WitnessVersion.TAPROOT
VANILLA_SYNC_LOOKBACK = 20
_EXTENDED_PUBLIC_KEY = re.compile(r"[xt]pub[1-9A-HJ-NP-Za-km-z]{107}")
_wallet_instances = {}
_wallet_locks = {}


class WalletNotFoundError(Exception):
    pass


class WalletStateExistsError(Exception):
    pass


def _allow_reckless_schemas() -> bool:
    value = os.getenv("ALLOW_RECKLESS_SCHEMAS", "false").strip().lower()
    if value not in {"true", "false"}:
        raise ValueError("ALLOW_RECKLESS_SCHEMAS must be true or false")
    return value == "true"


def _online_options() -> OnlineOptions:
    indexer_url = os.getenv("INDEXER_URL")
    if not indexer_url:
        raise ValueError("Missing required env var: INDEXER_URL")
    if urlsplit(indexer_url).scheme in {"http", "https"}:
        indexer = IndexerConfig.ESPLORA(indexer_url)
    else:
        indexer = IndexerConfig.ELECTRUM(indexer_url)
    try:
        chains = {
            int(chain_id): EvmChain(**chain)
            for chain_id, chain in json.loads(os.getenv("EVM_CHAINS", "{}")).items()
        }
    except (AttributeError, TypeError, ValueError):
        raise ValueError("EVM_CHAINS must map chain IDs to rpc_url and mint-lock bounds") from None

    return OnlineOptions(
        indexer_config=indexer,
        skip_consistency_check=False,
        vanilla_sync_lookback=VANILLA_SYNC_LOOKBACK,
        failed_witness_receive_grace_secs=604800,
        proxy_auth_keys={},
        evm_chains=chains,
    )


ALLOW_RECKLESS_SCHEMAS = _allow_reckless_schemas()
SUPPORTED_SCHEMAS = [AssetSchema.NIA, AssetSchema.CFA, AssetSchema.UDA]
if NETWORK != BitcoinNetwork.MAINNET:
    SUPPORTED_SCHEMAS.extend([AssetSchema.IFA, AssetSchema.BFA])
elif ALLOW_RECKLESS_SCHEMAS:
    SUPPORTED_SCHEMAS.append(AssetSchema.BFA)

ONLINE_OPTIONS = _online_options()


def _check_client_id(client_id: str) -> None:
    if not _EXTENDED_PUBLIC_KEY.fullmatch(client_id):
        raise RgbLibError.InvalidBitcoinKeys()


def _wallet_lock(client_id: str):
    _check_client_id(client_id)
    return _wallet_locks.setdefault(client_id, RLock())


def get_backup_path(client_id: str) -> Path:
    _check_client_id(client_id)
    BACKUP_PATH.mkdir(exist_ok=True)
    return BACKUP_PATH / f"{client_id}.backup"


def _new_wallet(
    data_dir: Path,
    xpub_van: str,
    xpub_col: str,
    master_fingerprint: str,
    mnemonic: str | None = None,
) -> Wallet:
    data = WalletData(
        data_dir=str(data_dir),
        bitcoin_network=NETWORK,
        database_type=DatabaseType.SQLITE,
        max_allocations_per_utxo=1,
        supported_schemas=SUPPORTED_SCHEMAS,
        allow_reckless_schemas=ALLOW_RECKLESS_SCHEMAS,
        address_reuse_vanilla=False,
        address_reuse_colored_auto=False,
    )
    keys = SinglesigKeys(
        account_xpub_vanilla=xpub_van,
        account_xpub_colored=xpub_col,
        vanilla_keychain=VANILLA_KEYCHAIN,
        master_fingerprint=master_fingerprint,
        mnemonic=mnemonic,
        witness_version=WITNESS_VERSION,
    )
    return Wallet(data, keys)


def create_wallet_instance(xpub_van: str, xpub_col: str, master_fingerprint: str):
    with _wallet_lock(xpub_van):
        (BASE_PATH / xpub_van).mkdir(parents=True, exist_ok=True)
        return load_wallet_instance(xpub_van, xpub_col, master_fingerprint)


def load_wallet_instance(xpub_van: str, xpub_col: str, master_fingerprint: str):
    key = (xpub_van, xpub_col, master_fingerprint)
    with _wallet_lock(xpub_van):
        if key in _wallet_instances:
            return _wallet_instances[key]

        data_dir = BASE_PATH / xpub_van
        if not data_dir.is_dir():
            raise WalletNotFoundError("Wallet does not exist")
        wallet = _new_wallet(data_dir, *key)
        try:
            online = wallet.go_online(ONLINE_OPTIONS)
        except BaseException as exc:
            # rgb-lib 0.3.0b8 locks the wallet directory until the Wallet is
            # freed. The traceback's frames still hold it, so clear them, drop
            # it and collect, or every later request gets WalletAlreadyOpen.
            exc.__traceback__ = None
            del wallet
            gc.collect()
            raise
        _wallet_instances[key] = (wallet, online)
        return wallet, online


def restore_wallet_instance(
    xpub_van: str,
    xpub_col: str,
    master_fingerprint: str,
    password: str,
    backup_path: Path,
):
    with _wallet_lock(xpub_van):
        restore_path = BASE_PATH / xpub_van
        try:
            restore_path.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            raise WalletStateExistsError(
                "Wallet state already exists. Restoring over an existing state is not allowed because it can corrupt RGB state."
            ) from None

        try:
            restore_backup(str(backup_path), password, str(restore_path))
            return load_wallet_instance(xpub_van, xpub_col, master_fingerprint)
        except Exception:
            shutil.rmtree(restore_path)
            raise


def sign_psbt(
    xpub_van: str,
    xpub_col: str,
    master_fingerprint: str,
    mnemonic: str,
    psbt: str,
) -> str:
    # Use the same descriptors as the watch-only wallet without putting a
    # seed-backed wallet in the online cache or opening its database.
    with TemporaryDirectory() as signer_dir:
        wallet = _new_wallet(Path(signer_dir), xpub_van, xpub_col, master_fingerprint, mnemonic)
        try:
            return wallet.sign_psbt(psbt)
        finally:
            del wallet
