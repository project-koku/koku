# On-prem upload verification

This run verifies the Koku implementation at commit `2c07c9329`. The [specification](spec.md) was written before implementation. The work proceeded autonomously without a separate spec approval.

| Spec | Coverage |
| --- | --- |
| U1 | Django client sends CMMO-format multipart and verifies both file field names, the exact success response, object contents and write order |
| U2 | Missing or malformed gateway identity and incomplete claims return `401`. The upload bypasses the user RBAC lookup. |
| U3 | Real PostgreSQL sources in separate orgs exercise scoped acceptance and rejection. Extraction exercises the direct-upload flag guard, and the staged task test verifies that the marker's flag reaches extraction. |
| U4–U5 | Malformed multipart, gzip boundaries and checksum errors, unsafe or duplicate tar entries, invalid manifests and date ranges, media type, content length and size limits |
| U6–U7 | Failure injected at each of the three writes yields `503`; failure after writing the marker still yields `202`. Existing staging tests cover marker reconciliation. |
| U8–U9 | JSON and form probes and all mode combinations for URL registration |

## Local results

- 169 tests passed using PostgreSQL 16.13 and Python 3.11.15. The run included the direct upload, on-prem URL gating, OpenAPI view, staging, staged worker and legacy Kafka suites. Coverage for the new upload module was 181/181 statements and 56/56 branches.
- All repository pre-commit checks and the Red Hat gitleaks hook passed.
- The full local parallel run found 5,214 tests and reported results for 3,506 with 5 failures and 268 errors, including closed PostgreSQL connections. The same run on untouched main (`96227f042`) also hit closed connections and then aborted when the runner could not serialize a worker exception. The focused suite passed independently.
- Four isolated negative controls failed on the intended assertions after separately removing request identity validation, source org scoping, the pending-marker write and the worker's direct-upload scope guard.
- A local Gunicorn instance received an upload from the [current CMMO streaming encoder](https://github.com/project-koku/koku-metrics-operator/blob/b4fb40ac2bf4bbcb33ae6af2363f3198fa400081/internal/crhchttp/http_cloud_dot_redhat.go#L52-L108) using a Go-generated CMMO-layout archive. It returned `202` with the matching header and body request ID. MinIO held the original bytes, receipt and pending marker. Running the staging reconciler registered the pending row in PostgreSQL using the expected org and direct-upload flag.
- The local HTTP run used the gateway identity format and loopback connections. Envoy JWT filtering, NetworkPolicy, and report-to-Cost processing remain integration checks for [the operator rollout](plan.md#2-operator-wiring-and-lab-verification). The project targets Python 3.12 in CI.

## Reproduce the focused checks

Use the repository's [PostgreSQL test setup](../../agent/testing.md), then run:

```sh
pipenv run coverage run --branch koku/manage.py test --noinput \
  api.test.test_onprem_upload api.test.test_onprem_url_gating api.openapi.test_openapi \
  masu.test.external.downloader.ocp.test_payload_landing \
  masu.test.processor.ocp.staged_payloads.test_process_staged \
  masu.test.external.test_kafka_msg_handler
pipenv run coverage report --include='*/api/onprem_upload.py' --show-missing --fail-under=100
pipenv run pre-commit run --all-files
pipenv run pre-commit run --config ~/.config/pre-commit/config.yaml
```

The coverage threshold applies to the new upload view, parser and archive validation. The suite exercises the default route configuration and uses an enabled on-prem configuration for the new endpoint. The operator follow-up will test the deployed configuration.

### Python 3.12 archive validation

The CI failure reproduced on Python 3.12.14. Its tar reader bypassed the overridden `TarInfo.frombuf` hook while advancing through an archive. The upload parser now validates each raw header using the public `TarInfo.frombuf` function before reading or skipping the member's body. The malformed-archive matrix rejects non-regular entries, invalid checksums, truncated members and missing terminators on Python 3.11 and 3.12. The focused Django regression suite passed again with full coverage of the upload module.
