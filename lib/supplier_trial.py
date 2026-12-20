"""Read-only network checks for the administrator's supplier wizard."""

import http.client
import io
import ipaddress
import os
import re
import socket
import ssl
import subprocess
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

MAX_FILE = 16 * 1024 * 1024


class TrialError(ValueError):
    """A message safe to display without exposing network or file details."""


class PublicReader:
    """One bounded download session, with no cookies, credentials or proxy settings."""

    def __init__(self):
        self.deadline = time.monotonic() + 15
        self.remaining = MAX_FILE + 4 * 1024 * 1024

    def timeout(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        return min(6, left)

    def open(self, request, timeout=None):
        # Adapter for the same public Yandex folder resolver as scheduled downloads.
        return io.BytesIO(self.read(request.full_url, 2 * 1024 * 1024))

    def read(self, url, limit=MAX_FILE):
        for _ in range(6):
            parsed = urlsplit(url)
            host = parsed.hostname
            secure = parsed.scheme == "https"
            port = 443 if secure else 80
            if (
                not host
                or parsed.scheme not in ("http", "https")
                or parsed.username is not None
                or parsed.port not in (None, port)
                or "\\" in url
                or "%" in host
            ):
                raise TrialError("Нужна публичная HTTP(S)-ссылка со стандартным портом.")
            addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            for _, _, _, _, address in addresses:
                ip = ipaddress.ip_address(address[0])
                if not ip.is_global or ip.is_multicast or getattr(ip, "ipv4_mapped", None):
                    raise TrialError("Пробная загрузка доступна только с публичного адреса.")
            # Pin the checked IP, keeping the original hostname for TLS and Host.
            conn = http.client.HTTPConnection(host, port)
            try:
                for _, _, _, _, address in addresses:
                    try:
                        conn.sock = socket.create_connection((address[0], port), self.timeout())
                        break
                    except OSError:
                        continue
                if conn.sock is None:
                    raise ConnectionError
                if secure:
                    conn.sock = ssl.create_default_context().wrap_socket(
                        conn.sock, server_hostname=host
                    )
                target = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
                conn.request(
                    "GET", target, headers={"Host": parsed.netloc, "User-Agent": "ComDone/preview"}
                )
                with conn.getresponse() as response:
                    if response.status in (301, 302, 303, 307, 308):
                        url = urljoin(url, response.getheader("Location") or "")
                        if secure and urlsplit(url).scheme != "https":
                            raise TrialError("Небезопасное перенаправление.")
                        continue
                    if response.status != 200:
                        raise TrialError(f"Поставщик ответил HTTP {response.status}.")
                    body = bytearray()
                    while True:
                        self.timeout()
                        block = response.read(65536)
                        if not block:
                            if response.length:
                                raise OSError
                            return bytes(body)
                        self.remaining -= len(block)
                        if self.remaining < 0 or len(body) + len(block) > limit:
                            raise TrialError("Превышен лимит пробной загрузки.")
                        body.extend(block)
            finally:
                conn.close()
        raise TrialError("Слишком много перенаправлений.")


def download_sample(values):
    from extensions.supplier_stock_files import _discover_yandex_file
    from lib.supplier_preview import table_sample

    reader = PublicReader()
    url = values.get("url")
    name = "Пробная загрузка"
    ext = values.get("ext") or Path(urlsplit(url or "").path).suffix.lstrip(".").lower()
    if values.get("page"):
        html = reader.read(values["page"], 2 * 1024 * 1024).decode("utf-8", "ignore")
        link = re.search(r"https://disk(?:\.360)?\.yandex\.ru/d/[A-Za-z0-9_-]+", html)
        if not link:
            raise TrialError("На странице нет ссылки на папку Яндекс Диска.")
        result = _discover_yandex_file(reader, link[0], values["suffix"], 6)
        url = result["url"]
        name = result["remote_name"]
        ext = "xlsx"
    if ext not in ("xlsx", "csv"):
        raise TrialError("Для пробы выберите XLSX или CSV.")
    data = reader.read(url)
    if not data or data.lstrip().startswith(b"<"):
        raise TrialError("Получена пустая страница или HTML вместо таблицы.")
    return name, table_sample(io.BytesIO(data), "." + ext)


def check_directories(config, draft):
    from extensions import supplier_stock_files as stock

    targets, _ = stock._resolve_transfer_targets(config, draft.get("key"), draft["kind"])
    subdir = stock._build_upload_subdir(draft["values"]["upload_subdir"])
    if not targets:
        return "Нет включённых каталогов выгрузки."
    lines = ["Проверка чтения · без записи"]
    for target in targets:
        path = target["unc_path"]
        name = str(target.get("name") or "Каталог")[:60]
        status = "недоступен для чтения"
        try:
            if stock._is_unc_path(path) and os.name != "nt":
                client = stock._resolve_smbclient_path(config)
                if not client:
                    status = "нет smbclient"
                elif smb_readable(client, target, subdir):
                    status = "чтение доступно"
            else:
                folder = stock._compose_target_dir(path, subdir)
                if folder and folder.is_dir() and os.access(folder, os.R_OK | os.X_OK):
                    status = "чтение доступно"
        except (OSError, ValueError, subprocess.TimeoutExpired):
            status = "ошибка доступа или тайм-аут"
        lines.append(f"{name} · {status}")
    return "\n".join(lines)


def smb_readable(client, target, subdir):
    from extensions import supplier_stock_files as stock

    parsed = stock._split_unc_path(target["unc_path"])
    if not parsed:
        return False
    server, share, base = parsed
    folder = stock._normalize_subdir("/".join(filter(None, [base, subdir])))
    args = [client, f"//{server}/{share}"]
    if folder:
        args.extend(["-D", folder])
    auth = None
    try:
        if target.get("login"):
            domain, user = stock._split_smb_login(target["login"])
            auth = stock._create_smbclient_auth_file(
                user or target["login"], target.get("password"), domain
            )
            args.extend(["-A", auth])
        else:
            args.append("-N")
        result = subprocess.run(
            [*args, "-c", "ls"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=5,
            check=False,
        )
        return result.returncode == 0 and b"NT_STATUS" not in result.stdout
    finally:
        if auth:
            Path(auth).unlink(missing_ok=True)
