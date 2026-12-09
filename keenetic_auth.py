"""Keenetic RCI sessions and Windows DPAPI-protected credential storage.
"""
import base64
import ctypes
import hashlib
import hmac
import ipaddress
import json
import os
import re
import sys
import threading
import time
from urllib.parse import urlsplit, urlunsplit
from functools import partial

from build import APP_NAME, APP_NAME_LONG

import requests

def get_application_hash(entry_path=None):
    """Идентификатор экземпляра по пути запуска, совместимый с настройками."""
    if entry_path is None:
        entry_path = sys.executable if getattr(sys, 'frozen', False) else sys.argv[0]
    normalized = os.path.abspath(os.fspath(entry_path)).lower()
    return base64.urlsafe_b64encode(normalized.encode('utf-8')).decode('utf-8').rstrip('=')


def get_instance_registry_path(entry_path=None):
    return rf"Software\{APP_NAME}\Instances\{get_application_hash(entry_path)}"


class AuthError(requests.exceptions.RequestException):
    """Authentication failed, without including credentials or server data."""


class NDW4PhaseOneUnavailable(AuthError):
    """Only HTTP 401 without X-NDM-Data on phase 1 permits a legacy retry."""


def normalize_url(url):
    url = url.strip()
    if '://' not in url:
        url = 'http://' + url
    try:
        p = urlsplit(url)
        port = p.port  # Also validates the port.
        if p.scheme.lower() not in ('http', 'https') or not p.hostname or any(c.isspace() for c in p.netloc) or p.netloc.endswith(':') or p.username is not None or p.password is not None or p.path not in ('', '/') or p.query or p.fragment:
            raise ValueError
        if port is not None and not 1 <= port <= 65535:
            raise ValueError
        host = p.hostname
        try:
            ipaddress.ip_address(host)
        except ValueError:
            # Numeric dotted addresses must be valid IPv4, not DNS names.
            if re.fullmatch(r'[0-9.]+', host) or ':' in host:
                raise ValueError
            ascii_host = host.encode('idna').decode('ascii').rstrip('.')
            labels = ascii_host.split('.')
            if len(ascii_host) > 253 or any(
                not re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?', label)
                for label in labels
            ):
                raise ValueError
    except (ValueError, UnicodeError):
        raise ValueError('Укажите адрес роутера: http://192.168.1.1 или http://192.168.1.1:81') from None
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), '', '', ''))


def uses_auth(url):
    return urlsplit(normalize_url(url)).port is None


def _credential_name(url, username):
    value = normalize_url(url) + '\n' + username
    return "KeeneticPassword_" + hashlib.sha256(value.encode('utf-8')).hexdigest()


class _Blob(ctypes.Structure):
    _fields_ = [('cbData', ctypes.c_ulong), ('pbData', ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi(data, decrypt=False):
    if os.name != 'nt':
        raise OSError('Защита пароля доступна только в Windows (DPAPI)')
    buf = ctypes.create_string_buffer(data, len(data))
    source = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    output = _Blob()
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    if decrypt:
        fn = crypt.CryptUnprotectData
        fn.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_Blob)]
        ok = fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output))
    else:
        fn = crypt.CryptProtectData
        fn.argtypes = [ctypes.POINTER(_Blob), ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_Blob)]
        ok = fn(ctypes.byref(source), 'PolicyTraySwitch', None, None, None, 1, ctypes.byref(output))
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        kernel.LocalFree(output.pbData)


def save_password(url, username, password, registry_path=None):
    import winreg
    encrypted = _dpapi(password.encode('utf-8'))
    registry_path = registry_path or get_instance_registry_path()
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, registry_path) as key:
        winreg.SetValueEx(key, _credential_name(url, username), 0, winreg.REG_BINARY, encrypted)


def load_password(url, username, registry_path=None):
    import winreg
    registry_path = registry_path or get_instance_registry_path()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, registry_path) as key:
            data, kind = winreg.QueryValueEx(key, _credential_name(url, username))
    except FileNotFoundError:
        return None
    if kind != winreg.REG_BINARY:
        raise OSError('Неверный формат сохранённого пароля')
    return _dpapi(data, decrypt=True).decode('utf-8')



def _token_name(url):
    return "KeeneticToken_" + hashlib.sha256(normalize_url(url).encode('utf-8')).hexdigest()


def validate_token(token):
    # Header values must not contain whitespace or control characters.
    if not token or len(token) > 4096 or not all(33 <= ord(c) <= 126 for c in token):
        raise ValueError('Токен должен содержать только печатные символы ASCII без пробелов')
    return token


def mask_token(token):
    if not token:
        return 'Не сохранён'
    if len(token) <= 6:
        return '••••••'
    return token[:3] + '...' + token[-3:]


def save_token(url, token, registry_path=None):
    import winreg
    encrypted = _dpapi(validate_token(token).encode('ascii'))
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, registry_path or get_instance_registry_path()) as key:
        winreg.SetValueEx(key, _token_name(url), 0, winreg.REG_BINARY, encrypted)


def load_token(url, registry_path=None):
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, registry_path or get_instance_registry_path()) as key:
            data, kind = winreg.QueryValueEx(key, _token_name(url))
    except FileNotFoundError:
        return None
    if kind != winreg.REG_BINARY:
        raise OSError('Неверный формат сохранённого токена')
    return validate_token(_dpapi(data, decrypt=True).decode('ascii'))


def _ndw4_endpoint(header):
    match = re.search(r'x-ndw4-interactive\b([^,]*)', header, re.I)
    if not match:
        return None
    endpoint = re.search(r'\bendpoint="([^"]+)"', match.group(1), re.I)
    if not endpoint:
        raise AuthError('Роутер не указал адрес авторизации NDW4')
    path = endpoint.group(1)
    p = urlsplit(path)
    if not path.startswith('/') or path.startswith('//') or p.netloc or p.scheme or p.fragment:
        raise AuthError('Роутер указал недопустимый адрес авторизации NDW4')
    return path


def _ndw4_data(response, phase):
    if not response.headers.get('X-NDM-Data'):
        if phase == 1 and response.status_code == 401 and 'X-NDM-Data' not in response.headers:
            raise NDW4PhaseOneUnavailable('NDW4: HTTP 401 на этапе 1 без X-NDM-Data; пароль ещё не проверялся. Проверьте логин, блокировку и совместимость роутера')
        raise AuthError(f'NDW4: на этапе {phase} отсутствует X-NDM-Data (HTTP {response.status_code})')
    try:
        data = json.loads(base64.b64decode(response.headers['X-NDM-Data'], validate=True))
        if not isinstance(data, dict) or data.get('error') or data.get('e'):
            raise ValueError
        return data
    except (KeyError, ValueError, TypeError):
        raise AuthError('Ошибка авторизации NDW4: некорректный ответ роутера') from None


class KeeneticClient:
    def __init__(self, url, username='', password=None, session=None, password_loader=None, logger=None, registry_path=None, auth_protocol='auto', credential_type='password', token=None, token_loader=None):
        if auth_protocol not in ('auto', 'ndw2', 'ndw4'):
            raise ValueError('Неизвестный протокол авторизации')
        if credential_type not in ('password', 'token'):
            raise ValueError('Неизвестный метод авторизации')
        self.credential_type = credential_type
        self.token = token
        self.token_loader = token_loader if token_loader is not None else partial(load_token, registry_path=registry_path)
        self._token_capability_checked = False
        self.auth_protocol = auth_protocol
        self.url = normalize_url(url)
        self.auth_enabled = uses_auth(self.url)
        self.username = username.strip()
        self.password = password
        self.password_loader = password_loader if password_loader is not None else partial(load_password, registry_path=registry_path)
        self.logger = logger
        self.session = session or requests.Session()
        self.session.headers['User-agent'] = APP_NAME_LONG
        self._authenticated = False
        self.auth_method = None
        self.used_ndw2_fallback = False
        self._lock = threading.RLock()
        self._failed_at = 0
        self._last_error = None

    def _post_auth(self, path, data):
        return self.session.post(self.url + path, json=data, timeout=5, allow_redirects=False)

    def _ndw4(self, endpoint, password):
        try:
            from argon2.low_level import hash_secret_raw, Type
        except ImportError:
            raise AuthError('Для NDW4 установите пакет argon2-cffi') from None

        # Этап 1: запрашиваем параметры, пароль на этом этапе не отправляется.
        client_nonce = base64.b64encode(os.urandom(16)).decode('ascii')
        response = self._post_auth(endpoint, {'login': self.username, 'nonce': client_nonce})
        challenge = _ndw4_data(response, 1)
        try:
            combined_nonce = challenge['nonce']
            salt = challenge['salt']
            iterations = int(challenge['iter'])
            memory_kib = int(challenge['memcost'])
            salt_bytes = base64.b64decode(salt, validate=True)
            if (not isinstance(combined_nonce, str)
                    or not combined_nonce.startswith(client_nonce)
                    or len(combined_nonce) <= len(client_nonce)
                    or len(combined_nonce) > 1024
                    or len(salt_bytes) != 16
                    or not 1 <= iterations <= 64
                    or not 8 <= memory_kib <= 262144):
                raise ValueError
            # Параметры подписываются в исходном виде, полученном от роутера.
            auth_message = (
                f"login1={self.username},nonce1={client_nonce};"
                f"iter2={challenge['iter']},memcost2={challenge['memcost']},"
                f"nonce2={combined_nonce},salt2={salt};"
                f"login3={self.username},nonce3={combined_nonce}"
            )
        except (KeyError, ValueError, TypeError):
            raise AuthError('Некорректные параметры авторизации NDW4') from None

        salted_password = hash_secret_raw(password.encode('utf-8'), salt_bytes,
                                          iterations, memory_kib, 1, 64, Type.ID)
        digest = hashlib.sha3_512
        client_key = hmac.new(salted_password, b'NDW4 Interactive Client Key', digest).digest()
        stored_key = digest(client_key).digest()
        server_key = hmac.new(salted_password, b'NDW4 Interactive Server Key', digest).digest()

        def make_proof(message):
            signature = hmac.new(stored_key, message.encode('utf-8'), digest).digest()
            proof_bytes = bytes(a ^ b for a, b in zip(client_key, signature))
            return base64.b64encode(proof_bytes).decode('ascii')

        # Этап 2: доказываем знание пароля и проверяем подпись роутера.
        response = self._post_auth(endpoint, {
            'login': self.username, 'nonce': combined_nonce, 'proof': make_proof(auth_message),
        })
        data = _ndw4_data(response, 2)
        signature = data.get('signature', '')
        expected = base64.b64encode(hmac.new(server_key, auth_message.encode('utf-8'), digest).digest()).decode('ascii')
        if not isinstance(signature, str) or not hmac.compare_digest(signature, expected):
            raise AuthError('Не удалось проверить подпись роутера NDW4')
        if self.logger:
            self.logger.debug('NDW4: подпись роутера проверена')

        # Этап 3 выполняется только после успешной проверки подписи.
        response = self._post_auth(endpoint, {
            'login': self.username,
            'nonce': combined_nonce,
            'signature-proof': make_proof(auth_message + ';signature4=' + signature),
        })
        if response.status_code != 200:
            raise AuthError('Авторизация NDW4 отклонена роутером')

    def _ndw2(self, response, password):
        if self.logger:
            self.logger.debug('Keenetic: выбрана авторизация NDW2')
        realm, challenge = response.headers.get('X-NDM-Realm'), response.headers.get('X-NDM-Challenge')
        if not realm or not challenge:
            raise AuthError('Роутер не предоставил заголовки авторизации Keenetic')
        digest = hashlib.md5(f'{self.username}:{realm}:{password}'.encode('utf-8')).hexdigest()
        key = hashlib.sha256((challenge + digest).encode('utf-8')).hexdigest()
        result = self._post_auth('/auth', {'login': self.username, 'password': key})
        if result.status_code != 200:
            raise AuthError('Авторизация NDW2 отклонена: проверьте имя пользователя и пароль')
        if self.logger:
            self.logger.info('Keenetic: авторизация NDW2 выполнена')

    @staticmethod
    def _offers_ndw2(response):
        return bool(re.search(r'\bx-ndw2-interactive\b', response.headers.get('WWW-Authenticate', ''), re.I))

    def _load_password(self):
        try:
            password = self.password if self.password is not None else self.password_loader(self.url, self.username)
        except (OSError, UnicodeError) as exc:
            raise AuthError('Не удалось прочитать защищённый пароль Windows') from exc
        if not password:
            raise AuthError('Введите пароль роутера в настройках')
        return password

    def _fallback_to_ndw2(self, password):
        # Только отказ первого этапа NDW4 без данных допускает переход.
        if self.logger:
            self.logger.warning('Keenetic: NDW4 отклонена до проверки пароля; пробуем менее защищённую NDW2')
        # После неудачи получаем новую cookie и новый challenge.
        self.session.cookies.clear()
        fresh_response = self.session.get(self.url + '/auth', timeout=5, allow_redirects=False)
        if fresh_response.status_code != 401 or not self._offers_ndw2(fresh_response):
            raise AuthError('NDW2: роутер не предоставил новое приглашение авторизации') from None
        self._ndw2(fresh_response, password)
        self.used_ndw2_fallback = True
        if self.logger:
            self.logger.warning('Keenetic: выполнен переход на NDW2; схема слабее NDW4')

    def _login_with_offered_protocol(self, response, password):
        endpoint = None
        if self.auth_protocol != 'ndw2':
            endpoint = _ndw4_endpoint(response.headers.get('WWW-Authenticate', ''))
        if self.auth_protocol == 'ndw4' and not endpoint:
            raise AuthError('Роутер не предложил авторизацию NDW4')
        if not endpoint:
            self._ndw2(response, password)
            return 'NDW2'
        if self.logger:
            self.logger.debug('Keenetic: выбрана авторизация NDW4')
        try:
            self._ndw4(endpoint, password)
        except NDW4PhaseOneUnavailable:
            if self.auth_protocol != 'auto' or not self._offers_ndw2(response):
                raise
            self._fallback_to_ndw2(password)
            return 'NDW2'
        if self.logger:
            self.logger.info('Keenetic: авторизация NDW4 выполнена')
        return 'NDW4'

    def _authenticate(self):
        # Повторные попытки после ошибки ждут пять минут в рамках этого клиента.
        if self._failed_at and time.monotonic() - self._failed_at < 300:
            raise AuthError(self._last_error)
        try:
            if self.logger:
                self.logger.debug('Авторизация Keenetic: GET /auth')
            response = self.session.get(self.url + '/auth', timeout=5, allow_redirects=False)
            if response.status_code == 200:
                self._authenticated = True
                self.auth_method = 'existing'
                if self.logger:
                    self.logger.info('Keenetic: сессия уже авторизована')
                return
            if response.status_code != 401:
                raise AuthError(f'Ошибка авторизации роутера: HTTP {response.status_code}')
            if not self.username:
                raise AuthError('Укажите имя пользователя роутера')
            password = self._load_password()
            self.used_ndw2_fallback = False
            self.auth_method = self._login_with_offered_protocol(response, password)
            self._authenticated = True
            self._failed_at = 0
        except AuthError as exc:
            self._authenticated = False
            self._failed_at = time.monotonic()
            self._last_error = str(exc)
            raise

    def _token_value(self):
        try:
            token = self.token if self.token is not None else self.token_loader(self.url)
            if token:
                return validate_token(token)
        except (OSError, UnicodeError, ValueError):
            raise AuthError('Не удалось прочитать или проверить токен') from None
        raise AuthError('Введите токен роутера в настройках')

    def _check_token_capability(self):
        if urlsplit(self.url).scheme != 'https':
            raise AuthError('Авторизация по токену доступна только по HTTPS')
        if self._token_capability_checked:
            return
        # x-ndw4-authenticate is the documented token indicator. Interactive
        # NDW4 alone is only a compatibility hint, not proof of token support.
        self.session.cookies.clear()
        try:
            response = self.session.get(self.url + '/auth', timeout=5, allow_redirects=False, verify=True)
        finally:
            self.session.cookies.clear()
        header = response.headers.get('WWW-Authenticate', '')
        if response.status_code not in (200, 401):
            raise AuthError(f'Не удалось проверить возможности роутера: HTTP {response.status_code}')
        if not re.search(r'\bx-ndw4-(?:authenticate|interactive)(?![a-z0-9_-])', header, re.I):
            raise AuthError('У Роутера отсутствует поддержка авторизации по токену, используйте имя пользователя и пароль')
        self._token_capability_checked = True

    def _request_with_token(self, method, path, **kwargs):
        # Не повторяем ошибочный токен на каждом опросе роутера.
        if self._failed_at and time.monotonic() - self._failed_at < 300:
            raise AuthError(self._last_error)
        try:
            return self._send_with_token(method, path, **kwargs)
        except AuthError as exc:
            self._failed_at = time.monotonic()
            self._last_error = str(exc)
            raise

    def _send_with_token(self, method, path, **kwargs):
        self._check_token_capability()
        token = self._token_value()
        headers = dict(kwargs.pop('headers', {}) or {})
        # Do not let callers override the token header using different casing.
        if any(k.lower() == 'x-ndma-tkn' for k in headers):
            raise ValueError('Заголовок токена задаётся клиентом')
        headers['X-NDMA-TKN'] = token
        kwargs['verify'] = True
        kwargs['allow_redirects'] = False
        self.session.cookies.clear()
        try:
            response = self.session.request(method, self.url + path, headers=headers, **kwargs)
        finally:
            self.session.cookies.clear()
        if response.status_code in (401, 403):
            raise AuthError(f'Роутер отклонил доступ по токену (HTTP {response.status_code}); проверьте токен, права и поддержку')
        return response

    def authenticate(self):
        """Проверить вход или токен, не сохраняя учётные данные."""
        if not self.auth_enabled:
            raise AuthError('Авторизация отключена: в адресе указан порт')
        with self._lock:
            if self.credential_type == 'token':
                response = self._request_with_token('GET', '/rci/show/version', timeout=5)
                if response.status_code != 200:
                    raise AuthError(f'Проверка токена: HTTP {response.status_code}')
                return 'токен'
            if not self._authenticated:
                self._authenticate()
            return self.auth_method

    def request(self, method, path, **kwargs):
        # One session/cookie jar shared safely by the tray's worker threads.
        if not path.startswith('/') or path.startswith('//'):
            raise ValueError('Invalid RCI path')
        kwargs.setdefault('timeout', 5)
        kwargs.setdefault('allow_redirects', False)
        headers = requests.structures.CaseInsensitiveDict(kwargs.pop('headers', None) or {})
        headers['User-agent'] = APP_NAME_LONG
        kwargs['headers'] = headers
        with self._lock:
            if self.auth_enabled and self.credential_type == 'token':
                return self._request_with_token(method, path, **kwargs)
            if self.auth_enabled and not self._authenticated:
                self._authenticate()
            response = self.session.request(method, self.url + path, **kwargs)
            if self.auth_enabled and response.status_code == 401:
                if self.logger:
                    self.logger.info('Keenetic: сессия истекла или отклонена, повторная авторизация')
                self._authenticated = False
                self._authenticate()
                response = self.session.request(method, self.url + path, **kwargs)
                if response.status_code == 401:
                    self._authenticated = False
                    self._failed_at = time.monotonic()
                    self._last_error = 'Роутер отклонил доступ к RCI после авторизации'
                    raise AuthError(self._last_error)
            return response
