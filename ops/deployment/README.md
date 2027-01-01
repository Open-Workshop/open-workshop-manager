# Manual production release

Open the **Manual Open Workshop release** workflow in the Manager repository's
Actions tab. Select `main`, the service, and one of these modes:

- `check`: run tests and build artifacts on GitHub without server access.
- `probe`: do the same, then check the restricted SSH connection.
- `stage`: also transfer and install the prebuilt dependencies on the servers,
  then delete the staged release without restarting anything.
- `deploy`: stage, activate, health-check, and roll back on a failed health check.

Access and Botfilter are staged and activated on both Base and Storage. Storage
deploys its Loader and Distributor together. Scrapers are not part of this workflow. The
workflow refuses non-`main` runs, actors without maintain/admin permission,
and deployments whose source `main` moved after the build. Environments named
`production-<server>-<service>` must remain restricted to `main`; their SSH
secrets must never be made repository-wide. Each environment has its own key,
and the server binds that key to one service. Build jobs have no server keys.
Signing jobs use separate `production-sign-<service>` environments, with only
that service's signing key and no SSH credentials. Servers verify the signature,
service, host, operation, run, revision, expiry and artifact hash before doing
anything. A staging-only run never receives an activation authorization.

The SvelteKit website is built in [the website repository](https://github.com/Open-Workshop/open-workshop-website/actions/workflows/verify.yml)
on pushes to `main`. Its release artifact is separate from this workflow.

Manager and Access require Python 3.13 or newer. Production uses
CPython 3.15.3 on both Base and Storage. Before staging the first release,
install the interpreter at `/opt/ow-python/cpython-3.15.3-linux-x86_64-gnu/bin/python3.15`
on both hosts, update the bootstrap environment and install the matching
receiver. Retain the previous interpreters while rollback is possible.
Access uses the same tested wheels for both Linux x86-64 hosts.

Python wheels and Rust binaries are built by GitHub. On a server, an
unprivileged account installs only the supplied wheels offline and checks their
imports; no source compilation occurs. The receiver uses the Manager and Access checkouts under
`/var/www` on Base and release directories under `/opt/ow-ci` on Storage.
The Base venv changes via a symlink. Existing
configuration, secrets and untracked files are not included in the artifact.

The receiver refuses a Manager release when migration or DB files changed.
Review and perform any required database migration separately, then enable the
`migrations_prepared` option for that release. Storage may run its own existing startup schema checks; assess data
and binary compatibility before releasing changes to those checks. Health checks
cover service startup, not every user interaction or database migration.

Receivers are installed as `/usr/local/libexec/ow-ci-receive`. Their locked
down SSH keys cannot open a shell. `/opt/ow-ci/bootstrap` points to an existing
pip-enabled venv matching the server's Python version and must be retained.
`/etc/ow-ci/retention-hours` configures how long old CI releases are retained;
cleanup preserves the current and immediately previous release. Deployment
failures, including a failed rollback on the second Access host, must be
investigated from the workflow log before retrying.

Botfilter is built against the Nginx version and source checksum in
`nginx-source.env`. Each host refuses a different installed Nginx version and
tests the candidate module and managed assets with `nginx -t` before activation.
The production TOML, GeoIP databases and signing keys stay on the servers.
The receiver adds the browser-check file settings to the existing TOML on
activation. The JavaScript source and bundled obfuscator are shipped as separate
files. Issuer hosts require Node at `/usr/bin/node`; validator hosts do not run it.
Managed policy, templates and script are updated from the Botfilter repository;
if one of those files has been changed directly on a server, staging stops so
the change is not overwritten. Activation tests Nginx again, restarts it to
load the new module, and restores the previous files if the check fails. Each
host has a short interruption during its restart.
