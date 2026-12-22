# On-prem CMMO direct upload specification

[COST-8653](https://redhat.atlassian.net/browse/COST-8653) moves the on-prem Cost upload path from Insights Ingress and Kafka to Koku. This specification covers the first, opt-in Koku backend. See the [implementation and rollout plan](plan.md).

## Wire contract

The Koku [OpenAPI document](../../specs/openapi.json) describes this operation under the on-prem gateway server. The baseline is the [Ingress OpenAPI document](https://github.com/RedHatInsights/insights-ingress-go/blob/9905a39111f7e9b3d5c94aeffd043e34f65290bc/internal/api/openapi.json), its [upload handler](https://github.com/RedHatInsights/insights-ingress-go/blob/9905a39111f7e9b3d5c94aeffd043e34f65290bc/internal/upload/upload.go), and the [CMMO request encoder](https://github.com/project-koku/koku-metrics-operator/blob/b4fb40ac2bf4bbcb33ae6af2363f3198fa400081/internal/crhchttp/http_cloud_dot_redhat.go#L52-L108).

| Boundary | Ingress | Koku direct upload |
| --- | --- | --- |
| URL | `POST /api/ingress/v1/upload` | Same URL and method |
| Request | Multipart `file`, with `upload` fallback; routes multiple vendors from the part media type | Same file fields; CMMO's `application/vnd.redhat.hccm.tar+tgz` part type; requires a bounded request with `Content-Length`, which the CMMO encoder supplies |
| Identity | Gateway authenticates, Ingress receives `X-Rh-Identity` | Same gateway contract; Koku scopes source lookup to the verified org |
| Acceptance | `202`, `x-rh-insights-request-id`, JSON `request_id` and `upload` | Same. Use the observed `upload.account_number` and `upload.org_id` fields. The Ingress schema calls the first field `account`. |
| Connectivity probe | `test=test` form field or JSON object `{"test":"test"}` gives `200` | Preserve authenticated form and JSON probes without accepting a report |
| Unsupported API surface | Version, tracker, platform metadata and Advisor-specific `201` | Outside the CMMO upload contract. The operator will map the existing public readiness path to the health endpoint of the deployment that serves uploads. |
| Invalid reports | Ingress can acknowledge an upload before validating its source and manifest | Reject a malformed archive with `400`. Return one `409` for a missing or foreign source or a provider that's still provisioning. |

Enable the route only when both `ONPREM` and `ONPREM_DIRECT_UPLOAD` are true. The latter defaults to false. A Koku deployment can enable it only when the operator restricts that deployment's inbound traffic to the authenticated Envoy gateway. This applies to a dedicated upload deployment and to the regular API deployment. Koku accepts the gateway-issued identity on this route without a user entitlement or an RBAC call. Upload access is org-wide for registered sources. Source registration and role enforcement stay on the existing Sources API.

The archive uses flat regular files with a single `manifest.json`. CMMO writes this layout as USTAR with its [tar writer](https://github.com/project-koku/koku-metrics-operator/blob/b4fb40ac2bf4bbcb33ae6af2363f3198fa400081/internal/packaging/packaging.go#L213-L275). Nise, which QE uses to send test reports, archives a temporary directory with Python's `tarfile`. Its archives also contain a leading unnamed root directory entry and per-member PAX headers. The view accepts those additions only. A PAX header may carry `mtime`, `atime`, `ctime` and `path` records. A `path` record replaces the member name and is validated like the name it replaces. The view rejects links, other directories, nested or unsafe names, duplicate members, GNU and global extension headers, and any other PAX record. The validation step inspects the archive without extracting report files. A declared report interval is limited to 366 days to bound the worker's per-day metadata calculation.

## Acceptance criteria

| ID | Input or failure | Observable result |
| --- | --- | --- |
| U1 | Authenticated CMMO multipart upload for an active source in the same org | `202` JSON, generated request ID echoed in the response header, byte-for-byte archive plus receipt then pending marker in the Koku bucket, and best-effort registration; the `upload` fallback has the same behavior |
| U2 | No identity, malformed identity, or missing org/account | `401`; no source lookup, staging or enqueue |
| U3 | Unknown cluster, a cluster in a different org, or a source without a provisioned provider | Identical `409` responses; no staging. Tenant lookup uses the authenticated identity, and the worker always uses org-scoped lookup for these uploads even if the legacy cross-org flag is enabled. |
| U4 | Missing file, malformed multipart or corrupt gzip/tar, missing or invalid manifest, duplicate archive member, or archive structure or PAX metadata outside the accepted CMMO and Nise layouts | `400`; no staging. Unmodified CMMO and Nise archives are accepted. |
| U5 | Unsupported media type, missing `Content-Length`, oversize file/request/archive, or excessive archive members | `415`, `411`, or `413` respectively; no staging. The file cap is `ONPREM_UPLOAD_MAX_BYTES` (100 MiB by default), with 1 MiB extra for multipart framing. Apply the existing Koku expanded-byte/member limits and 10 MiB manifest cap. |
| U6 | Tarball, receipt or marker write fails | `503`; no enqueue and no false acceptance. The marker is the last write. Partially completed writes can leave unreferenced objects. |
| U7 | Celery submission or lock `s3_key` update fails after the marker is written | `202`; the lock stays and the existing staging reconciler can discover the durable pending marker. |
| U11 | Retry while the same `(org_id, cluster_id, assembly_id)` is pending or processing | `409` with no second copy staged; the client retains the report and retries later. The staging row written before the S3 writes is the in-flight lock, enforced by a partial uniqueness constraint that also covers concurrent requests. |
| U12 | Retry after that assembly was processed, within the staging retention window | `202` echoing the original request ID, with no second copy staged or enqueued. A failed row does not block a new upload; dead locks — with no staged marker or receipt — are removed by the reconciler after the lock grace, and the lock row records its S3 key as soon as staging is durable. |
| U8 | Authenticated form or JSON probe | `200` with the same JSON shape and request ID header; no source lookup or writes |
| U9 | SaaS or on-prem with the backend disabled | The new route is absent. The legacy Kafka ingestion path and its flag behavior are preserved. |
| U10 | The view returns an upload or probe outcome | One structured record with the request ID in `tracing_id`, numeric HTTP status, verified org, and the cluster ID from the validated manifest. On `409`, the cluster ID is the one the client reported. Use null when the org or manifest is unavailable. Exclude the encoded identity and request body. |

A `202` commits to durable staging and asynchronous processing. The worker can still reject bad report data or a source removed after acceptance. Uploads are idempotent per `(org_id, cluster_id, assembly_id)` while a copy is pending or processing (`409`) and for the retention window after it is processed (`202` without re-staging), so a retry after a lost response does not create a second copy. The marker registration path applies the same dedupe, so a Kafka redelivery of the same assembly drops its copy instead of staging one. CMMO retains its local report on non-`202` responses. [CMMO acceptance handling](https://github.com/project-koku/koku-metrics-operator/blob/b4fb40ac2bf4bbcb33ae6af2363f3198fa400081/internal/controller/costmanagementmetricsconfig_controller.go#L674-L697)
