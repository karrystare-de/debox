# Can debox still reach Exchange mail through OWA and EWS?

Research for [#23](https://github.com/karrystare-de/debox/issues/23), checked on 2026-12-09.
The question: can a script still list a mailbox and download attachments through OWA or EWS,
on Exchange Online and on on-premises Exchange, and with which sign-in? Sources are Microsoft
Learn, the Exchange and Microsoft 365 developer blogs, PyPI and exchangelib's own repository.
Lines marked *(inference)* are my reading, not a source's words.

## Short answer

- **The old `owa` type never called OWA.** Its HTTP half was Microsoft Graph; its other half
  was EWS through exchangelib with NTLM (see "What the old client did").
- **Exchange Online: EWS is being switched off.** Blocking started on 1 October 2026. An admin
  can turn it back on only until 1 April 2027, when it is gone for good, with no exceptions.
  Basic sign-in has been off since 2022–2023, so only OAuth ever works there.
- **Exchange Online: Graph is the only HTTP API left** for mailbox content. IMAP with OAuth
  also still works. Both need an app registration in Microsoft Entra ID.
- **On-premises (Exchange Server SE): EWS is unchanged.** NTLM, Kerberos, Basic and OAuth
  (hybrid or AD FS) still work. Graph cannot read on-premises mailboxes.
- **OWA has no documented API.** The old Outlook REST API was shut down from March 2024.
- **exchangelib is maintained, slowly, and supports OAuth.** Last release 5.6.0 on
  10 October 2025; its author will not add Graph.
- **For the plugin:** `mail` should be Graph over HTTPS (Exchange Online), and `mail[ews]`
  should be exchangelib for on-premises Exchange only.

## What the old client did

From `git show dc3289409f21:src/debox/modules/transfer/types/owa.py`:

- **`backend = graph`** (the default, Exchange Online). Standard library only (`urllib`).
  - Sign-in at `https://login.microsoftonline.com/<tenant>/oauth2/v2.0`: `oauth_client` is
    the client-credentials grant with scope `https://graph.microsoft.com/.default` and a client
    secret; `oauth_device` is the device-code grant with scope
    `offline_access https://graph.microsoft.com/Mail.Read`, then a saved refresh token.
  - List: `GET /v1.0/users/{mailbox}/mailFolders/{folder}/messages` with
    `$filter=hasAttachments eq true and receivedDateTime ge …`, `$top=50`, following
    `@odata.nextLink`.
  - Download: `GET …/messages/{id}/attachments`, then `…/attachments/{id}/$value` for each
    file attachment.
- **`backend = ews`** (on-premises). `exchangelib.Credentials(user, password)`,
  `auth_type=NTLM`, a fixed `server`, `autodiscover=False`, `access_type=DELEGATE`. It filters
  on `has_attachments` and `datetime_received` and reads `attachment.content`.
- Its own docstring already said Microsoft retires EWS in Exchange Online from October 2026.

The toolkit's `toolkit/tools/exchange/` check does the same two things (EWS with NTLM, Basic or
OAuth; Graph with a client secret). Nothing in the old code calls an OWA endpoint. So "OWA over
HTTP" in the design and Task 31 means, in practice, Graph.

## Route by route

| Route | Exchange Online | On-premises (Exchange Server SE) |
|---|---|---|
| OWA's own endpoints | No documented API *(inference)*. Outlook REST API shut down from 31 Mar 2024. | No documented API *(inference)*. The OWA host also serves EWS. |
| EWS | Being disabled since 1 Oct 2026; admin can re-enable until 1 Apr 2027; then gone. OAuth only. | Supported, no changes planned. NTLM, Kerberos, Basic, OAuth (HMA or AD FS). |
| Graph | Works. The named replacement. Entra app registration, OAuth. | Not available. Hybrid REST ended July 2023. |

### OWA

**Exchange Online.**
- Microsoft documents no API for the endpoints Outlook on the web itself calls *(inference:
  none found on Microsoft Learn)*. A client built on them would replay a browser sign-in and
  depend on internal behaviour that can change at any time.
- The HTTP API that did live on Outlook's own host, the Outlook REST API v2.0 and beta, was
  decommissioned "starting March 31, 2024", except for Outlook add-ins. Microsoft points to
  Graph instead ([Final reminder, 15 Feb 2024][rest-v2]).

**On-premises.**
- Outlook on the web signs in with forms, Basic, AD FS claims or Hybrid Modern Auth, and does
  not follow Exchange authentication policies ([AD FS modern auth][adfs]; [HMA][hma]). It is a
  browser app, not an API.
- REST access to on-premises mailboxes through Microsoft 365 ("hybrid REST") is "no longer
  available" since July 2023 ([Hybrid REST, deprecated][hybrid-rest]).
- *(Inference)* On-premises, "OWA" in practice means "the server Outlook on the web runs on".
  The documented API on that server is EWS (`https://<owa host>/EWS/Exchange.asmx`).

### EWS

**Exchange Online: being switched off.**
- July 2018: no more feature updates. 2023: disablement set for October 2026
  ([EWS deprecation in Exchange Online][ews-learn]).
- 5 Feb 2026: Microsoft announced a phased, admin-controllable plan
  ([EWS, your time is almost up][ews-endgame], updated 27 Oct 2026):
  - **1 October 2026:** any tenant whose `EWSEnabled` is still `Null` is set to `False` as the
    rollout proceeds, which blocks EWS for every app. Tenants that set `EWSEnabled` to `True`
    with an AppID allow list by the end of September are excluded.
  - **Until April 2027:** an admin can turn EWS back on ("Re-enabling EWS is possible until
    April 2027"), with `Set-OrganizationConfig -EWSEnabled $true` or Baseline Security Mode.
  - **1 April 2027:** EWS is fully disabled and admins lose the switch. "There will be no
    exceptions past April 2027."
  - The change is Exchange Online only: "no changes to EWS in Exchange Server".
- 21 Oct 2026: "Retirement of this protocol is now in progress." Microsoft pre-filled each
  tenant's allow list with apps seen in the last 60 days; list changes take 24 hours
  ([EWS application stopped working?][ews-stopped]).
- With `EWSEnabled = True`, only the app IDs in `EwsAllowedAppIDs` may use EWS. A blocked call
  gets HTTP 403 with an `X-EWS-Policy-Reason` header: "EWS is disabled for this user or tenant"
  or "EWS is blocked by policy for this user or tenant" ([Control access to EWS][ews-access]).

**Exchange Online: sign-in.**
- Basic authentication for EWS (and EAS, POP, IMAP, Autodiscover and others) is off in every
  tenant, and "no one (you or Microsoft support) can re-enable" it. The date was 1 October 2022
  (21Vianet: 31 March 2023); tenants with extensions followed in early 2023
  ([Basic auth deprecation][basic]). So NTLM or a password never works against Exchange Online.
- OAuth needs an app registered in Microsoft Entra ID ([EWS with OAuth][ews-oauth]):
  - **Delegated:** scope `https://outlook.office365.com/EWS.AccessAsUser.All`; the user or an
    admin consents; the app acts as the signed-in user.
  - **Application:** permission `full_access_as_app`, admin consent, a client secret, token
    scope `https://outlook.office365.com/.default`; the app must impersonate the target mailbox
    and send `X-AnchorMailbox`.
  - RBAC for Applications can scope app access to some mailboxes, with the role
    `Application EWS.AccessAsApp` ([RBAC for Applications][rbac-apps]).
- On top of that, from October 2026 the tenant admin must keep EWS enabled and the app's ID on
  the allow list (above).

**On-premises: supported.**
- Exchange Server SE became available on 1 July 2025 under the Modern Lifecycle Policy, with
  "no fixed end date" while kept up to date. Support for Exchange 2016 and 2019 ended in
  October 2025 ([Exchange SE is now available][se-ga]).
- EWS on Exchange Server is unchanged ([EWS, your time is almost up][ews-endgame]). In a hybrid
  organisation, on-premises mailboxes may keep using EWS while cloud mailboxes move to Graph
  (same source).
- Sign-in choices on the EWS virtual directory:
  - **NTLM and Negotiate (Kerberos).** Exchange's HTTP virtual directories accept several
    methods at once; Microsoft's examples show `{Ntlm, OAuth, Negotiate}` ([AD FS modern
    auth][adfs]; [HMA][hma]).
  - **Hybrid Modern Auth (HMA):** Exchange accepts OAuth tokens from Microsoft Entra ID for
    on-premises mailboxes. EWS: yes. Needs Exchange 2016 CU8+ or 2019 CU1+, users synced to
    Entra ID and the Hybrid Configuration Wizard ([HMA][hma]).
  - **AD FS modern auth (pure on-premises):** Exchange 2019 CU13+ and SE, AD FS as token
    issuer. EWS: yes; IMAP and POP: no ([AD FS modern auth][adfs]). The guide registers only
    Microsoft's own mail clients in an AD FS application group. *(Inference)* A script would
    need its own AD FS client registration, which the guide does not describe.
- NTLM has a horizon. Windows plans to disable network NTLM by default in the next major
  Windows Server release; it can be re-enabled by policy; timelines are "subject to change"
  ([Disabling NTLM by default, 29 Jan 2026][ntlm]). Exchange SE CU1 was planned to make
  Kerberos, not NTLMv2, the default between Exchange servers ([Exchange roadmap][roadmap]).
  *(Inference)* An NTLM-only client keeps working on today's servers but is the weakest choice
  for the long run; Kerberos or OAuth last longer.

### Microsoft Graph

**Exchange Online: works, and is the named replacement.**
- Microsoft recommends Graph for every EWS app ([EWS deprecation][ews-learn]).
- **List messages:** `GET /users/{id}/mailFolders/{id}/messages`, with OData `$filter`,
  `$select` and `$top` (1 to 1000, default 10), paging by `@odata.nextLink`. Least permission:
  `Mail.ReadBasic` (delegated) or `Mail.ReadBasic.All` (application); `Mail.Read` also works
  ([List messages][graph-list]).
- **Download attachments:** `GET …/messages/{id}/attachments/{id}/$value` returns the raw
  bytes. It needs `Mail.Read`. An attached Outlook item comes back as MIME; a cloud-link
  ("reference") attachment returns HTTP 405 ([Get attachment][graph-att]). `Mail.ReadBasic`
  excludes attachments and bodies ([RBAC for Applications][rbac-apps]), so `Mail.Read` is the
  real minimum for downloads.
- **Gaps that might matter later:** in-place archive mailboxes are not reachable through Graph
  yet (target Q4 2026); generic public folder and group mailbox access will never be added
  ([EWS deprecation][ews-learn]). The Inbox and normal folders are fully covered.

**Exchange Online: sign-in.**
- Always an app registration in Microsoft Entra ID. Two shapes:
  - **Delegated, for one person's own mailbox.** The device-code grant fits a terminal: the
    user signs in on another device; with `offline_access` the app gets a refresh token
    ([Device code flow][device-code]). But Microsoft "recommends blocking device code flow
    wherever possible" through Conditional Access ([Authentication flows][ca-flows]), so some
    tenants will refuse it. *(Inference)* The authorization-code flow with a local browser is
    the fallback; it is also listed for IMAP ([IMAP, POP and SMTP with OAuth][imap-oauth]).
  - **Application, no user.** Client-credentials grant with a client secret and admin
    consent ([EWS with OAuth][ews-oauth] shows the same shape for EWS). RBAC for
    Applications scopes it to chosen mailboxes and replaces Application Access Policies
    ([RBAC for Applications][rbac-apps]).
- Either way, a tenant admin may have to register the app or consent to `Mail.Read`.

**Exchange Online: what a Python client needs.**
- Plain HTTPS is enough. The token and Graph endpoints are documented REST; Microsoft
  recommends MSAL but documents the raw protocol ([Device code flow][device-code]). The old
  client did it with `urllib` alone.
- Package options, from PyPI on 2026-12-09:
  - `msal` 1.39.0 (17 Sep 2026): needs `requests`, `PyJWT[crypto]` and `cryptography`
    ([PyPI msal][pypi-msal]).
  - `msgraph-sdk` 1.67.0 (3 Dec 2026): needs `azure-identity`, `msgraph_core` and four
    `microsoft-kiota-serialization-*` packages, and its calls are `async`
    ([PyPI msgraph-sdk][pypi-graph]; the Python sample in [List messages][graph-list]).
- *(Inference)* `requests` (already in debox's `main` extra) plus optional `msal` is the light
  choice. The SDK adds weight and an async API for four or five GET calls.

**Is Graph the only route left for Exchange Online?** For an HTTP API, yes: Outlook REST is
gone and EWS goes on 1 April 2027. The other live route is IMAP or POP with OAuth (SASL
`XOAUTH2`), delegated (`IMAP.AccessAsUser.All`) or app-only (`IMAP.AccessAsApp`, plus
`New-ServicePrincipal` and `Add-MailboxPermission` by an admin)
([IMAP, POP and SMTP with OAuth][imap-oauth]). It needs the same app registration.

**On-premises: not available.**
- Graph access to on-premises mailboxes in hybrid ended in July 2023
  ([Hybrid REST, deprecated][hybrid-rest]).
- The 2026 "Graph hybrid workflow" for Exchange SE (May 2026 hotfix or later) covers rich
  coexistence only: free/busy, MailTips and profile pictures. It does not say third-party apps
  can read on-premises mailboxes through Graph ([Update hybrid to Graph][hybrid-graph]).

## exchangelib

- **Maintained, slowly.** Latest release 5.6.0 on 10 October 2025; before that 5.5.1 (March
  2025) and 5.5.0 (October 2024). Requires Python 3.10+. Marked "Production/Stable"
  ([PyPI exchangelib][pypi-exl]).
- Commits continue on `master`, the latest on 27 November 2026; the repository is not archived
  ([GitHub exchangelib][exl-repo]). The owner wrote almost all of it (2,207 of the commits
  counted by GitHub's contributor list).
- Exchange SE works: SE RTM "is code equivalent to Exchange Server 2019 CU15"
  ([What's new in Exchange SE][se-new]), and an unreleased exchangelib change only fixes the
  name it prints for SE ([PR #1377][exl-1377]).
- **No Graph, ever.** The owner on the EWS end-of-life issue: adding Graph is "a huge
  undertaking", better done in another package, and "I have no plans to take on this effort
  myself" ([issue #1359][exl-1359]).
- **OAuth: yes** ([exchangelib docs][exl-docs]):
  - `OAuth2Credentials` (client id, secret, tenant) with `access_type=IMPERSONATION` and
    `full_access_as_app` for app access;
  - `OAuth2AuthorizationCodeCredentials` for the authorization-code flow;
  - `OAuth2LegacyCredentials` for username and password through OAuth, delegated
    (`EWS.AccessAsUser.All`);
  - `O365InteractiveConfiguration` for an MSAL browser sign-in (the `msal` extra).
  - The docs describe OAuth only for Office 365; they do not mention AD FS.
- **Other sign-ins:** NTLM (default for on-premises), Kerberos (`GSSAPI`, extra `kerberos`),
  SSPI on Windows (extra `sspi`) and client certificates ([exchangelib docs][exl-docs];
  extras from [PyPI][pypi-exl]).

## What this means for the mail plugin

1. **Rename the base feature.** `mail` is "Microsoft Graph over HTTPS (Exchange Online)", not
   "OWA over HTTP". The port is the old `GraphMailbox`; nothing OWA-specific exists to port.
2. **Scope `mail[ews]` to on-premises Exchange.** On Exchange Online, EWS works today only if
   the tenant admin re-enabled it, and stops for good on 1 April 2027 *(inference: not worth
   building for)*. On Exchange Server SE it is the only documented API.
3. **Sign-in per feature.**
   - `mail` (Graph): `oauth_client` (client credentials; secret now, certificate later) and
     `oauth_device` (delegated, refresh token in the vault). Expect tenants that block device
     code; a local-browser authorization-code flow is the fallback. Least scope `Mail.Read`.
   - `mail[ews]`: NTLM as before; Kerberos or SSPI cost only an exchangelib extra; OAuth
     through HMA is possible with exchangelib's OAuth classes *(inference: not tested against
     an on-premises server)*.
4. **Dependencies.** Graph needs no new driver: `requests` is in `main` already; `msal` is
   optional. `exchangelib` stays in the `ews` extra only.
5. **Probe and errors.** Map EWS's 403 plus `X-EWS-Policy-Reason` to a hint ("the tenant admin
   has EWS off or this app is not on the allow list; Exchange Online EWS ends 1 April 2027").
   Map Graph 401/403 to "needs `Mail.Read` and consent, or the RBAC scope excludes this
   mailbox".
6. **Secrets** (client secret, refresh token, password) go to the vault, as
   [#16](https://github.com/karrystare-de/debox/issues/16) decided. Refresh tokens are long;
   [#26](https://github.com/karrystare-de/debox/issues/26) covers keyring size limits.

## Sources

[ews-learn]: https://learn.microsoft.com/en-us/exchange/clients-and-mobile-in-exchange-online/deprecation-of-ews-exchange-online
[ews-endgame]: https://techcommunity.microsoft.com/blog/exchange/exchange-online-ews-your-time-is-almost-up/4492361
[ews-stopped]: https://techcommunity.microsoft.com/blog/exchange/exchange-online-ews-application-stopped-working-do-this-/4566215
[ews-access]: https://learn.microsoft.com/en-us/exchange/client-developer/exchange-web-services/how-to-control-access-to-ews-in-exchange
[ews-oauth]: https://learn.microsoft.com/en-us/exchange/client-developer/exchange-web-services/how-to-authenticate-an-ews-application-by-using-oauth
[basic]: https://learn.microsoft.com/en-us/exchange/clients-and-mobile-in-exchange-online/deprecation-of-basic-authentication-exchange-online
[rest-v2]: https://devblogs.microsoft.com/microsoft365dev/final-reminder-outlook-rest-api-v2-0-and-beta-endpoints-decommissioning/
[hybrid-rest]: https://learn.microsoft.com/en-us/graph/hybrid-rest-support
[hybrid-graph]: https://techcommunity.microsoft.com/blog/exchange/update-your-exchange-se-hybrid-on-premises-rich-coexistence-to-graph/4517520
[se-ga]: https://techcommunity.microsoft.com/blog/exchange/exchange-server-subscription-edition-se-is-now-available/4424924
[se-new]: https://learn.microsoft.com/en-us/exchange/new-features
[roadmap]: https://techcommunity.microsoft.com/blog/exchange/exchange-server-roadmap-update/4132742
[adfs]: https://learn.microsoft.com/en-us/exchange/plan-and-deploy/post-installation-tasks/enable-modern-auth-in-exchange-server-on-premises
[hma]: https://learn.microsoft.com/en-us/microsoft-365/enterprise/configure-exchange-server-for-hybrid-modern-authentication
[ntlm]: https://techcommunity.microsoft.com/blog/windows-itpro-blog/advancing-windows-security-disabling-ntlm-by-default/4489526
[graph-list]: https://learn.microsoft.com/en-us/graph/api/user-list-messages?view=graph-rest-1.0
[graph-att]: https://learn.microsoft.com/en-us/graph/api/attachment-get?view=graph-rest-1.0
[rbac-apps]: https://learn.microsoft.com/en-us/exchange/permissions-exo/application-rbac
[device-code]: https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-device-code
[ca-flows]: https://learn.microsoft.com/en-us/entra/identity/conditional-access/concept-authentication-flows
[imap-oauth]: https://learn.microsoft.com/en-us/exchange/client-developer/legacy-protocols/how-to-authenticate-an-imap-pop-smtp-application-by-using-oauth
[pypi-exl]: https://pypi.org/project/exchangelib/#history
[pypi-msal]: https://pypi.org/project/msal/
[pypi-graph]: https://pypi.org/project/msgraph-sdk/
[exl-repo]: https://github.com/ecederstrand/exchangelib
[exl-docs]: https://ecederstrand.github.io/exchangelib/
[exl-1359]: https://github.com/ecederstrand/exchangelib/issues/1359
[exl-1377]: https://github.com/ecederstrand/exchangelib/pull/1377

- [Deprecation of EWS in Exchange Online][ews-learn] (Microsoft Learn, updated 3 Dec 2026)
- [Exchange Online EWS, your time is almost up][ews-endgame] (Exchange Team, 5 Feb 2026,
  updated 27 Oct 2026)
- [Exchange Online EWS application stopped working? Do this][ews-stopped] (Exchange Team,
  21 Oct 2026)
- [Control access to EWS in Exchange][ews-access] (Microsoft Learn, updated 7 Oct 2026)
- [Authenticate an EWS application by using OAuth][ews-oauth] (Microsoft Learn)
- [Deprecation of Basic authentication in Exchange Online][basic] (Microsoft Learn, updated
  16 Jul 2026)
- [Final reminder: Outlook REST API v2.0 and beta decommissioning][rest-v2] (Microsoft 365
  Developer Blog, 15 Feb 2024)
- [Use REST APIs in Exchange hybrid deployments (deprecated)][hybrid-rest] (Microsoft Learn)
- [Update your Exchange SE hybrid rich coexistence to Graph][hybrid-graph] (Exchange Team,
  7 May 2026, updated 31 Aug 2026)
- [Exchange Server Subscription Edition (SE) is now available][se-ga] (Exchange Team,
  1 Jul 2025)
- [What's new in Exchange Server SE][se-new] (Microsoft Learn, updated 5 Aug 2025)
- [Exchange Server roadmap update][roadmap] (Exchange Team, 7 May 2024, updated 13 Jun 2025)
- [Enable Modern Auth in Exchange Server on-premises][adfs] (Microsoft Learn, updated
  4 Nov 2026)
- [Configure Exchange Server to use Hybrid Modern Auth][hma] (Microsoft Learn, updated
  30 Oct 2026)
- [Advancing Windows security: disabling NTLM by default][ntlm] (Windows IT Pro Blog,
  29 Jan 2026, updated 22 Oct 2026)
- [List messages][graph-list] and [Get attachment][graph-att] (Microsoft Graph v1.0 reference)
- [RBAC for Applications in Exchange Online][rbac-apps] (Microsoft Learn, updated 27 Oct 2026)
- [OAuth 2.0 device authorization grant][device-code] and
  [Authentication flows in Conditional Access][ca-flows] (Microsoft Learn)
- [Authenticate an IMAP, POP or SMTP connection using OAuth][imap-oauth] (Microsoft Learn)
- [exchangelib on PyPI][pypi-exl], [repository][exl-repo], [docs][exl-docs],
  [issue #1359][exl-1359], [PR #1377][exl-1377]
- [msal on PyPI][pypi-msal], [msgraph-sdk on PyPI][pypi-graph]
