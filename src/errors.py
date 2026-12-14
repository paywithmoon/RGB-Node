import logging

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from rgb_lib import RgbLibError


logger = logging.getLogger(__name__)

RGB_ERROR_STATUS = {
    "InsufficientBitcoins": 422,
    "InvalidAmountZero": 422,
    "AssetNotFound": 404,
    "FileAlreadyExists": 409,
    "IO": 500,
    "Io": 500,
    "Internal": 500,
    "SyncNeeded": 428,
    "CannotAbortPendingVanillaTx": 404,
    "WalletAlreadyOpen": 409,
    "WalletRestoreIncomplete": 409,
}

RGB_ERROR_MESSAGES = {
    "AssetNotFound": "Asset not found",
    "InsufficientAllocationSlots": "Insufficient allocation slots",
    "InsufficientAssignments": "Insufficient RGB assignments",
    "InsufficientBitcoins": "Insufficient bitcoins",
    "InvalidAmountZero": "Amount must be greater than zero",
    "InvalidBitcoinKeys": "Invalid wallet public keys",
    "InvalidInvoice": "Invalid RGB invoice",
    "InvalidMnemonic": "Invalid wallet mnemonic",
    "InvalidPsbt": "Invalid PSBT",
    "InvalidProxyProtocol": "Unsupported RGB proxy protocol",
    "InvalidTransportEndpoints": "Invalid RGB transport endpoints",
    "InvoiceExpired": "RGB invoice has expired",
    "CannotAbortPendingVanillaTx": "No pending vanilla transaction with this txid",
    "WalletAlreadyOpen": "Wallet is busy, try again",
    "WalletRestoreIncomplete": "Wallet restore is incomplete, restore the backup again",
}


class UvicornExceptionFilter(logging.Filter):
    """Keep server fallback tracebacks from echoing wallet inputs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info:
            record.msg = "Server error: %s"
            record.args = (record.exc_info[0].__name__,)
            record.exc_info = None
            record.exc_text = None
        return True


def _route_name(request: Request) -> str:
    return getattr(request.scope.get("route"), "path", "<unmatched>")


async def rgb_lib_exception_handler(request: Request, exc: RgbLibError):
    error = type(exc).__name__
    status = RGB_ERROR_STATUS.get(error, 400)
    logger.warning("RGB error on %s %s: %s", request.method, _route_name(request), error)
    return JSONResponse(
        status_code=status,
        content={"error": error, "message": RGB_ERROR_MESSAGES.get(error, "RGB operation failed"), "status": status},
    )


async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={
            "detail": [
                {"loc": item["loc"][:1], "msg": "Invalid request value", "type": item["type"]}
                for item in exc.errors()
            ],
        },
    )


async def generic_exception_handler(request: Request, exc: Exception):
    logger.error(
        "Unhandled request error on %s %s: %s",
        request.method, _route_name(request), type(exc).__name__,
    )
    return JSONResponse(
        status_code=500,
        content={
            "error": "InternalServerError",
            "message": "[Manager] An unexpected error occurred. Please try again later.",
        },
    )
