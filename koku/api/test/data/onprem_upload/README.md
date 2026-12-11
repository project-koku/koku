# On-prem upload producer archives

Regression fixtures for `api.test.test_onprem_upload`. Each archive keeps the tar layout of a client that uploads reports to the on-prem endpoint.

| File | Producer | Layout |
| --- | --- | --- |
| `cmmo-packager.tar.gz` | Go `archive/tar` with the header fields from CMMO's `addFileToTarWriter` | Flat USTAR regular files, whole-second mtimes |
| `nise-5.4.6.tar.gz` | `koku-nise==5.4.6` `ocp_create_report` with `insights_upload` | Unnamed root directory entry, then a PAX `mtime` header before each regular file |

The CMMO fixture was written by a small Go program that copies the `tar.Header` fields CMMO sets: name, size, mode `0644` and modification time. It has the same layout as a current CMMO archive from a lab cluster, with smaller report content.

The Nise fixture is one per-file upload archive that Nise generated for a one-day report. Only the owner name fields in its tar headers were replaced. All other tar bytes are unchanged, and the gzip wrapper was regenerated.
