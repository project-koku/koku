# On-prem Cost upload rollout plan

The [upload specification](spec.md) defines the CMMO compatibility boundary. The [staging pipeline](../../../koku/masu/external/downloader/ocp/payload_landing/) already has storage, registration, reconciliation and an OCP consumer.

## 1. Koku endpoint

- Use a branch in a separate worktree from current Koku main. Use the existing Python environment, scratch PostgreSQL 16 and Koku's Django tests. No additional runtime packages.
- Document the on-prem gateway operation in [OpenAPI](../../specs/openapi.json). Add the gated Django route and view, reuse S3 staging writes, and preserve org scoping when the staged worker rechecks a source.
- Exercise the public URL and middleware with a CMMO-format multipart request, real archive parser and database lookup. Inject failures only at S3 and Celery boundaries. Run legacy staging and routing tests alongside the new coverage. Check that source isolation and acceptance order assertions fail under deliberate local regressions.
- Open a draft Koku PR with the spec, implementation, test results and remaining integration checks.

## 2. Operator wiring and lab verification

- Add an opt-in Koku backend in the operator. Deploy Koku's upload route with its own internal Service and a NetworkPolicy allowing only the gateway. Keep the public upload URL and TLS, JWT validation and identity replacement. Point the existing readiness path at the new deployment's health endpoint.
- Carry over profile and custom upload limits, align gateway and worker timeouts, and bound temporary storage and concurrency. Check that the gateway preserves a usable content length for real CMMO uploads. Validate browser and other clients separately if they become part of the supported upload contract.
- On Beaker `beaker-0`, verify missing/invalid JWTs and an invalid audience at Envoy, a same-org CMMO upload through to Cost data, a failed cross-org source lookup, and reconciliation after a broker interruption. Verify that the upload Service cannot be reached by other workloads. Exercise retries, the configured upload size boundary and concurrent reports before making the backend the default.

## 3. Cutover and retirement

- Switch Envoy to Koku for new reports. Retain the legacy listener, its Kafka topic and the old bucket until the legacy consumer group is caught up and all previously acknowledged reports have been handed off. Verify this with an in-flight upload during rollout.
- Keep a rollback route to Ingress until the new backend has processed real reports. Staged uploads continue through the worker during rollback.
- Once drained, omit Ingress, its bucket prerequisite and the upload listener for the Koku backend. Make Kafka optional for Cost-only deployments by gating the remaining ROS-related publishers and prerequisites. Retain Kafka for ROS deployments. Cover fresh Cost-only installs, migration and rollback in operator integration tests.
