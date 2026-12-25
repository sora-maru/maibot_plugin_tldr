from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import tempfile
from dataclasses import dataclass, field
from io import BytesIO
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse


class BiliLoginError(Exception):
    pass


class BiliCredentialStore:
    def __init__(self, data_dir: str | os.PathLike[str]):
        self.data_dir = Path(data_dir)
        self.key_path = self.data_dir / "credential.key"
        self.credential_path = self.data_dir / "credential.bin"

    def _key(self, *, read_only: bool) -> bytes:
        override = os.getenv("BILI_MASTER_KEY", "").strip()
        if override:
            try:
                key = base64.b64decode(override, validate=True)
            except Exception as exc:
                raise ValueError("BILI_MASTER_KEY 必须是 base64 编码的 32 字节密钥") from exc
            if len(key) != 32:
                raise ValueError("BILI_MASTER_KEY 必须是 base64 编码的 32 字节密钥")
            return key
        if self.key_path.exists():
            key = self.key_path.read_bytes()
            if len(key) != 32:
                raise ValueError("凭据密钥文件长度无效")
            return key
        if self.credential_path.exists():
            raise ValueError("凭据密钥缺失，无法解密")
        if read_only:
            raise ValueError("只读目录缺少凭据密钥")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        key = secrets.token_bytes(32)
        try:
            with self.key_path.open("xb") as handle:
                handle.write(key)
            try:
                os.chmod(self.key_path, 0o600)
            except OSError:
                pass
        except FileExistsError:
            return self._key(read_only=read_only)
        return key

    @staticmethod
    def _aes():
        try:
            from Cryptodome.Cipher import AES
            return "pycrypto", AES
        except ImportError:
            try:
                from Crypto.Cipher import AES
                return "pycrypto", AES
            except ImportError:
                try:
                    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
                    return "cryptography", AESGCM
                except ImportError as exc:
                    raise RuntimeError("缺少 AES-GCM 加密库，请安装 pycryptodomex 或 cryptography") from exc

    def load(self, read_only: bool = True) -> dict[str, Any] | None:
        if not self.credential_path.exists():
            return None
        raw = self.credential_path.read_bytes()
        if len(raw) < 28:
            raise ValueError("credential.bin 格式无效")
        key = self._key(read_only=read_only)
        backend, aes = self._aes()
        nonce, tag, ciphertext = raw[:12], raw[12:28], raw[28:]
        if backend == "pycrypto":
            cipher = aes.new(key, aes.MODE_GCM, nonce=nonce)
            plaintext = cipher.decrypt_and_verify(ciphertext, tag)
        else:
            plaintext = aes(key).decrypt(nonce, ciphertext + tag, None)
        value = json.loads(plaintext.decode("utf-8"))
        return value if isinstance(value, dict) else None

    def save(self, credential: dict[str, Any]) -> None:
        key = self._key(read_only=False)
        nonce = secrets.token_bytes(12)
        backend, aes = self._aes()
        plaintext = json.dumps(credential, ensure_ascii=False).encode("utf-8")
        if backend == "pycrypto":
            cipher = aes.new(key, aes.MODE_GCM, nonce=nonce)
            ciphertext, tag = cipher.encrypt_and_digest(plaintext)
        else:
            combined = aes(key).encrypt(nonce, plaintext, None)
            ciphertext, tag = combined[:-16], combined[-16:]
        self.data_dir.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".credential-", dir=self.data_dir)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(nonce + tag + ciphertext)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.credential_path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def clear(self) -> None:
        self.credential_path.unlink(missing_ok=True)


def resolve_bilibili_credential(
    own_data_dir: str | os.PathLike[str] | None, *, share_bilibili_login: bool, manual_sessdata: str = ""
) -> tuple[dict[str, Any] | None, str]:
    try:
        own = BiliCredentialStore(own_data_dir).load() if own_data_dir else None
        if own and str(own.get("sessdata") or "").strip():
            return own, "own_qr"
    except Exception:
        pass
    if share_bilibili_login and own_data_dir:
        try:
            parent = Path(own_data_dir).resolve().parent
        except (OSError, RuntimeError, ValueError):
            parent = None
        if parent is None:
            manual = manual_sessdata.strip()
            return ({"sessdata": manual}, "manual_config") if manual else (None, "anonymous")
        for plugin_id in ("github.sora-maru.bilibili", "sora-maru.bilibili", "local.bilibili", "maibot_plugin_bilibili"):
            try:
                candidate = (parent / plugin_id).resolve()
                if candidate.parent != parent:
                    continue
                encrypted_path = candidate / "credential.bin"
                if any(path.resolve().parent != candidate for path in (encrypted_path, candidate / "credential.key", candidate / "subscriptions.json")):
                    continue
                cred = BiliCredentialStore(candidate).load(read_only=True)
                if cred and str(cred.get("sessdata") or "").strip():
                    return cred, "shared_bilibili"
                if encrypted_path.exists():
                    continue
            except Exception:
                continue
            try:
                value = json.loads((candidate / "subscriptions.json").read_text(encoding="utf-8-sig"))
                cred = value.get("credential") if isinstance(value, dict) else None
                if isinstance(cred, dict) and str(cred.get("sessdata") or "").strip():
                    return cred, "shared_bilibili"
            except Exception:
                pass
    manual = manual_sessdata.strip()
    return ({"sessdata": manual}, "manual_config") if manual else (None, "anonymous")


def build_cookie_header(cred: dict[str, Any] | None, *, fallback_buvid3: str = "", fallback_buvid4: str = "") -> str:
    cred = cred or {}
    values = (("SESSDATA", cred.get("sessdata")), ("bili_jct", cred.get("bili_jct")), ("DedeUserID", cred.get("dedeuserid")), ("buvid3", cred.get("buvid3") or fallback_buvid3), ("buvid4", cred.get("buvid4") or fallback_buvid4))
    safe = []
    for key, value in values:
        value = str(value or "").replace("\r", "").replace("\n", "").replace(";", "")
        if value.strip():
            safe.append(f"{key}={value}")
    return "; ".join(safe)


def credential_fingerprint(cred: dict[str, Any] | None, source: str) -> str:
    if not cred or not str(cred.get("sessdata") or "").strip():
        return "anon"
    raw = json.dumps([source, cred.get("sessdata"), cred.get("bili_jct"), cred.get("dedeuserid")], ensure_ascii=False).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


@dataclass(frozen=True)
class QrCodeInfo:
    url: str = field(repr=False)
    qrcode_key: str = field(repr=False)
    image_b64: str = field(repr=False)


@dataclass(frozen=True)
class LoginPollResult:
    login_state_code: int
    message: str
    credential: dict[str, Any] | None = field(default=None, repr=False)

    @property
    def is_done(self) -> bool:
        return self.login_state_code == 0 and self.credential is not None

    @property
    def is_timeout(self) -> bool:
        return self.login_state_code == 86038


class BiliQrLoginClient:
    def __init__(self, timeout_secs=10):
        self.timeout_secs = timeout_secs
        self.qrcode_key = ""

    def _create_session(self):
        import aiohttp
        return aiohttp.ClientSession(
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com/"},
            timeout=aiohttp.ClientTimeout(total=self.timeout_secs),
        )

    async def generate_qrcode(self) -> QrCodeInfo:
        try:
            import qrcode
            import PIL.Image
        except ImportError as exc:
            raise BiliLoginError("扫码登录需要 qrcode 与 Pillow，请安装后重试") from exc
        async with self._create_session() as session:
            async with session.get("https://passport.bilibili.com/x/passport-login/web/qrcode/generate") as response:
                payload = await response.json()
        data = payload.get("data") or {}
        if payload.get("code") != 0 or not data.get("url") or not data.get("qrcode_key"):
            raise BiliLoginError("生成 B 站二维码失败")
        image = qrcode.make(data["url"])
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        self.qrcode_key = str(data["qrcode_key"])
        return QrCodeInfo(str(data["url"]), self.qrcode_key, base64.b64encode(buffer.getvalue()).decode("ascii"))

    async def poll(self) -> LoginPollResult:
        if not self.qrcode_key:
            raise BiliLoginError("尚未生成二维码")
        async with self._create_session() as session:
            async with session.get("https://passport.bilibili.com/x/passport-login/web/qrcode/poll", params={"qrcode_key": self.qrcode_key}) as response:
                payload = await response.json()
            if payload.get("code") != 0:
                raise BiliLoginError("轮询 B 站登录状态失败")
            data = payload.get("data") or {}
            code = int(data.get("code", -1))
            message = str(data.get("message") or "")
            if code != 0:
                return LoginPollResult(code, message)
            url = str(data.get("url") or "")
            query = parse_qs(urlparse(url).query)
            cred = {"sessdata": (query.get("SESSDATA") or [""])[0], "bili_jct": (query.get("bili_jct") or [""])[0], "dedeuserid": (query.get("DedeUserID") or [""])[0], "buvid3": (query.get("buvid3") or [""])[0], "buvid4": (query.get("buvid4") or [""])[0], "ac_time_value": str(data.get("refresh_token") or "")}
            parsed = urlparse(url)
            if parsed.path.endswith("/crossDomain"):
                if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"passport.bilibili.com", "passport.biligame.com"} or parsed.username or parsed.password or parsed.port not in {None, 80, 443} or not query.get("ticket"):
                    raise BiliLoginError("B 站登录跳转地址无效")
                allowed_hosts = {"passport.bilibili.com", "passport.biligame.com", "www.bilibili.com", "bilibili.com"}
                if parsed.hostname not in allowed_hosts:
                    raise BiliLoginError("invalid cross-domain redirect host")
                current_url = url
                for _ in range(6):
                    current = urlparse(current_url)
                    if current.scheme not in {"http", "https"} or current.hostname not in allowed_hosts or current.username or current.password or current.port not in {None, 80, 443}:
                        raise BiliLoginError("invalid cross-domain redirect")
                    async with session.get(current_url, allow_redirects=False) as response:
                        for hop in (*getattr(response, "history", ()), response):
                            for header in hop.headers.getall("Set-Cookie", []):
                                cookies = SimpleCookie()
                                cookies.load(header)
                                for cookie in cookies.values():
                                    cred[{"SESSDATA": "sessdata", "DedeUserID": "dedeuserid"}.get(cookie.key, cookie.key)] = cookie.value
                        location = response.headers.get("Location")
                        status = int(getattr(response, "status", 200))
                    if not location or status not in {301, 302, 303, 307, 308}:
                        break
                    current_url = urljoin(current_url, location)
                else:
                    raise BiliLoginError("too many cross-domain redirects")
            for cookie in session.cookie_jar:
                cred[{"SESSDATA": "sessdata", "DedeUserID": "dedeuserid"}.get(cookie.key, cookie.key)] = cookie.value
            if not all(cred.get(key) for key in ("sessdata", "bili_jct", "dedeuserid")):
                raise BiliLoginError("扫码成功但凭据不完整（缺少 SESSDATA/bili_jct/DedeUserID）")
            return LoginPollResult(0, message, cred)
