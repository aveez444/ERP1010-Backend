# apps/crm_link/client.py
"""Calls to the ApoCorp CRM's API with the company's API key. `request` is the one place that talks HTTP (tests replace it)."""
import json
import urllib.error
import urllib.parse
import urllib.request


class CrmError(Exception):
    def __init__(self, message, status=None, data=None):
        super().__init__(message)
        self.status, self.data = status, data


def request(method, url, headers, body=None, timeout=20):
    """→ (status code, parsed JSON or text). Network problems raise CrmError."""
    data = json.dumps(body, default=str).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:      # noqa: S310 — address set by a manager
            code, raw = resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        code, raw = exc.code, exc.read() if exc.fp else b''
    except Exception as exc:                                             # DNS, refused, timeout, TLS …
        raise CrmError(f'Could not reach the CRM: {type(exc).__name__}: {exc}')
    text = raw.decode('utf-8', 'replace')
    try:
        return code, json.loads(text) if text else None
    except ValueError:
        return code, text


def _message(data):
    if isinstance(data, dict):
        if 'detail' in data:
            return str(data['detail'])
        parts = []
        for k, v in data.items():
            parts.append(f'{k}: {v[0] if isinstance(v, list) and v else v}')
        return '; '.join(parts)[:500]
    return str(data)[:500]


class Crm:
    def __init__(self, settings):
        self.base = settings.crm_url.rstrip('/') + '/api/'
        self.headers = {'Authorization': f'Bearer {settings.api_key}', 'Content-Type': 'application/json',
                        'Accept': 'application/json', 'User-Agent': 'ApoCorp-ERP-CRM-Link/1.0'}
        self.calls = 0

    def call(self, method, path, body=None, ok=(200, 201, 204)):
        self.calls += 1
        code, data = request(method, self.base + path, self.headers, body)
        if code not in ok:
            raise CrmError(f'CRM said {code}: {_message(data)}', status=code, data=data)
        return data

    @staticmethod
    def q(code):
        return urllib.parse.quote(str(code), safe='')

    # ── the bridge endpoints ─────────────────────────────────────────────────
    def check(self):
        return self.call('GET', 'accounts/?page_size=1')

    def get_linked(self, obj, code):
        try:
            return self.call('GET', f'integrations/external/erp/{obj}/{self.q(code)}/')
        except CrmError as exc:
            if exc.status == 404:
                return None
            raise

    def upsert(self, obj, code, data):
        return self.call('PUT', f'integrations/external/erp/{obj}/{self.q(code)}/', data)

    def link(self, obj, code, crm_id):
        return self.call('POST', f'integrations/external/erp/{obj}/{self.q(code)}/link/', {'id': crm_id})

    def search(self, plural, text):
        return (self.call('GET', f'{plural}/?q={self.q(text)}&page_size=20') or {}).get('results', [])

    def send_documents(self, documents):
        return self.call('POST', 'integrations/erp/documents/', {'documents': documents})
