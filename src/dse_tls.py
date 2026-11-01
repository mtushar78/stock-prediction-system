"""Shared TLS handling for dsebd.org requests.

DSE renewed their certificate (Sectigo "Public Server Authentication CA DV R36"
issuer) but their server does NOT send the intermediate certificate, so strict
clients fail with "unable to get local issuer certificate". Browsers hide this
by caching the intermediate.

We restore verification by bundling the missing intermediate into our CA file
(Option A: ``DSE_CA_BUNDLE``), and ``dse_get`` falls back to an unverified
request if their chain breaks again (Option B).
"""

import os
import tempfile
import warnings

import requests
import certifi

# DSE moved its public site to www.dse.com.bd (a new Next.js app) around
# 2026-09-24; every legacy www.dsebd.org/*.php page now answers 410 Gone. The
# legacy pages still live, unchanged, on old.dsebd.org — use that host.
DSE_LEGACY_BASE = "https://old.dsebd.org"
# New site's JSON feed (same data as latest_share_price_scroll_l.php plus a
# real OPEN price). Used as the primary source by the daily scraper.
DSE_LIVE_SNAPSHOT_URL = "https://www.dse.com.bd/api/live/snapshot"
from urllib3.exceptions import InsecureRequestWarning

# Sectigo "Public Server Authentication CA DV R36" intermediate, fetched from
# http://crt.sectigo.com/SectigoPublicServerAuthenticationCADVR36.crt
# (the CA Issuers URI advertised in the dsebd.org leaf certificate's AIA).
_DSE_INTERMEDIATE_PEM = """-----BEGIN CERTIFICATE-----
MIIGTDCCBDSgAwIBAgIQOXpmzCdWNi4NqofKbqvjsTANBgkqhkiG9w0BAQwFADBf
MQswCQYDVQQGEwJHQjEYMBYGA1UEChMPU2VjdGlnbyBMaW1pdGVkMTYwNAYDVQQD
Ey1TZWN0aWdvIFB1YmxpYyBTZXJ2ZXIgQXV0aGVudGljYXRpb24gUm9vdCBSNDYw
HhcNMjEwMzIyMDAwMDAwWhcNMzYwMzIxMjM1OTU5WjBgMQswCQYDVQQGEwJHQjEY
MBYGA1UEChMPU2VjdGlnbyBMaW1pdGVkMTcwNQYDVQQDEy5TZWN0aWdvIFB1Ymxp
YyBTZXJ2ZXIgQXV0aGVudGljYXRpb24gQ0EgRFYgUjM2MIIBojANBgkqhkiG9w0B
AQEFAAOCAY8AMIIBigKCAYEAljZf2HIz7+SPUPQCQObZYcrxLTHYdf1ZtMRe7Yeq
RPSwygz16qJ9cAWtWNTcuICc++p8Dct7zNGxCpqmEtqifO7NvuB5dEVexXn9RFFH
12Hm+NtPRQgXIFjx6MSJcNWuVO3XGE57L1mHlcQYj+g4hny90aFh2SCZCDEVkAja
EMMfYPKuCjHuuF+bzHFb/9gV8P9+ekcHENF2nR1efGWSKwnfG5RawlkaQDpRtZTm
M64TIsv/r7cyFO4nSjs1jLdXYdz5q3a4L0NoabZfbdxVb+CUEHfB0bpulZQtH1Rv
38e/lIdP7OTTIlZh6OYL6NhxP8So0/sht/4J9mqIGxRFc0/pC8suja+wcIUna0HB
pXKfXTKpzgis+zmXDL06ASJf5E4A2/m+Hp6b84sfPAwQ766rI65mh50S0Di9E3Pn
2WcaJc+PILsBmYpgtmgWTR9eV9otfKRUBfzHUHcVgarub/XluEpRlTtZudU5xbFN
xx/DgMrXLUAPaI60fZ6wA+PTAgMBAAGjggGBMIIBfTAfBgNVHSMEGDAWgBRWc1hk
lfmSGrASKgRieaFAFYghSTAdBgNVHQ4EFgQUaMASFhgOr872h6YyV6NGUV3LBycw
DgYDVR0PAQH/BAQDAgGGMBIGA1UdEwEB/wQIMAYBAf8CAQAwHQYDVR0lBBYwFAYI
KwYBBQUHAwEGCCsGAQUFBwMCMBsGA1UdIAQUMBIwBgYEVR0gADAIBgZngQwBAgEw
VAYDVR0fBE0wSzBJoEegRYZDaHR0cDovL2NybC5zZWN0aWdvLmNvbS9TZWN0aWdv
UHVibGljU2VydmVyQXV0aGVudGljYXRpb25Sb290UjQ2LmNybDCBhAYIKwYBBQUH
AQEEeDB2ME8GCCsGAQUFBzAChkNodHRwOi8vY3J0LnNlY3RpZ28uY29tL1NlY3Rp
Z29QdWJsaWNTZXJ2ZXJBdXRoZW50aWNhdGlvblJvb3RSNDYucDdjMCMGCCsGAQUF
BzABhhdodHRwOi8vb2NzcC5zZWN0aWdvLmNvbTANBgkqhkiG9w0BAQwFAAOCAgEA
YtOC9Fy+TqECFw40IospI92kLGgoSZGPOSQXMBqmsGWZUQ7rux7cj1du6d9rD6C8
ze1B2eQjkrGkIL/OF1s7vSmgYVafsRoZd/IHUrkoQvX8FZwUsmPu7amgBfaY3g+d
q1x0jNGKb6I6Bzdl6LgMD9qxp+3i7GQOnd9J8LFSietY6Z4jUBzVoOoz8iAU84OF
h2HhAuiPw1ai0VnY38RTI+8kepGWVfGxfBWzwH9uIjeooIeaosVFvE8cmYUB4TSH
5dUyD0jHct2+8ceKEtIoFU/FfHq/mDaVnvcDCZXtIgitdMFQdMZaVehmObyhRdDD
4NQCs0gaI9AAgFj4L9QtkARzhQLNyRf87Kln+YU0lgCGr9HLg3rGO8q+Y4ppLsOd
unQZ6ZxPNGIfOApbPVf5hCe58EZwiWdHIMn9lPP6+F404y8NNugbQixBber+x536
WrZhFZLjEkhp7fFXf9r32rNPfb74X/U90Bdy4lzp3+X1ukh1BuMxA/EEhDoTOS3l
7ABvc7BYSQubQ2490OcdkIzUh3ZwDrakMVrbaTxUM2p24N6dB+ns2zptWCva6jzW
r8IWKIMxzxLPv5Kt3ePKcUdvkBU/smqujSczTzzSjIoR5QqQA6lN1ZRSnuHIWCvh
JEltkYnTAH41QJ6SAWO66GrrUESwN/cgZzL4JLEqz1Y=
-----END CERTIFICATE-----
"""


def _build_dse_ca_bundle():
    """Write certifi roots + the missing DSE intermediate to a cache file.

    Returns the bundle path, or certifi's default bundle if anything fails.
    """
    try:
        with open(certifi.where(), "r", encoding="utf-8") as f:
            roots = f.read()
        bundle = roots.rstrip() + "\n" + _DSE_INTERMEDIATE_PEM.strip() + "\n"
        path = os.path.join(tempfile.gettempdir(), "dse_ca_bundle.pem")
        with open(path, "w", encoding="utf-8") as f:
            f.write(bundle)
        return path
    except Exception as e:  # pragma: no cover - defensive
        print(f"Warning: could not build DSE CA bundle ({e}); using certifi default")
        return certifi.where()


DSE_CA_BUNDLE = _build_dse_ca_bundle()


def dse_get(url, **kwargs):
    """``requests.get`` for dsebd.org with the cert chain fixed.

    Option A: verify against certifi roots + the bundled DSE intermediate.
    Option B: if DSE's chain is still broken (e.g. they rotated intermediates),
    retry without verification so data keeps flowing, logging loudly.
    """
    kwargs.setdefault("verify", DSE_CA_BUNDLE)
    try:
        return requests.get(url, **kwargs)
    except requests.exceptions.SSLError as ssl_err:
        print(f"Warning: TLS verification failed ({ssl_err}); "
              f"retrying WITHOUT certificate verification")
        kwargs["verify"] = False
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", category=InsecureRequestWarning)
            return requests.get(url, **kwargs)
