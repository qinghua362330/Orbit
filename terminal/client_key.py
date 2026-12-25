"""Input safeguards for the local panel's command-line clients."""

import getpass
import re
import warnings


def valid_key(value):
    # Match the panel's generate_api_key format before opening a local socket.
    return (
        isinstance(value, str)
        and re.fullmatch(r"sk-vm-[0-9a-f]{64}", value) is not None
    )


def read_key():
    # Refuse getpass's fallback to an echoed read when the tty can't be secured.
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            value = getpass.getpass("粘贴面板里的槽位 API Key（隐藏输入） ").strip()
        except (EOFError, getpass.GetPassWarning) as exc:
            raise RuntimeError("无法隐藏输入，请在本机终端重试。") from exc
    if not valid_key(value):
        raise RuntimeError("请复制本机面板「接口」里的槽位 Key，不要输入上游密钥。")
    return value
