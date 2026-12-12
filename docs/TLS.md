# UAEG TLS Guide — Certificates, Private Keys and HTTPS

This guide explains everything you need to install UAEG with working HTTPS:
what the `--cert` and `--key` options expect, why they must form a matching
pair, how SAN validation works, and how to troubleshoot the common failures.

Operators who want the short version can jump to
[the quick matrix](#quick-reference-which-option-should-i-use).

---

## 1. What TLS protects in UAEG

UAEG serves its public MCP endpoint over HTTPS. Every agent request carries
a bearer key — the credential that grants **full root shell execution on
this server**. Without TLS that credential would cross the network in
plaintext. The dashboard (when exposed publicly) additionally *requires*
TLS before it will bind publicly.

UAEG supports three TLS modes:

| Mode | Selected by | Material | Trust |
|---|---|---|---|
| `certbot` | `--domain gw.example.com` | Let's Encrypt (automated) | trusted by all clients |
| `manual` | `--cert FILE --key FILE` | your own certificate | depends on your CA |
| `self-signed` | `--self-signed` (default) | generated on the server | NOT trusted by hosted clients |

> **Self-signed limitation:** hosted MCP platforms (cloud agents) perform
> standard certificate validation and will **reject a self-signed
> certificate**. Self-signed mode exists for LAN testing, isolated
> deployments and situations where you import the certificate fingerprint
> into the client manually. For real hosted-agent connections use a domain
> + Let's Encrypt, or a certificate from a CA your client trusts.

## 2. X.509 certificates and private keys, in one page

- An **X.509 certificate** is a signed statement: "this public key belongs
  to this name (and these alternative names), issued by this CA, valid from
  X until Y". Clients use it to authenticate the *server* and to encrypt
  the session.
- A **private key** is the secret half of the key pair. The server proves
  its identity by demonstrating it holds the private key matching the
  certificate's public key.
- **PEM format** is the base64 text encoding you see in these files:
  a certificate is wrapped in `-----BEGIN CERTIFICATE-----` blocks, a key
  in `-----BEGIN PRIVATE KEY-----` (or `-----BEGIN RSA PRIVATE KEY-----`
  for the legacy PKCS##8/PKCS##1 forms). OpenSSL tools (and UAEG) read PEM.
- A certificate and a key must form a **matching pair** from the SAME
  issuance: the certificate's embedded public key must equal the key's
  public part. A valid certificate next to the *wrong* key is one of the
  most common installation failures — both files parse cleanly, and the
  service only fails when it first tries to serve HTTPS.

### The Let's Encrypt file names

| File | Contains | Use as |
|---|---|---|
| `fullchain.pem` | your certificate **plus every intermediate CA certificate** needed to build the chain to a trusted root | `--cert` (UAEG writes this to `tls.cert`) |
| `privkey.pem` | the private key for that certificate | `--key` (UAEG writes this to `tls.key`) |
| `cert.pem` | your certificate **only**, no intermediates | not sufficient on its own (see below) |

**Why `cert.pem` may not be enough:** a client must build the full chain
*server certificate → intermediates → trusted root*. If the server presents
only the leaf certificate, clients that do not already have the
intermediate cached will fail with "unable to verify the first certificate"
/ "untrusted chain" errors. That is why UAEG's installer and docs use
`fullchain.pem` — always pass the full chain, never the bare leaf.

## 3. SAN validation — why hostname verification fails without it

Since 2017 (RFC 6125, enforced by all modern client stacks) hostname
verification uses **only** the `subjectAltName` (SAN) extension — the
Common Name (CN) is ignored. A certificate is valid for a host only when
one SAN entry matches:

- `DNS:gw.example.com` for a DNS name (case-insensitive), or
- `IP:203.0.113.7` / `IP:2001:db8::1` for IP literals (v4 and v6, compared
  semantically).

UAEG validates the SAN against the **configured public host** at THREE
places:

1. **The installer preflight** — before any mutation. With `--public-ip` /
   `--domain` the SAN is checked at argument-parse time; the pair match,
   parse and expiry are always checked there (and again as root before the
   service is stopped).
2. **The TLS provisioning phase** — through `uaeg.tlsutil` with the fully
   resolved host, including semantic IPv6 comparison. A wrong-SAN
   certificate is a refused installation, not a runtime surprise.
3. **Every service startup** — `uaeg doctor` reports it; the server warns
   loudly for manual/certbot mode and refuses to start with expired or
   unparseable material (fail closed).

**DNS vs IP certificates:** a certificate issued for `DNS:example.com`
does NOT cover `IP:1.2.3.4`, even if that IP hosts the domain — SAN
entries are typed. If your agents connect by IP, the certificate needs an
`IP:` SAN for that address (Let's Encrypt does not issue IP certificates
for most cases; use a DNS name instead). Conversely an `IP:` SAN never
matches a DNS-name connection.

## 4. The three installation recipes

### 4.1 Existing Let's Encrypt certificate (manual mode)

If you already run certbot (or another ACME client) and want UAEG to use
the existing certificate — e.g. a multi-service host where one name serves
several daemons:

```bash
sudo ./install.sh \
  --cert /etc/letsencrypt/live/gateway.example.com/fullchain.pem \
  --key  /etc/letsencrypt/live/gateway.example.com/privkey.pem \
  --public-ip gateway.example.com
```

Notes:

- `--public-ip` also accepts a DNS name: it is stored as `public_host`
  (the host agents connect to) and is what the SAN is validated against.
- Renewals are **your** job: UAEG warns at startup within the renewal
  window (`RENEWAL_WINDOW_DAYS`, 30 by default) and `uaeg doctor` reports
  expiry. Add a deploy hook that restarts UAEG after renewal:
  `systemctl restart uaeg` (systemd hosts) or `rc-service uaeg restart`
  (OpenRC/Alpine hosts).
- Copy or point at the live files; `chmod 0600 privkey.pem` — see
  [permissions](#6-file-permissions).

### 4.2 Automated Let's Encrypt (certbot mode)

The simplest trusted setup on a host with a public DNS name and port 80
reachable:

```bash
sudo ./install.sh --domain gateway.example.com
```

The installer runs `certbot certonly --standalone`, writes the renewal
deploy hook that reloads UAEG, and the config records `tls.mode=certbot`.
Renewals are then automatic (certbot's timer + the deploy hook).

### 4.3 Self-signed (testing only)

```bash
sudo ./install.sh --self-signed
```

The certificate is provisioned by `uaeg.tlsutil` with exactly one
correctly typed SAN for the configured host, generated atomically, and
**reused only while valid**: on every startup the server re-validates the
pair (parse, key match, SAN coverage, renewal window) and **rotates** it
loudly when it no longer matches the configured host or is near expiry.
Rotation changes the certificate fingerprint — clients that pinned the old
fingerprint must re-import the new one (this is announced in the log).

## 5. Certificate from an external / internal CA

Any CA your clients trust works — a corporate CA, a private CA you
operate, or a commercial certificate:

```bash
sudo ./install.sh --cert /etc/ssl/uaeg/fullchain.pem --key /etc/ssl/uaeg/privkey.pem
```

Requirements:

- `--cert` must contain the **full chain** (leaf + intermediates) in PEM;
  `--key` must be an **unencrypted** PEM private key (UAEG does not unlock
  passphrase-protected keys at startup);
- the certificate's SAN must cover the host agents will connect to;
- the certificate must not be expired at install time (the preflight
  rejects it) and must be renewed before expiry (30-day warning window);
- intermediate CA certificates are also acceptable — but the *root* CA
  must not be in the served chain.

## 6. File permissions

- The **private key** must be readable by the service user (root) and
  should be mode `0600` — group/world-readable key material is a
  local-privilege risk. The installer preflight warns when the key is
  readable beyond its owner; `uaeg doctor` reports it as a failure.
  Fix: `sudo chmod 0600 /etc/letsencrypt/live/<name>/privkey.pem`.
- The **certificate (chain)** is public material; `0644` is normal.
- Never make the key directory world-writable; never copy a private key
  into a repository or a backup that is not access-restricted.

UAEG's TLS material lives under the data dir (`/var/lib/uaeg/tls` for
self-signed; manual/certbot material stays where you put it and is
referenced from the configuration).

## 7. Expiration and renewal

| Event | Behavior |
|---|---|
| Certificate expired | installer preflight REFUSES the pair; the server refuses to start (fail closed); `uaeg doctor` reports EXPIRED |
| Expires within 30 days | installer note; startup warning; `uaeg doctor` warns with the exact `notAfter` |
| Certbot renewals | automatic (timer + deploy hook restarts UAEG) |
| Manual renewals | replace the files, restart UAEG (`systemctl restart uaeg` / `rc-service uaeg restart`) |

## 8. Troubleshooting the common TLS errors

| Symptom | Meaning | Fix |
|---|---|---|
| `manual TLS preflight: the certificate and the private key do NOT belong to each other` | cert/key pair mismatch | supply the key from the SAME issuance as the certificate (`fullchain.pem` + `privkey.pem` pair) |
| `cannot parse the certificate` / `cannot parse the private key` | not valid PEM X.509 / not a usable PEM key | check the file, decode order (leaf first for chains), remove passphrase protection from the key |
| `the certificate has EXPIRED` | past `notAfter` | renew (`certbot renew` or a new pair), re-run the installer |
| `the certificate does not cover the configured host` | SAN does not match `public_host` | pass `--public-ip`/`--domain` matching the SAN, or issue a certificate covering the host |
| `unable to verify the first certificate` / `self-signed certificate in chain` on clients | incomplete chain served | use `fullchain.pem`, not `cert.pem` |
| Hosted client rejects the connection while local `curl -k` works | self-signed material | move to a domain + certbot or a trusted-CA certificate |
| `SSL_ERROR: certificate verify failed` with correct chain | hostname mismatch | connect by the SAN-covered name, or fix `public_host` |
| Doctor: `private key is readable beyond its owner` | permissions too open | `chmod 0600 <key>` |

Diagnostic tools:

```bash
sudo uaeg doctor            # full TLS validation with remediation text
sudo uaeg doctor --json | jq '.checks[] | select(.name == "TLS certificate")'
openssl x509 -in fullchain.pem -noout -subject -dates -ext subjectAltName
openssl x509 -in cert.pem -noout -pubkey | sha256sum
openssl pkey -in privkey.pem -pubout | sha256sum   # equal hashes = matching pair
```

The installer's preflight output is honest about its scope: a passing
preflight means the FILES are validated; actual service startup is
verified at the end of the installation (and by `uaeg doctor` afterwards).

## 9. Quick reference: which option should I use?

| Your situation | Command |
|---|---|
| Public DNS name, port 80 free (best) | `sudo ./install.sh --domain gw.example.com` |
| Existing Let's Encrypt cert on this host | `sudo ./install.sh --cert .../fullchain.pem --key .../privkey.pem --public-ip gw.example.com` |
| Corporate/internal CA certificate | `sudo ./install.sh --cert fullchain.pem --key privkey.pem` |
| LAN-only testing / fingerprint pinning | `sudo ./install.sh --self-signed` |

Related documentation: `docs/INSTALL.md` (installer options),
`docs/CONFIGURATION.md` (`tls.*` keys), `docs/TROUBLESHOOTING.md`,
`docs/SECURITY.md` (threat model).
