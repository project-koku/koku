# On-prem upload verification

The following checks cover the [direct upload contract](spec.md#acceptance-criteria).

| Spec | Coverage |
| --- | --- |
| U1 | Django client sends CMMO-format multipart and verifies both file field names, the exact success response, object contents and write order |
| U2 | Missing or malformed gateway identity and incomplete claims return `401`. The upload bypasses the user RBAC lookup. |
| U3 | Real PostgreSQL sources in separate orgs exercise scoped acceptance and rejection. Extraction exercises the direct-upload flag guard, and the staged task test verifies that the marker's flag reaches extraction. |
| U4–U5 | Malformed multipart, gzip boundaries and checksum errors, unsafe or duplicate tar entries, invalid manifests and date ranges, media type, content length and size limits. CMMO-format and Nise 5.4.6 fixture archives are staged byte-for-byte and extract in the worker. A Python `tarfile` archive built the way Nise builds one, with long names, exercises PAX `path` records. Unsupported, malformed or misplaced PAX records and directory entries return `400`. |
| U6–U7 | Failure injected at each of the three writes yields `503`; failure after writing the marker still yields `202`. Existing staging tests cover marker reconciliation. |
| U8–U9 | JSON and form probes and all mode combinations for URL registration |
| U10 | Structured outcome logs for accepted uploads and expected rejections, including request correlation and exclusion of identity data |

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

The coverage threshold applies to the upload view, parser and archive validation. For gateway and cluster checks, see the [operator rollout plan](plan.md#2-operator-wiring-and-lab-verification).
