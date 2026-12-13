# PENETRATION TEST AUTHORIZATION TEMPLATE — UAEG

**Fill in every field, sign, and hand this letter to the engaged testing
company BEFORE any testing begins.** The signed letter is a mandatory part
of the engagement package (see PENETRATION_TEST_SCOPE.md); the final
report must reference it.

---

## Letter of authorization

To: **[testing company / independent tester name and address]**

From: **[system owner legal name, role, company]**

Date: **[YYYY-MM-DD]**

Engagement reference: **[unique engagement id]**

I, the undersigned, am the lawful owner and administrator of the
information systems described below and hereby authorize
**[testing company / tester]** ("the Tester") to conduct a penetration
test against them under the terms of this letter.

### 1. Systems authorized for testing (the "PT host")

| Field | Value |
|---|---|
| Host | **[staging VPS hostname / IP — disposable, dedicated]** |
| Operating system | Debian 12 and/or Alpine 3.20 (fresh install) |
| Software under test | UAEG v**[version]** — https://github.com/smahud/uaeg (commit **[full SHA]**) |
| Installation | fresh install from the pinned release channel (install.sh) |
| Exposed services | MCP HTTPS on port 3902; dashboard on **[bind:port]** |
| Valid credentials provided | **[e.g. one agent key + dashboard password, delivered out-of-band]** |
| Snapshot taken before testing | **[backup/snapshot id]** |

### 2. Scope

Exactly the test categories and cases of `PENETRATION_TEST_SCOPE.md`
§3 (reference **[engagement id]** in the scope document). No other
system, network, or account is authorized.

### 3. Explicit restrictions

- The PT host is the ONLY authorized target. Attacks against GitHub
  infrastructure, the repository's release signing environment, any
  production host, any third-party system, or any network device
  en route are PROHIBITED.
- Destructive techniques (data corruption, service destruction) are
  permitted ONLY on the PT host, since it is disposable and rebuilt from
  the snapshot above.
- No social engineering, no physical access, no testing of personnel.
- Testing windows: **[e.g. 24/7; the PT host is dedicated]**.

### 4. Handling of findings

- All findings are CONFIDENTIAL, shared with the owner only.
- The Tester must deliver the report specified in
  `PENETRATION_TEST_SCOPE.md` §4 (methodology, findings with evidence
  and severity, remediation guidance, retest results).
- No unresolved Critical or High findings are acceptable for the
  production release gate; the owner commits to fixing and requesting a
  retest for every Critical/High finding.

### 5. Tester qualifications

The Tester warrants: **[certifications held, e.g. OSCP/CREST; years of
application-security testing experience; relevant prior engagements]**.

### 6. Signatures

Owner: ____________________  Date: ____________

(name, title, contact email)

Tester: ____________________  Date: ____________

(name, title, contact email)

---

## Compliance checklist (owner, before handing over)

- [ ] PT host freshly provisioned from the pinned release; NOT production.
- [ ] Snapshot/backup of the PT host taken and id recorded above.
- [ ] Scope document (PENETRATION_TEST_SCOPE.md) attached with the
      engagement reference filled in.
- [ ] Test credentials delivered out-of-band (not in this letter).
- [ ] Point of contact for the engagement window nominated.
- [ ] This letter signed by BOTH parties before the first packet.
