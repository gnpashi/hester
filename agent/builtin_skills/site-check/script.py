import ipaddress
import json
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


def public(host):
    """Only sites on the internet: never this server, the local network or cloud metadata."""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as e:
        raise ValueError(f"can't find {host}: {e}") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise ValueError(f"{host} is a private address ({ip}): only public sites")


class NoPrivateRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        public(urllib.parse.urlsplit(newurl).hostname or "")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


opener = urllib.request.build_opener(NoPrivateRedirects())
HEADERS = {"User-Agent": "Hester site-check"}


def check(target):
    url = target.strip()
    if "://" not in url:
        url = "https://" + url
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return {"url": target, "up": False, "error": "not a web address"}
    try:
        public(parts.hostname)
    except ValueError as e:
        return {"url": target, "up": False, "error": str(e)}
    start = time.monotonic()
    for method in ("HEAD", "GET"):  # some sites refuse HEAD
        req = urllib.request.Request(url, method=method, headers=HEADERS)
        try:
            with opener.open(req, timeout=10) as r:
                return {"url": target, "up": True, "status": r.status, "ms": int((time.monotonic() - start) * 1000),
                        "final_url": r.geturl()}
        except urllib.error.HTTPError as e:
            if method == "HEAD" and e.code in (403, 405, 501):
                continue
            return {"url": target, "up": e.code < 500, "status": e.code,
                    "ms": int((time.monotonic() - start) * 1000)}
        except ValueError as e:  # a redirect to a private address
            return {"url": target, "up": False, "error": str(e)}
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, "reason", e)
            if isinstance(reason, ssl.SSLCertVerificationError):
                # It answered; only its certificate couldn't be checked. Ask once more,
                # unverified (a ping sends nothing), to say whether it is up.
                quiet = urllib.request.build_opener(NoPrivateRedirects(),
                                                    urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
                try:
                    with quiet.open(urllib.request.Request(url, method="GET", headers=HEADERS), timeout=10) as r:
                        return {"url": target, "up": True, "status": r.status,
                                "ms": int((time.monotonic() - start) * 1000), "final_url": r.geturl(),
                                "certificate": f"could not be verified: {reason.verify_message}"}
                except (urllib.error.URLError, OSError, ValueError):
                    pass
            return {"url": target, "up": False, "error": str(reason), "ms": int((time.monotonic() - start) * 1000)}
    return {"url": target, "up": False, "error": "no answer"}


data = json.load(sys.stdin)
urls = data.get("url") if isinstance(data, dict) else data
urls = urls if isinstance(urls, list) else [urls]
urls = [u for u in urls if isinstance(u, str) and u.strip()][:5]
if not urls:
    sys.exit('input: {"url": "example.com"}')
print(json.dumps({"results": [check(u) for u in urls]}))
