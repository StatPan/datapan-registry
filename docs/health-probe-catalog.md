# Health probe catalog contract

`reports/health-probe-catalog.json` is the Registry-owned, versioned input to one-shot `datapan.health-probe.v1` executions. It binds stable `operation_id` policy keys to current Registry selectors and to the operation-key alias emitted by datapan-cli. Display names and CLI operation keys remain aliases; consumers persist the Registry operation ID as the immutable identity.

An entry is executable only when its eligibility status is `eligible` or `credential_required` and the schema supplies a bounded execution policy. Credential requirements describe only type and scope. Safe parameters are generator constraints, never query values, and request budget is fixed to one. Freshness is `not_asserted` unless an entry opts into an explicit timestamp path, format, timezone, and age bound. A `not_asserted` entry records whether its upstream timestamp contract is not yet reviewed or its response has no stable timestamp; it is never a claim that the data is fresh. Empty data is always an observation, not an outage decision.

The catalog intentionally excludes credentials, generated query values, response rows, mutable receipts, and live health state. A runner supplies credentials and evaluates a request; Datapan Status stores or projects the resulting mutable observations outside the Registry release. A `not_asserted` freshness policy is not a fresh/stale claim: the Healthcheck stores and presents probe availability and last observation as its separate runtime state.

The reviewed set contains ten canaries: seven data.go.kr gateway routes and three registered external-adapter routes. `fixtures/health-probe-catalog/cli-health-probe-v1.json` proves that every selector resolves to the contract used by datapan-cli. The operation-key algorithm remains `datapan-cli-health-operation-key-v1`; the CLI receives the Service Key only at execution time and emits a redacted `datapan.health-probe.v1` receipt.

## SISUL gateway selection

Policy version 2 of `dpr-op-00000009` selects the current official SISUL gateway dataset `15158559`, operation `69640`, using the existing canonical GET contract at `apis.data.go.kr` path `/B553774/Publicgarage/getPublicgarageQry`. Only `pageNo=1` and `numOfRows=1` are approved; the request budget remains one. The service key and service entitlement must still be supplied and verified at execution.

The official metadata for the previously selected `15109030` now reports that the dataset does not exist. The [current official gateway dataset](https://www.data.go.kr/data/15158559/openapi.do) identifies SISUL and the same bus-depot operation; its matching operation is already present in the canonical Registry. `policy/health-probe-canaries.json` records both metadata identities, acquisition time and digests, the old/new operation selectors and the version change.

This is a reviewed change of the logical monitor's selected API. It does not assert an official retirement date, a redirect relationship or a successful live gateway response. Both canonical records and historical failure evidence are retained. Consumers must adopt the exact newly published catalog/revision and policy version; an observation of the previous API cannot be accepted as a result for this version. Source/immutable publication proof and actual provider/runtime acceptance remain separate.

Each endpoint now declares its upstream `http` or `https` scheme. Consumers must preserve that scheme rather than reconstruct every request as HTTPS. This catalog requires the transport support in datapan-cli #178 (planned release v0.1.40); the older v0.1.37 baseline and v0.1.39 runtime cannot prove execution of this contract. Publication and consumer installation must be verified separately from source validation. Source query values are excluded; the bounded parameter policy alone supplies request parameters.

## SSIS resource v2 & KORAD gateway selections (2026-12-10)

Policy version 2 of `dpr-op-00000004` retains dataset `15001839` (`한국사회보장정보원_자원정보서비스 현황`, operation `26193`) with a reviewed Registry-owned endpoint correction from retired v1 path `/B554287/resrceInfoInqireService/getPrvateResrcByProvdServiceInfoInqire` to current v2 HTTPS path `/B554287/resrceInfoInqireService2/getPrvateResrcByProvdServiceInfoInqire2` per the [official operation specification](https://www.data.go.kr/data/15001839/openapi.do) (`dateModified: 2026-09-01`).

Policy version 2 of `dpr-op-00000007` selects the current official KORAD gateway dataset `15158782` (`한국원자력환경공단_방사성폐기물처분장 기상데이터_정보_GW`, operation `69212`) at `https://apis.data.go.kr/B553023/weatherMoniterSvc/getWeatherMoniterDataList`, because official metadata for previously selected `15004206` now reports that the dataset does not exist. Both canonical records and historical evidence are retained in `policy/health-probe-canaries.json`.

`scripts/validate-health-probe-catalog.py` checks Registry resolution, CLI operation-key compatibility, bounded parameters, dependency classification, fixture coverage, mutable-data exclusion, and release-manifest digests. Consumers must retain the catalog's `source_registry` SHA-256 and their consumed manifest provenance with each observation so a public status result remains traceable to this immutable policy input.
